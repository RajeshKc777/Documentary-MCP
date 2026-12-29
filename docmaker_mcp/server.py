"""docmaker-mcp FastMCP server: documentary pipeline tools, resources, prompts.

Transport:
    python -m docmaker_mcp                 # stdio (default)
    python -m docmaker_mcp --transport streamable-http --port 8765
    python -m docmaker_mcp --transport sse --port 8765
"""
from __future__ import annotations

import argparse
import functools
import hmac
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from . import assets, audio, build as build_mod, config, planner, projects, providers, rea, render, timeline, tts
from . import providers as prov_mod
from .jobs import JOBS, JobConflictError

INSTRUCTIONS = """\
docmaker-mcp builds narrated documentary videos end-to-end from a script:
script -> Edge TTS narration -> watermark-free stock footage search/plan -> assets ->
download -> per-segment frame-accurate render -> original score + ducked master ->
concat/mux -> ffprobe verification.

Golden workflow:
1. list_voices (optional) then create_project(title, script, ...) with markdown script
   (# headings become chapters, sentences become narrated shots).
2. synthesize_narration(project) -> returns a job_id. Poll wait_job/get_job.
3. (optional) search_footage to review candidates, pin_sentence_source to lock a clip
   for a sentence id (or "intro"), clear_sentence_source to unpin.
4. build_final(project) -> returns a job_id. Poll get_job/wait_job. It runs:
   narration, timeline, auto_plan (unless plan_mode="existing"), assets, footage,
   render, audio, concat, credits, verify.
5. Use get_plan / get_build_status / verify_video / get_credits to inspect results.
   Use run_step(project, step) to redo a single step.

Rules:
- Only watermark-free original files are used: providers are Pexels, Pixabay, Coverr
  (non-premium), NASA, Wikimedia Commons, Internet Archive, Openverse. Never use
  preview/thumbnail URLs as video sources.
- API keys are read from environment / .env files by the server. Never ask the user
  for secrets in chat. list_providers reports availability without revealing values.
- Long work is asynchronous: always return/poll job_id instead of blocking.
- Script edits can change timing: after update_sentence with new text, rerun
  synthesize_narration (then build with plan_mode="existing" to keep the plan).

Resources: docmaker://guide, docmaker://docs/providers, docmaker://docs/rea,
docmaker://docs/pexels-rea, docmaker://docs/singularity-example, docmaker://projects.
Prompt: documentary_workflow.
"""

mcp = FastMCP(
    "docmaker-mcp",
    instructions=INSTRUCTIONS,
    website_url="https://github.com/kalil0321/reverse-api-engineer",
)


