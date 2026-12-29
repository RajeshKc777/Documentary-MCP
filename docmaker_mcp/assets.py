"""Generated title / chapter / tail / placeholder cards (PIL)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import projects


def _font_candidates(bold: bool = False) -> list[str]:
    win = Path("C:/Windows/Fonts")
    names_bold = ["arialbd.ttf", "segoeuib.ttf", "calibrib.ttf", "DejaVuSans-Bold.ttf"]
    names_reg = ["arial.ttf", "segoeui.ttf", "calibri.ttf", "DejaVuSans.ttf"]
    candidates = [str(win / n) for n in (names_bold if bold else names_reg)]
    candidates += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial Bold.ttf" if bold else "/Library/Fonts/Arial.ttf",
    ]
    return candidates


def load_font(size: int, bold: bool = False):
    from PIL import ImageFont

    for c in _font_candidates(bold):
        if Path(c).exists():
            try:
                return ImageFont.truetype(c, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    words = str(text or "").split()
    if not words:
        return [""]
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        trial = cur + " " + w
        bbox = draw.textbbox((0, 0), trial, font=font)
        if bbox[2] - bbox[0] <= max_width:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _bg(W: int, H: int, accent=(90, 180, 255), palette="title"):
    from PIL import Image, ImageDraw

    # Each card family gets its own palette / texture so title, chapter and tail
    # read as distinct scenes even before motion is added.
    if palette == "chapter":
        top, bottom, line_tint = (20, 17, 14), (6, 5, 4), (255, 178, 92)
    elif palette == "tail":
        top, bottom, line_tint = (12, 13, 18), (3, 4, 7), (126, 164, 220)
    else:
        top, bottom, line_tint = (10, 24, 46), (2, 5, 12), accent
    img = Image.new("RGB", (W, H), bottom)
    draw = ImageDraw.Draw(img)
    for y in range(H):
        u = y / max(1, H - 1)
        # subtle vignette toward edges
        t = 1.0 - abs(u - 0.5) * 1.35
        t = max(0.0, min(1.0, t))
        r = int(bottom[0] + (top[0] - bottom[0]) * t)
        g = int(bottom[1] + (top[1] - bottom[1]) * t)
        b = int(bottom[2] + (top[2] - bottom[2]) * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b))
    # geometric texture differs by card type
    if palette == "title":
        step = max(36, int(min(W, H) / 22))
        for x in range(0, W, step):
            draw.line([(x, 0), (x, H)], fill=(18, 36, 62), width=1)
        for y in range(0, H, step):
            draw.line([(0, y), (W, y)], fill=(15, 29, 50), width=1)
    elif palette == "chapter":
        # diagonal hatched corner band
        band = max(40, int(min(W, H) * 0.08))
        for k in range(-H, W + H, band):
            draw.line([(k, 0), (k + H, H)], fill=(34, 28, 21), width=1)
    else:
        # fine horizontal film-grain-style lines and soft center vignette
        for y in range(0, H, 4):
            draw.line([(0, y), (W, y)], fill=(18, 20, 27), width=1)
    return img, draw


def _center_text(draw, W: int, text: str, font, y: int, fill, max_width: int, line_gap: float = 1.18) -> int:
    for line in _wrap(draw, text, font, max_width):
        bbox = draw.textbbox((0, 0), line, font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
        draw.text(((W - w) // 2, y), line, font=font, fill=fill)
        y += int(h * line_gap) + 6
    return y


def _left_text(draw, x: int, text: str, font, y: int, fill, max_width: int, line_gap: float = 1.18) -> int:
    for line in _wrap(draw, text, font, max_width):
        bbox = draw.textbbox((0, 0), line, font=font)
        h = bbox[3] - bbox[1]
        draw.text((x, y), line, font=font, fill=fill)
        y += int(h * line_gap) + 6
    return y


def make_title_card(meta: dict[str, Any], path: Path) -> Path:
    W, H = int(meta["width"]), int(meta["height"])
    s = min(W, H) / 1080.0
    img, draw = _bg(W, H, palette="title")
    f_title = load_font(max(24, int(74 * s)), bold=True)
    f_sub = load_font(max(16, int(36 * s)), bold=False)
    f_small = load_font(max(12, int(22 * s)), bold=False)
    title = meta.get("title", "DOCUMENTARY").upper()
    subtitle = meta.get("subtitle", "")
    # layered accent lines + corner frames (title suite)
    cx, cy = W // 2, H // 2
    draw.rectangle([cx - int(210 * s), cy - int(16 * s), cx + int(210 * s), cy - int(11 * s)], fill=(90, 180, 255))
    draw.rectangle([cx - int(90 * s), cy - int(23 * s), cx + int(90 * s), cy - int(20 * s)], fill=(45, 95, 145))
    y = cy - int(140 * s)
    y = _center_text(draw, W, title, f_title, y, (238, 245, 255), int(W * 0.84))
    if subtitle:
        y += int(24 * s)
        y = _center_text(draw, W, subtitle, f_sub, y, (175, 198, 230), int(W * 0.82))
    top_y = max(int(42 * s), int(H * 0.07))
    draw.rectangle([int(W * 0.08), top_y, int(W * 0.92), top_y + max(2, int(3 * s))], fill=(45, 95, 145))
    _center_text(draw, W, "A DOCUMENTARY", f_small, H - int(H * 0.14), (128, 153, 190), int(W * 0.8))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path


def make_chapter_card(meta: dict[str, Any], chapter: str, path: Path, index: int | None = None) -> Path:
    W, H = int(meta["width"]), int(meta["height"])
    s = min(W, H) / 1080.0
    img, draw = _bg(W, H, palette="chapter")
    f = load_font(max(20, int(64 * s)), bold=True)
    f_kicker = load_font(max(12, int(26 * s)), bold=True)
    f_small = load_font(max(11, int(20 * s)), bold=False)
    kicker = f"CHAPTER {index:02d}" if index else "CHAPTER"
    left = int(W * 0.12)
    max_w = int(W * 0.76)
    # left-aligned editorial layout with vertical amber bar
    bar_x = int(W * 0.07)
    draw.rectangle([bar_x, int(H * 0.26), bar_x + max(5, int(10 * s)), int(H * 0.74)], fill=(255, 178, 92))
    draw.rectangle([left, int(H * 0.26), left + int(74 * s), int(H * 0.26) + max(3, int(4 * s))], fill=(255, 178, 92))
    y = _left_text(draw, left, kicker, f_kicker, int(H * 0.30), (255, 196, 120), max_w)
    y += int(20 * s)
    _left_text(draw, left, chapter.upper(), f, y, (246, 240, 230), max_w, 1.12)
    _left_text(draw, left, meta.get("title", ""), f_small, int(H * 0.80), (150, 136, 118), max_w)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path


def make_tail_card(meta: dict[str, Any], lines: list[str], path: Path) -> Path:
    W, H = int(meta["width"]), int(meta["height"])
    s = min(W, H) / 1080.0
    img, draw = _bg(W, H, palette="tail")
    f_title = load_font(max(18, int(42 * s)), bold=True)
    f_small = load_font(max(12, int(24 * s)), bold=False)
    f_tiny = load_font(max(10, int(18 * s)), bold=False)
    # top/bottom rules make the closing card distinct from title and chapter cards
    draw.rectangle([int(W * 0.14), int(H * 0.14), int(W * 0.86), int(H * 0.14) + max(2, int(2 * s))], fill=(126, 164, 220))
    draw.rectangle([int(W * 0.22), int(H * 0.86), int(W * 0.78), int(H * 0.86) + max(1, int(2 * s))], fill=(70, 86, 116))
    y = int(H * 0.20)
    y = _center_text(draw, W, meta.get("title", ""), f_title, y, (236, 242, 252), int(W * 0.80))
    if meta.get("subtitle"):
        y = _center_text(draw, W, meta["subtitle"], f_small, y + int(6 * s), (182, 199, 223), int(W * 0.76))
    draw.rectangle([W // 2 - int(48 * s), y + int(10 * s), W // 2 + int(48 * s), y + int(10 * s) + max(2, int(2 * s))], fill=(126, 164, 220))
    y += int(38 * s)
    max_credit_y = int(H * 0.82)
    for line in lines:
        if y > max_credit_y:
            break
        y = _center_text(draw, W, line, f_tiny, y, (154, 170, 194), int(W * 0.80), 1.22)
        y += int(5 * s)
    _center_text(draw, W, "END CREDITS", f_tiny, int(H * 0.88), (92, 108, 136), int(W * 0.8))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path


def placeholder_path(slug: str, text: str) -> Path:
    d = projects.project_dir(slug)
    safe = "".join(ch if ch.isalnum() else "_" for ch in text.lower())[:40] or "placeholder"
    return d / "assets" / f"placeholder_{safe}.png"


def make_placeholder(meta: dict[str, Any], text: str, path: Path) -> Path:
    W, H = int(meta["width"]), int(meta["height"])
    s = min(W, H) / 1080.0
    img, draw = _bg(W, H)
    f = load_font(max(18, int(48 * s)), bold=True)
    f_small = load_font(max(12, int(22 * s)), bold=False)
    _center_text(draw, W, text.upper(), f, H // 2 - int(40 * s), (210, 220, 240), int(W * 0.8))
    _center_text(draw, W, "VISUAL PLACEHOLDER", f_small, H // 2 + int(30 * s), (110, 130, 160), int(W * 0.8))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path


def make_assets(slug: str, credits_lines: list[str] | None = None, progress=None) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    scenes = projects.load_scenes(slug)
    d = projects.project_dir(slug)
    assets = d / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    if progress:
        progress("generating title card")
    make_title_card(meta, assets / "title_card.png")
    made = ["title_card.png"]
    chapter_index = 0
    for sc in scenes:
        ch = (sc.get("chapter") or "").strip()
        if ch:
            chapter_index += 1
            p = assets / f"chapter_{sc['id']}.png"
            if progress:
                progress(f"chapter card {sc['id']}: {ch}")
            make_chapter_card(meta, ch, p, index=chapter_index)
            made.append(p.name)
    if credits_lines is None:
        credits_lines = default_credits_lines(slug)
    p = make_tail_card(meta, credits_lines, assets / "tail_card.png")
    made.append(p.name)
    return {"ok": True, "project": slug, "assets": made, "dir": str(assets)}


def default_credits_lines(slug: str) -> list[str]:
    meta = projects.load_meta(slug)
    plan_path = projects.project_dir(slug) / "plan.json"
    providers_used: set[str] = set()
    if plan_path.exists():
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            for sh in plan.get("shots", []):
                prov = (sh.get("source") or {}).get("provider")
                if prov:
                    providers_used.add(prov)
        except Exception:  # noqa: BLE001
            pass
    labels = {
        "pexels": "Pexels",
        "pixabay": "Pixabay",
        "coverr": "Coverr",
        "wikimedia": "Wikimedia Commons",
        "nasa": "NASA",
        "archive": "Internet Archive",
        "openverse": "Openverse",
    }
    prov_text = ", ".join(labels.get(p, p) for p in sorted(providers_used)) or "Free stock providers"
    lines = [
        f"Narration: Microsoft Edge TTS ({meta.get('voice', '')})",
        f"Footage & archival: {prov_text} (watermark-free)",
        "Music: original synthesized score",
        "Produced with docmaker-mcp / FFmpeg",
    ]
    if meta.get("credits"):
        lines = meta["credits"].splitlines() + lines
    return lines
