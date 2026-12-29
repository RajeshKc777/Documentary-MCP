"""Async job manager for long-running MCP builds with cancellation/stale recovery."""
from __future__ import annotations

import concurrent.futures as cf
import json
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable

from . import config, runtime

ACTIVE_STATUSES = ("queued", "running", "cancelling")
TERMINAL_STATUSES = ("done", "error", "cancelled", "timed_out", "interrupted")


class JobConflictError(RuntimeError):
    """Raised when an exclusive project already has another active job."""

    def __init__(self, message: str, job: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.job = job or {}


class JobManager:
    def __init__(self, max_workers: int | None = None) -> None:
        workers = int(max_workers or config.job_workers())
        self._max_workers = max(1, workers)
        self._executor = cf.ThreadPoolExecutor(
            max_workers=self._max_workers, thread_name_prefix="docmaker-job"
        )
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._futures: dict[str, cf.Future] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._stop = threading.Event()
        config.ensure_home()
        self._load_existing()
        self._janitor = threading.Thread(
            target=self._janitor_loop, name="docmaker-job-janitor", daemon=True
        )
        self._janitor.start()

    # ------------------------------------------------------------------ persistence
    def _path(self, job_id: str) -> Path:
        return config.JOBS_DIR / f"{job_id}.json"

    def _load_existing(self) -> None:
        if not config.JOBS_DIR.exists():
            return
        for p in sorted(config.JOBS_DIR.glob("*.json")):
            try:
                j = json.loads(p.read_text(encoding="utf-8"))
                j.setdefault("id", p.stem)
                if j.get("status") in ACTIVE_STATUSES:
                    j["status"] = "interrupted"
                    j["error"] = "Server restarted before the job finished"
                    j["interrupted"] = True
                    j["finished_at"] = int(time.time())
                    j["updated_at"] = int(time.time())
                    j["cancel_requested"] = True
                    self._persist(j)
                self._jobs[j["id"]] = j
            except Exception:  # noqa: BLE001
                continue

    def _persist(self, job: dict[str, Any]) -> None:
        try:
            path = self._path(job["id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(job, indent=1, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ stale recovery
    def _summary_locked(self, job: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        now = now if now is not None else time.time()
        prog = job.get("progress") or []
        return {
            "id": job["id"],
            "kind": job.get("kind"),
            "project": job.get("project"),
            "status": job.get("status"),
            "created_at": job.get("created_at"),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "progress_percent": job.get("progress_percent"),
            "stage": job.get("stage"),
            "eta_seconds": job.get("eta_seconds"),
            "cancel_requested": bool(job.get("cancel_requested")),
            "stale": bool(job.get("stale")),
            "last_progress": prog[-1]["msg"] if prog else "",
            "error": job.get("error"),
        }

    def _reap_stale_locked(self) -> None:
        now = time.time()
        stale_after = config.job_stale_seconds()
        queue_after = config.job_queue_timeout()
        for job in self._jobs.values():
            status = job.get("status")
            jid = job.get("id")
            if status == "queued":
                created = float(job.get("created_at") or now)
                age = now - created
                if age > queue_after:
                    fut = self._futures.get(jid or "")
                    canceled = bool(fut and fut.cancel())
                    ev = self._cancel_events.get(jid or "")
                    if ev:
                        ev.set()
                    if canceled:
                        self._cancel_events.pop(jid or "", None)
                    job["status"] = "timed_out"
                    job["error"] = f"Job expired in queue after {int(age)}s"
                    job["finished_at"] = int(now)
                    job["updated_at"] = int(now)
                    job["stale"] = True
                    job["cancel_requested"] = True
                    self._persist(job)
            elif status in ("running", "cancelling"):
                last = float(
                    job.get("last_progress_at")
                    or job.get("heartbeat_at")
                    or job.get("started_at")
                    or job.get("created_at")
                    or now
                )
                age = now - last
                if age > stale_after:
                    ev = self._cancel_events.get(jid or "")
                    if ev:
                        ev.set()
                    job["status"] = "timed_out"
                    job["error"] = f"No progress for {int(age)}s; marked stale/timed out"
                    job["finished_at"] = int(now)
                    job["updated_at"] = int(now)
                    job["stale"] = True
                    job["cancel_requested"] = True
                    self._persist(job)

    def _reap_stale(self) -> None:
        with self._lock:
            self._reap_stale_locked()

    def _janitor_loop(self) -> None:
        while not self._stop.wait(5.0):
            try:
                self._reap_stale()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        self._stop.set()
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ submit
    def find_active(
        self,
        project: str | None = None,
        kinds: list[str] | tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        self._reap_stale()
        with self._lock:
            now = time.time()
            out = []
            for job in self._jobs.values():
                if job.get("status") not in ACTIVE_STATUSES:
                    continue
                if project is not None and job.get("project") != project:
                    continue
                if kinds is not None and job.get("kind") not in kinds:
                    continue
                out.append(self._summary_locked(job, now))
            out.sort(key=lambda j: j.get("created_at") or 0)
            return out

    def submit_with_info(
        self,
        kind: str,
        project: str | None,
        fn: Callable[..., Any],
        args: tuple = (),
        kwargs: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        exclusive_project: bool = False,
    ) -> dict[str, Any]:
        now_f = time.time()
        now = int(now_f)
        job_id = "job_" + uuid.uuid4().hex[:12]
        with self._lock:
            self._reap_stale_locked()
            active = [j for j in self._jobs.values() if j.get("status") in ACTIVE_STATUSES]
            if dedupe_key:
                existing = next((j for j in active if j.get("dedupe_key") == dedupe_key), None)
                if existing is not None:
                    return {
                        "job_id": existing["id"],
                        "duplicate": True,
                        "kind": existing.get("kind"),
                        "project": existing.get("project"),
                        "status": existing.get("status"),
                    }
            if exclusive_project and project is not None:
                conflict = next((j for j in active if j.get("project") == project), None)
                if conflict is not None:
                    raise JobConflictError(
                        f"Project '{project}' already has active job {conflict['id']} "
                        f"({conflict.get('kind')}, {conflict.get('status')}); wait or cancel it first.",
                        job=self._summary_locked(conflict, now_f),
                    )
            job: dict[str, Any] = {
                "id": job_id,
                "kind": kind,
                "project": project,
                "status": "queued",
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "updated_at": now,
                "heartbeat_at": now_f,
                "last_progress_at": now_f,
                "progress": [],
                "progress_fraction": None,
                "progress_percent": 0.0,
                "stage": "queued",
                "eta_seconds": None,
                "cancel_requested": False,
                "dedupe_key": dedupe_key,
                "result": None,
                "error": None,
                "meta": meta or {},
            }
            event = threading.Event()
            self._jobs[job_id] = job
            self._cancel_events[job_id] = event
            self._persist(job)

        def progress(
            msg: str,
            fraction: float | None = None,
            eta_seconds: float | None = None,
            stage: str | None = None,
            **extra: Any,
        ) -> None:
            if event.is_set():
                raise runtime.JobCancelled("Job cancelled")
            now_p = time.time()
            with self._lock:
                if event.is_set() or job.get("status") in ("cancelled", "timed_out", "interrupted"):
                    raise runtime.JobCancelled("Job cancelled")
                entry: dict[str, Any] = {"t": round(now_p - now_f, 2), "msg": str(msg)[:500]}
                if fraction is not None:
                    try:
                        frac = round(max(0.0, min(1.0, float(fraction))), 4)
                    except (TypeError, ValueError):
                        frac = None
                    if frac is not None:
                        entry["fraction"] = frac
                        job["progress_fraction"] = frac
                        job["progress_percent"] = round(frac * 100.0, 1)
                if eta_seconds is not None:
                    try:
                        eta = round(max(0.0, float(eta_seconds)), 1)
                    except (TypeError, ValueError):
                        eta = None
                    if eta is not None:
                        entry["eta_seconds"] = eta
                        job["eta_seconds"] = eta
                if stage:
                    entry["stage"] = str(stage)
                    job["stage"] = str(stage)
                elif str(msg).startswith("=== step:"):
                    job["stage"] = str(msg).split("step:", 1)[1].strip(" =")[:80]
                job["progress"].append(entry)
                if len(job["progress"]) > 300:
                    job["progress"] = job["progress"][-300:]
                job["last_progress_at"] = now_p
                job["heartbeat_at"] = now_p
                job["updated_at"] = int(now_p)
                self._persist(job)

        def runner() -> dict[str, Any] | None:
            with self._lock:
                if event.is_set() or job.get("status") in ("cancelled", "timed_out", "interrupted"):
                    if job.get("status") == "queued":
                        job["status"] = "cancelled"
                        job["cancel_requested"] = True
                        job["error"] = "Job cancelled before start"
                        job["finished_at"] = int(time.time())
                        job["updated_at"] = int(time.time())
                    self._persist(job)
                    return job.get("result")
                job["status"] = "running"
                job["stage"] = "starting"
                job["started_at"] = int(time.time())
                job["last_progress_at"] = time.time()
                job["heartbeat_at"] = time.time()
                job["updated_at"] = int(time.time())
                self._persist(job)

            tokens = runtime.bind_cancel_event(event, job_id)
            try:
                kw = dict(kwargs or {})
                kw["progress"] = progress
                result = fn(*args, **kw)
                with self._lock:
                    if job.get("status") in ("cancelled", "timed_out", "interrupted") or event.is_set():
                        if job.get("status") not in ("cancelled", "timed_out", "interrupted"):
                            job["status"] = "cancelled"
                            job["error"] = "Job cancelled"
                        job["finished_at"] = int(time.time())
                        job["updated_at"] = int(time.time())
                    else:
                        job["result"] = result
                        job["status"] = "done"
                        job["stage"] = "done"
                        job["progress_percent"] = 100.0
                        job["progress_fraction"] = 1.0
                        job["eta_seconds"] = 0.0
                        job["finished_at"] = int(time.time())
                        job["updated_at"] = int(time.time())
                    self._persist(job)
                return result
            except runtime.JobCancelled:
                with self._lock:
                    if job.get("status") not in ("timed_out", "interrupted"):
                        job["status"] = "cancelled"
                        job["error"] = "Job cancelled"
                    job["cancel_requested"] = True
                    job["finished_at"] = int(time.time())
                    job["updated_at"] = int(time.time())
                    self._persist(job)
                return None
            except Exception as exc:  # noqa: BLE001
                tb = traceback.format_exc()
                with self._lock:
                    if job.get("status") not in ("timed_out", "interrupted"):
                        if event.is_set() or job.get("cancel_requested"):
                            job["status"] = "cancelled"
                            job["error"] = "Job cancelled"
                        else:
                            job["status"] = "error"
                            job["error"] = f"{type(exc).__name__}: {exc}"
                            job["traceback"] = tb[-2500:]
                        job["finished_at"] = int(time.time())
                        job["updated_at"] = int(time.time())
                    self._persist(job)
                return None
            finally:
                runtime.reset_cancel_event(tokens)
                with self._lock:
                    if job.get("status") not in ACTIVE_STATUSES:
                        self._cancel_events.pop(job_id, None)

        fut = self._executor.submit(runner)
        with self._lock:
            self._futures[job_id] = fut
        return {"job_id": job_id, "duplicate": False, "kind": kind, "project": project, "status": "queued"}

    def submit(
        self,
        kind: str,
        project: str | None,
        fn: Callable[..., Any],
        args: tuple = (),
        kwargs: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        exclusive_project: bool = False,
    ) -> str:
        return self.submit_with_info(
            kind,
            project,
            fn,
            args=args,
            kwargs=kwargs,
            meta=meta,
            dedupe_key=dedupe_key,
            exclusive_project=exclusive_project,
        )["job_id"]

    # ------------------------------------------------------------------ query
    def _queue_position_locked(self, job: dict[str, Any]) -> int | None:
        if job.get("status") != "queued":
            return None
        queued = sorted(
            [j for j in self._jobs.values() if j.get("status") == "queued"],
            key=lambda j: (j.get("created_at") or 0, j.get("id") or ""),
        )
        for idx, item in enumerate(queued, start=1):
            if item.get("id") == job.get("id"):
                return idx
        return None

    def _job_view_locked(self, job: dict[str, Any], progress_tail: int = 30) -> dict[str, Any]:
        now = time.time()
        out = dict(job)
        prog = list(job.get("progress") or [])
        out["progress_count"] = len(prog)
        out["progress_tail"] = prog[-progress_tail:] if progress_tail else []
        out.pop("progress", None)
        out["last_progress"] = prog[-1]["msg"] if prog else ""
        out.pop("traceback", None)
        status = out.get("status")
        start = out.get("started_at") or out.get("created_at")
        end = out.get("finished_at") or now
        elapsed = max(0.0, float(end) - float(start)) if start else 0.0
        out["elapsed_seconds"] = round(elapsed, 1)
        if status == "done":
            out["progress_percent"] = 100.0
            out["eta_seconds"] = 0.0
        else:
            frac = out.get("progress_fraction")
            if status == "running" and out.get("eta_seconds") is None and frac is not None:
                try:
                    f = float(frac)
                    if 0.0 < f < 1.0 and elapsed > 0:
                        out["eta_seconds"] = round(elapsed * (1.0 - f) / f, 1)
                except (TypeError, ValueError):
                    pass
            if status == "queued":
                out["eta_seconds"] = None
        out["queue_position"] = self._queue_position_locked(job)
        out["cancel_requested"] = bool(job.get("cancel_requested"))
        out["stale"] = bool(job.get("stale"))
        return out

    def get(self, job_id: str, progress_tail: int = 30) -> dict[str, Any] | None:
        self._reap_stale()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                p = self._path(job_id)
                if not p.exists():
                    return None
                try:
                    job = json.loads(p.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    return None
            return self._job_view_locked(job, progress_tail=progress_tail)

    def wait(self, job_id: str, timeout: float = 60.0) -> dict[str, Any] | None:
        with self._lock:
            fut = self._futures.get(job_id)
        if fut is not None:
            try:
                fut.result(timeout=max(0.0, float(timeout)))
            except cf.TimeoutError:
                pass
            except Exception:  # noqa: BLE001
                pass
        return self.get(job_id, progress_tail=10)

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        self._reap_stale()
        with self._lock:
            now = time.time()
            jobs = sorted(
                self._jobs.values(), key=lambda j: j.get("created_at", 0), reverse=True
            )
            out = []
            for j in jobs[:limit]:
                prog = j.get("progress") or []
                view = self._job_view_locked(j, progress_tail=0)
                out.append(
                    {
                        "id": j["id"],
                        "kind": j.get("kind"),
                        "project": j.get("project"),
                        "status": j.get("status"),
                        "created_at": j.get("created_at"),
                        "started_at": j.get("started_at"),
                        "finished_at": j.get("finished_at"),
                        "progress_percent": view.get("progress_percent"),
                        "elapsed_seconds": view.get("elapsed_seconds"),
                        "eta_seconds": view.get("eta_seconds"),
                        "stage": j.get("stage"),
                        "queue_position": view.get("queue_position"),
                        "cancel_requested": bool(j.get("cancel_requested")),
                        "stale": bool(j.get("stale")),
                        "last_progress": prog[-1]["msg"] if prog else "",
                        "error": j.get("error"),
                        "output": (j.get("result") or {}).get("out")
                        or (j.get("result") or {}).get("output")
                        or (j.get("result") or {}).get("output_path"),
                    }
                )
            return out

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {"ok": False, "job_id": job_id, "error": "Job not found"}
            status = job.get("status")
            if status not in ACTIVE_STATUSES:
                return {
                    "ok": False,
                    "job_id": job_id,
                    "status": status,
                    "error": f"Job is already {status}",
                }
            event = self._cancel_events.get(job_id)
            if status == "queued":
                fut = self._futures.get(job_id)
                if fut is not None and fut.cancel():
                    job["status"] = "cancelled"
                    job["cancel_requested"] = True
                    job["error"] = "Job cancelled before start"
                    job["finished_at"] = int(time.time())
                    job["updated_at"] = int(time.time())
                    self._cancel_events.pop(job_id, None)
                    self._persist(job)
                    return {
                        "ok": True,
                        "job_id": job_id,
                        "status": "cancelled",
                        "message": "Queued job cancelled before it started",
                    }
            if event is not None:
                event.set()
            job["cancel_requested"] = True
            job["status"] = "cancelling"
            job["updated_at"] = int(time.time())
            self._persist(job)
            return {
                "ok": True,
                "job_id": job_id,
                "status": "cancelling",
                "message": "Cancellation requested; worker will stop at its next checkpoint",
            }

    def cancel_pending(self) -> int:
        with self._lock:
            queued = [j["id"] for j in self._jobs.values() if j.get("status") == "queued"]
        n = 0
        for jid in queued:
            res = self.cancel(jid)
            if res.get("status") == "cancelled":
                n += 1
        return n


JOBS = JobManager()
