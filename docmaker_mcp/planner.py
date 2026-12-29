"""Automatic shot planning + manual source overrides."""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from . import assets, config, entity_photos, profiling, projects, providers, runtime, timeline

DEFAULT_ORDER = ["pixabay", "coverr", "pexels", "nasa", "wikimedia", "archive"]
STILL_ORDER = ["wikimedia", "nasa", "openverse"]
MIN_RELEVANCE = 0.30

_CACHE_STATS_LOCK = threading.Lock()
_CACHE_INFLIGHT: dict[str, cf.Future] = {}
_CACHE_INFLIGHT_LOCK = threading.Lock()
_SEARCH_POOL_LOCK = threading.Lock()
_SEARCH_POOL: cf.ThreadPoolExecutor | None = None


def _sources_path(slug: str) -> Path:
    return projects.project_dir(slug) / "sources.json"


def load_sources(slug: str) -> dict[str, Any]:
    p = _sources_path(slug)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_sources(slug: str, data: dict[str, Any]) -> None:
    _sources_path(slug).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def set_sentence_source(
    slug: str,
    sentence_id: str,
    provider: str,
    id: str,
    url: str = "",
    kind: str = "video",
    title: str = "",
    duration: float = 0.0,
    width: int = 0,
    height: int = 0,
    page_url: str = "",
    license: str = "",
    author: str = "",
    preview: str = "",
) -> dict[str, Any]:
    projects.load_meta(slug)
    data = load_sources(slug)
    data[sentence_id] = {
        "provider": provider,
        "id": str(id),
        "kind": kind if kind in ("video", "image") else "video",
        "url": url,
        "title": title,
        "duration": float(duration or 0),
        "width": int(width or 0),
        "height": int(height or 0),
        "page_url": page_url,
        "license": license,
        "author": author,
        "preview": preview,
        "watermark_free": True,
        "pinned": True,
    }
    save_sources(slug, data)
    return {"ok": True, "project": slug, "sentence_id": sentence_id, "source": data[sentence_id]}


def clear_sentence_source(slug: str, sentence_id: str) -> dict[str, Any]:
    data = load_sources(slug)
    removed = data.pop(sentence_id, None)
    save_sources(slug, data)
    return {"ok": True, "removed": bool(removed)}


def _canonical_query(query: str) -> str:
    """Normalize near-identical queries (word order/punctuation/stems) for cache reuse."""
    terms = sorted(_tokens(query))
    if terms:
        return " ".join(terms)
    return " ".join(re.findall(r"[a-z0-9]+", str(query or "").lower()))


def _cache_key(provider: str, query: str, kind: str, orientation: str, per_page: int = 12) -> str:
    canon = _canonical_query(query)
    raw = f"{provider}|{kind}|{orientation}|{int(per_page)}|{canon}"
    h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    return f"{provider}_{config.slugify(canon)[:40] or 'q'}_{kind}_{orientation}_{int(per_page)}_{h}.json"


def _stat_add(
    stats: dict[str, Any] | None,
    key: str,
    amount: float = 1,
    *,
    provider: str | None = None,
    bucket: str | None = None,
) -> None:
    if stats is None:
        return
    with _CACHE_STATS_LOCK:
        if bucket is not None:
            sub = stats.setdefault(bucket, {})
            sub[provider or "unknown"] = sub.get(provider or "unknown", 0) + amount
        else:
            stats[key] = stats.get(key, 0) + amount


def _read_cache_file(path: Path, ttl: float) -> Any | None:
    if not path.exists():
        return None
    if ttl > 0:
        try:
            if time.time() - path.stat().st_mtime >= ttl:
                return None
        except OSError:
            return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _search_pool() -> cf.ThreadPoolExecutor:
    global _SEARCH_POOL
    with _SEARCH_POOL_LOCK:
        if _SEARCH_POOL is None:
            _SEARCH_POOL = cf.ThreadPoolExecutor(
                max_workers=max(8, config.search_workers() * 2),
                thread_name_prefix="docmaker-search",
            )
        return _SEARCH_POOL


