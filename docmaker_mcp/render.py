"""Footage download, segment rendering, concat/mux and verification."""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import assets, config, projects, providers, runtime

# Bump when editing rules change so cached rendered segments are regenerated.
EDIT_VERSION = 3

GRADES = {
    "neutral": "eq=contrast=1.05:saturation=1.0",
    "cool": "eq=contrast=1.08:saturation=0.95:gamma=1.02,colorbalance=bs=0.08:bm=0.02",
    "cool_dark": "eq=contrast=1.15:saturation=0.75:gamma=0.98,colorbalance=bs=0.10:bm=0.05:rs=-0.04",
    "sepia": "colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131,eq=contrast=1.05:saturation=0.85",
    "warm": "eq=contrast=1.02:saturation=1.15:gamma=1.03,colorbalance=rs=0.08:gs=0.04:rm=0.03",
}


def _run(cmd: list[str], timeout: int | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({' '.join(cmd[:6])} ...): {r.stderr[-600:]}")
    return r


def _auto_grade(chapter: str) -> str:
    ch = (chapter or "").lower()
    if any(k in ch for k in ("history", "historical", "past", "origin", "evolution", "timeline", "war", "ancient")):
        return "sepia"
    if any(k in ch for k in ("risk", "danger", "threat", "warning", "crisis", "dark", "challenge")):
        return "cool_dark"
    if any(k in ch for k in ("promise", "hope", "future", "benefit", "solution", "opportunity", "impact")):
        return "warm"
    if any(k in ch for k in ("idea", "concept", "agi", "singularity", "recursive", "machine", "technology", "tech", "science", "how")):
        return "cool"
    return "neutral"


def _grade_for(meta: dict[str, Any], scene_id: str | None, chapter_by_scene: dict[str, str]) -> str:
    overrides = meta.get("grades") or {}
    if scene_id and scene_id in overrides:
        g = overrides[scene_id]
        return GRADES.get(g, g)
    g = _auto_grade(chapter_by_scene.get(scene_id or "", ""))
    return GRADES[g]


def _run_parallel(items: list[Any], fn: Callable[[Any], Any], workers: int, label: str) -> None:
    """Run independent tasks concurrently while preserving the job cancel context."""
    if not items:
        return
    workers = max(1, min(int(workers), len(items)))
    if workers == 1:
        for item in items:
            runtime.check_cancelled()
            fn(item)
        return
    executor = cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"docmaker-{label}")
    futures: list[cf.Future] = []
    try:
        for item in items:
            ctx = runtime.capture_context()
            futures.append(executor.submit(runtime.run_in_context, ctx, fn, item))
        for fut in cf.as_completed(futures):
            fut.result()
    except BaseException:
        for fut in futures:
            fut.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    executor.shutdown(wait=True)


def download_footage(slug: str, force: bool = False, progress: Callable[..., None] | None = None) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    d = projects.project_dir(slug)
    plan_path = d / "plan.json"
    if not plan_path.exists():
        raise FileNotFoundError("plan.json missing. Run auto_plan first or start_build.")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    work: list[dict[str, Any]] = []
    for shot in plan.get("shots", []):
        src = shot.get("source") or {}
        st = src.get("type")
        if st in ("generated", "placeholder"):
            continue
        local = src.get("local")
        if not local:
            continue
        work.append(shot)
    total_work = max(1, len(work))
    lock = threading.Lock()
    state = {"downloaded": 0, "skipped": 0, "processed": 0, "changed": False}
    errors: list[str] = []
    pending: list[dict[str, Any]] = []
    for shot in work:
        src = shot.get("source") or {}
        dest = d / str(src.get("local"))
        if dest.exists() and dest.stat().st_size > 5000 and not force:
            state["skipped"] += 1
            state["processed"] += 1
        else:
            pending.append(shot)
    started = time.perf_counter()

    def download_one(shot: dict[str, Any]) -> None:
        src = shot.get("source") or {}
        st = src.get("type")
        dest = d / str(src.get("local"))
        item = {
            "provider": src.get("provider") or st,
            "id": src.get("id"),
            "kind": src.get("kind", "video"),
            "url": src.get("url", ""),
        }
        error_msg: str | None = None
        try:
            providers.download_item(item, dest.parent, filename=dest.name)
        except runtime.JobCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            error_msg = f"{st}:{src.get('id')} failed: {type(exc).__name__}: {exc}"
        with lock:
            state["processed"] += 1
            processed = state["processed"]
            if error_msg is None:
                state["downloaded"] += 1
            else:
                errors.append(error_msg)
                # fall back to a generated placeholder so the build can continue
                shot["source"] = {
                    "type": "placeholder",
                    "text": shot.get("query") or shot.get("id") or "visual",
                    "kind": "image",
                    "watermark_free": True,
                }
                state["changed"] = True
            if progress is not None:
                elapsed = time.perf_counter() - started
                eta = (elapsed / max(1, processed)) * (total_work - processed) if processed > 0 else None
                runtime.emit_progress(
                    progress,
                    f"download {processed}/{total_work} {shot.get('id') or shot.get('type')}: {st}:{src.get('id')}",
                    fraction=processed / total_work,
                    eta_seconds=eta,
                    stage="footage",
                )

    # Cached shots are counted up front; only missing ones enter the worker pool.
    _run_parallel(pending, download_one, config.download_workers(), "download")
    if state["changed"]:
        plan_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    if work:
        runtime.emit_progress(
            progress,
            f"footage ready: {state['downloaded']} downloaded, {state['skipped']} cached",
            fraction=1.0,
            eta_seconds=0.0,
            stage="footage",
        )
    return {
        "ok": True,
        "project": slug,
        "downloaded": state["downloaded"],
        "skipped": state["skipped"],
        "errors": errors,
    }


