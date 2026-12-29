"""Cooperative cancellation and progress helpers shared by pipeline stages."""
from __future__ import annotations

import contextvars
import functools
import threading
from typing import Any, Callable

_CANCEL_EVENT: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "docmaker_cancel_event", default=None
)
_JOB_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("docmaker_job_id", default=None)


class JobCancelled(Exception):
    """Raised inside a worker when the owning async job has been cancelled."""


def bind_cancel_event(event: threading.Event, job_id: str | None = None):
    return _CANCEL_EVENT.set(event), _JOB_ID.set(job_id)


def reset_cancel_event(tokens: tuple[Any, Any]) -> None:
    try:
        _CANCEL_EVENT.reset(tokens[0])
        _JOB_ID.reset(tokens[1])
    except Exception:  # noqa: BLE001
        pass


def check_cancelled() -> None:
    ev = _CANCEL_EVENT.get()
    if ev is not None and ev.is_set():
        raise JobCancelled("Job cancelled")


def current_job_id() -> str | None:
    return _JOB_ID.get()


def capture_context() -> contextvars.Context:
    """Capture the caller's cancellation/job context for a worker thread."""
    return contextvars.copy_context()


def run_in_context(ctx: contextvars.Context, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a thread-pool task with cancellation/job contextvars preserved."""
    return ctx.run(functools.partial(fn, *args, **kwargs))


def emit_progress(
    progress: Callable[..., Any] | None,
    msg: str,
    *,
    fraction: float | None = None,
    eta_seconds: float | None = None,
    stage: str | None = None,
) -> None:
    """Call a progress callback with optional structured fields.

    Older callbacks that only accept a single positional message still work.
    """
    if progress is None:
        return
    kwargs: dict[str, Any] = {}
    if fraction is not None:
        kwargs["fraction"] = round(max(0.0, min(1.0, float(fraction))), 4)
    if eta_seconds is not None:
        kwargs["eta_seconds"] = round(max(0.0, float(eta_seconds)), 1)
    if stage:
        kwargs["stage"] = str(stage)
    if not kwargs:
        progress(msg)
        return
    try:
        progress(msg, **kwargs)
    except TypeError:
        progress(msg)


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    try:
        sec = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        return "?"
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {rem:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins:02d}m"