def _cached_search(
    provider: str,
    query: str,
    kind: str,
    orientation: str,
    per_page: int,
    cache_dir: Path | None = None,
    use_cache: bool = True,
    stats: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> list[dict]:
    cache_dir = Path(cache_dir) if cache_dir is not None else config.SEARCH_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    f = cache_dir / _cache_key(provider, query, kind, orientation, per_page)
    ttl = config.search_cache_ttl()
    if use_cache:
        cached = _read_cache_file(f, ttl)
        if cached is not None:
            _stat_add(stats, "cache_hits")
            return cached

    if not use_cache:
        t0 = time.perf_counter()
        try:
            items = providers.search_provider_checked(
                provider, query, kind=kind, orientation=orientation, per_page=per_page, timeout=timeout
            )
        except Exception:
            elapsed = time.perf_counter() - t0
            _stat_add(stats, "provider_errors", 1, provider=provider, bucket="provider_error_counts")
            _stat_add(stats, "provider_error_seconds", elapsed, provider=provider, bucket="provider_error_seconds")
            raise
        elapsed = time.perf_counter() - t0
        _stat_add(stats, "network_calls")
        _stat_add(stats, "provider_calls", 1, provider=provider, bucket="provider_calls")
        _stat_add(stats, "provider_seconds", elapsed, provider=provider, bucket="provider_seconds")
        return items

    # Single-flight: concurrent identical queries wait for one network call.
    key = str(f)
    with _CACHE_INFLIGHT_LOCK:
        fut = _CACHE_INFLIGHT.get(key)
        if fut is None:
            fut = cf.Future()
            _CACHE_INFLIGHT[key] = fut
            leader = True
        else:
            leader = False
    if not leader:
        wait_budget = float(timeout if timeout is not None else config.provider_timeout(provider)) + 6.0
        try:
            items = fut.result(timeout=wait_budget)
        except cf.TimeoutError as exc:
            raise RuntimeError(f"{provider} search already in flight timed out") from exc
        _stat_add(stats, "inflight_hits")
        return items

    try:
        _stat_add(stats, "cache_misses")
        cached = _read_cache_file(f, ttl)
        if cached is not None:
            _stat_add(stats, "cache_hits")
            fut.set_result(cached)
            return cached
        t0 = time.perf_counter()
        try:
            items = providers.search_provider_checked(
                provider, query, kind=kind, orientation=orientation, per_page=per_page, timeout=timeout
            )
        except Exception as exc:
            elapsed = time.perf_counter() - t0
            _stat_add(stats, "provider_errors", 1, provider=provider, bucket="provider_error_counts")
            _stat_add(stats, "provider_error_seconds", elapsed, provider=provider, bucket="provider_error_seconds")
            fut.set_exception(exc)
            raise
        elapsed = time.perf_counter() - t0
        _stat_add(stats, "network_calls")
        _stat_add(stats, "provider_calls", 1, provider=provider, bucket="provider_calls")
        _stat_add(stats, "provider_seconds", elapsed, provider=provider, bucket="provider_seconds")
        try:
            tmp = f.with_name(f.name + f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
            tmp.replace(f)
        except OSError:
            pass
        fut.set_result(items)
        return items
    finally:
        with _CACHE_INFLIGHT_LOCK:
            _CACHE_INFLIGHT.pop(key, None)


def _norm_token(token: str) -> str:
    t = (token or "").lower().strip("'_-")
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 4 and t.endswith("ing"):
        return t[:-3]
    if len(t) > 4 and t.endswith("ed"):
        return t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def _tokens(text: Any) -> set[str]:
    if isinstance(text, (list, tuple, set)):
        text = " ".join(map(str, text))
    out: set[str] = set()
    for raw in re.findall(r"[A-Za-z0-9]+", str(text or "").lower()):
        t = _norm_token(raw)
        if len(t) < 2 or t in projects.STOPWORDS:
            continue
        out.add(t)
    return out


def _item_match_text(item: dict[str, Any]) -> str:
    """Candidate-owned metadata used for relevance (never the search query itself)."""
    parts: list[str] = []
    for key in ("title", "description", "tags"):
        val = item.get(key)
        if isinstance(val, (list, tuple, set)):
            parts.append(" ".join(map(str, val)))
        elif val:
            parts.append(str(val))
    for key in ("page_url", "url"):
        raw = str(item.get(key) or "")
        if not raw:
            continue
        try:
            path = urllib.parse.unquote(urllib.parse.urlparse(raw).path)
            parts.append(re.sub(r"[-_/.]+", " ", path))
        except Exception:  # noqa: BLE001
            parts.append(raw)
    return " ".join(parts)


def relevance_score(item: dict[str, Any], sentence_text: str = "", query: str = "") -> float:
    """Weighted overlap of sentence/query terms with the clip's own metadata (0..1)."""
    q_terms = _tokens(query)
    s_terms = _tokens(sentence_text)
    entity_terms = _tokens(item.get("entity") or "")
    entity_ok = bool(entity_terms) and entity_terms <= (q_terms | s_terms)
    if not q_terms and not s_terms:
        return 1.0
    meta_terms = _tokens(_item_match_text(item))
    if not meta_terms:
        return 0.9 if entity_ok else 0.0

    def hit_ratio(terms: set[str]) -> float:
        if not terms:
            return 0.0
        hits = 0
        for t in terms:
            if t in meta_terms:
                hits += 1
                continue
            # simple stem-prefix tolerance (e.g. machine/machines, neural/neurons not forced)
            if len(t) >= 4 and any(len(m) >= 4 and abs(len(m) - len(t)) <= 3 and (m.startswith(t) or t.startswith(m)) for m in meta_terms):
                hits += 1
        return hits / len(terms)

    q_ratio = hit_ratio(q_terms)
    s_ratio = hit_ratio(s_terms)
    if q_terms and s_terms:
        rel = 0.65 * q_ratio + 0.35 * s_ratio
    elif q_terms:
        rel = q_ratio
    else:
        rel = s_ratio
    phrase = str(query or "").strip().lower()
    if phrase and len(q_terms) >= 2 and phrase in _item_match_text(item).lower():
        rel = min(1.0, rel + 0.08)
    if entity_ok:
        # A verified Wikipedia lead photo of an entity explicitly named in the
        # sentence is stronger evidence than incidental metadata keyword overlap.
        rel = max(rel, 0.9)
    return round(max(0.0, min(1.0, rel)), 4)


def _score(item: dict[str, Any], orientation: str, sentence_dur: float, relevance: float = 0.0) -> float:
    score = relevance * 30.0
    score += float(providers.PROVIDERS_META.get(item.get("provider", ""), {}).get("priority", 3)) * 0.6
    w, h = int(item.get("width") or 0), int(item.get("height") or 0)
    if w and h:
        if orientation == "landscape":
            if w >= 1920 and h >= 1080:
                score += 4
            elif w >= 1280 and h >= 720:
                score += 2
        elif orientation == "portrait":
            if h >= 1920 and w >= 1080:
                score += 4
            elif h >= 1280 and w >= 720:
                score += 2
        else:
            if min(w, h) >= 1080:
                score += 4
            elif min(w, h) >= 720:
                score += 2
    d = float(item.get("duration") or 0)
    if item.get("kind") == "image":
        score += 1
    elif d:
        if d >= sentence_dur + 0.5:
            score += 5
        elif d >= 4:
            score += 2
        if d > 60:
            score -= 1
    if not item.get("watermark_free", True):
        score -= 1000
    return score


def _pick(
    candidates: list[dict[str, Any]],
    used: set[tuple[str, str]],
    orientation: str,
    sentence_dur: float,
    sentence_text: str = "",
    query: str = "",
    min_relevance: float = MIN_RELEVANCE,
) -> dict[str, Any] | None:
    usable = [
        it for it in candidates
        if it.get("watermark_free", True) and (it.get("url") or it.get("provider") in ("archive", "nasa"))
    ]
    fresh = [it for it in usable if (it.get("provider"), str(it.get("id"))) not in used]
    pool = fresh or usable
    best = None
    best_score = -1e9
    for it in pool:
        rel = relevance_score(it, sentence_text, query)
        if rel < min_relevance:
            continue
        s = _score(it, orientation, sentence_dur, rel)
        if s > best_score:
            best_score = s
            best = it
    if best is None:
        return None
    chosen = dict(best)
    chosen["relevance"] = relevance_score(best, sentence_text, query)
    return chosen


def auto_plan(
    slug: str,
    providers_order: list[str] | None = None,
    per_sentence_results: int = 6,
    use_cache: bool = True,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    prof = profiling.StageProfiler()
    wall_t0 = time.perf_counter()
    with prof.stage("load"):
        meta = projects.load_meta(slug)
        scenes = projects.load_scenes(slug)
        d = projects.project_dir(slug)
        orientation = str(meta.get("orientation") or "landscape")
        tl_path = d / "build" / "timeline.json"
        if not tl_path.exists():
            tl = timeline.compute_timeline(slug)
        else:
            tl = json.loads(tl_path.read_text(encoding="utf-8"))
        shots = [s for s in tl["segments"] if s["type"] in ("speech", "intro", "title", "chapter", "tail")]
        durations = {s["id"]: s.get("dur", 0.0) for s in shots if s["type"] == "speech"}
        overrides = load_sources(slug)
        status = providers.provider_status()

    per_sentence_results = max(1, min(20, int(per_sentence_results or 6)))
    raw_order = providers_order or DEFAULT_ORDER
    requested = [p for p in raw_order if status.get(p, {}).get("enabled", False)]
    requested_set = set(requested)
    official_pexels = status.get("pexels", {}).get("search_mode") == "official_api"

    # Tier 1: fast direct APIs. Pexels REA (and slower keyless archives) are fallback-only.
    fast_candidates = ["pixabay", "coverr"]
    if official_pexels:
        fast_candidates.append("pexels")
    fast_candidates.append("nasa")
    fallback_candidates = ["wikimedia", "archive"]
    if not official_pexels:
        fallback_candidates.append("pexels")
    fast_order = [p for p in fast_candidates if p in requested_set]
    fallback_order = [p for p in fallback_candidates if p in requested_set]
    if requested and not fast_order and not fallback_order:
        fallback_order = list(requested)
    still_order = [p for p in STILL_ORDER if status.get(p, {}).get("enabled", False)]

    cache_dir = config.SEARCH_CACHE_DIR
    still_per_page = max(1, min(4, per_sentence_results))
    provider_budget = float(config.provider_timeout())
    stats: dict[str, Any] = {
        "plan_workers": config.plan_workers(),
        "search_workers": config.search_workers(),
        "per_sentence_results": per_sentence_results,
        "cache_hits": 0,
        "cache_misses": 0,
        "inflight_hits": 0,
        "network_calls": 0,
        "provider_calls": {},
        "provider_seconds": {},
        "provider_error_counts": {},
        "tasks": 0,
        "tier1_relevant": 0,
        "fallback_waves": 0,
        "still_waves": 0,
        "stills_hits": 0,
        "alt_queries": 0,
        "entity_photo_hits": 0,
        "pins": 0,
        "placeholders": 0,
    }

    def make_source_entry(it: dict[str, Any]) -> dict[str, Any]:
        prov = it.get("provider", "unknown")
        is_video = it.get("kind", "video") == "video"
        ext = ".mp4" if is_video else ".jpg"
        url = it.get("url") or ""
        path = urllib.parse.urlparse(url).path.lower() if url else ""
        for e in (".mp4", ".webm", ".mov", ".jpg", ".jpeg", ".png"):
            if path.endswith(e):
                ext = ".jpg" if e == ".jpeg" else e
                break
        fname = f"{prov}_{providers.safe_filename(str(it.get('id', '0')), 48)}{ext}"
        local = ("footage/" if is_video else "archival/") + fname
        entry = {
            "type": prov,
            "provider": prov,
            "id": str(it.get("id", "")),
            "kind": it.get("kind", "video"),
            "url": url,
            "title": it.get("title", ""),
            "description": it.get("description", ""),
            "tags": it.get("tags", ""),
            "duration": float(it.get("duration") or 0),
            "width": int(it.get("width") or 0),
            "height": int(it.get("height") or 0),
            "page_url": it.get("page_url", ""),
            "license": it.get("license", ""),
            "author": it.get("author", ""),
            "preview": it.get("preview", ""),
            "watermark_free": True,
            "local": local,
        }
        if it.get("relevance") is not None:
            entry["relevance"] = float(it.get("relevance") or 0.0)
        if it.get("entity"):
            entry["entity"] = str(it.get("entity"))
        if it.get("pinned"):
            entry["pinned"] = True
        return entry

    def has_relevant(items: list[dict[str, Any]], sentence_text: str, query: str) -> bool:
        for it in items:
            if not isinstance(it, dict) or not it.get("watermark_free", True):
                continue
            if not (it.get("url") or it.get("provider") in ("archive", "nasa")):
                continue
            if relevance_score(it, sentence_text, query) >= MIN_RELEVANCE:
                return True
        return False

    def search_wave(
        prov_names: list[str],
        query: str,
        kind: str,
        sentence_text: str,
        per_page: int,
        budget: float,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        if not prov_names:
            return [], []
        with prof.stage("search_wave"):
            started = time.monotonic()
            hard_deadline = started + float(budget) + 2.5
            grace_deadline: float | None = None
            futures = {
                _search_pool().submit(
                    _cached_search,
                    prov,
                    query,
                    kind,
                    orientation,
                    per_page,
                    cache_dir,
                    use_cache,
                    stats,
                    float(budget),
                ): prov
                for prov in prov_names
            }
            pending = set(futures)
            items: list[dict[str, Any]] = []
            errors: list[str] = []
            while pending:
                now = time.monotonic()
                if now >= hard_deadline:
                    for fut in pending:
                        fut.cancel()
                    errors.append(f"search deadline reached for '{query}' ({kind})")
                    break
                wait_until = hard_deadline if grace_deadline is None else min(hard_deadline, grace_deadline)
                wait_for = max(0.0, min(0.35, wait_until - now))
                done, pending = cf.wait(pending, timeout=wait_for, return_when=cf.FIRST_COMPLETED)
                got_relevant = False
                for fut in done:
                    prov = futures[fut]
                    try:
                        rows = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc)
                        if "circuit breaker" not in msg.lower():
                            errors.append(f"{prov} search failed for '{query}': {type(exc).__name__}: {exc}")
                        continue
                    if not isinstance(rows, list):
                        continue
                    items.extend(rows)
                    if has_relevant(rows, sentence_text, query):
                        got_relevant = True
                if got_relevant and grace_deadline is None:
                    # Give peers a brief grace window, then stop waiting on slow providers.
                    grace_deadline = time.monotonic() + 0.8
                if grace_deadline is not None and time.monotonic() >= grace_deadline:
                    for fut in pending:
                        fut.cancel()
                    break
            seen: set[tuple[Any, str]] = set()
            deduped: list[dict[str, Any]] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                key = (it.get("provider"), str(it.get("id")))
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(it)
            return deduped, errors

    entity_prefetch: dict[int, list[dict[str, Any]]] = {}

    def resolve_task(task: dict[str, Any]) -> dict[str, Any]:
        query = task["query"]
        text = task["text"]
        out: dict[str, Any] = {"index": task["index"], "groups": [], "warnings": []}
        errs: list[str] = []
        try:
            if task.get("allow_entity_photo") and task.get("allow_still", True):
                if task["index"] in entity_prefetch:
                    entity_rows = entity_prefetch[task["index"]]
                else:
                    entity_rows = entity_photos.lookup_entity_photo(text, query, orientation)
                if entity_rows:
                    _stat_add(stats, "entity_photo_hits")
                    out["groups"].append(
                        {"query": f"{query} (entity photo)", "videos": [], "stills": entity_rows, "kind": "entity_photo"}
                    )
                    return out
            videos: list[dict[str, Any]] = []
            if fast_order:
                rows, e = search_wave(fast_order, query, "video", text, per_sentence_results, provider_budget)
                videos.extend(rows)
                errs.extend(e)
            fast_has = has_relevant(videos, text, query)
            if fast_has:
                _stat_add(stats, "tier1_relevant")
            elif fallback_order:
                _stat_add(stats, "fallback_waves")
                rows, e = search_wave(fallback_order, query, "video", text, per_sentence_results, provider_budget)
                videos.extend(rows)
                errs.extend(e)

            group: dict[str, Any] = {"query": query, "videos": videos, "stills": []}
            if task.get("allow_still", True) and not has_relevant(videos, text, query):
                _stat_add(stats, "still_waves")
                rows, e = search_wave(
                    still_order, query, "image", text, still_per_page, min(provider_budget, 5.0)
                )
                group["stills"] = rows
                errs.extend(e)
                if has_relevant(rows, text, query):
                    _stat_add(stats, "stills_hits")
            out["groups"].append(group)

            primary_has = has_relevant(videos, text, query) or has_relevant(group["stills"], text, query)
            alt_query = str(task.get("alt_query") or "").strip()
            if alt_query and alt_query != query and not primary_has:
                _stat_add(stats, "alt_queries")
                alt_videos: list[dict[str, Any]] = []
                if fast_order:
                    rows, e = search_wave(fast_order, alt_query, "video", text, per_sentence_results, provider_budget)
                    alt_videos.extend(rows)
                    errs.extend(e)
                if not has_relevant(alt_videos, text, alt_query) and fallback_order:
                    rows, e = search_wave(fallback_order, alt_query, "video", text, per_sentence_results, provider_budget)
                    alt_videos.extend(rows)
                    errs.extend(e)
                alt_group: dict[str, Any] = {"query": alt_query, "videos": alt_videos, "stills": []}
                if task.get("allow_still", True) and not has_relevant(alt_videos, text, alt_query):
                    rows, e = search_wave(
                        still_order, alt_query, "image", text, still_per_page, min(provider_budget, 5.0)
                    )
                    alt_group["stills"] = rows
                    errs.extend(e)
                out["groups"].append(alt_group)
            out["warnings"] = errs[:12]
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(
                f"planning task failed for {task.get('key')}: {type(exc).__name__}: {exc}"
            )
        return out

    # Phase 1: resolve search/fetch candidates concurrently for all unpinned shots.
    tasks: list[dict[str, Any]] = []
    for shot_index, shot in enumerate(shots):
        if shot["type"] == "speech":
            sid = shot["id"]
            if sid in overrides:
                continue
            sc = next((s for s in scenes if any(y["id"] == sid for y in s["sentences"])), None)
            sent = next((y for y in sc["sentences"] if y["id"] == sid), {}) if sc else {}
            text = sent.get("text", "")
            query = str(sent.get("query") or "").strip() or projects.auto_query(text)
            tasks.append(
                {
                    "index": shot_index,
                    "key": sid,
                    "query": query,
                    "alt_query": projects.auto_query(text),
                    "text": text,
                    "duration": float(durations.get(sid, 6.0)),
                    "allow_still": True,
                    "allow_entity_photo": True,
                }
            )
        elif shot["type"] == "intro" and "intro" not in overrides:
            iq = str(meta.get("intro_query") or "").strip() or f"{meta.get('title', '')} cinematic aerial"
            intro_text = f"{meta.get('title', '')} {meta.get('subtitle', '')} {iq}"
            tasks.append(
                {
                    "index": shot_index,
                    "key": "intro",
                    "query": iq,
                    "alt_query": "",
                    "text": intro_text,
                    "duration": 3.0,
                    "allow_still": True,
                }
            )

    stats["tasks"] = len(tasks)
    resolved: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    if tasks:
        entity_cases = [
            (t["index"], t["text"], t["query"])
            for t in tasks
            if t.get("allow_entity_photo")
        ]
        if entity_cases:
            with prof.stage("entity_photos"):
                runtime.emit_progress(
                    progress,
                    f"entity photos: checking {len(entity_cases)} named-entity shots",
                    fraction=0.0,
                    eta_seconds=None,
                    stage="plan",
                )
                entity_prefetch.update(entity_photos.lookup_many(entity_cases, orientation=orientation))
        runtime.check_cancelled()
        plan_pool = cf.ThreadPoolExecutor(
            max_workers=min(config.plan_workers(), len(tasks)),
            thread_name_prefix="docmaker-plan",
        )
        futures = {plan_pool.submit(resolve_task, task): task for task in tasks}
        pending = set(futures)
        completed = 0
        resolve_started = time.perf_counter()
        try:
            with prof.stage("resolve_candidates"):
                while pending:
                    runtime.check_cancelled()
                    done, pending = cf.wait(pending, timeout=0.25, return_when=cf.FIRST_COMPLETED)
                    for fut in done:
                        task = futures[fut]
                        try:
                            res = fut.result()
                        except Exception as exc:  # noqa: BLE001
                            res = {
                                "index": task["index"],
                                "groups": [],
                                "warnings": [f"planning {task['key']} failed: {type(exc).__name__}: {exc}"],
                            }
                        resolved[task["index"]] = res
                        completed += 1
                        elapsed = time.perf_counter() - resolve_started
                        eta = (elapsed / completed) * (len(tasks) - completed) if completed else None
                        runtime.emit_progress(
                            progress,
                            f"planning {completed}/{len(tasks)} {task['key']}: {str(task['query'])[:60]} "
                            f"[{elapsed:.1f}s elapsed, ETA {runtime.format_duration(eta)}]",
                            fraction=completed / len(tasks),
                            eta_seconds=eta,
                            stage="plan",
                        )
        finally:
            plan_pool.shutdown(wait=False, cancel_futures=True)

    # Phase 2: deterministic assembly + duplicate-clip avoidance (fast CPU work).
    used: set[tuple[str, str]] = set()
    plan_shots: list[dict[str, Any]] = []
    counts: dict[str, int] = {}

    with prof.stage("assemble"):
        for shot_index, shot in enumerate(shots):
            runtime.check_cancelled()
            entry: dict[str, Any] = {
                "type": shot["type"],
                "start_frame": shot["start_frame"],
                "end_frame": shot["end_frame"],
                "frames": shot["frames"],
            }
            if shot["type"] == "speech":
                sid = shot["id"]
                sc = next((s for s in scenes if any(y["id"] == sid for y in s["sentences"])), None)
                sent = next((y for y in sc["sentences"] if y["id"] == sid), {}) if sc else {}
                text = sent.get("text", "")
                query = str(sent.get("query") or "").strip() or projects.auto_query(text)
                entry["id"] = sid
                entry["scene"] = shot["scene"]
                entry["text"] = text
                entry["query"] = query
                if sid in overrides:
                    src = make_source_entry(overrides[sid])
                    src["relevance"] = round(relevance_score(src, text, query), 4)
                    used.add((src["provider"], src["id"]))
                    _stat_add(stats, "pins")
                else:
                    res = resolved.get(shot_index) or {"groups": [], "warnings": []}
                    warnings.extend(res.get("warnings") or [])
                    chosen = None
                    candidate_count = 0
                    for group in res.get("groups") or []:
                        q = group.get("query", query)
                        vids = group.get("videos") or []
                        stills = group.get("stills") or []
                        candidate_count += len(vids) + len(stills)
                        chosen = _pick(vids, used, orientation, float(durations.get(sid, 6.0)), text, q)
                        if chosen is None and stills:
                            chosen = _pick(stills, used, orientation, float(durations.get(sid, 6.0)), text, q)
                        if chosen is not None:
                            break
                    if chosen is None:
                        warnings.append(
                            f"no candidate reached relevance {MIN_RELEVANCE:.2f} for {sid} '{query}' "
                            f"({candidate_count} candidates); placeholder used"
                        )
                        src = {"type": "placeholder", "text": query, "kind": "image", "watermark_free": True}
                        _stat_add(stats, "placeholders")
                    else:
                        src = make_source_entry(chosen)
                        used.add((src["provider"], src["id"]))
                entry["source"] = src
                counts[src["type"]] = counts.get(src["type"], 0) + 1
            elif shot["type"] == "intro":
                iq = str(meta.get("intro_query") or "").strip() or f"{meta.get('title', '')} cinematic aerial"
                intro_text = f"{meta.get('title', '')} {meta.get('subtitle', '')} {iq}"
                if "intro" in overrides:
                    src = make_source_entry(overrides["intro"])
                    src["relevance"] = round(
                        relevance_score(src, f"{meta.get('title', '')} {meta.get('subtitle', '')}", iq), 4
                    )
                    _stat_add(stats, "pins")
                else:
                    res = resolved.get(shot_index) or {"groups": [], "warnings": []}
                    warnings.extend(res.get("warnings") or [])
                    chosen = None
                    for group in res.get("groups") or []:
                        q = group.get("query", iq)
                        chosen = _pick(
                            group.get("videos") or [], used, orientation, 3.0, intro_text, q
                        )
                        if chosen is None and group.get("stills"):
                            chosen = _pick(
                                group.get("stills") or [], used, orientation, 3.0, intro_text, q
                            )
                        if chosen is not None:
                            break
                    if chosen is None:
                        warnings.append(f"no relevant intro clip found for '{iq}'; placeholder used")
                        src = {
                            "type": "placeholder",
                            "text": meta.get("title", "Documentary"),
                            "kind": "image",
                            "watermark_free": True,
                        }
                        _stat_add(stats, "placeholders")
                    else:
                        src = make_source_entry(chosen)
                        used.add((src["provider"], src["id"]))
                entry["source"] = src
                counts[src["type"]] = counts.get(src["type"], 0) + 1
            elif shot["type"] == "title":
                entry["source"] = {"type": "generated", "name": "title_card", "local": "assets/title_card.png"}
            elif shot["type"] == "chapter":
                entry["scene"] = shot.get("scene")
                entry["chapter"] = shot.get("chapter", "")
                entry["source"] = {
                    "type": "generated",
                    "name": "chapter_card",
                    "scene": shot.get("scene"),
                    "chapter": shot.get("chapter", ""),
                    "title": shot.get("chapter", ""),
                    "local": f"assets/chapter_{shot.get('scene')}.png",
                }
            elif shot["type"] == "tail":
                entry["source"] = {"type": "generated", "name": "tail_card", "local": "assets/tail_card.png"}
            plan_shots.append(entry)

    profile = prof.snapshot()
    with _CACHE_STATS_LOCK:
        pcalls = dict(stats.get("provider_calls") or {})
        pseconds = dict(stats.get("provider_seconds") or {})
        perrors = dict(stats.get("provider_error_counts") or {})
        perror_seconds = dict(stats.get("provider_error_seconds") or {})
    providers_profile: dict[str, Any] = {}
    for prov in sorted(set(pcalls) | set(pseconds) | set(perrors) | set(perror_seconds)):
        calls = int(pcalls.get(prov, 0))
        seconds = float(pseconds.get(prov, 0.0))
        error_seconds = float(perror_seconds.get(prov, 0.0))
        providers_profile[prov] = {
            "calls": calls,
            "errors": int(perrors.get(prov, 0)),
            "sum_seconds": round(seconds, 3),
            "error_seconds": round(error_seconds, 3),
            "avg_seconds": round(seconds / calls, 3) if calls else 0.0,
        }
    profile["providers"] = providers_profile
    profile["total_seconds"] = round(time.perf_counter() - wall_t0, 3)
    profile["tiers"] = {"fast": fast_order, "fallback": fallback_order, "stills": still_order}
    stats["elapsed_seconds"] = profile["total_seconds"]

    plan = {
        "project": slug,
        "fps": meta["fps"],
        "width": meta["width"],
        "height": meta["height"],
        "total_frames": tl["total_frames"],
        "shots": plan_shots,
        "counts": counts,
        "warnings": sorted(set(warnings))[:25],
        "created_at": int(time.time()),
        "stats": stats,
        "profile": profile,
    }
    (d / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    return {
        "ok": True,
        "project": slug,
        "shots": len(plan_shots),
        "counts": counts,
        "warnings": plan["warnings"],
        "plan_path": str(d / "plan.json"),
        "stats": stats,
        "profile": profile,
        "sources": [
            {
                "id": s.get("id"),
                "scene": s.get("scene"),
                "query": s.get("query"),
                "source": s["source"].get("type"),
                "clip_id": s["source"].get("id"),
                "title": s["source"].get("title", ""),
                "author": s["source"].get("author", ""),
                "license": s["source"].get("license", ""),
                "relevance": s["source"].get("relevance"),
            }
            for s in plan_shots
            if s.get("type") == "speech"
        ],
    }

def get_plan(slug: str) -> dict[str, Any]:
    d = projects.project_dir(slug)
    p = d / "plan.json"
    if not p.exists():
        return {"ok": False, "error": "No plan.json yet. Run auto_plan or start_build."}
    plan = json.loads(p.read_text(encoding="utf-8"))
    rows = []
    for s in plan.get("shots", []):
        src = s.get("source") or {}
        rows.append(
            {
                "type": s.get("type"),
                "id": s.get("id"),
                "scene": s.get("scene"),
                "start_frame": s.get("start_frame"),
                "end_frame": s.get("end_frame"),
                "query": s.get("query"),
                "source_type": src.get("type"),
                "provider": src.get("provider"),
                "clip_id": src.get("id"),
                "title": src.get("title", ""),
                "author": src.get("author", ""),
                "local": src.get("local"),
                "url": src.get("url", ""),
                "preview": src.get("preview", ""),
                "license": src.get("license", ""),
                "relevance": src.get("relevance"),
                "pinned": bool(src.get("pinned")),
            }
        )
    return {"ok": True, "project": slug, "fps": plan.get("fps"), "total_frames": plan.get("total_frames"), "counts": plan.get("counts", {}), "shots": rows}


def _truncate(draw, text: str, font, max_width: int) -> str:
    text = str(text or "").replace("\n", " ").strip()
    if not text:
        return ""
    if draw.textlength(text, font=font) <= max_width:
        return text
    ell = "..."
    while text and draw.textlength(text + ell, font=font) > max_width:
        text = text[:-1]
    return text.rstrip() + ell


def _resolve_contact_thumbnail(slug: str, meta: dict[str, Any], shot: dict[str, Any], d: Path, thumb_dir: Path) -> tuple[Path | None, str]:
    """Return (local thumbnail path, note); download previews only for plan review, never render footage."""
    src = shot.get("source") or {}
    st = src.get("type")
    if st == "generated":
        name = src.get("name") or ""
        if name == "title_card":
            p = d / "assets" / "title_card.png"
            if not p.exists():
                assets.make_title_card(meta, p)
            return p, "generated"
        if name == "chapter_card":
            scene = src.get("scene") or shot.get("scene") or "chapter"
            ch = src.get("chapter") or shot.get("chapter") or shot.get("query") or "Chapter"
            p = d / "assets" / f"chapter_{scene}.png"
            if not p.exists():
                assets.make_chapter_card(meta, ch, p)
            return p, "generated"
        if name == "tail_card":
            p = d / "assets" / "tail_card.png"
            if not p.exists():
                assets.make_tail_card(meta, assets.default_credits_lines(slug), p)
            return p, "generated"
    if st == "placeholder":
        text = src.get("text") or shot.get("query") or "visual"
        p = assets.placeholder_path(slug, text)
        if not p.exists():
            assets.make_placeholder(meta, text, p)
        return p, "placeholder"
    local = src.get("local")
    if local:
        lp = d / local
        if lp.exists() and lp.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
            return lp, "local-asset"
    url = str(src.get("preview") or "")
    if url.lower().startswith(("http://", "https://")):
        h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
        dest = thumb_dir / f"{providers.safe_filename(str(src.get('provider') or st or 'src'), 24)}_{providers.safe_filename(str(src.get('id') or '0'), 32)}_{h}.jpg"
        try:
            providers.download_preview(url, dest)
            return dest, "preview"
        except Exception as exc:  # noqa: BLE001
            return None, f"preview failed: {exc}"
    return None, "no preview url"


def make_contact_sheet(slug: str, progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Build paginated PNG contact sheets from plan source previews for human review before rendering."""
    from PIL import Image, ImageDraw, ImageOps

    meta = projects.load_meta(slug)
    d = projects.project_dir(slug)
    plan_path = d / "plan.json"
    if not plan_path.exists():
        raise FileNotFoundError("plan.json missing. Run auto_plan first.")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    shots = plan.get("shots", [])
    thumb_dir = d / "cache" / "thumbs"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    sheet_dir = d / "build" / "contact_sheet"
    sheet_dir.mkdir(parents=True, exist_ok=True)
    for old in sheet_dir.glob("contact_sheet_*.png"):
        try:
            old.unlink()
        except OSError:
            pass

    cols, rows, page_size = 4, 5, 20
    tile_w, tile_h, gap, margin, header_h = 380, 214, 18, 28, 78
    caption_h = 102
    row_h = tile_h + caption_h
    f_head = assets.load_font(26, bold=True)
    f_sub = assets.load_font(14, bold=False)
    f_label = assets.load_font(14, bold=True)
    f_text = assets.load_font(13, bold=False)
    f_small = assets.load_font(12, bold=False)

    pages: list[list[tuple[int, dict[str, Any]]]] = []
    if not shots:
        pages = [[]]
    else:
        for start in range(0, len(shots), page_size):
            pages.append(list(enumerate(shots[start:start + page_size], start=start)))

    out_paths: list[Path] = []
    missing_thumbnails: list[dict[str, Any]] = []
    total_shots = len(shots)
    for page_idx, page_items in enumerate(pages, start=1):
        if progress:
            progress(f"contact sheet page {page_idx}/{len(pages)} ({len(page_items)} shots)")
        used_rows = max(1, (len(page_items) + cols - 1) // cols)
        W = margin * 2 + cols * tile_w + (cols - 1) * gap
        H = header_h + used_rows * row_h + max(0, used_rows - 1) * gap + margin
        sheet = Image.new("RGB", (W, H), (13, 15, 21))
        draw = ImageDraw.Draw(sheet)
        draw.rectangle([0, 0, W, header_h - 1], fill=(20, 24, 34))
        draw.text((margin, 14), _truncate(draw, str(meta.get("title", slug)).upper(), f_head, W - margin * 2 - 250), font=f_head, fill=(236, 243, 255))
        span = f"SHOTS {page_items[0][0] + 1}-{page_items[-1][0] + 1} OF {total_shots}" if page_items else "NO SHOTS"
        draw.text((W - margin - draw.textlength(span, font=f_sub), 18), span, font=f_sub, fill=(130, 154, 194))
        draw.text((W - margin - draw.textlength(f"PAGE {page_idx}/{len(pages)}", font=f_sub), 42), f"PAGE {page_idx}/{len(pages)}", font=f_sub, fill=(130, 154, 194))
        draw.text((margin, 48), "PLAN REVIEW BEFORE RENDER - previews are thumbnails, not footage sources", font=f_small, fill=(132, 146, 170))

        for pos, (shot_idx, shot) in enumerate(page_items):
            row, col = divmod(pos, cols)
            x = margin + col * (tile_w + gap)
            y = header_h + row * (row_h + gap)
            draw.rounded_rectangle([x, y, x + tile_w, y + row_h], radius=8, fill=(24, 27, 37), outline=(48, 55, 72), width=1)
            thumb, note = _resolve_contact_thumbnail(slug, meta, shot, d, thumb_dir)
            img = None
            if thumb is not None:
                try:
                    with Image.open(thumb) as im:
                        img = ImageOps.contain(im.convert("RGB"), (tile_w - 8, tile_h - 8), Image.Resampling.LANCZOS)
                except Exception as exc:  # noqa: BLE001
                    note = f"image unreadable: {exc}"
                    img = None
            if img is None:
                if note.startswith("no preview") or note.startswith("preview failed") or note.startswith("image"):
                    missing_thumbnails.append({"id": shot.get("id") or shot.get("type"), "note": note})
                draw.rectangle([x + 4, y + 4, x + tile_w - 4, y + tile_h - 4], fill=(10, 12, 18), outline=(42, 48, 64))
                msg = note if thumb is not None else "NO PREVIEW"
                draw.text((x + 18, y + tile_h // 2 - 8), _truncate(draw, msg, f_text, tile_w - 36), font=f_text, fill=(110, 126, 152))
            else:
                iw, ih = img.size
                px = x + 4 + (tile_w - 8 - iw) // 2
                py = y + 4 + (tile_h - 8 - ih) // 2
                draw.rectangle([x + 4, y + 4, x + tile_w - 4, y + tile_h - 4], fill=(8, 9, 13))
                sheet.paste(img, (px, py))

            src = shot.get("source") or {}
            st = src.get("type") or "?"
            ref = f"{src.get('provider')}:{src.get('id')}" if src.get("provider") else (src.get("name") or st)
            sid = shot.get("id") or shot.get("type") or "?"
            ty = y + tile_h + 6
            pinned = " [PINNED]" if src.get("pinned") else ""
            draw.text((x + 8, ty), _truncate(draw, f"#{sid} {shot.get('type')}{pinned}  {st} {ref}", f_label, tile_w - 16), font=f_label, fill=(235, 242, 255))
            ty += 20
            title = src.get("title") or shot.get("chapter") or src.get("text") or ""
            draw.text((x + 8, ty), _truncate(draw, title, f_text, tile_w - 16), font=f_text, fill=(186, 200, 224))
            ty += 18
            rel = src.get("relevance")
            rel_txt = f"rel {float(rel):.2f}" if rel is not None else "rel n/a"
            dur = float(src.get("duration") or 0)
            dims = f"{int(src.get('width') or 0)}x{int(src.get('height') or 0)}"
            draw.text((x + 8, ty), _truncate(draw, f"{rel_txt} | {shot.get('frames', 0)}f | {dur:.1f}s src | {dims}", f_small, tile_w - 16), font=f_small, fill=(143, 176, 222))
            ty += 17
            q = shot.get("query") or shot.get("chapter") or ""
            draw.text((x + 8, ty), _truncate(draw, f"q: {q}", f_small, tile_w - 16), font=f_small, fill=(125, 141, 168))
            ty += 17
            author = src.get("author") or "unknown author"
            lic = src.get("license") or ("generated in-house" if st == "generated" else "license unknown")
            draw.text((x + 8, ty), _truncate(draw, f"{author} | {lic}", f_small, tile_w - 16), font=f_small, fill=(125, 141, 168))

        out_path = sheet_dir / f"contact_sheet_{page_idx:02d}.png"
        sheet.save(out_path)
        out_paths.append(out_path)

    return {
        "ok": True,
        "project": slug,
        "path": str(out_paths[0]) if out_paths else None,
        "paths": [str(p) for p in out_paths],
        "pages": len(out_paths),
        "shots": total_shots,
        "missing_thumbnails": missing_thumbnails,
        "note": "Review this sheet before rendering. Pin replacements with pin_sentence_source, then rerun auto_plan/build_final.",
    }