def _sha1(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _segment_name(seg_dir: Path, i: int, seg: dict[str, Any], signature: str = "") -> Path:
    ident = str(seg.get("id") or seg.get("scene") or "x").replace("/", "_").replace("\\", "_")
    suffix = f"_{signature}" if signature else ""
    return seg_dir / f"{i:04d}_{seg['type']}_{ident}{suffix}.mp4"


def _segment_signature(
    slug: str,
    meta: dict[str, Any],
    seg: dict[str, Any],
    source: dict[str, Any] | None,
    d: Path,
    chapter_by_scene: dict[str, str],
) -> str:
    """Content-addressed cache key: timeline frames + source metadata/URL + local/card file stamps."""
    src = source or {}
    files: list[Path] = []
    local = src.get("local")
    if local:
        files.append(d / local)
    if src.get("type") == "generated":
        name = src.get("name")
        if name == "title_card":
            files.append(d / "assets" / "title_card.png")
        elif name == "tail_card":
            files.append(d / "assets" / "tail_card.png")
        elif name == "chapter_card":
            files.append(d / "assets" / f"chapter_{src.get('scene') or seg.get('scene') or 'chapter'}.png")
    if seg.get("type") == "title":
        files.append(d / "assets" / "title_card.png")
    elif seg.get("type") == "tail":
        files.append(d / "assets" / "tail_card.png")
    elif seg.get("type") == "chapter" or (seg.get("type") == "gap" and seg.get("kind") == "chapter"):
        if seg.get("scene"):
            files.append(d / "assets" / f"chapter_{seg.get('scene')}.png")
    if src.get("type") == "placeholder":
        text = src.get("text") or src.get("query") or "visual"
        files.append(assets.placeholder_path(slug, str(text)))
    file_stamps: dict[str, Any] = {}
    for p in files:
        try:
            st = p.stat()
            file_stamps[str(p)] = [st.st_size, st.st_mtime_ns]
        except OSError:
            file_stamps[str(p)] = None
    payload = {
        "type": seg.get("type"),
        "id": seg.get("id"),
        "kind": seg.get("kind"),
        "frames": int(seg.get("frames") or 0),
        "fps": int(meta.get("fps") or 0),
        "size": [int(meta.get("width") or 0), int(meta.get("height") or 0)],
        "scene": seg.get("scene"),
        "chapter": seg.get("chapter"),
        "source": src,
        "grade": _grade_for(meta, seg.get("scene"), chapter_by_scene),
        "edit_version": EDIT_VERSION,
        "files": file_stamps,
    }
    return _sha1(payload)


def _segment_entries(
    slug: str,
    meta: dict[str, Any],
    tl: dict[str, Any],
    plan: dict[str, Any],
    scenes: list[dict[str, Any]],
    seg_dir: Path,
) -> list[dict[str, Any]]:
    segs = tl.get("segments", [])
    plan_map = {(p.get("type"), p.get("id"), p.get("start_frame")): p for p in plan.get("shots", [])}
    chapter_by_scene = {sc["id"]: sc.get("chapter", "") for sc in scenes}
    sources: list[dict[str, Any] | None] = []
    for seg in segs:
        p = plan_map.get((seg.get("type"), seg.get("id"), seg.get("start_frame")))
        sources.append(p.get("source") if p else None)

    base_sigs: dict[int, str] = {}
    for i, seg in enumerate(segs):
        is_sentence_gap = seg.get("type") == "gap" and seg.get("kind") != "chapter"
        if not is_sentence_gap:
            base_sigs[i] = _segment_signature(slug, meta, seg, sources[i], projects.project_dir(slug), chapter_by_scene)

    entries: list[dict[str, Any]] = []
    for i, seg in enumerate(segs):
        if i in base_sigs:
            sig = base_sigs[i]
        else:
            # Crossfade gaps depend on both neighboring rendered segments.
            prev_sig = next((base_sigs[j] for j in range(i - 1, -1, -1) if j in base_sigs), "")
            next_sig = next((base_sigs[j] for j in range(i + 1, len(segs)) if j in base_sigs), "")
            sig = _sha1({"type": "gap_crossfade", "frames": int(seg.get("frames") or 0), "prev": prev_sig, "next": next_sig,
                         "fps": int(meta.get("fps") or 0), "size": [int(meta.get("width") or 0), int(meta.get("height") or 0)]})
        out = _segment_name(seg_dir, i, seg, sig)
        entries.append({"index": i, "seg": seg, "source": sources[i], "signature": sig, "path": out})
    return entries


def _make_black(out: Path, frames: int, W: int, H: int, fps: int, ffmpeg: str) -> None:
    _run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={fps}",
          "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-an", str(out)])


