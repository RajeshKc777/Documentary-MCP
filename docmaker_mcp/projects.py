"""Project workspaces and script normalization for docmaker-mcp."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from . import config

STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "then", "than", "that", "this", "these", "those",
    "is", "are", "was", "were", "be", "been", "being", "am", "do", "does", "did", "have", "has",
    "had", "will", "would", "could", "should", "can", "may", "might", "must", "to", "of", "in",
    "on", "at", "by", "for", "with", "from", "as", "into", "about", "over", "after", "before",
    "it", "its", "we", "our", "us", "you", "your", "they", "their", "them", "he", "she", "his",
    "her", "i", "me", "my", "not", "no", "so", "what", "which", "who", "whom", "when", "where",
    "why", "how", "there", "here", "all", "any", "each", "both", "more", "most", "other", "some",
    "such", "only", "own", "same", "too", "very", "just", "now", "up", "out", "also", "still",
    "yet", "one", "two", "first", "much", "many", "well", "even", "because", "while", "until",
}

ORIENTATIONS = {
    "landscape": (1920, 1080),
    "portrait": (1080, 1920),
    "square": (1080, 1080),
}

DEFAULT_VOICE = "en-US-ChristopherNeural"


def auto_query(text: str, max_words: int = 5) -> str:
    words = re.findall(r"[A-Za-z][A-Za-z0-9'-]+", text or "")
    picked: list[str] = []
    for w in words:
        lw = w.lower()
        if lw in STOPWORDS or len(lw) <= 2:
            continue
        if lw in picked:
            continue
        picked.append(lw)
        if len(picked) >= max_words:
            break
    return " ".join(picked) if picked else "cinematic abstract"


def _split_sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text.strip())
    if not text:
        return []
    parts = re.split(r"(?<=[.!?…])\s+(?=[\"'“”‘’(\[]?[A-Z0-9])", text)
    return [p.strip() for p in parts if p.strip()]


def parse_script(script: Any) -> list[dict[str, Any]]:
    """Return scenes: [{'chapter': str, 'sentences': [{'text': str, 'query': str, 'source': dict|None}]}]."""
    scenes: list[dict[str, Any]] = []

    if isinstance(script, str):
        lines = script.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        current: dict[str, Any] | None = None
        para: list[str] = []

        def flush_para():
            nonlocal para, current
            if not para:
                return
            block = " ".join(para).strip()
            para = []
            if not block:
                return
            if current is None:
                current = {"chapter": "", "sentences": []}
                scenes.append(current)
            if "\n" in block:
                sentences = _split_sentences(block)
            else:
                # one paragraph block -> split on punctuation; single short lines stay as-is
                sentences = _split_sentences(block)
            for s in sentences:
                if s:
                    current["sentences"].append({"text": s, "query": "", "source": None})

        for raw in lines:
            line = raw.rstrip()
            if re.match(r"^\s{0,3}#{1,6}\s+\S", line):
                flush_para()
                chapter = re.sub(r"^\s{0,3}#{1,6}\s+", "", line).strip()
                current = {"chapter": chapter, "sentences": []}
                scenes.append(current)
                continue
            if not line.strip():
                flush_para()
                continue
            para.append(line.strip())
        flush_para()
        # single-line-per-sentence markdown lists etc: if a scene ended up with 1 huge sentence, split
        for sc in scenes:
            fixed: list[dict[str, Any]] = []
            for item in sc["sentences"]:
                txt = item["text"]
                if len(txt) > 240:
                    for sub in _split_sentences(txt):
                        fixed.append({"text": sub, "query": "", "source": None})
                else:
                    fixed.append(item)
            sc["sentences"] = fixed
        return [sc for sc in scenes if sc["sentences"]]

    if isinstance(script, list) and script:
        if all(isinstance(x, dict) and ("sentences" in x or "chapter" in x or "title" in x) for x in script):
            # scene objects
            for sc in script:
                chapter = str(sc.get("chapter") or sc.get("title") or "").strip()
                sents = []
                for s in sc.get("sentences") or []:
                    if isinstance(s, str):
                        sents.append({"text": s.strip(), "query": "", "source": None})
                    elif isinstance(s, dict) and s.get("text"):
                        sents.append(
                            {
                                "text": str(s["text"]).strip(),
                                "query": str(s.get("query") or "").strip(),
                                "source": s.get("source"),
                            }
                        )
                if sents:
                    scenes.append({"chapter": chapter, "sentences": sents})
            return scenes
        # flat list of strings / dicts
        flat: list[dict[str, Any]] = []
        for s in script:
            if isinstance(s, str):
                for sub in _split_sentences(s):
                    flat.append({"text": sub, "query": "", "source": None})
            elif isinstance(s, dict) and s.get("text"):
                flat.append(
                    {
                        "text": str(s["text"]).strip(),
                        "query": str(s.get("query") or "").strip(),
                        "source": s.get("source"),
                        "chapter": str(s.get("chapter") or s.get("scene") or "").strip(),
                    }
                )
        current = None
        for item in flat:
            ch = item.pop("chapter", "")
            if current is None or ch != current["chapter"]:
                current = {"chapter": ch, "sentences": []}
                scenes.append(current)
            current["sentences"].append(item)
        return [sc for sc in scenes if sc["sentences"]]

    raise ValueError("script must be a markdown/text string or a list of scenes/sentences")


def normalize_scenes(parsed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    scenes = []
    counter = 1
    for si, sc in enumerate(parsed, start=1):
        chapter = (sc.get("chapter") or "").strip()
        sents = []
        for s in sc.get("sentences") or []:
            text = str(s.get("text") or "").strip()
            if not text:
                continue
            sid = f"s{counter:02d}"
            counter += 1
            query = str(s.get("query") or "").strip() or auto_query(text)
            sents.append({"id": sid, "text": text, "query": query, "source": s.get("source")})
        if sents:
            scenes.append({"id": f"sc{si}", "chapter": chapter, "sentences": sents})
    return scenes


def project_dir(slug: str) -> Path:
    p = Path(slug)
    if p.exists() and p.is_dir() and (p / "project.json").exists():
        return p.resolve()
    return (config.PROJECTS_DIR / config.slugify(slug)).resolve()


def load_meta(slug: str) -> dict[str, Any]:
    d = project_dir(slug)
    meta_path = d / "project.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"Project '{slug}' not found at {d}")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def save_meta(slug: str, meta: dict[str, Any]) -> None:
    d = project_dir(slug)
    meta["updated_at"] = int(time.time())
    (d / "project.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def load_scenes(slug: str) -> list[dict[str, Any]]:
    d = project_dir(slug)
    p = d / "storyboard.json"
    if not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    return data.get("scenes", data if isinstance(data, list) else [])


def save_scenes(slug: str, scenes: list[dict[str, Any]]) -> None:
    d = project_dir(slug)
    (d / "storyboard.json").write_text(json.dumps({"scenes": scenes}, indent=2, ensure_ascii=False), encoding="utf-8")


def iter_sentences(scenes: list[dict[str, Any]]):
    for sc in scenes:
        for s in sc.get("sentences", []):
            yield sc, s


def find_sentence(scenes: list[dict[str, Any]], sentence_id: str) -> tuple[dict, dict] | tuple[None, None]:
    for sc, s in iter_sentences(scenes):
        if s.get("id") == sentence_id:
            return sc, s
    return None, None


def create_project(
    title: str,
    script: Any,
    subtitle: str = "",
    slug: str = "",
    orientation: str = "landscape",
    width: int | None = None,
    height: int | None = None,
    fps: int = 24,
    voice: str = DEFAULT_VOICE,
    rate: str = "-4%",
    pitch: str = "-2Hz",
    intro_seconds: float = 2.0,
    title_seconds: float = 5.2,
    sentence_gap: float = 0.30,
    chapter_break: float = 1.15,
    target_frames: int | None = None,
    target_seconds: float | None = None,
    tail_seconds: float = 5.0,
    music: str = "cinematic",
    lufs: float = -14.0,
    style: str = "cinematic",
    intro_query: str = "",
    credits: str = "",
) -> dict[str, Any]:
    config.ensure_home()
    if orientation not in ORIENTATIONS:
        raise ValueError(f"orientation must be one of {list(ORIENTATIONS)}")
    default_w, default_h = ORIENTATIONS[orientation]
    width = int(width or default_w)
    height = int(height or default_h)
    if width % 2 or height % 2:
        raise ValueError("width and height must be even numbers")
    slug = config.slugify(slug or title)
    d = (config.PROJECTS_DIR / slug)
    if (d / "project.json").exists():
        raise FileExistsError(f"Project '{slug}' already exists at {d}. Choose another slug.")
    parsed = parse_script(script)
    scenes = normalize_scenes(parsed)
    if not scenes:
        raise ValueError("No sentences found in script")
    for sub in ("cache", "cache/search", "cache/voice", "footage", "archival", "assets", "build", "out"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    meta = {
        "slug": slug,
        "title": title.strip(),
        "subtitle": subtitle.strip(),
        "orientation": orientation,
        "width": width,
        "height": height,
        "fps": int(fps),
        "voice": voice,
        "rate": rate,
        "pitch": pitch,
        "intro_seconds": float(intro_seconds),
        "title_seconds": float(title_seconds),
        "sentence_gap": float(sentence_gap),
        "chapter_break": float(chapter_break),
        "target_frames": int(target_frames) if target_frames else None,
        "target_seconds": float(target_seconds) if target_seconds else None,
        "tail_seconds": float(tail_seconds),
        "music": music,
        "lufs": float(lufs),
        "style": style,
        "intro_query": intro_query.strip(),
        "credits": credits.strip(),
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
    }
    (d / "project.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    save_scenes(slug, scenes)
    return {
        "ok": True,
        "project": meta,
        "path": str(d),
        "scenes": [{"id": sc["id"], "chapter": sc["chapter"], "sentences": sc["sentences"]} for sc in scenes],
        "sentence_count": sum(len(sc["sentences"]) for sc in scenes),
        "next_step": "Call synthesize_narration(project), then start_build(project) (or auto_plan/search_footage first to choose footage).",
    }


def list_projects() -> list[dict[str, Any]]:
    config.ensure_home()
    out = []
    if config.PROJECTS_DIR.exists():
        for d in sorted(config.PROJECTS_DIR.iterdir()):
            pj = d / "project.json"
            if not pj.exists():
                continue
            try:
                meta = json.loads(pj.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            scenes = load_scenes(str(d))
            out.append(
                {
                    "slug": meta.get("slug", d.name),
                    "title": meta.get("title", ""),
                    "path": str(d),
                    "sentences": sum(len(sc.get("sentences", [])) for sc in scenes),
                    "scenes": len(scenes),
                    "has_narration": (d / "cache" / "voice" / "manifest.json").exists(),
                    "has_plan": (d / "plan.json").exists(),
                    "has_timeline": (d / "build" / "timeline.json").exists(),
                    "video": str(d / "out" / f"{meta.get('slug', d.name)}.mp4") if (d / "out" / f"{meta.get('slug', d.name)}.mp4").exists() else None,
                }
            )
    return out


def update_sentence(slug: str, sentence_id: str, text: str | None = None, query: str | None = None) -> dict[str, Any]:
    scenes = load_scenes(slug)
    sc, s = find_sentence(scenes, sentence_id)
    if s is None:
        raise KeyError(f"Sentence '{sentence_id}' not found")
    if text is not None:
        s["text"] = text.strip()
    if query is not None:
        s["query"] = query.strip()
    save_scenes(slug, scenes)
    return {"ok": True, "sentence": s, "scene": sc["id"]}


def get_script(slug: str) -> dict[str, Any]:
    meta = load_meta(slug)
    scenes = load_scenes(slug)
    return {
        "ok": True,
        "project": slug,
        "title": meta.get("title"),
        "voice": meta.get("voice"),
        "scenes": scenes,
    }
