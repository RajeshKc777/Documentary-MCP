"""Frame-accurate timeline schedule."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import projects


def compute_timeline(slug: str) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    scenes = projects.load_scenes(slug)
    d = projects.project_dir(slug)
    manifest_path = d / "cache" / "voice" / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError("Narration manifest missing. Run synthesize_narration first.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    fps = int(meta["fps"])
    intro = round(float(meta.get("intro_seconds", 2.0)) * fps)
    title = round(float(meta.get("title_seconds", 5.2)) * fps)
    sentence_gap = round(float(meta.get("sentence_gap", 0.30)) * fps)
    chapter_break = round(float(meta.get("chapter_break", 1.15)) * fps)

    flat: list[dict[str, Any]] = []
    for sc in scenes:
        for s in sc["sentences"]:
            sid = s["id"]
            if sid not in manifest:
                raise KeyError(f"Missing narration for sentence {sid}")
            flat.append(
                {
                    "id": sid,
                    "scene": sc["id"],
                    "chapter": sc.get("chapter", ""),
                    "duration": float(manifest[sid]["duration"]),
                    "frames": int(round(float(manifest[sid]["duration"]) * fps)),
                }
            )
    speech_total = sum(x["frames"] for x in flat)

    segments: list[dict[str, Any]] = []
    t = 0

    def add(seg: dict[str, Any]) -> None:
        nonlocal t
        seg["frames"] = int(seg["frames"])
        seg["start_frame"] = t
        seg["end_frame"] = t + seg["frames"]
        t += seg["frames"]
        segments.append(seg)

    add({"type": "intro", "frames": intro})
    add({"type": "title", "frames": title})
    gap_total = 0
    for i, s in enumerate(flat):
        add({"type": "speech", "id": s["id"], "scene": s["scene"], "frames": s["frames"], "dur": s["duration"]})
        if i < len(flat) - 1:
            nxt = flat[i + 1]
            if s["scene"] != nxt["scene"] and nxt.get("chapter"):
                # The chapter card occupies the chapter break, so narration starts stay frame-exact.
                g = chapter_break
                add({
                    "type": "chapter",
                    "kind": "chapter",
                    "scene": nxt["scene"],
                    "chapter": nxt.get("chapter", ""),
                    "frames": g,
                    "after": s["id"],
                    "before": nxt["id"],
                })
            else:
                g = sentence_gap
                add({"type": "gap", "kind": "sentence", "frames": g, "after": s["id"], "before": nxt["id"]})
            gap_total += g

    base = t
    target_frames = meta.get("target_frames")
    target_seconds = meta.get("target_seconds")
    if target_frames:
        target_frames = int(target_frames)
    elif target_seconds:
        target_frames = int(round(float(target_seconds) * fps))
    else:
        target_frames = None
    if target_frames:
        tail = target_frames - base
        if tail <= 0:
            raise ValueError(
                f"Target {target_frames} frames is too short: intro+title+speech+gaps already need {base} frames. "
                f"Reduce pauses or shorten the script."
            )
        total = target_frames
    else:
        tail = int(round(float(meta.get("tail_seconds", 5.0)) * fps))
        total = base + tail
    add({"type": "tail", "frames": tail})

    out = {
        "fps": fps,
        "width": meta["width"],
        "height": meta["height"],
        "target_frames": total,
        "target_seconds": total / fps,
        "intro_frames": intro,
        "title_frames": title,
        "speech_total_frames": speech_total,
        "gap_total_frames": gap_total,
        "sentence_gap_frames": sentence_gap,
        "chapter_break_frames": chapter_break,
        "tail_frames": tail,
        "tail_seconds": tail / fps,
        "total_frames": t,
        "segments": segments,
    }
    assert t == total, (t, total)
    build = d / "build"
    build.mkdir(parents=True, exist_ok=True)
    (build / "timeline.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    shots = [s for s in segments if s["type"] in ("speech", "intro", "title", "chapter", "tail")]
    (build / "shots.json").write_text(json.dumps(shots, indent=2, ensure_ascii=False), encoding="utf-8")
    return out


def timeline_summary(slug: str) -> dict[str, Any]:
    d = projects.project_dir(slug)
    p = d / "build" / "timeline.json"
    if not p.exists():
        p = Path(compute_timeline(slug) and p)
        p = d / "build" / "timeline.json"
    tl = json.loads(p.read_text(encoding="utf-8"))
    return {
        "ok": True,
        "project": slug,
        "fps": tl["fps"],
        "width": tl["width"],
        "height": tl["height"],
        "total_frames": tl["total_frames"],
        "total_seconds": tl["target_seconds"],
        "intro_frames": tl["intro_frames"],
        "title_frames": tl["title_frames"],
        "speech_frames": tl["speech_total_frames"],
        "gap_frames": tl["gap_total_frames"],
        "tail_frames": tl["tail_frames"],
        "tail_seconds": tl["tail_seconds"],
        "segments": len(tl["segments"]),
        "timeline_path": str(p),
    }