def _compose_still_frame(img: Path, out: Path, W: int, H: int) -> Path | None:
    """Compose portrait/square/very-wide photos onto a blurred cinematic canvas.

    Wikipedia portraits are often 3:4 or tall; cropping them to 16:9 cuts faces.
    Placing the whole photo over a darkened blurred copy keeps the subject intact
    while matching the video frame and motion treatment.
    """
    try:
        from PIL import Image, ImageFilter, ImageOps
    except Exception:  # noqa: BLE001
        return None
    try:
        with Image.open(img) as raw:
            raw = ImageOps.exif_transpose(raw)
            has_alpha = raw.mode in ("RGBA", "LA") or (raw.mode == "P" and "transparency" in raw.info)
            rgba = raw.convert("RGBA") if has_alpha else None
            transparent = False
            if rgba is not None:
                alpha = rgba.getchannel("A")
                lo, hi = alpha.getextrema()
                transparent = bool(lo < 240 and hi > 0)
            tmp = out.parent / f".{out.stem}_compose.png"
            if transparent:
                # Diagram SVGs/PNGs are often transparent with black linework and
                # huge transparent margins. Flatten onto a clean light slide and
                # crop the margins so the diagram stays legible.
                mask = alpha.point(lambda v: 255 if v > 12 else 0)
                bbox = mask.getbbox()
                if not bbox:
                    return None
                cropped = rgba.crop(bbox)
                bg = Image.new("RGB", (W, H), (242, 245, 250))
                fg = ImageOps.contain(cropped, (int(W * 0.88), int(H * 0.90)), method=Image.Resampling.LANCZOS)
                x = (W - fg.width) // 2
                y = (H - fg.height) // 2
                bg.paste(fg, (x, y), fg.getchannel("A"))
                out.parent.mkdir(parents=True, exist_ok=True)
                bg.save(tmp, format="PNG")
                return tmp
            im = rgba.convert("RGB") if rgba is not None else raw.convert("RGB")
            w, h = im.size
            if not w or not h:
                return None
            target = W / H
            aspect = w / h
            if 0.80 <= aspect / target <= 1.35:
                return None
            bg = ImageOps.fit(im, (W, H), method=Image.Resampling.LANCZOS, centering=(0.5, 0.35))
            bg = bg.filter(ImageFilter.GaussianBlur(radius=max(14, W // 80)))
            bg = Image.blend(bg, Image.new("RGB", (W, H), (8, 9, 14)), 0.55)
            fg = ImageOps.contain(im, (int(W * 0.90), int(H * 0.92)), method=Image.Resampling.LANCZOS)
            x = (W - fg.width) // 2
            y = (H - fg.height) // 2
            bg.paste(fg, (x, y))
            out.parent.mkdir(parents=True, exist_ok=True)
            bg.save(tmp, format="PNG")
            return tmp
    except Exception:  # noqa: BLE001
        return None


def _make_image_segment(img: Path, out: Path, frames: int, W: int, H: int, fps: int, ffmpeg: str, grade: str, zoom: str = "in", fade_in: float = 0.0, fade_out: float = 0.0) -> None:
    """Render a still with a distinct motion profile (title/chapter/tail/stock)."""
    n = max(1, int(frames))
    render_img = img
    tmp_img: Path | None = None
    if zoom in ("in", "out") and img.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        tmp_img = _compose_still_frame(img, out, W, H)
        if tmp_img is not None:
            render_img = tmp_img
    cx = "iw/2-(iw/zoom/2)"
    cy = "ih/2-(ih/zoom/2)"
    if zoom == "title":
        target = 1.075
        inc = (target - 1.0) / max(1, n - 1)
        z = f"min(1+{inc:.7f}*on,{target})"
        x = cx
        y = f"max(0,{cy}-ih*0.010*on/{n})"
    elif zoom == "chapter":
        start_z = 1.10
        end_z = 1.02
        dec = (start_z - end_z) / max(1, n - 1)
        z = f"max({start_z}-{dec:.7f}*on,{end_z})"
        x = f"min(iw-iw/zoom,max(0,{cx}+iw*0.014*on/{n}))"
        y = cy
    elif zoom == "tail":
        target = 1.04
        inc = (target - 1.0) / max(1, n - 1)
        z = f"min(1+{inc:.7f}*on,{target})"
        x = cx
        y = f"max(0,{cy}+ih*0.007*on/{n})"
    elif zoom == "in":
        target = 1.06
        inc = (target - 1.0) / max(1, n - 1)
        z = f"min(1+{inc:.7f}*on,{target})"
        x, y = cx, cy
    elif zoom == "out":
        start_z = 1.06
        dec = (start_z - 1.0) / max(1, n - 1)
        z = f"max({start_z}-{dec:.7f}*on,1.0)"
        x, y = cx, cy
    else:
        z = "1.03"
        x, y = cx, cy
    vf = (
        f"scale={W * 2}:-2,zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={W}x{H}:fps={fps},"
        f"{grade}"
    )
    if fade_in > 0:
        vf += f",fade=t=in:st=0:d={fade_in:.3f}"
    if fade_out > 0:
        vf += f",fade=t=out:st={max(0.0, frames / fps - fade_out):.3f}:d={fade_out:.3f}"
    vf += ",format=yuv420p"
    try:
        _run([ffmpeg, "-y", "-v", "error", "-loop", "1", "-i", str(render_img), "-vf", vf, "-frames:v", str(frames),
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-an", str(out)])
    finally:
        if tmp_img is not None:
            try:
                tmp_img.unlink()
            except OSError:
                pass


def _make_video_segment(video: Path, out: Path, frames: int, W: int, H: int, fps: int, ffmpeg: str, grade: str, fade_in: float = 0.0, fade_out: float = 0.0, motion: str = "in") -> None:
    n = max(1, int(frames))
    if motion == "out":
        # Start slightly tighter and pull out across the whole shot for alternating energy.
        start = 1.04
        dec = (start - 1.0) / max(1, n - 1)
        z = f"max({start:.4f}-{dec:.7f}*on,1.0)"
    else:
        inc = 0.04 / max(1, n - 1)
        z = f"min(1+{inc:.7f}*on,1.04)"
    vf = (
        f"scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},"
        f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={fps},"
        f"{grade}"
    )
    if fade_in > 0:
        vf += f",fade=t=in:st=0:d={fade_in:.3f}"
    if fade_out > 0:
        vf += f",fade=t=out:st={max(0.0, frames / fps - fade_out):.3f}:d={fade_out:.3f}"
    vf += ",format=yuv420p"
    _run([ffmpeg, "-y", "-v", "error", "-stream_loop", "-1", "-i", str(video), "-vf", vf, "-frames:v", str(frames),
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-an", str(out)])


def _chapter_asset(slug: str, meta: dict[str, Any], d: Path, seg: dict[str, Any], source: dict[str, Any] | None) -> Path | None:
    src = source or {}
    scene = seg.get("scene") or src.get("scene")
    chapter = seg.get("chapter") or src.get("chapter") or ""
    if not scene:
        return None
    p = d / "assets" / f"chapter_{scene}.png"
    if not p.exists() and chapter:
        try:
            scenes = projects.load_scenes(slug)
            idx = next((k for k, sc in enumerate([s for s in scenes if (s.get("chapter") or "").strip()], start=1) if sc["id"] == scene), None)
            assets.make_chapter_card(meta, str(chapter), p, index=idx)
        except Exception:  # noqa: BLE001
            return None
    return p if p.exists() else None


def _extract_png_frame(clip: Path, png: Path, ffmpeg: str, last: bool) -> None:
    if png.exists():
        try:
            png.unlink()
        except OSError:
            pass
    if last:
        cmd = [ffmpeg, "-y", "-v", "error", "-sseof", "-0.5", "-i", str(clip), "-vf", "reverse", "-frames:v", "1", "-update", "1", str(png)]
    else:
        cmd = [ffmpeg, "-y", "-v", "error", "-i", str(clip), "-frames:v", "1", "-update", "1", str(png)]
    _run(cmd, timeout=60)
    if not png.exists() or png.stat().st_size < 100:
        raise RuntimeError(f"Failed to extract frame from {clip}")


def _make_crossfade_segment(prev_out: Path, next_out: Path, out: Path, frames: int, W: int, H: int, fps: int, ffmpeg: str) -> None:
    """Render exactly `frames` frames blending prev's last frame into next's first frame."""
    tmp_a = out.parent / f".{out.stem}_a.png"
    tmp_b = out.parent / f".{out.stem}_b.png"
    try:
        _extract_png_frame(prev_out, tmp_a, ffmpeg, last=True)
        _extract_png_frame(next_out, tmp_b, ffmpeg, last=False)
        n = max(1, int(frames))
        vf = (
            f"[0:v]scale={W}:{H},format=yuv420p[a];"
            f"[1:v]scale={W}:{H},format=yuv420p[b];"
            f"[a][b]blend=all_expr='A*(1-N/{n})+B*(N/{n})':shortest=1,format=yuv420p[v]"
        )
        _run([
            ffmpeg, "-y", "-v", "error",
            "-loop", "1", "-framerate", str(fps), "-i", str(tmp_a),
            "-loop", "1", "-framerate", str(fps), "-i", str(tmp_b),
            "-filter_complex", vf, "-map", "[v]", "-frames:v", str(n), "-r", str(fps),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-an", str(out),
        ], timeout=120)
    finally:
        for tmp in (tmp_a, tmp_b):
            try:
                tmp.unlink()
            except OSError:
                pass


def _render_one(
    slug: str,
    i: int,
    seg: dict[str, Any],
    source: dict[str, Any] | None,
    d: Path,
    out: Path,
    meta: dict[str, Any],
    chapter_by_scene: dict[str, str],
    ffmpeg: str,
    force: bool,
    prev_out: Path | None = None,
    next_out: Path | None = None,
) -> Path:
    if out.exists() and out.stat().st_size > 10000 and not force:
        return out
    W, H, fps = int(meta["width"]), int(meta["height"]), int(meta["fps"])
    frames = int(seg["frames"])
    t = seg["type"]
    card_grade = "eq=contrast=1.02:saturation=1.0"
    if t == "gap":
        if seg.get("kind") == "chapter":
            card = _chapter_asset(slug, meta, d, seg, source)
            if card is not None:
                _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="chapter", fade_in=0.28, fade_out=0.32)
            else:
                _make_black(out, frames, W, H, fps, ffmpeg)
        elif prev_out and next_out and prev_out.exists() and next_out.exists():
            _make_crossfade_segment(prev_out, next_out, out, frames, W, H, fps, ffmpeg)
        else:
            _make_black(out, frames, W, H, fps, ffmpeg)
        return out
    grade = _grade_for(meta, seg.get("scene"), chapter_by_scene)
    if t == "title":
        card = d / "assets" / "title_card.png"
        if not card.exists():
            assets.make_title_card(meta, card)
        _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="title", fade_in=0.7, fade_out=0.9)
        return out
    if t == "chapter":
        card = _chapter_asset(slug, meta, d, seg, source)
        if card is None:
            _make_black(out, frames, W, H, fps, ffmpeg)
        else:
            _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="chapter", fade_in=0.28, fade_out=0.32)
        return out
    if t == "tail":
        card = d / "assets" / "tail_card.png"
        if not card.exists():
            assets.make_tail_card(meta, assets.default_credits_lines(slug), card)
        _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="tail", fade_in=1.0, fade_out=1.5)
        return out
    src = source or {}
    st = src.get("type")
    if st == "generated":
        name = src.get("name")
        if name == "chapter_card":
            card = _chapter_asset(slug, meta, d, seg, src)
            if card is not None:
                _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="chapter", fade_in=0.28, fade_out=0.32)
                return out
        elif name == "title_card":
            card = d / "assets" / "title_card.png"
            if not card.exists():
                assets.make_title_card(meta, card)
            _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="title", fade_in=0.7, fade_out=0.9)
            return out
        elif name == "tail_card":
            card = d / "assets" / "tail_card.png"
            if not card.exists():
                assets.make_tail_card(meta, assets.default_credits_lines(slug), card)
            _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="tail", fade_in=1.0, fade_out=1.5)
            return out
        card = d / "assets" / "title_card.png"
        if not card.exists():
            assets.make_title_card(meta, card)
        _make_image_segment(card, out, frames, W, H, fps, ffmpeg, card_grade, zoom="in", fade_in=0.5, fade_out=0.6)
        return out
    if st == "placeholder":
        text = str(src.get("text") or src.get("query") or "visual")
        p = assets.make_placeholder(meta, text, assets.placeholder_path(slug, text))
        _make_image_segment(p, out, frames, W, H, fps, ffmpeg, grade, zoom="in")
        return out
    local = src.get("local")
    path = (d / local) if local else None
    motion = "out" if i % 2 else "in"
    if path and path.exists():
        kind = src.get("kind") or ("image" if st in ("wikimedia", "openverse") and str(path).lower().endswith((".jpg", ".jpeg", ".png")) else "video")
        if kind == "image" or path.suffix.lower() in (".jpg", ".jpeg", ".png"):
            _make_image_segment(path, out, frames, W, H, fps, ffmpeg, grade, zoom=motion)
        else:
            fade_in = 0.5 if t == "intro" else 0.0
            _make_video_segment(path, out, frames, W, H, fps, ffmpeg, grade, fade_in=fade_in, motion=motion)
        return out
    # missing local asset -> placeholder rather than crash
    text = src.get("title") or src.get("query") or seg.get("id") or "visual"
    p = assets.make_placeholder(meta, text, assets.placeholder_path(slug, text))
    _make_image_segment(p, out, frames, W, H, fps, ffmpeg, grade, zoom=motion)
    return out


