"""Watermark-free stock footage / still providers.

All adapters return normalized result dicts and only expose direct, original
(or CDN-original) downloadable files -- never watermarked previews.

Built-in providers:
- pexels      : official API (if PEXELS_API_KEY) or the REA-generated web client
- pixabay     : official API (PIXABAY_API_KEY)
- coverr      : official API (COVERR_API_KEY), free non-premium hits only
- wikimedia   : Wikimedia Commons API (keyless) - images + video
- nasa        : NASA Image and Video Library (keyless) - public domain
- archive     : Internet Archive (keyless) - public domain / CC films
- openverse   : Openverse (keyless) - CC images / audio
"""
from __future__ import annotations

import concurrent.futures as cf
import contextlib
import hashlib
import html
import importlib.util
import json
import os
import random
import re
import shutil
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterator

import requests

from . import config

USER_AGENT = "docmaker-mcp/1.0 (documentary builder; contact: local user)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT = 25

PROVIDERS_META: dict[str, dict[str, Any]] = {
    "pexels": {
        "label": "Pexels",
        "kinds": ["video"],
        "key_env": "PEXELS_API_KEY (optional; falls back to REA web client)",
        "watermark_free": True,
        "license": "Pexels License (free use, no attribution required)",
        "site": "https://www.pexels.com",
        "priority": 10,
    },
    "pixabay": {
        "label": "Pixabay",
        "kinds": ["video"],
        "key_env": "PIXABAY_API_KEY",
        "watermark_free": True,
        "license": "Pixabay Content License (free use, no attribution required)",
        "site": "https://pixabay.com/videos/",
        "priority": 9,
    },
    "coverr": {
        "label": "Coverr",
        "kinds": ["video"],
        "key_env": "COVERR_API_KEY",
        "watermark_free": True,
        "license": "Coverr License (free, non-premium clips only)",
        "site": "https://coverr.co",
        "priority": 8,
    },
    "nasa": {
        "label": "NASA Image and Video Library",
        "kinds": ["video", "image"],
        "key_env": None,
        "watermark_free": True,
        "license": "Public domain (NASA media usage guidelines)",
        "site": "https://images.nasa.gov",
        "priority": 7,
    },
    "wikimedia": {
        "label": "Wikimedia Commons",
        "kinds": ["video", "image"],
        "key_env": None,
        "watermark_free": True,
        "license": "Free licenses (CC BY/CC BY-SA/public domain) - check metadata",
        "site": "https://commons.wikimedia.org",
        "priority": 6,
    },
    "archive": {
        "label": "Internet Archive",
        "kinds": ["video"],
        "key_env": None,
        "watermark_free": True,
        "license": "Public domain / CC (per item) - check metadata",
        "site": "https://archive.org/details/movies",
        "priority": 5,
    },
    "openverse": {
        "label": "Openverse",
        "kinds": ["image"],
        "key_env": None,
        "watermark_free": True,
        "license": "CC / public domain (per item)",
        "site": "https://openverse.org",
        "priority": 4,
    },
    "wikipedia": {
        "label": "Wikipedia / Wikimedia lead photos",
        "kinds": ["image"],
        "key_env": None,
        "watermark_free": True,
        "license": "Wikimedia Commons free license / public domain (per file)",
        "site": "https://en.wikipedia.org",
        "priority": 9,
    },
}

# Direct API providers are listed before the REA-backed Pexels fallback.
DEFAULT_SEARCH_ORDER = ["pixabay", "coverr", "pexels", "nasa", "wikimedia", "archive", "openverse"]
DEFAULT_VIDEO_ORDER = ["pixabay", "coverr", "pexels", "nasa", "wikimedia", "archive"]

_http = requests.Session()
_http.headers.update({"User-Agent": BROWSER_UA, "Accept": "application/json, text/plain, */*"})

# Per-provider request limits inside one process. Browser/REA-style clients and
# fragile keyless APIs stay single-flight; fast JSON APIs get a little slack.
PROVIDER_CONCURRENCY = {
    "pixabay": 3,
    "coverr": 2,
    "nasa": 2,
    "pexels": 1,
    "wikimedia": 1,
    "archive": 1,
    "openverse": 1,
    "wikipedia": 1,
}

_SEARCH_LOCAL = threading.local()
_CIRCUIT_LOCK = threading.Lock()
_CIRCUITS: dict[str, dict[str, Any]] = {}
_SEM_LOCK = threading.Lock()
_GLOBAL_SEMS: dict[int, threading.BoundedSemaphore] = {}
_PROVIDER_SEMS: dict[tuple[str, int], threading.BoundedSemaphore] = {}
_FOOTAGE_LOCKS: dict[str, threading.Lock] = {}
_FOOTAGE_LOCKS_GUARD = threading.Lock()


class ProviderUnavailable(RuntimeError):
    """Raised when a provider is intentionally skipped (circuit breaker/budget)."""


RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def _retry_after_seconds(headers: Any) -> float | None:
    """Parse Retry-After as delta seconds or HTTP date."""
    raw = None
    try:
        raw = headers.get("Retry-After") if headers is not None else None
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except Exception:  # noqa: BLE001
        return None


def _backoff_seconds(attempt: int, retry_after: float | None = None, base: float = 0.8, cap: float = 20.0) -> float:
    """Exponential backoff with jitter; honor server Retry-After up to the cap."""
    if retry_after is not None:
        return min(cap, max(0.0, float(retry_after)))
    delay = min(cap, base * (2 ** max(0, int(attempt))))
    # small full-jitter component keeps clients from retrying in lockstep
    return min(cap, delay + random.uniform(0, min(0.35, delay * 0.25)))