def safe_tool(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            res = fn(*args, **kwargs)
            if isinstance(res, dict):
                res.setdefault("ok", True)
            return res
        except JobConflictError as exc:
            return {"ok": False, "error": str(exc), "active_job": exc.job}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return wrapper


# =========================================================================== project / script
@mcp.tool()
@safe_tool
def list_voices(query: str | None = None, locale: str | None = None) -> dict[str, Any]:
    """List curated Microsoft Edge TTS voices (any Edge voice name is accepted)."""
    return tts.list_voices(query=query, locale=locale)


@mcp.tool()
@safe_tool
def create_project(
    title: str,
    script: str | list[Any],
    subtitle: str = "",
    slug: str = "",
    orientation: str = "landscape",
    width: int | None = None,
    height: int | None = None,
    fps: int = 24,
    voice: str = projects.DEFAULT_VOICE,
    rate: str = "-4%",
    pitch: str = "-2Hz",
    intro_seconds: float = 2.0,
    title_seconds: float = 5.2,
    sentence_gap: float = 0.30,
    chapter_break: float = 1.15,
    target_seconds: float | None = None,
    target_frames: int | None = None,
    tail_seconds: float = 5.0,
    music: str = "cinematic",
    lufs: float = -14.0,
    style: str = "cinematic",
    intro_query: str = "",
    credits: str = "",
) -> dict[str, Any]:
    """Create a documentary project workspace from a script.

    script: markdown/text string where '#'/'##' headings start chapters and sentences are
    split automatically, OR a list of scene objects
    [{"chapter": "Idea", "sentences": [{"text": "...", "query": "optional footage query"}]}]
    or a flat list of sentence strings/dicts.
    orientation: landscape (1920x1080), portrait (1080x1920), square (1080x1080).
    target_seconds/target_frames: optional exact duration target (tail is the remainder).
    Every sentence gets an auto-generated stock-footage query which you can edit.
    """
    return projects.create_project(
        title=title,
        script=script,
        subtitle=subtitle,
        slug=slug,
        orientation=orientation,
        width=width,
        height=height,
        fps=fps,
        voice=voice,
        rate=rate,
        pitch=pitch,
        intro_seconds=intro_seconds,
        title_seconds=title_seconds,
        sentence_gap=sentence_gap,
        chapter_break=chapter_break,
        target_seconds=target_seconds,
        target_frames=target_frames,
        tail_seconds=tail_seconds,
        music=music,
        lufs=lufs,
        style=style,
        intro_query=intro_query,
        credits=credits,
    )


@mcp.tool()
@safe_tool
def list_projects() -> dict[str, Any]:
    """List existing documentary projects with pipeline progress."""
    return {"ok": True, "projects": projects.list_projects(), "projects_dir": str(config.PROJECTS_DIR)}


@mcp.tool()
@safe_tool
def get_script(project: str) -> dict[str, Any]:
    """Get a project's scenes, chapter names, sentence ids, narration text and footage queries."""
    return projects.get_script(project)


@mcp.tool()
@safe_tool
def update_sentence(project: str, sentence_id: str, text: str | None = None, query: str | None = None) -> dict[str, Any]:
    """Edit one sentence's narration text and/or its stock-footage search query.

    If text changes, rerun synthesize_narration(project) before building.
    """
    return projects.update_sentence(project, sentence_id, text=text, query=query)


# =========================================================================== providers / footage
@mcp.tool()
@safe_tool
def list_providers() -> dict[str, Any]:
    """List available watermark-free footage/still providers and their auth status (no secret values)."""
    return {
        "ok": True,
        "providers": providers.provider_status(),
        "provider_runtime": providers.provider_runtime_state(),
        "search_limits": {
            "plan_workers": config.plan_workers(),
            "search_workers": config.search_workers(),
            "provider_timeout_seconds": config.provider_timeout(),
            "job_workers": config.job_workers(),
        },
        "default_video_order": providers.DEFAULT_VIDEO_ORDER,
        "default_still_order": ["wikimedia", "nasa", "openverse"],
        "watermark_policy": (
            "Only direct original/CDN files from free-license providers are used. "
            "Coverr premium clips are excluded. Thumbnails/previews are never used as video sources. "
            "Always check each item's license string and credit when attribution is required."
        ),
    }


@mcp.tool()
@safe_tool
def search_footage(
    query: str,
    kind: str = "video",
    orientation: str = "landscape",
    per_page: int = 10,
    page: int = 1,
    providers: list[str] | None = None,
    provider: str | None = None,
    limit_total: int = 40,
) -> dict[str, Any]:
    """Search watermark-free stock footage (or stills) across all enabled providers at once.

    Use this to let the AI choose clips: pick items (provider + id + url) and pass them to
    pin_sentence_source(project, sentence_id, ...). provider= restricts to one provider.
    kind: video | image | any. orientation: landscape | portrait | square | any.
    """
    if provider:
        status = prov_mod.provider_status()
        if not status.get(provider, {}).get("enabled", True):
            return {"ok": False, "error": f"Provider '{provider}' unavailable: {status.get(provider, {}).get('reason', '')}"}
        items = prov_mod.search_provider_checked(provider, query, kind=kind, orientation=orientation, per_page=per_page, page=page)
        res = {
            "query": query,
            "kind": kind,
            "orientation": orientation,
            "providers_queried": [provider],
            "results": items[:limit_total],
            "total": len(items),
            "providers": {provider: {"ok": True, "count": len(items)}},
        }
    else:
        res = prov_mod.search_all(query, kind=kind, orientation=orientation, per_page=per_page, providers=providers, page=page)
        res["total"] = len(res["results"])
        res["results"] = res["results"][:limit_total]
    return res


@mcp.tool()
@safe_tool
def pin_sentence_source(
    project: str,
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
    """Pin a specific footage item to a sentence (sentence_id from get_script, or 'intro').

    Pass values from a search_footage result. The item must be watermark-free; passing a
    direct file URL is preferred. For archive/nasa items without url, link resolution runs
    at download time.
    """
    return planner.set_sentence_source(
        project, sentence_id, provider=provider, id=id, url=url, kind=kind, title=title,
        duration=duration, width=width, height=height, page_url=page_url, license=license,
        author=author, preview=preview,
    )


@mcp.tool()
@safe_tool
def clear_sentence_source(project: str, sentence_id: str) -> dict[str, Any]:
    """Remove a pinned footage override for a sentence (or 'intro')."""
    return planner.clear_sentence_source(project, sentence_id)


# =========================================================================== narration / timeline / plan
@mcp.tool()
@safe_tool
def synthesize_narration(
    project: str,
    voice: str | None = None,
    rate: str | None = None,
    pitch: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Synthesize Edge TTS narration for every sentence (async job). Returns job_id."""
    projects.load_meta(project)
    info = JOBS.submit_with_info(
        "narration", project, tts.synthesize_narration, args=(project,),
        kwargs={"voice": voice, "rate": rate, "pitch": pitch, "force": force},
        dedupe_key=f"narration:{project}", exclusive_project=True,
    )
    return {
        "ok": True, "job_id": info["job_id"], "duplicate": info.get("duplicate", False),
        "kind": "narration", "project": project, "poll_with": "get_job / wait_job",
    }


@mcp.tool()
@safe_tool
def compute_timeline(project: str) -> dict[str, Any]:
    """Compute the frame-accurate timeline from narration durations and timing settings."""
    timeline.compute_timeline(project)
    return timeline.timeline_summary(project)


@mcp.tool()
@safe_tool
def get_timeline(project: str) -> dict[str, Any]:
    """Get timeline summary (computes it if narration is ready and timeline is missing)."""
    return timeline.timeline_summary(project)


@mcp.tool()
@safe_tool
def auto_plan(
    project: str,
    providers_order: list[str] | None = None,
    per_sentence_results: int = 6,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Auto-select watermark-free footage for every shot (async job). Returns job_id.

    Uses pinned overrides from pin_sentence_source when present. Later, get_plan shows
    chosen clips; pin any replacements then rerun auto_plan or build_final.
    Planning runs bounded concurrent shot workers against fast direct providers first,
    with keyless/REA fallback only when needed; results are cached globally for 24h.
    """
    projects.load_meta(project)
    info = JOBS.submit_with_info(
        "plan", project, planner.auto_plan, args=(project,),
        kwargs={"providers_order": providers_order, "per_sentence_results": per_sentence_results, "use_cache": use_cache},
        dedupe_key=f"plan:{project}", exclusive_project=True,
    )
    return {
        "ok": True, "job_id": info["job_id"], "duplicate": info.get("duplicate", False),
        "kind": "plan", "project": project,
    }


@mcp.tool()
@safe_tool
def get_plan(project: str) -> dict[str, Any]:
    """Show the current shot plan (source provider/clip per shot, licenses, local paths)."""
    return planner.get_plan(project)


@mcp.tool()
@safe_tool
def make_assets(project: str) -> dict[str, Any]:
    """Generate title, chapter and tail cards for the project (PNG)."""
    return assets.make_assets(project)


@mcp.tool()
@safe_tool
def make_contact_sheet(project: str) -> dict[str, Any]:
    """Build PNG contact sheet(s) of planned shot thumbnails and metadata for review before rendering."""
    return planner.make_contact_sheet(project)


# =========================================================================== build jobs
@mcp.tool()
@safe_tool
def build_final(
    project: str,
    force: bool = False,
    providers_order: list[str] | None = None,
    plan_mode: str = "auto",
) -> dict[str, Any]:
    """Run the full pipeline and render the final documentary (async job). Returns job_id.

    plan_mode: "auto" plans footage from scratch (pinned overrides kept), "existing" reuses
    plan.json as-is. force=True re-does narration, downloads, segments and renders.
    """
    projects.load_meta(project)
    info = JOBS.submit_with_info(
        "build", project, build_mod.full_build, args=(project,),
        kwargs={"force": force, "providers_order": providers_order, "plan_mode": plan_mode},
        dedupe_key=f"build:{project}", exclusive_project=True,
    )
    return {
        "ok": True, "job_id": info["job_id"], "duplicate": info.get("duplicate", False),
        "kind": "build", "project": project, "poll_with": "get_job / wait_job",
    }


@mcp.tool()
@safe_tool
def run_step(project: str, step: str, force: bool = False, plan_mode: str = "auto") -> dict[str, Any]:
    """Run one pipeline step as an async job. Returns job_id.

    step: narration | timeline | plan | assets | contact_sheet | footage | render | audio | concat | credits | verify
    """
    projects.load_meta(project)
    if step not in build_mod.STEPS:
        return {"ok": False, "error": f"Unknown step '{step}'. Valid: {', '.join(build_mod.STEPS)}"}
    info = JOBS.submit_with_info(
        f"step:{step}", project, build_mod.run_step, args=(project, step),
        kwargs={"force": force, "plan_mode": plan_mode},
        dedupe_key=f"step:{step}:{project}", exclusive_project=True,
    )
    return {
        "ok": True, "job_id": info["job_id"], "duplicate": info.get("duplicate", False),
        "kind": f"step:{step}", "project": project,
    }


@mcp.tool()
@safe_tool
def get_job(job_id: str, progress_tail: int = 25) -> dict[str, Any]:
    """Get status/progress/result of an async job by job_id."""
    job = JOBS.get(job_id, progress_tail=progress_tail)
    if job is None:
        return {"ok": False, "error": f"Job '{job_id}' not found"}
    job["ok"] = True
    return job


@mcp.tool()
@safe_tool
def wait_job(job_id: str, timeout: float = 30.0) -> dict[str, Any]:
    """Wait up to timeout seconds for a job to finish, then return its status snapshot."""
    job = JOBS.wait(job_id, timeout=timeout)
    if job is None:
        return {"ok": False, "error": f"Job '{job_id}' not found"}
    job["ok"] = True
    return job


@mcp.tool()
@safe_tool
def list_jobs(limit: int = 20) -> dict[str, Any]:
    """List recent async jobs (newest first), including percent/stage/ETA/status."""
    return {"ok": True, "jobs": JOBS.list(limit=limit)}


@mcp.tool()
@safe_tool
def cancel_job(job_id: str = "", project: str = "") -> dict[str, Any]:
    """Cancel an async job by job_id, or all active job(s) for a project.

    Queued jobs are cancelled immediately. Running jobs stop at their next cooperative
    checkpoint (planning, download, TTS and render loops check between items).
    """
    if job_id:
        return JOBS.cancel(job_id)
    if project:
        active = JOBS.find_active(project=project)
        if not active:
            return {"ok": False, "error": f"No active job for project '{project}'"}
        results = [JOBS.cancel(j["id"]) for j in active]
        return {"ok": True, "project": project, "results": results}
    return {"ok": False, "error": "Provide job_id or project"}


@mcp.tool()
@safe_tool
def get_build_status(project: str) -> dict[str, Any]:
    """Summarize project build artifacts and progress (narration, plan, segments, audio, output)."""
    meta = projects.load_meta(project)
    d = projects.project_dir(project)
    scenes = projects.load_scenes(project)
    total_sentences = sum(len(sc.get("sentences", [])) for sc in scenes)
    manifest_path = d / "cache" / "voice" / "manifest.json"
    manifest = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            manifest = {}
    tl_path = d / "build" / "timeline.json"
    plan_path = d / "plan.json"
    out_path = d / "out" / f"{meta.get('slug', project)}.mp4"
    seg_dir = d / "build" / "segments"
    seg_count = len(list(seg_dir.glob("*.mp4"))) if seg_dir.exists() else 0
    tl_segments = 0
    if tl_path.exists():
        try:
            tl_segments = len(json.loads(tl_path.read_text(encoding="utf-8")).get("segments", []))
        except Exception:  # noqa: BLE001
            pass
    missing_local = 0
    planned = 0
    plan_performance: dict[str, Any] = {}
    sheet_dir = d / "build" / "contact_sheet"
    sheet_pages = sorted(sheet_dir.glob("contact_sheet_*.png")) if sheet_dir.exists() else []
    if plan_path.exists():
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            plan_prof = plan.get("profile") or {}
            plan_performance = {
                "elapsed_seconds": plan_prof.get("total_seconds"),
                "providers": plan_prof.get("providers", {}),
                "tiers": plan_prof.get("tiers", {}),
            }
            for sh in plan.get("shots", []):
                src = sh.get("source") or {}
                if src.get("type") in ("generated", "placeholder", None):
                    continue
                planned += 1
                local = src.get("local")
                if local and not (d / local).exists():
                    missing_local += 1
        except Exception:  # noqa: BLE001
            pass
    profile_path = d / "build" / "profile.json"
    return {
        "active_jobs": JOBS.find_active(project=project),
        "plan_performance": plan_performance,
        "build_profile_path": str(profile_path) if profile_path.exists() else None,
        "ok": True,
        "project": project,
        "path": str(d),
        "sentences": total_sentences,
        "narrated": sum(1 for sc in scenes for s in sc["sentences"] if s["id"] in manifest),
        "has_timeline": tl_path.exists(),
        "timeline_segments": tl_segments,
        "has_plan": plan_path.exists(),
        "planned_sources": planned,
        "missing_footage": missing_local,
        "segments_rendered": seg_count,
        "contact_sheet_pages": len(sheet_pages),
        "contact_sheet": str(sheet_pages[-1]) if sheet_pages else None,
        "has_voice_wav": (d / "build" / "voice.wav").exists(),
        "has_master_wav": (d / "build" / "master.wav").exists(),
        "has_video_only": (d / "build" / "video_only.mp4").exists(),
        "output": str(out_path) if out_path.exists() else None,
        "voice": meta.get("voice"),
        "fps": meta.get("fps"),
        "size": f"{meta.get('width')}x{meta.get('height')}",
    }


@mcp.tool()
@safe_tool
def verify_video(project: str | None = None, path: str | None = None) -> dict[str, Any]:
    """ffprobe-verify the final video (codec, frames, fps, duration, audio); compares against timeline if project given."""
    return render.verify(slug=project, path=path)


@mcp.tool()
@safe_tool
def get_credits(project: str) -> dict[str, Any]:
    """Write and return out/credits.txt for the project."""
    return render.write_credits(project)


# =========================================================================== reverse-api-engineer
@mcp.tool()
@safe_tool
def rea_status() -> dict[str, Any]:
    """Check reverse-api-engineer CLI/config, existing Pexels REA client, and registered generated clients."""
    return rea.rea_status()


@mcp.tool()
@safe_tool
def rea_list_runs() -> dict[str, Any]:
    """List reverse-api-engineer runs recorded by the CLI."""
    return rea.list_rea_runs()


@mcp.tool()
@safe_tool
def rea_show_run(run_id: str) -> dict[str, Any]:
    """Show details of a reverse-api-engineer run."""
    return rea.show_rea_run(run_id)


@mcp.tool()
@safe_tool
def rea_generate_provider(
    site_url: str,
    prompt: str,
    name: str = "",
    headless: bool = True,
    timeout_seconds: int = 1500,
) -> dict[str, Any]:
    """Generate a new API client for a stock-footage site with reverse-api-engineer (async job).

    site_url: the site's search page URL. prompt: what endpoints/behavior to capture.
    Generated clients land in ~/.docmaker-mcp/rea_runs/<name>_<timestamp>/ and are
    registered in ~/.docmaker-mcp/rea_clients.json. Built-in providers cover
    Pexels/Pixabay/Coverr/NASA/Wikimedia/Internet Archive/Openverse already.
    """
    job_id = JOBS.submit(
        "rea_generate", None, rea.generate_provider,
        kwargs={"site_url": site_url, "prompt": prompt, "name": name, "headless": headless, "timeout_seconds": timeout_seconds},
    )
    return {"ok": True, "job_id": job_id, "kind": "rea_generate", "site_url": site_url}


# =========================================================================== resources
def _sanitize_doc(text: str) -> str:
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{16,}", r"\1<redacted>", text)
    text = re.sub(r"\b[A-Fa-f0-9]{32,}\b", "<redacted>", text)
    text = re.sub(r"(?i)((?:api[_-]?key|authorization|token|secret)\s*[:=]\s*['\"]?)[^\s'\"]{8,}", r"\1<redacted>", text)
    return text


@mcp.resource("docmaker://guide")
def resource_guide() -> str:
    """Complete usage guide for docmaker-mcp."""
    return """# docmaker-mcp guide

## Pipeline
1. `create_project(title, script, ...)` -> project workspace in `~/Projects/docmaker-projects/<slug>/`.
   - Markdown `#`/`##` headings start chapters.
   - Sentences are split automatically and each gets an auto footage query.
   - Or pass scene objects: `[{"chapter": "Idea", "sentences": [{"text": "...", "query": "..."}]}]`.
2. `synthesize_narration(project)` -> async job (Edge TTS per sentence, trimmed, cached).
3. `compute_timeline(project)` -> exact frame schedule (intro, title, speech, gaps, tail).
4. `auto_plan(project)` or let `build_final` do it -> ranks watermark-free footage per sentence
   by metadata relevance to the sentence/query (rejects weak matches below 0.30 and uses a
   placeholder instead). Shots are planned concurrently (bounded workers); fast direct APIs
   (Pixabay/Coverr/NASA/official Pexels) run first, then keyless archives/Pexels REA fallback
   and stills only when no relevant clip was found. Search results are cached globally for
   24h and duplicate queries are single-flighted; `plan.json` records stats/profile timings.
5. `search_footage(query, ...)` -> review candidates across providers; `pin_sentence_source`
   to lock a specific clip (title/author/license/page URL preserved in plan and credits),
   `clear_sentence_source` to unpin. Re-plan.
6. `make_contact_sheet(project)` -> paginated PNG thumbnails of the planned shots under
   `build/contact_sheet/` for review BEFORE rendering (thumbnails are never used as footage).
   `build_final` runs this automatically after assets. Then review and render.
7. `build_final(project)` -> async job running all steps through concat/mux/verify. Segments
   carry source/file signatures, so changing a pinned source invalidates its cached segment
   (and adjacent crossfade gap); gaps are true crossfades, chapter breaks are animated cards.

## Project layout
- project.json          settings (title, size, fps, voice, timing, music, lufs)
- storyboard.json       scenes + sentences (id, text, query)
- sources.json          pinned overrides per sentence id / "intro"
- cache/voice/          Edge TTS wavs + manifest.json
- cache/search/         shared global search cache at ~/.docmaker-mcp/cache/search
- plan.json             shot plan with sources/licenses/local paths + stats/profile
- footage/, archival/   downloaded watermark-free clips / stills (globally cached)
- assets/               generated title/chapter/tail/placeholder cards
- build/                timeline.json, shots.json, profile.json, segments/, contact_sheet/,
                        voice.wav, score.wav, master.wav, video_only.mp4, concat.txt
- out/<slug>.mp4        final video; out/credits.txt

## Timing
intro_seconds + title_seconds + sum(sentence frames) + gaps + tail frames = total frames.
Gap is sentence_gap inside a scene, chapter_break when the next scene has a chapter.
If target_seconds/target_frames is set, the tail absorbs the remainder (and errors if
the narration already exceeds the target).

## Watermark-free policy
All built-in providers return direct original/CDN files with `watermark_free: true`:
- Pexels (official key or REA web client), Pixabay, Coverr (non-premium only)
- NASA (public domain), Wikimedia Commons, Internet Archive, Openverse (stills)
Preview/thumbnail URLs are never used as video sources. Check each item's license string;
credit attribution-required items in out/credits.txt (auto-written) or project credits.

## Async jobs
Long tools return `{"ok": true, "job_id": "job_..."}`. Poll with `get_job(job_id)` or
`wait_job(job_id, timeout)`; `list_jobs()` shows recent jobs with percent/stage/ETA.
`cancel_job(job_id=...)` or `cancel_job(project=...)` stops queued/running work
cooperatively. A project has at most one active mutating job; duplicate identical
requests return the existing job with `duplicate: true`, and conflicting requests return
`active_job`. Stale/running jobs are timed out/reaped and server-restart orphans are marked
`interrupted`; statuses are queued, running, cancelling, done, error, cancelled, timed_out,
interrupted. Job progress is persisted under `~/.docmaker-mcp/jobs/`.

## Transports
- stdio: `python -m docmaker_mcp` (OpenCode / Claude Desktop config).
- Streamable HTTP: `python -m docmaker_mcp --transport streamable-http --host 127.0.0.1 --port 8765`
  -> endpoint `http://127.0.0.1:8765/mcp` (for ChatGPT custom connector, expose via HTTPS tunnel).
- SSE (legacy): `--transport sse` -> `http://127.0.0.1:8765/sse`.
HTTP auth is REQUIRED (fail-closed): set a long random `DOCMAKER_MCP_AUTH_TOKEN`; clients send
`Authorization: Bearer <token>`. Optional `DOCMAKER_MCP_PLUGIN_KEY` also accepts `?key=...` for
connectors that cannot set headers. `/health` is public. Use a stable named Cloudflare tunnel,
not a quick tunnel, for remote connectors. See README.md for named-tunnel commands.
"""


@mcp.resource("docmaker://docs/providers")
def resource_providers() -> str:
    """Provider list, auth env names, licenses and watermark policy (no secret values)."""
    status = providers.provider_status()
    lines = [
        "# Watermark-free footage providers",
        "",
        "Only direct original/CDN files are returned. No previews. Coverr premium excluded.",
        "",
    ]
    for name, info in status.items():
        lines += [
            f"## {name} — {info['label']}",
            f"- enabled: {info['enabled']}" + (f" ({info['reason']})" if info.get("reason") else ""),
            f"- auth: {info.get('auth', info.get('key_env') or 'keyless')}",
            f"- search_mode: {info.get('search_mode')} (fallback_only={info.get('fallback_only')}, timeout={info.get('timeout_seconds')}s)",
            f"- kinds: {', '.join(info['kinds'])}",
            f"- license: {info['license']}",
            f"- site: {info['site']}",
            "- watermark_free: true",
            "",
        ]
    lines += [
        "Env vars (values never printed): PEXELS_API_KEY (optional), PIXABAY_API_KEY, COVERR_API_KEY.",
        "Keyless: NASA, Wikimedia Commons, Internet Archive, Openverse, plus Pexels via REA web client.",
        "",
        "Use search_footage(query, kind='video', providers=[...]) and pin_sentence_source to choose clips.",
    ]
    return "\n".join(lines)


@mcp.resource("docmaker://docs/rea")
def resource_rea() -> str:
    """reverse-api-engineer reference: repo URL, CLI usage, generated client registry."""
    return rea.REA_REFERENCE


@mcp.resource("docmaker://docs/pexels-rea")
def resource_pexels_rea() -> str:
    """README of the REA-generated Pexels web client (secrets redacted)."""
    script_dir = config.pexels_rea_script_dir()
    if not script_dir:
        return "Pexels REA client not found. Set PEXELS_REA_SCRIPT_DIR or generate one with rea_generate_provider."
    lines = [f"# Pexels REA client\nPath: {script_dir}\n"]
    for fname in ("README.md", "readme.md"):
        p = script_dir / fname
        if p.exists():
            lines.append(_sanitize_doc(p.read_text(encoding="utf-8", errors="ignore"))[:6000])
            break
    api_py = script_dir / "api_client.py"
    if api_py.exists():
        text = api_py.read_text(encoding="utf-8", errors="ignore")
        funcs = re.findall(r"^def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", text, re.M)
        lines.append("\n## Functions exposed by api_client.py\n" + ", ".join(funcs))
    return "\n".join(lines)


@mcp.resource("docmaker://docs/singularity-example")
def resource_singularity() -> str:
    """Reference example: the singularity documentary project files and verified specs."""
    root = Path.home() / "Projects" / "singularity-doc"
    out = []
    if root.exists():
        out.append(f"# Singularity documentary example\nPath: {root}\n")
        for rel in ("plan.json", "build/timeline.json", "out/credits.txt"):
            p = root / rel
            if p.exists():
                out.append(f"- {rel}: exists ({p.stat().st_size} bytes)")
        mp4 = root / "out" / "singularity.mp4"
        if mp4.exists():
            out.append(f"- out/singularity.mp4: exists ({mp4.stat().st_size} bytes)")
        out += [
            "",
            "Verified final specs (built manually before this MCP): 9000 frames, 24 fps, 375.000 s,",
            "1920x1080, H.264 + AAC 48 kHz stereo. 71 planned shots: 61 Pexels, 9 archival, 1 generated.",
            "Timeline: intro 48 + title 125 + speech 6329 + gaps 637 (59x7 intra-scene + 8x28 chapter breaks) + tail 1861 = 9000.",
            "Scripts: src/storyboard.py, src/frames.py, src/plan.py, src/download.py, src/make_assets.py,",
            "src/render.py, src/build_audio.py, src/concat.py.",
            "Audio note: voice must be asplit=2 because it feeds both sidechaincompress and amix.",
            "A re-encode with -frames:v 9000 -r 24 fixes concat copy drift (copy join produced 9003 frames).",
            "",
            "This MCP generalizes that pipeline with project workspaces and multi-provider footage search.",
        ]
    else:
        out.append("singularity-doc example project not found at ~/Projects/singularity-doc.")
    return "\n".join(out)


@mcp.resource("docmaker://projects")
def resource_projects() -> str:
    """JSON listing of existing documentary projects."""
    return json.dumps({"projects_dir": str(config.PROJECTS_DIR), "projects": projects.list_projects()}, indent=2)


# =========================================================================== prompts
@mcp.prompt()
def documentary_workflow(topic: str, duration_seconds: str = "360", orientation: str = "landscape", style: str = "cinematic") -> str:
    """Plan and build a narrated stock-footage documentary on any topic."""
    try:
        duration = max(15, int(float(duration_seconds)))
    except (TypeError, ValueError):
        duration = 360
    return f"""\
You are producing a {style} documentary on: "{topic}".
Target duration: about {duration} seconds. Orientation: {orientation}.

Use the docmaker-mcp tools in this order:
1. list_voices — pick a documentary narrator voice.
2. Write a compelling script (~{max(60, round(duration * 2.2))} words) in markdown with
   `## Chapter Name` headings; keep every sentence self-contained and visual.
3. create_project(title=..., script=<markdown>, orientation="{orientation}",
   target_seconds={duration}, ...).
4. synthesize_narration(project) -> poll the job with wait_job/get_job until done.
5. compute_timeline(project) to confirm the exact frame budget.
6. For each sentence that needs a specific visual, search_footage(query, kind="video",
   orientation="{orientation}") and pin_sentence_source(project, sentence_id, ...)
   with a watermark-free direct file result. Leave the rest to auto_plan.
7. build_final(project) -> poll the job. On errors, inspect get_job, fix, and run_step(project, step).
8. verify_video(project) and get_credits(project); report the output path and specs.

Never ask the user for API keys. Never use watermarked or preview-only footage.
"""


# =========================================================================== main
CORS_ORIGINS = [
    "https://gemini.google.com",
    "https://chatgpt.com",
    "https://chat.openai.com",
]


class _AuthAndHealth:
    """Pure ASGI middleware: auth, CORS/preflight, /health, and Gemini compatibility."""

    def __init__(self, app, token: str = "", plugin_key: str = "", reject_mcp_get: bool = False) -> None:
        self.app = app
        self.token = token
        self.plugin_key = plugin_key
        self.reject_mcp_get = reject_mcp_get

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "").upper()
        path = scope.get("path", "")
        raw_headers = list(scope.get("headers", []))
        origin = ""
        for k, v in raw_headers:
            if k.lower() == b"origin":
                origin = v.decode("latin-1")
                break
        cors_origin = origin if origin in CORS_ORIGINS else ""

        async def _send(message):
            if cors_origin and message["type"] == "http.response.start":
                headers_out = list(message.get("headers", []))
                headers_out += [
                    (b"access-control-allow-origin", cors_origin.encode("latin-1")),
                    (b"access-control-expose-headers", b"Mcp-Session-Id, MCP-Protocol-Version"),
                    (b"vary", b"Origin"),
                ]
                message = {**message, "headers": headers_out}
            await send(message)

        if method == "OPTIONS":
            if cors_origin:
                headers_out = [
                    (b"access-control-allow-origin", cors_origin.encode("latin-1")),
                    (b"access-control-allow-methods", b"POST, GET, DELETE, OPTIONS"),
                    (b"access-control-allow-headers", b"Content-Type, Accept, Authorization, Mcp-Session-Id, MCP-Protocol-Version"),
                    (b"access-control-expose-headers", b"Mcp-Session-Id, MCP-Protocol-Version"),
                    (b"access-control-max-age", b"600"),
                    (b"vary", b"Origin"),
                ]
                await send({"type": "http.response.start", "status": 204, "headers": headers_out})
                await send({"type": "http.response.body", "body": b""})
            else:
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json"), (b"content-length", b"22")]})
                await send({"type": "http.response.body", "body": b'{"error":"forbidden"}'})
            return
        if path == "/health":
            body = json.dumps({
                "ok": True,
                "service": "docmaker-mcp",
                "auth_required": True,
                "plugin_query_auth": bool(self.plugin_key),
            }).encode()
            await _send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await _send({"type": "http.response.body", "body": body})
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
        authorized = bool(self.token) and hmac.compare_digest(headers.get("authorization", ""), f"Bearer {self.token}")
        if not authorized and self.plugin_key:
            qs = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            supplied = (qs.get("key") or [""])[0]
            authorized = bool(supplied) and hmac.compare_digest(supplied, self.plugin_key)
        if not authorized:
            body = b'{"error":"unauthorized"}'
            await _send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await _send({"type": "http.response.body", "body": body})
            return
        if self.reject_mcp_get and method == "GET" and path == "/mcp":
            body = b'{"error":"method not allowed; use POST"}'
            await _send({
                "type": "http.response.start",
                "status": 405,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"allow", b"POST, DELETE"),
                ],
            })
            await _send({"type": "http.response.body", "body": body})
            return
        if method == "POST" and path == "/mcp":
            # Postel's law: accept missing, */*, or JSON-only Accept headers from stricter clients (e.g. Gemini).
            norm_headers = [(k, v) for k, v in raw_headers if k.lower() != b"accept"]
            norm_headers.append((b"accept", b"application/json, text/event-stream"))
            scope = dict(scope, headers=norm_headers)
        await self.app(scope, receive, _send)