def render_segments(slug: str, force: bool = False, progress: Callable[..., None] | None = None) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    d = projects.project_dir(slug)
    ffmpeg = config.ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found. Set FFMPEG_PATH or install FFmpeg.")
    tl = json.loads((d / "build" / "timeline.json").read_text(encoding="utf-8"))
    plan = json.loads((d / "plan.json").read_text(encoding="utf-8"))
    scenes = projects.load_scenes(slug)
    chapter_by_scene = {sc["id"]: sc.get("chapter", "") for sc in scenes}
    seg_dir = d / "build" / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    entries = _segment_entries(slug, meta, tl, plan, scenes, seg_dir)
    segs = tl["segments"]
    total_entries = max(1, len(entries))
    lock = threading.Lock()
    state = {"rendered": 0, "processed": 0}
    started = time.perf_counter()

    def render_entry(entry: dict[str, Any], prev_out: Path | None = None, next_out: Path | None = None) -> None:
        runtime.check_cancelled()
        i = entry["index"]
        seg = entry["seg"]
        out = entry["path"]
        # remove stale cache versions for this slot only
        for old in seg_dir.glob(f"{i:04d}_{seg['type']}_*.mp4"):
            if old.name != out.name:
                try:
                    old.unlink()
                except OSError:
                    pass
        existed = out.exists() and out.stat().st_size > 10000
        _render_one(slug, i, seg, entry["source"], d, out, meta, chapter_by_scene, ffmpeg, force, prev_out=prev_out, next_out=next_out)
        with lock:
            if not existed:
                state["rendered"] += 1
            state["processed"] += 1
            processed = state["processed"]
            if progress and (processed == 1 or processed % 5 == 0 or processed == len(entries)):
                elapsed = time.perf_counter() - started
                eta = (elapsed / processed) * (len(entries) - processed) if processed > 0 else None
                runtime.emit_progress(
                    progress,
                    f"render {processed}/{len(entries)} {seg['type']} {seg.get('id', '')} frames={seg['frames']}",
                    fraction=processed / total_entries,
                    eta_seconds=eta,
                    stage="render",
                )

    # Pass 1: all standalone segments (including chapter cards).
    pass1 = [
        entry for entry in entries
        if not (entry["seg"].get("type") == "gap" and entry["seg"].get("kind") != "chapter")
    ]
    _run_parallel(pass1, lambda e: render_entry(e), config.render_workers(), "render")

    # Pass 2: sentence gaps are true crossfades between the already-rendered neighbors.
    pass2: list[tuple[dict[str, Any], Path | None, Path | None]] = []
    for entry in entries:
        seg = entry["seg"]
        if not (seg.get("type") == "gap" and seg.get("kind") != "chapter"):
            continue
        i = entry["index"]
        prev_out = next((entries[j]["path"] for j in range(i - 1, -1, -1) if entries[j]["seg"].get("type") != "gap" or entries[j]["seg"].get("kind") == "chapter"), None)
        next_out = next((entries[j]["path"] for j in range(i + 1, len(entries)) if entries[j]["seg"].get("type") != "gap" or entries[j]["seg"].get("kind") == "chapter"), None)
        pass2.append((entry, prev_out, next_out))
    _run_parallel(pass2, lambda item: render_entry(item[0], item[1], item[2]), config.render_workers(), "render")

    if entries:
        runtime.emit_progress(
            progress,
            f"render complete: {state['processed']}/{len(entries)} segments ({state['rendered']} new)",
            fraction=1.0,
            eta_seconds=0.0,
            stage="render",
        )
    return {
        "ok": True,
        "project": slug,
        "segments": len(segs),
        "rendered": state["rendered"],
        "dir": str(seg_dir),
        "workers": config.render_workers(),
    }