def _is_retryable_exception(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    try:
        if status is not None and int(status) in RETRYABLE_STATUSES:
            return True
    except (TypeError, ValueError):
        pass
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    text = str(exc).lower()
    return any(tok in text for tok in ("http 429", "http 408", "http 500", "http 502", "http 503", "http 504", "too busy", "too-busy", "rate limit", "maxlag"))


# --------------------------------------------------------------------------- resilience helpers
def provider_timeout(name: str = "") -> float:
    return config.provider_timeout(name)


def remaining_search_budget() -> float | None:
    deadline = getattr(_SEARCH_LOCAL, "deadline", None)
    if deadline is None:
        return None
    return float(deadline) - time.monotonic()


@contextlib.contextmanager
def search_budget(name: str, timeout: float | None = None) -> Iterator[None]:
    """Cap one provider call (including its retries/backoff) to a total wall budget."""
    prev_deadline = getattr(_SEARCH_LOCAL, "deadline", None)
    prev_provider = getattr(_SEARCH_LOCAL, "provider", None)
    budget = float(timeout if timeout is not None else provider_timeout(name))
    _SEARCH_LOCAL.deadline = time.monotonic() + max(0.2, budget)
    _SEARCH_LOCAL.provider = name
    try:
        yield
    finally:
        _SEARCH_LOCAL.deadline = prev_deadline
        _SEARCH_LOCAL.provider = prev_provider


def provider_circuit_open(name: str) -> str | None:
    """Return the last error if the provider is cooling down, else None."""
    now = time.time()
    with _CIRCUIT_LOCK:
        state = _CIRCUITS.get(name)
        if not state:
            return None
        if float(state.get("open_until") or 0) > now:
            return str(state.get("last_error") or "temporarily unavailable")
        if state.get("open_until"):
            state["open_until"] = 0.0
            state["failures"] = 0
            state["last_error"] = ""
    return None


def _record_provider_result(name: str, error: str | None = None) -> None:
    with _CIRCUIT_LOCK:
        state = _CIRCUITS.setdefault(name, {"failures": 0, "open_until": 0.0, "last_error": ""})
        if error is None:
            state["failures"] = 0
            state["last_error"] = ""
            if not state.get("open_until"):
                state["open_until"] = 0.0
            return
        state["failures"] = int(state.get("failures") or 0) + 1
        state["last_error"] = str(error)[:300]
        threshold = config.env_int("DOCMAKER_CIRCUIT_FAILURES", 2, 1, 20)
        cooldown = config.env_float("DOCMAKER_CIRCUIT_COOLDOWN", 300.0, 5.0)
        low = str(error).lower()
        if any(
            tok in low
            for tok in (
                "timeout", "timed out", "budget", "too busy", "too-busy", "maxlag",
                "rate limit", "query limit", "quota", "exceeded", "http 429",
                "http 403", "http 401", "unauthorized", "forbidden",
            )
        ):
            # Fail fast on retry storms / quota exhaustion: one timeout/busy/quota
            # response opens the circuit instead of hammering the provider.
            state["failures"] = max(int(state["failures"]), threshold)
        if int(state["failures"]) >= threshold:
            state["open_until"] = time.time() + cooldown


def reset_provider_circuits() -> None:
    """Clear runtime circuit-breaker state (used by diagnostics/tests)."""
    with _CIRCUIT_LOCK:
        _CIRCUITS.clear()


def provider_runtime_state() -> dict[str, Any]:
    now = time.time()
    with _CIRCUIT_LOCK:
        return {
            name: {
                "failures": int(state.get("failures") or 0),
                "open": float(state.get("open_until") or 0) > now,
                "cooldown_remaining": round(max(0.0, float(state.get("open_until") or 0) - now), 1),
                "last_error": state.get("last_error", ""),
            }
            for name, state in _CIRCUITS.items()
        }


def _global_search_semaphore() -> threading.BoundedSemaphore:
    limit = config.search_workers()
    with _SEM_LOCK:
        sem = _GLOBAL_SEMS.get(limit)
        if sem is None:
            sem = threading.BoundedSemaphore(limit)
            _GLOBAL_SEMS[limit] = sem
        return sem


def _provider_semaphore(name: str) -> threading.BoundedSemaphore:
    limit = max(1, int(PROVIDER_CONCURRENCY.get(name, 1)))
    key = (name, limit)
    with _SEM_LOCK:
        sem = _PROVIDER_SEMS.get(key)
        if sem is None:
            sem = threading.BoundedSemaphore(limit)
            _PROVIDER_SEMS[key] = sem
        return sem


def _get_json(url: str, params: dict | None = None, headers: dict | None = None, timeout: int = TIMEOUT, retries: int = 4) -> Any:
    last: Exception | None = None
    for attempt in range(retries + 1):
        remaining = remaining_search_budget()
        if remaining is not None and remaining <= 0.05:
            raise RuntimeError(f"GET {url} failed: search budget exhausted")
        eff_timeout: float = timeout
        if remaining is not None:
            eff_timeout = max(0.2, min(float(timeout), float(remaining)))
        try:
            r = _http.get(url, params=params, headers=headers, timeout=eff_timeout)
        except requests.RequestException as exc:
            last = exc
            if attempt < retries:
                delay = _backoff_seconds(attempt)
                now_remaining = remaining_search_budget()
                if now_remaining is not None and delay + 0.1 >= now_remaining:
                    break
                time.sleep(delay)
                continue
            break
        if r.status_code in RETRYABLE_STATUSES:
            retry_after = _retry_after_seconds(r.headers)
            last = RuntimeError(f"HTTP {r.status_code}")
            if attempt < retries:
                delay = _backoff_seconds(attempt, retry_after)
                now_remaining = remaining_search_budget()
                if now_remaining is not None and delay + 0.1 >= now_remaining:
                    raise RuntimeError(f"GET {url} failed: HTTP {r.status_code} (search budget exhausted)")
                time.sleep(delay)
                continue
            raise RuntimeError(f"GET {url} failed after {attempt + 1} attempt(s): HTTP {r.status_code}")
        if r.status_code >= 400:
            raise RuntimeError(f"GET {url} failed: HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json()
        except ValueError as exc:
            last = exc
            if attempt < retries:
                delay = _backoff_seconds(attempt)
                now_remaining = remaining_search_budget()
                if now_remaining is not None and delay + 0.1 >= now_remaining:
                    break
                time.sleep(delay)
                continue
    raise RuntimeError(f"GET {url} failed: {last}")


def _matches_orientation(width: Any, height: Any, orientation: str | None) -> bool:
    try:
        w, h = int(width or 0), int(height or 0)
    except (TypeError, ValueError):
        return True
    if not w or not h:
        return True
    o = (orientation or "landscape").lower()
    if o == "landscape":
        return w >= h
    if o == "portrait":
        return h > w
    if o == "square":
        return abs(w - h) <= 0.08 * max(w, h)
    return True


# --------------------------------------------------------------------------- Pexels
_rea_client_cache: dict[str, Any] = {}


def _load_pexels_rea():
    script_dir = config.pexels_rea_script_dir()
    if not script_dir:
        raise RuntimeError(
            "No Pexels REA client found and PEXELS_API_KEY is not set. "
            "Generate one with reverse-api-engineer or set PEXELS_REA_SCRIPT_DIR."
        )
    key = str(script_dir)
    if key in _rea_client_cache:
        return _rea_client_cache[key]
    api_file = script_dir / "api_client.py"
    spec = importlib.util.spec_from_file_location("docmaker_pexels_rea", str(api_file))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load REA client at {api_file}")
    mod = importlib.util.module_from_spec(spec)
    # ensure the client's own directory is importable (it may import siblings)
    if key not in sys.path:
        sys.path.insert(0, key)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    _rea_client_cache[key] = mod
    return mod


def _best_pexels_link(links: list[str], mp4_url: str = "") -> str:
    links = [l for l in (links or []) if isinstance(l, str)]
    for pattern in ("1920_1080", "hd_1920_1080", "1280_720", "hd_1280_720"):
        for l in links:
            if pattern in l:
                return l
    return mp4_url or (links[-1] if links else "")


def _pexels_orientation(orientation: str | None) -> str:
    """Normalize orientation for Pexels. 'any'/'all'/empty means no orientation filter."""
    o = (orientation or "landscape").strip().lower()
    if o in ("any", "all", ""):
        return "any"
    return o if o in ("landscape", "portrait", "square") else "any"


def _pexels_title(page_url: str, fallback: str) -> str:
    """Build a readable title from the Pexels page slug when the API has no title."""
    try:
        slug = urllib.parse.urlparse(page_url or "").path.strip("/").split("/")[-1]
    except Exception:  # noqa: BLE001
        slug = ""
    slug = re.sub(r"[-_]+", " ", urllib.parse.unquote(slug))
    slug = re.sub(r"\s+\d+$", "", slug).strip()
    slug = re.sub(r"\s+", " ", slug)
    return slug.title() if slug else fallback


def _call_pexels_rea(mod: Any, query: str, orientation: str, per_page: int, page: int, retries: int = 2) -> list[dict]:
    """Call the REA Pexels client with retry/backoff on 429/busy errors and 'any' orientation support."""
    last: Exception | None = None
    target = mod
    getter = getattr(mod, "get_default_client", None)
    if callable(getter):
        try:
            target = getter()
        except Exception:  # noqa: BLE001
            target = mod
    budget = remaining_search_budget()
    old_timeout = getattr(target, "timeout", None) if budget is not None else None
    old_retries = getattr(target, "max_retries", None) if budget is not None else None
    if budget is not None:
        if old_timeout is not None:
            try:
                target.timeout = max(0.2, min(float(old_timeout), float(budget)))
            except Exception:  # noqa: BLE001
                pass
        if old_retries is not None:
            try:
                target.max_retries = 1
            except Exception:  # noqa: BLE001
                pass
    try:
        for attempt in range(retries + 1):
            remaining = remaining_search_budget()
            if remaining is not None and remaining <= 0.05:
                raise RuntimeError("Pexels search budget exhausted")
            try:
                try:
                    return target.search_videos(query, orientation=orientation, per_page=per_page, page=page)
                except TypeError:
                    # REA-generated clients vary: some only expose (query, orientation, per_page)
                    return target.search_videos(query, orientation=orientation, per_page=per_page)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt < retries and _is_retryable_exception(exc):
                    delay = _backoff_seconds(attempt)
                    now_remaining = remaining_search_budget()
                    if now_remaining is not None and delay + 0.1 >= now_remaining:
                        raise RuntimeError(f"Pexels search budget exhausted: {type(exc).__name__}: {exc}") from exc
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"Pexels search failed: {type(exc).__name__}: {exc}") from exc
    finally:
        if budget is not None:
            if old_timeout is not None:
                try:
                    target.timeout = old_timeout
                except Exception:  # noqa: BLE001
                    pass
            if old_retries is not None:
                try:
                    target.max_retries = old_retries
                except Exception:  # noqa: BLE001
                    pass
    raise RuntimeError(f"Pexels search failed: {last}")


def search_pexels(query: str, orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    orientation = _pexels_orientation(orientation)
    api_key = config.env("PEXELS_API_KEY")
    if api_key:
        params = {"query": query, "per_page": min(max(per_page, 1), 80), "page": max(page, 1)}
        if orientation in ("landscape", "portrait", "square"):
            params["orientation"] = orientation
        headers = {"Authorization": api_key}
        data = _get_json("https://api.pexels.com/videos/search", params=params, headers=headers)
        out = []
        for v in data.get("videos", []):
            files = sorted(
                v.get("video_files", []),
                key=lambda f: abs(int(f.get("width") or 0) - 1920),
            )
            best = files[0] if files else {}
            pics = v.get("video_pictures") or []
            author = (v.get("user", {}) or {}).get("name", "")
            page_url = v.get("url") or f"https://www.pexels.com/video/{v.get('id')}/"
            out.append(
                {
                    "provider": "pexels",
                    "id": str(v.get("id")),
                    "kind": "video",
                    "title": _pexels_title(page_url, author or f"Pexels {v.get('id')}"),
                    "description": v.get("alt") or "",
                    "duration": float(v.get("duration") or 0),
                    "width": int(best.get("width") or v.get("width") or 0),
                    "height": int(best.get("height") or v.get("height") or 0),
                    "url": best.get("link") or "",
                    "preview": (pics[0].get("picture") if pics else "") or v.get("image") or "",
                    "page_url": page_url,
                    "license": PROVIDERS_META["pexels"]["license"],
                    "author": author,
                    "watermark_free": True,
                    "source": "pexels_official",
                }
            )
        return out

    mod = _load_pexels_rea()
    # The REA client accepts portrait/landscape/square/all; its "all" is the any-orientation mode.
    rea_orientation = "all" if orientation == "any" else orientation
    raw = _call_pexels_rea(mod, query, rea_orientation, max(per_page, 1), max(page, 1))
    out = []
    for v in raw:
        pid = str(v.get("id"))
        url = _best_pexels_link(v.get("mp4_links") or [], v.get("mp4_url") or "")
        page_url = v.get("page_url") or f"https://www.pexels.com/video/{pid}/"
        out.append(
            {
                "provider": "pexels",
                "id": pid,
                "kind": "video",
                "title": v.get("title") or _pexels_title(page_url, f"Pexels {pid}"),
                "description": v.get("description") or "",
                "tags": v.get("tags") or "",
                "duration": float(v.get("duration") or 0),
                "width": int(v.get("width") or 0),
                "height": int(v.get("height") or 0),
                "url": url,
                "preview": v.get("thumbnail") or "",
                "page_url": page_url,
                "license": PROVIDERS_META["pexels"]["license"],
                "author": v.get("author") or v.get("user") or "",
                "watermark_free": True,
                "source": "pexels_rea",
            }
        )
    return out


# --------------------------------------------------------------------------- Pixabay
def search_pixabay(query: str, orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    key = config.env("PIXABAY_API_KEY")
    if not key:
        raise RuntimeError("PIXABAY_API_KEY is not configured")
    params: dict[str, Any] = {
        "key": key,
        "q": query,
        "per_page": max(3, min(per_page, 200)),  # API minimum is 3
        "page": max(page, 1),
        "safesearch": "true",
        "video_type": "all",
    }
    if orientation in ("landscape", "portrait"):
        params["orientation"] = "horizontal" if orientation == "landscape" else "vertical"
    data = _get_json("https://pixabay.com/api/videos/", params=params)
    out = []
    for h in data.get("hits", []):
        videos = h.get("videos") or {}
        chosen = None
        for key_name in ("large", "medium", "small"):
            v = videos.get(key_name) or {}
            if v.get("url"):
                chosen = v
                break
        if not chosen:
            continue
        out.append(
            {
                "provider": "pixabay",
                "id": str(h.get("id")),
                "kind": "video",
                "title": (h.get("tags") or h.get("name") or f"Pixabay {h.get('id')}").strip(),
                "description": str(h.get("tags") or ""),
                "tags": str(h.get("tags") or ""),
                "duration": float(h.get("duration") or 0),
                "width": int(chosen.get("width") or 0),
                "height": int(chosen.get("height") or 0),
                "url": chosen.get("url") or "",
                "preview": f"https://i.vimeocdn.com/video/{h.get('picture_id')}_640x360.jpg" if h.get("picture_id") else "",
                "page_url": h.get("pageURL") or f"https://pixabay.com/videos/id-{h.get('id')}/",
                "license": PROVIDERS_META["pixabay"]["license"],
                "author": h.get("user") or "",
                "watermark_free": True,
                "source": "pixabay_api",
            }
        )
    return out


# --------------------------------------------------------------------------- Coverr
def search_coverr(query: str, orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    key = config.env("COVERR_API_KEY")
    if not key:
        raise RuntimeError("COVERR_API_KEY is not configured")
    params = {"query": query, "page_size": max(1, min(per_page, 50)), "page": max(page - 1, 0)}
    data = _get_json(
        "https://api.coverr.co/videos",
        params=params,
        headers={"Authorization": f"Bearer {key}"},
    )
    out = []
    for h in data.get("hits", []):
        if h.get("is_premium"):
            continue  # never use premium clips
        base = h.get("base_filename")
        if not base:
            continue
        max_h = int(h.get("max_height") or 0)
        max_w = int(h.get("max_width") or 0)
        quality = "1080p" if max_h >= 1080 or not max_h else "720p"
        if max_h >= 2160:
            quality = "1080p"  # 1080p is the broadly supported free download
        url = f"https://cdn.coverr.co/videos/{base}/{quality}.mp4"
        out.append(
            {
                "provider": "coverr",
                "id": str(h.get("id") or h.get("objectID")),
                "kind": "video",
                "title": (h.get("title") or f"Coverr {h.get('id')}").strip(),
                "description": str(h.get("description") or ""),
                "tags": " ".join(map(str, h.get("tags") or [])) if isinstance(h.get("tags"), list) else str(h.get("tags") or ""),
                "duration": float(h.get("duration") or 0),
                "width": max_w,
                "height": max_h,
                "url": url,
                "preview": h.get("thumbnail") or h.get("poster") or "",
                "page_url": f"https://coverr.co/videos/{h.get('slug') or h.get('id')}",
                "license": PROVIDERS_META["coverr"]["license"],
                "author": "",
                "watermark_free": True,
                "source": "coverr_api",
            }
        )
    return out


# --------------------------------------------------------------------------- Wikimedia Commons
def _strip_html(s: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", str(s or "")))).strip()


def search_wikimedia(query: str, kind: str = "any", orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    if kind == "video":
        gsr = f"filetype:video {query}"
    elif kind == "image":
        gsr = f"filetype:bitmap {query}"
    else:
        gsr = f"filetype:bitmap|video {query}"
    params = {
        "action": "query",
        "generator": "search",
        "gsrsearch": gsr,
        "gsrnamespace": 6,
        "gsrlimit": max(1, min(per_page, 50)),
        "gsroffset": max(page - 1, 0) * max(1, min(per_page, 50)),
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
        "iiurlwidth": 1920,
        "format": "json",
    }
    data: dict[str, Any] = {}
    busy_codes = {"cirrussearch-too-busy-error", "maxlag", "internal_api_error_DBQueryError"}
    for attempt in range(5):
        remaining = remaining_search_budget()
        if remaining is not None and remaining <= 0.1:
            raise RuntimeError("Wikimedia API search budget exhausted")
        data = _get_json(
            "https://commons.wikimedia.org/w/api.php",
            params=params,
            headers={"User-Agent": USER_AGENT},
            retries=2 if remaining is None else 1,
        )
        err = data.get("error")
        if not err:
            break
        code = str(err.get("code") or "")
        if (code in busy_codes or "busy" in code.lower() or "maxlag" in str(err.get("info") or "").lower()) and attempt < 4:
            delay = _backoff_seconds(attempt, retry_after=_retry_after_seconds(err) if isinstance(err, dict) else None, base=1.0)
            now_remaining = remaining_search_budget()
            if now_remaining is not None and delay + 0.1 >= now_remaining:
                raise RuntimeError(f"Wikimedia API error: {code} (search budget exhausted)")
            time.sleep(delay)
            continue
        raise RuntimeError(f"Wikimedia API error: {code}: {err.get('info')}")
    if data.get("error"):
        raise RuntimeError(f"Wikimedia API busy: {data['error'].get('code')}")
    pages = (data.get("query") or {}).get("pages") or {}
    out = []
    for _, p in pages.items():
        info = (p.get("imageinfo") or [{}])[0]
        mime = str(info.get("mime") or "")
        if mime.startswith("image/"):
            k = "image"
        elif mime.startswith("video/") or mime == "application/ogg":
            k = "video"
        else:
            continue
        if kind in ("video", "image") and k != kind:
            continue
        w = int(info.get("width") or 0)
        h = int(info.get("height") or 0)
        if not _matches_orientation(w, h, orientation):
            continue
        meta = info.get("extmetadata") or {}
        license_short = _strip_html((meta.get("LicenseShortName") or {}).get("value") or "See Wikimedia Commons")
        artist = _strip_html((meta.get("Artist") or {}).get("value") or "")
        description = _strip_html((meta.get("ImageDescription") or {}).get("value") or "")[:300]
        title = str(p.get("title") or "").replace("File:", "")
        if k == "image":
            url = info.get("thumburl") or info.get("url") or ""
            if w and w <= 1920:
                url = info.get("url") or url
        else:
            url = info.get("url") or ""
        out.append(
            {
                "provider": "wikimedia",
                "id": str(p.get("pageid") or title),
                "kind": k,
                "title": title.rsplit(".", 1)[0],
                "description": description,
                "duration": 0.0,
                "width": w,
                "height": h,
                "url": url,
                "preview": info.get("thumburl") or url,
                "page_url": info.get("descriptionurl") or "",
                "license": f"Wikimedia Commons: {license_short}",
                "author": artist,
                "watermark_free": True,
                "source": "wikimedia_api",
            }
        )
    return out


# --------------------------------------------------------------------------- NASA
def search_nasa(query: str, kind: str = "video", orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    media_type = "video" if kind in ("video", "any") else "image"
    params = {"q": query, "media_type": media_type, "page_size": max(1, min(per_page, 100)), "page": max(page, 1)}
    data = _get_json("https://images-api.nasa.gov/search", params=params, headers={"User-Agent": USER_AGENT})
    items = ((data.get("collection") or {}).get("items")) or []
    out = []
    for it in items:
        dd = (it.get("data") or [{}])[0]
        links = it.get("links") or []
        preview = ""
        for l in links:
            if l.get("rel") == "preview" and l.get("href"):
                preview = l["href"]
                break
        if not preview and links:
            preview = links[0].get("href") or ""
        nasa_id = dd.get("nasa_id") or ""
        out.append(
            {
                "provider": "nasa",
                "id": str(nasa_id),
                "kind": "video" if str(dd.get("media_type") or "video") == "video" else "image",
                "title": dd.get("title") or nasa_id,
                "duration": 0.0,
                "width": 0,
                "height": 0,
                "url": "",  # resolved on download via NASA asset manifest
                "preview": preview,
                "page_url": f"https://images.nasa.gov/details/{urllib.parse.quote(str(nasa_id))}",
                "license": PROVIDERS_META["nasa"]["license"],
                "author": dd.get("center") or "NASA",
                "watermark_free": True,
                "source": "nasa_api",
                "description": (dd.get("description") or "")[:300],
            }
        )
    return out


# --------------------------------------------------------------------------- Internet Archive
def search_archive(query: str, kind: str = "video", orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    q = f'mediatype:movies AND ({query})'
    params = {
        "q": q,
        "fl[]": ["identifier", "title", "year", "description", "downloads", "licenseurl", "creator", "uploader", "collection"],
        "rows": max(1, min(per_page, 50)),
        "page": max(page, 1),
        "output": "json",
        "sort[]": "downloads desc",
    }
    data = _get_json("https://archive.org/advancedsearch.php", params=params, headers={"User-Agent": USER_AGENT})
    docs = (data.get("response") or {}).get("docs") or []
    out = []
    for d in docs:
        ident = str(d.get("identifier") or "")
        if not ident:
            continue
        desc = d.get("description")
        if isinstance(desc, list):
            desc = " ".join(map(str, desc))
        creator = str(d.get("creator") or "")
        uploader = str(d.get("uploader") or "")
        collection = d.get("collection") or []
        if isinstance(collection, list):
            collection_text = " ".join(map(str, collection))
        else:
            collection_text = str(collection)
        # PeriscopeFilm uploads carry visible PF overlays/watermarks and film
        # leader/countdowns. They are not clean watermark-free footage.
        if any("periscopefilm" in s.lower() for s in (creator, uploader, collection_text, str(desc))):
            continue
        out.append(
            {
                "provider": "archive",
                "id": ident,
                "kind": "video",
                "title": str(d.get("title") or ident),
                "duration": 0.0,
                "width": 0,
                "height": 0,
                "url": "",  # resolved on download
                "preview": f"https://archive.org/services/img/{ident}",
                "page_url": f"https://archive.org/details/{ident}",
                "license": "Internet Archive item license" + (f": {d.get('licenseurl')}" if d.get("licenseurl") else ""),
                "author": "",
                "watermark_free": True,
                "source": "archive_api",
                "description": _strip_html(desc)[:300],
            }
        )
    return out


# --------------------------------------------------------------------------- Openverse
def search_openverse(query: str, kind: str = "image", orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    params = {
        "q": query,
        "page_size": max(1, min(per_page, 50)),
        "page": max(page, 1),
    }
    data = _get_json("https://api.openverse.org/v1/images/", params=params, headers={"User-Agent": USER_AGENT})
    out = []
    for r in data.get("results", []):
        w = int(r.get("width") or 0)
        h = int(r.get("height") or 0)
        if not _matches_orientation(w, h, orientation):
            continue
        lic = str(r.get("license") or "").upper()
        lv = str(r.get("license_version") or "")
        raw_tags = r.get("tags") or []
        tags = " ".join(
            str(t.get("name") if isinstance(t, dict) else t) for t in raw_tags
        ) if isinstance(raw_tags, list) else str(raw_tags)
        out.append(
            {
                "provider": "openverse",
                "id": str(r.get("id")),
                "kind": "image",
                "title": str(r.get("title") or f"Openverse {r.get('id')}"),
                "description": tags,
                "tags": tags,
                "duration": 0.0,
                "width": w,
                "height": h,
                "url": r.get("url") or "",
                "preview": r.get("thumbnail") or r.get("url") or "",
                "page_url": r.get("foreign_landing_url") or "",
                "license": f"Openverse: {lic} {lv}".strip(),
                "author": r.get("creator") or "",
                "watermark_free": True,
                "source": "openverse_api",
            }
        )
    return out


# --------------------------------------------------------------------------- Registry / aggregate
_SEARCH_FNS = {
    "pexels": search_pexels,
    "pixabay": search_pixabay,
    "coverr": search_coverr,
    "wikimedia": search_wikimedia,
    "nasa": search_nasa,
    "archive": search_archive,
    "openverse": search_openverse,
}


def provider_status() -> dict[str, Any]:
    """Report availability of each provider without revealing secrets."""
    out: dict[str, Any] = {}
    rea_dir = config.pexels_rea_script_dir()
    for name, meta in PROVIDERS_META.items():
        info: dict[str, Any] = dict(meta)
        info["enabled"] = True
        info["reason"] = ""
        info["search_mode"] = "direct_api"
        info["fallback_only"] = False
        if name == "pexels":
            if config.env("PEXELS_API_KEY"):
                info["auth"] = "official API key"
                info["search_mode"] = "official_api"
            elif rea_dir:
                info["auth"] = f"REA web client ({rea_dir})"
                info["search_mode"] = "rea_web_api"
                info["fallback_only"] = True
            else:
                info["enabled"] = False
                info["reason"] = "Set PEXELS_API_KEY or generate a REA client"
        elif name == "pixabay":
            if config.env("PIXABAY_API_KEY"):
                info["auth"] = "API key"
            else:
                info["enabled"] = False
                info["reason"] = "PIXABAY_API_KEY not set"
        elif name == "coverr":
            if config.env("COVERR_API_KEY"):
                info["auth"] = "API key"
            else:
                info["enabled"] = False
                info["reason"] = "COVERR_API_KEY not set"
        else:
            info["auth"] = "keyless"
        info["timeout_seconds"] = provider_timeout(name)
        out[name] = info
    return out


def search_provider(name: str, query: str, kind: str = "video", orientation: str = "landscape", per_page: int = 12, page: int = 1) -> list[dict]:
    if name not in _SEARCH_FNS:
        raise ValueError(f"Unknown provider '{name}'. Known: {', '.join(_SEARCH_FNS)}")
    if name == "wikimedia":
        return search_wikimedia(query, kind=kind, orientation=orientation, per_page=per_page, page=page)
    if name == "nasa":
        return search_nasa(query, kind=kind, orientation=orientation, per_page=per_page, page=page)
    if name == "archive":
        if kind == "image":
            return []
        return search_archive(query, kind="video", orientation=orientation, per_page=per_page, page=page)
    if name == "openverse":
        return search_openverse(query, kind="image", orientation=orientation, per_page=per_page, page=page)
    return _SEARCH_FNS[name](query, orientation=orientation, per_page=per_page, page=page)


def search_provider_checked(
    name: str,
    query: str,
    kind: str = "video",
    orientation: str = "landscape",
    per_page: int = 12,
    page: int = 1,
    timeout: float | None = None,
) -> list[dict]:
    """Run a provider search with a wall-clock budget, concurrency caps and circuit breaker."""
    if name not in _SEARCH_FNS:
        raise ValueError(f"Unknown provider '{name}'. Known: {', '.join(_SEARCH_FNS)}")
    open_reason = provider_circuit_open(name)
    if open_reason:
        raise ProviderUnavailable(f"{name} skipped by circuit breaker ({open_reason})")
    budget = max(0.2, float(timeout if timeout is not None else provider_timeout(name)))
    deadline = time.monotonic() + budget
    provider_sem = _provider_semaphore(name)
    global_sem = _global_search_semaphore()
    # Queue waits count against the same wall-clock budget as the request itself.
    # This prevents cancelled/slow waves from piling up long-lived worker tasks.
    if not provider_sem.acquire(timeout=budget):
        raise RuntimeError(f"{name} search queue timeout after {budget:.1f}s")
    try:
        again = provider_circuit_open(name)
        if again:
            raise ProviderUnavailable(f"{name} skipped by circuit breaker ({again})")
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise RuntimeError(f"{name} search budget exhausted while queued")
        if not global_sem.acquire(timeout=remaining):
            raise RuntimeError(f"{name} global search queue timeout after {budget:.1f}s")
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise RuntimeError(f"{name} search budget exhausted while queued")
            with search_budget(name, remaining):
                try:
                    items = search_provider(
                        name, query, kind=kind, orientation=orientation, per_page=per_page, page=page
                    )
                except Exception as exc:  # noqa: BLE001
                    _record_provider_result(name, f"{type(exc).__name__}: {exc}")
                    raise
                _record_provider_result(name, None)
                return items
        finally:
            global_sem.release()
    finally:
        provider_sem.release()


def status_summary() -> dict[str, Any]:
    """Lightweight diagnostics snapshot (no secrets)."""
    status = provider_status()
    return {
        "providers": {
            name: {
                "enabled": info.get("enabled"),
                "search_mode": info.get("search_mode"),
                "fallback_only": info.get("fallback_only"),
                "timeout_seconds": info.get("timeout_seconds"),
                "runtime": provider_runtime_state().get(name, {}),
            }
            for name, info in status.items()
        },
        "default_video_order": DEFAULT_VIDEO_ORDER,
        "plan_workers": config.plan_workers(),
        "search_workers": config.search_workers(),
    }


def search_all(
    query: str,
    kind: str = "video",
    orientation: str = "landscape",
    per_page: int = 12,
    providers: list[str] | None = None,
    page: int = 1,
) -> dict[str, Any]:
    """Search several watermark-free providers in parallel and merge results."""
    status = provider_status()
    names = providers or [n for n in DEFAULT_SEARCH_ORDER if status.get(n, {}).get("enabled")]
    names = [n for n in names if n in _SEARCH_FNS]
    results: list[dict] = []
    report: dict[str, Any] = {}

    def run(name: str):
        t0 = time.time()
        try:
            items = search_provider_checked(name, query, kind=kind, orientation=orientation, per_page=per_page, page=page)
            return name, items, None, time.time() - t0
        except Exception as exc:  # noqa: BLE001
            return name, [], f"{type(exc).__name__}: {exc}", time.time() - t0

    if names:
        workers = min(max(1, len(names)), config.search_workers())
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            for name, items, err, elapsed in ex.map(run, names):
                report[name] = {"ok": err is None, "count": len(items), "error": err, "seconds": round(elapsed, 2)}
                results.extend(items)

    # de-duplicate by (provider, id)
    seen = set()
    deduped = []
    for it in results:
        k = (it.get("provider"), it.get("id"))
        if k in seen:
            continue
        seen.add(k)
        deduped.append(it)

    return {
        "query": query,
        "kind": kind,
        "orientation": orientation,
        "providers_queried": names,
        "results": deduped,
        "providers": report,
        "note": "All results are direct, watermark-free originals from free-license providers. Verify license/attribution before publishing.",
    }


# --------------------------------------------------------------------------- Download helpers
def resolve_download_url(item: dict[str, Any]) -> str:
    url = item.get("url") or ""
    if url:
        return url
    provider = item.get("provider")
    if provider == "archive":
        ident = item.get("id")
        meta = _get_json(f"https://archive.org/metadata/{ident}", headers={"User-Agent": USER_AGENT})
        files = meta.get("files") or []
        candidates = []
        for f in files:
            name = str(f.get("name") or "")
            if not name.lower().endswith(".mp4"):
                continue
            try:
                size = int(f.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            fmt = str(f.get("format") or "")
            score = 0
            if size and size < 350 * 1024 * 1024:
                score += 3
            if size and size < 150 * 1024 * 1024:
                score += 2
            if "h.264" in fmt.lower() or "hd" in fmt.lower():
                score += 2
            if "512kb" in fmt.lower() or "mpeg4" in fmt.lower():
                score += 1
            if size > 0:
                score += min(size / (100 * 1024 * 1024), 2)
            candidates.append((score, name))
        if not candidates:
            raise RuntimeError(f"No MP4 file found in archive.org item {ident}")
        candidates.sort(reverse=True)
        name = candidates[0][1]
        return f"https://archive.org/download/{ident}/{urllib.parse.quote(name)}"
    if provider == "nasa":
        nasa_id = item.get("id")
        asset = _get_json(
            "https://images-api.nasa.gov/asset/" + urllib.parse.quote(str(nasa_id)),
            headers={"User-Agent": USER_AGENT},
        )
        files = [f.get("href") or "" for f in ((asset.get("collection") or {}).get("items") or [])]
        mp4s = [f for f in files if f.lower().endswith(".mp4")]
        for suffix in ("~orig.mp4", "~large.mp4", "~medium.mp4", "~small.mp4"):
            for f in mp4s:
                if f.lower().endswith(suffix):
                    return f.replace("http://", "https://")
        if mp4s:
            return mp4s[0].replace("http://", "https://")
        raise RuntimeError(f"No MP4 asset found for NASA id {nasa_id}")
    raise RuntimeError(f"Cannot resolve download URL for provider={provider} id={item.get('id')}")


def _ext_for(item: dict[str, Any], url: str) -> str:
    path = urllib.parse.urlparse(url).path.lower()
    for ext in (".mp4", ".webm", ".mov", ".jpg", ".jpeg", ".png"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".mp4" if item.get("kind") == "video" else ".jpg"


def safe_filename(text: str, max_len: int = 60) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(text)).strip("_")
    return (s[:max_len] or "clip").strip("_")


def footage_cache_dir() -> Path:
    path = config.CACHE_DIR / "footage"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _footage_lock(key: str) -> threading.Lock:
    with _FOOTAGE_LOCKS_GUARD:
        lock = _FOOTAGE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FOOTAGE_LOCKS[key] = lock
        return lock


def _find_cached_footage(cache_dir: Path, prefix: str) -> Path | None:
    if not cache_dir.exists():
        return None
    try:
        candidates = sorted(cache_dir.glob(prefix + ".*"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for p in candidates:
        if ".part" in p.name:
            continue
        try:
            if p.is_file() and p.stat().st_size > 2000:
                return p
        except OSError:
            continue
    return None


def _copy_footage_atomic(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".{threading.get_ident()}.tmp")
    try:
        try:
            os.link(src, tmp)
        except OSError:
            shutil.copyfile(src, tmp)
        tmp.replace(dest)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _download_to_tmp(url: str, tmp: Path, headers: dict[str, str], timeout: int, retries: int = 4) -> None:
    last: Exception | None = None
    for attempt in range(retries + 1):
        retry_after: float | None = None
        try:
            with _http.get(url, headers=headers, stream=True, timeout=timeout, allow_redirects=True) as r:
                if r.status_code in RETRYABLE_STATUSES:
                    retry_after = _retry_after_seconds(r.headers)
                    raise RuntimeError(f"HTTP {r.status_code}")
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code}")
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(chunk_size=256 * 1024):
                        if chunk:
                            f.write(chunk)
                if tmp.stat().st_size < 2000:
                    raise RuntimeError(f"Downloaded file too small ({tmp.stat().st_size} bytes)")
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            # Retry transient network/429/5xx and undersized partial files; fail fast on 403/404.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            text = str(exc)
            if status in (400, 401, 403, 404, 410) or "HTTP 400" in text or "HTTP 403" in text or "HTTP 404" in text:
                break
            if attempt < retries:
                time.sleep(_backoff_seconds(attempt, retry_after))
                continue
            break
    raise RuntimeError(f"Download failed for {url}: {last}")


def download_item(
    item: dict[str, Any],
    dest_dir: Path,
    filename: str | None = None,
    timeout: int = 180,
    use_cache: bool = True,
) -> Path:
    """Download a normalized provider item to dest_dir; returns the local path.

    Downloads are cached globally under ~/.docmaker-mcp/cache/footage so repeated
    clips across projects do not hit provider CDNs again.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    provider = str(item.get("provider") or "src")
    ident = str(item.get("id") or "0")
    kind = str(item.get("kind") or "video")
    url = str(item.get("url") or "")
    raw_key = f"{provider}|{ident}|{kind}|{url}"
    digest = hashlib.sha1(raw_key.encode("utf-8")).hexdigest()[:10]
    prefix = f"{safe_filename(provider, 24)}_{safe_filename(ident, 48)}_{digest}"
    cache_dir: Path | None = None
    cached: Path | None = None
    if use_cache:
        try:
            cache_dir = footage_cache_dir()
            cached = _find_cached_footage(cache_dir, prefix)
        except OSError:
            cache_dir = None
            use_cache = False
    if cached is None and not url:
        url = resolve_download_url(item)
    if not url and cached is None:
        raise RuntimeError("Empty download URL")
    ext = cached.suffix if cached is not None else _ext_for(item, url)
    if filename:
        name = filename if Path(filename).suffix else filename + ext
    else:
        name = f"{provider}_{safe_filename(ident)}" + ext
    dest = dest_dir / name
    if dest.exists() and dest.stat().st_size > 5000:
        return dest
    if cached is not None:
        _copy_footage_atomic(cached, dest)
        return dest
    if not url:
        url = resolve_download_url(item)
    headers = {"User-Agent": USER_AGENT if provider in ("wikimedia", "wikipedia", "archive", "nasa", "openverse") else BROWSER_UA}
    if use_cache and cache_dir is not None:
        cache_path = cache_dir / f"{prefix}{ext}"
        with _footage_lock(str(cache_path)):
            cached = _find_cached_footage(cache_dir, prefix)
            if cached is None:
                tmp = cache_path.with_name(cache_path.name + ".part")
                _download_to_tmp(url, tmp, headers, timeout)
                tmp.replace(cache_path)
                cached = cache_path
        _copy_footage_atomic(cached, dest)
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    _download_to_tmp(url, tmp, headers, timeout)
    tmp.replace(dest)
    return dest


def download_preview(url: str, dest: Path, timeout: int = 20, retries: int = 2, max_bytes: int = 8 * 1024 * 1024) -> Path:
    """Download a review thumbnail (never used as video footage) with retry/backoff."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 500:
        return dest
    if not url:
        raise RuntimeError("Empty preview URL")
    headers = {"User-Agent": BROWSER_UA, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}
    last: Exception | None = None
    for attempt in range(retries + 1):
        retry_after: float | None = None
        try:
            with _http.get(url, headers=headers, stream=True, timeout=timeout, allow_redirects=True) as r:
                if r.status_code in RETRYABLE_STATUSES:
                    retry_after = _retry_after_seconds(r.headers)
                    raise RuntimeError(f"HTTP {r.status_code}")
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code}")
                ctype = (r.headers.get("Content-Type") or "").lower()
                if ctype and not (ctype.startswith("image/") or ctype in ("application/octet-stream", "binary/octet-stream")):
                    raise RuntimeError(f"Not an image: {ctype}")
                tmp = dest.with_suffix(dest.suffix + ".part")
                total = 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            raise RuntimeError("Thumbnail too large")
                        f.write(chunk)
                if total < 200:
                    raise RuntimeError("Thumbnail file too small")
                tmp.replace(dest)
                return dest
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(_backoff_seconds(attempt, retry_after, base=0.5, cap=8.0))
                continue
            break
    raise RuntimeError(f"Preview download failed for {url}: {last}")
