"""Configuration, paths and external tool discovery for docmaker-mcp."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
HOME_DIR = Path(os.environ.get("DOCMAKER_HOME", Path.home() / ".docmaker-mcp")).expanduser()
PROJECTS_DIR = Path(
    os.environ.get("DOCMAKER_PROJECTS_DIR", Path.home() / "Projects" / "docmaker-projects")
).expanduser()
CACHE_DIR = HOME_DIR / "cache"
JOBS_DIR = HOME_DIR / "jobs"
SEARCH_CACHE_DIR = CACHE_DIR / "search"
REA_CLIENTS_FILE = HOME_DIR / "rea_clients.json"

_loaded_env: dict[str, str] = {}


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            out[key] = val
    return out


def _bootstrap_env() -> None:
    """Load .env files and discover existing provider keys without exposing them."""
    candidates = [PACKAGE_ROOT / ".env", HOME_DIR / ".env"]
    # Optional: reuse existing project keys the user already configured.
    for extra in (
        Path.home() / "Projects" / "quote-reels" / ".env",
    ):
        candidates.append(extra)
    allowed_extra = {"PIXABAY_API_KEY", "COVERR_API_KEY", "PEXELS_API_KEY"}
    for idx, path in enumerate(candidates):
        data = _parse_env_file(path)
        for k, v in data.items():
            if idx >= 2 and k not in allowed_extra:
                continue
            if v and k not in os.environ and k not in _loaded_env:
                _loaded_env[k] = v
                os.environ[k] = v


_bootstrap_env()


def env(key: str, default: str | None = None) -> str | None:
    val = os.environ.get(key)
    if val is not None and val != "":
        return val
    return _loaded_env.get(key, default)


def env_float(key: str, default: float, min_value: float | None = None, max_value: float | None = None) -> float:
    raw = env(key)
    try:
        value = float(raw) if raw not in (None, "") else float(default)
    except (TypeError, ValueError):
        value = float(default)
    if min_value is not None:
        value = max(float(min_value), value)
    if max_value is not None:
        value = min(float(max_value), value)
    return value


def env_int(key: str, default: int, min_value: int | None = None, max_value: int | None = None) -> int:
    raw = env(key)
    try:
        value = int(float(raw)) if raw not in (None, "") else int(default)
    except (TypeError, ValueError):
        value = int(default)
    if min_value is not None:
        value = max(int(min_value), value)
    if max_value is not None:
        value = min(int(max_value), value)
    return value


def search_cache_ttl() -> float:
    return env_float("DOCMAKER_SEARCH_CACHE_TTL", 86400.0, 0.0)


def provider_timeout(name: str = "") -> float:
    if name:
        specific = env(f"DOCMAKER_PROVIDER_TIMEOUT_{name.upper()}")
        if specific:
            try:
                return max(0.5, min(120.0, float(specific)))
            except ValueError:
                pass
    return env_float("DOCMAKER_PROVIDER_TIMEOUT", 7.0, 0.5, 120.0)


def plan_workers() -> int:
    return env_int("DOCMAKER_PLAN_WORKERS", 4, 1, 16)


def search_workers() -> int:
    return env_int("DOCMAKER_SEARCH_WORKERS", 8, 1, 32)


def job_workers() -> int:
    return env_int("DOCMAKER_JOB_WORKERS", 2, 1, 16)


def download_workers() -> int:
    return env_int("DOCMAKER_DOWNLOAD_WORKERS", 4, 1, 16)


def render_workers() -> int:
    return env_int("DOCMAKER_RENDER_WORKERS", 2, 1, 8)


def job_stale_seconds() -> float:
    return env_float("DOCMAKER_JOB_STALE_SECONDS", 600.0, 5.0, 86400.0)


def job_queue_timeout() -> float:
    return env_float("DOCMAKER_JOB_QUEUE_TIMEOUT", 300.0, 5.0, 86400.0)


def find_tool(name: str, env_var: str) -> str | None:
    override = env(env_var)
    if override and Path(override).exists():
        return override
    found = shutil.which(name)
    if found:
        return found
    candidates: list[Path] = []
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates += [
                Path(local) / "Programs" / "ffmpeg" / f"{name}.exe",
                Path(local) / "Microsoft" / "WinGet" / "Links" / f"{name}.exe",
            ]
        candidates += [
            Path(r"C:\ffmpeg\bin") / f"{name}.exe",
            Path(r"C:\Program Files\ffmpeg\bin") / f"{name}.exe",
        ]
    else:
        candidates += [Path("/usr/local/bin") / name, Path("/opt/homebrew/bin") / name, Path("/usr/bin") / name]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def ffmpeg_path() -> str | None:
    return find_tool("ffmpeg", "FFMPEG_PATH")


def ffprobe_path() -> str | None:
    return find_tool("ffprobe", "FFPROBE_PATH")


def pexels_rea_script_dir() -> Path | None:
    """Locate the REA-generated Pexels web client."""
    override = env("PEXELS_REA_SCRIPT_DIR")
    if override:
        p = Path(override).expanduser()
        if (p / "api_client.py").exists():
            return p
    base = Path.home() / "Projects" / "pexels-rea" / "run" / "scripts"
    if base.exists():
        # prefer the known stable run, otherwise newest directory containing api_client.py
        preferred = base / "869d7ca3505f"
        if (preferred / "api_client.py").exists():
            return preferred
        dirs = sorted(
            [d for d in base.iterdir() if (d / "api_client.py").exists()],
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        if dirs:
            return dirs[0]
    return None


def reverse_api_engineer_cli() -> str | None:
    return shutil.which("reverse-api-engineer")


def ensure_home() -> None:
    for d in (HOME_DIR, PROJECTS_DIR, CACHE_DIR, JOBS_DIR, SEARCH_CACHE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def slugify(text: str) -> str:
    import re

    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return s or "doc"