def _concat_list_text(paths: list[Path]) -> str:
    """Concat-demuxer list for video segments: each segment exactly once.

    Do not append a repeated last file (the old convention for image lists): for
    video streams that appends the last segment's full frame count a second time
    (e.g. a 120-frame tail card -> 120 extra frames).
    """
    if not paths:
        return ""
    return "\n".join(f"file '{Path(p).resolve().as_posix()}'" for p in paths) + "\n"


def _probe_frames(path: Path) -> dict[str, Any]:
    ffprobe = config.ffprobe_path()
    if not ffprobe:
        raise RuntimeError("ffprobe not found")
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
           "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,duration",
           "-of", "json", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    try:
        data = json.loads(r.stdout or "{}")
        return (data.get("streams") or [{}])[0]
    except Exception:  # noqa: BLE001
        return {}


def concat_and_mux(slug: str, progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    d = projects.project_dir(slug)
    build = d / "build"
    out_dir = d / "out"
    out_dir.mkdir(exist_ok=True)
    ffmpeg = config.ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    tl = json.loads((build / "timeline.json").read_text(encoding="utf-8"))
    segs = tl["segments"]
    fps = int(meta["fps"])
    total_frames = int(tl["total_frames"])
    duration = total_frames / fps
    plan = json.loads((d / "plan.json").read_text(encoding="utf-8"))
    scenes = projects.load_scenes(slug)
    entries = _segment_entries(slug, meta, tl, plan, scenes, build / "segments")
    paths = [e["path"] for e in entries]
    for p in paths:
        if not p.exists():
            raise FileNotFoundError(f"Missing rendered segment: {p}")
    concat_list = build / "concat.txt"
    concat_list.write_text(_concat_list_text(paths), encoding="utf-8")

    video_only = build / "video_only.mp4"
    if progress:
        progress("concatenating segments")
    _run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c:v", "copy", "-an", str(video_only)], timeout=None)
    info = _probe_frames(video_only)
    try:
        n_frames = int(info.get("nb_frames") or 0)
    except Exception:  # noqa: BLE001
        n_frames = 0
    master = build / "master.wav"
    if not master.exists():
        raise FileNotFoundError("master.wav missing. Run build_audio first.")
    final = out_dir / f"{meta.get('slug', slug)}.mp4"
    if n_frames == total_frames:
        if progress:
            progress(f"muxing final video ({total_frames} frames, stream copy)")
        _run([ffmpeg, "-y", "-v", "error", "-i", str(video_only), "-i", str(master), "-map", "0:v:0", "-map", "1:a:0",
              "-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-b:a", "192k", "-t", f"{duration:.6f}", "-movflags", "+faststart", str(final)])
    else:
        if progress:
            progress(f"video concat had {n_frames or '?'} frames; re-encoding to exact {total_frames}")
        _run([ffmpeg, "-y", "-v", "error", "-i", str(video_only), "-i", str(master), "-map", "0:v:0", "-map", "1:a:0",
              "-frames:v", str(total_frames), "-r", str(fps), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-b:a", "192k", "-t", f"{duration:.6f}", "-movflags", "+faststart", str(final)])
    return {"ok": True, "project": slug, "output": str(final), "duration": duration, "total_frames": total_frames}


def verify(slug: str | None = None, path: str | None = None) -> dict[str, Any]:
    if path:
        p = Path(path)
    elif slug:
        meta = projects.load_meta(slug)
        p = projects.project_dir(slug) / "out" / f"{meta.get('slug', slug)}.mp4"
    else:
        raise ValueError("Provide slug or path")
    if not p.exists():
        return {"ok": False, "error": f"File not found: {p}"}
    ffprobe = config.ffprobe_path()
    if not ffprobe:
        return {"ok": False, "error": "ffprobe not found"}
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,sample_rate,channels,duration",
           "-show_entries", "format=duration,size,bit_rate", "-of", "json", str(p)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    data = json.loads(r.stdout or "{}")
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    checks: dict[str, Any] = {}
    expected = None
    if slug:
        try:
            tl = json.loads((projects.project_dir(slug) / "build" / "timeline.json").read_text(encoding="utf-8"))
            expected = int(tl["total_frames"])
            meta = projects.load_meta(slug)
            checks["fps_matches"] = v.get("r_frame_rate") == f"{int(meta['fps'])}/1"
            checks["dimensions_match"] = int(v.get("width") or 0) == int(meta["width"]) and int(v.get("height") or 0) == int(meta["height"])
        except Exception:  # noqa: BLE001
            pass
    try:
        nb = int(v.get("nb_frames") or 0)
    except Exception:  # noqa: BLE001
        nb = 0
    if expected is not None:
        checks["frames_match"] = nb == expected
    checks["has_video"] = v.get("codec_name") == "h264"
    checks["has_audio"] = a.get("codec_name") == "aac" and int(a.get("sample_rate") or 0) == 48000
    return {
        "ok": all(bool(v) for v in checks.values()) if checks else False,
        "path": str(p),
        "size_bytes": int(data.get("format", {}).get("size") or p.stat().st_size),
        "duration": float(data.get("format", {}).get("duration") or 0),
        "video": {
            "codec": v.get("codec_name"),
            "width": v.get("width"),
            "height": v.get("height"),
            "fps": v.get("r_frame_rate"),
            "avg_fps": v.get("avg_frame_rate"),
            "frames": nb,
        },
        "audio": {
            "codec": a.get("codec_name"),
            "sample_rate": a.get("sample_rate"),
            "channels": a.get("channels"),
            "duration": a.get("duration"),
        },
        "expected_frames": expected,
        "checks": checks,
    }


def write_credits(slug: str) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    d = projects.project_dir(slug)
    plan_path = d / "plan.json"
    lines = [
        meta.get("title", "").upper(),
    ]
    if meta.get("subtitle"):
        lines.append(meta["subtitle"])
    lines += [
        "",
        f"Narration: Microsoft Edge TTS - {meta.get('voice')} (rate {meta.get('rate')}, pitch {meta.get('pitch')})",
        "Music/score: original synthesized bed generated by docmaker-mcp",
        "Built with docmaker-mcp (Python + FFmpeg)",
        "",
        "Footage & archival sources (all watermark-free originals):",
    ]
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        for sh in plan.get("shots", []):
            src = sh.get("source") or {}
            if src.get("type") in ("generated", "placeholder", None):
                continue
            if sh.get("type") not in ("speech", "intro"):
                continue
            title = src.get("title") or "Untitled"
            author = src.get("author") or "Unknown author"
            lic = src.get("license") or "See source page"
            lines.append(
                f"- [{sh.get('id') or sh.get('type')}] {src.get('type')}:{src.get('id')} - \"{title}\" "
                f"| Author: {author} | License: {lic} | {src.get('page_url', '')}"
            )
    out_dir = d / "out"
    out_dir.mkdir(exist_ok=True)
    p = out_dir / "credits.txt"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "path": str(p), "text": p.read_text(encoding="utf-8")}