def build_http_app(transport: str, allowed_hosts: list[str] | None, disable_host_check: bool):
    token = (config.env("DOCMAKER_MCP_AUTH_TOKEN") or "").strip()
    if not token:
        raise RuntimeError(
            "DOCMAKER_MCP_AUTH_TOKEN is required for HTTP transports (streamable-http/sse). "
            "Refusing to start an unauthenticated public endpoint."
        )
    settings = mcp.settings
    if transport == "streamable-http":
        # JSON mode accepts application/json-only clients and avoids SSE parsing issues in stricter web connectors.
        settings.json_response = True
    if disable_host_check or allowed_hosts:
        settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=bool(allowed_hosts),
            allowed_hosts=allowed_hosts or [],
            allowed_origins=CORS_ORIGINS,
        )
    app = mcp.streamable_http_app() if transport == "streamable-http" else mcp.sse_app()
    plugin_key = (config.env("DOCMAKER_MCP_PLUGIN_KEY") or "").strip()
    return _AuthAndHealth(app, token=token, plugin_key=plugin_key, reject_mcp_get=(transport == "streamable-http"))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="docmaker-mcp", description="Documentary builder MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default=config.env("DOCMAKER_MCP_TRANSPORT", "stdio"))
    parser.add_argument("--host", default=config.env("DOCMAKER_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(config.env("DOCMAKER_MCP_PORT", "8765")))
    parser.add_argument("--allowed-hosts", default=config.env("DOCMAKER_MCP_ALLOWED_HOSTS", ""), help="Comma-separated allowed Host headers for HTTP transport")
    parser.add_argument("--disable-host-check", action="store_true", default=config.env("DOCMAKER_MCP_DISABLE_HOST_CHECK", "") == "1")
    args = parser.parse_args(argv)
    config.ensure_home()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return
    import uvicorn

    mcp.settings.host = args.host
    mcp.settings.port = args.port
    allowed = [h.strip() for h in args.allowed_hosts.split(",") if h.strip()]
    if args.host in ("0.0.0.0", "::") and not allowed and not args.disable_host_check:
        # binding all interfaces: host checking must be explicit
        args.disable_host_check = True
    try:
        app = build_http_app(args.transport, allowed or None, args.disable_host_check)
    except RuntimeError as exc:
        raise SystemExit(str(exc))
    plugin_key_on = bool((config.env("DOCMAKER_MCP_PLUGIN_KEY") or "").strip())
    print(f"docmaker-mcp {args.transport} on http://{args.host}:{args.port}", file=sys.stderr)
    print(f"  streamable-http path: {mcp.settings.streamable_http_path}  sse path: {mcp.settings.sse_path}", file=sys.stderr)
    print(f"  bearer auth: required  plugin query key: {'enabled' if plugin_key_on else 'disabled'}  health: http://{args.host}:{args.port}/health", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
