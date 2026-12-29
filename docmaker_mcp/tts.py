"""Edge TTS narration synthesis per sentence, with silence trimming."""
from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import soundfile as sf

from . import config, projects, runtime

CURATED_VOICES = [
    {"name": "en-US-ChristopherNeural", "locale": "en-US", "gender": "Male", "style": "documentary / deep narrator"},
    {"name": "en-US-GuyNeural", "locale": "en-US", "gender": "Male", "style": "news / narration"},
    {"name": "en-US-EricNeural", "locale": "en-US", "gender": "Male", "style": "calm narration"},
    {"name": "en-US-RogerNeural", "locale": "en-US", "gender": "Male", "style": "warm narration"},
    {"name": "en-US-AndrewMultilingualNeural", "locale": "en-US", "gender": "Male", "style": "multilingual"},
    {"name": "en-US-BrianMultilingualNeural", "locale": "en-US", "gender": "Male", "style": "multilingual"},
    {"name": "en-US-AriaNeural", "locale": "en-US", "gender": "Female", "style": "news / narration"},
    {"name": "en-US-JennyNeural", "locale": "en-US", "gender": "Female", "style": "friendly narration"},
    {"name": "en-US-EmmaMultilingualNeural", "locale": "en-US", "gender": "Female", "style": "multilingual"},
    {"name": "en-GB-RyanNeural", "locale": "en-GB", "gender": "Male", "style": "British narration"},
    {"name": "en-GB-SoniaNeural", "locale": "en-GB", "gender": "Female", "style": "British narration"},
    {"name": "en-AU-WilliamNeural", "locale": "en-AU", "gender": "Male", "style": "Australian narration"},
    {"name": "en-IN-NeerjaNeural", "locale": "en-IN", "gender": "Female", "style": "Indian English"},
    {"name": "en-IN-PrabhatNeural", "locale": "en-IN", "gender": "Male", "style": "Indian English"},
    {"name": "hi-IN-MadhurNeural", "locale": "hi-IN", "gender": "Male", "style": "Hindi"},
    {"name": "hi-IN-SwaraNeural", "locale": "hi-IN", "gender": "Female", "style": "Hindi"},
    {"name": "ne-NP-HemkalaNeural", "locale": "ne-NP", "gender": "Female", "style": "Nepali"},
    {"name": "ne-NP-SagarNeural", "locale": "ne-NP", "gender": "Male", "style": "Nepali"},
]


def _key(text: str, voice: str, rate: str, pitch: str) -> str:
    h = hashlib.sha1(f"{voice}|{rate}|{pitch}|{text}".encode("utf-8")).hexdigest()[:12]
    safe_rate = rate.replace("%", "p").replace("+", "p").replace("-", "m")
    safe_pitch = pitch.replace("Hz", "h").replace("+", "p").replace("-", "m")
    short_voice = voice.split("-")[-1]
    return f"{short_voice}_{safe_rate}_{safe_pitch}_{h}"


def _trim_silence(wav: Path, threshold_db: float = -45.0) -> tuple[float, float]:
    data, sr = sf.read(str(wav), dtype="float32")
    original = len(data) / sr if sr else 0.0
    if data.ndim > 1:
        data = data.mean(axis=1)
    amp = np.abs(data)
    thresh = 10 ** (threshold_db / 20)
    idx = np.flatnonzero(amp > thresh)
    if len(idx) == 0:
        return original, original
    lead = max(0, idx[0] - int(0.03 * sr))
    tail = min(len(data), idx[-1] + int(0.10 * sr))
    sf.write(str(wav), data[lead:tail], sr, subtype="PCM_16")
    return min(original, (tail - lead) / sr), original


async def _synth_mp3(text: str, voice: str, rate: str, pitch: str, mp3: Path) -> None:
    import edge_tts

    comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
    audio = bytearray()
    async for chunk in comm.stream():
        if chunk.get("type") == "audio":
            audio.extend(chunk["data"])
    if len(audio) < 2000:
        raise RuntimeError("no audio received")
    mp3.write_bytes(bytes(audio))


def _synthesize_one(text: str, voice: str, rate: str, pitch: str, voice_dir: Path, ffmpeg: str | None, max_tries: int = 6) -> Path:
    name = _key(text, voice, rate, pitch)
    wav = voice_dir / f"{name}.wav"
    if wav.exists() and wav.stat().st_size > 4000:
        return wav
    mp3 = voice_dir / f"{name}.mp3"
    tmpwav = voice_dir / f"{name}.raw.wav"
    last: Exception | None = None
    for attempt in range(1, max_tries + 1):
        runtime.check_cancelled()
        try:
            asyncio.run(_synth_mp3(text, voice, rate, pitch, mp3))
            if not ffmpeg:
                raise RuntimeError("ffmpeg not found (set FFMPEG_PATH)")
            r = subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-i", str(mp3), "-ar", "48000", "-ac", "1", str(tmpwav)],
                capture_output=True,
                text=True,
            )
            if r.returncode != 0 or not tmpwav.exists():
                raise RuntimeError(f"decode failed: {r.stderr[-200:]}")
            _trim_silence(tmpwav)
            tmpwav.replace(wav)
            mp3.unlink(missing_ok=True)
            return wav
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"TTS failed after {max_tries} tries for {text[:50]!r}: {type(last).__name__}: {last}")


def synthesize_narration(
    slug: str,
    voice: str | None = None,
    rate: str | None = None,
    pitch: str | None = None,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    scenes = projects.load_scenes(slug)
    d = projects.project_dir(slug)
    voice_dir = d / "cache" / "voice"
    voice_dir.mkdir(parents=True, exist_ok=True)
    voice = voice or meta.get("voice") or projects.DEFAULT_VOICE
    rate = rate if rate is not None else meta.get("rate", "-4%")
    pitch = pitch if pitch is not None else meta.get("pitch", "-2Hz")
    if voice != meta.get("voice") or rate != meta.get("rate") or pitch != meta.get("pitch"):
        meta["voice"], meta["rate"], meta["pitch"] = voice, rate, pitch
        projects.save_meta(slug, meta)
    ffmpeg = config.ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found. Set FFMPEG_PATH or install FFmpeg.")
    meta_path = voice_dir / "manifest.json"
    manifest: dict[str, Any] = {}
    if meta_path.exists():
        try:
            manifest = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            manifest = {}
    total = 0
    count = 0
    items = list(projects.iter_sentences(scenes))
    total_sentences = max(1, len(items))
    started = time.perf_counter()
    for index, (sc, s) in enumerate(items, start=1):
        runtime.check_cancelled()
        sid = s["id"]
        wav = voice_dir / f"{_key(s['text'], voice, rate, pitch)}.wav"
        existed = wav.exists() and wav.stat().st_size > 4000
        if force and existed:
            wav.unlink()
        elapsed = time.perf_counter() - started
        eta = (elapsed / (index - 1)) * (total_sentences - index + 1) if index > 1 else None
        runtime.emit_progress(
            progress,
            f"TTS {index}/{total_sentences} {sid} ({'cache' if existed and not force else 'synth'}): {s['text'][:60]}",
            fraction=(index - 1) / total_sentences,
            eta_seconds=eta,
            stage="narration",
        )
        wav = _synthesize_one(s["text"], voice, rate, pitch, voice_dir, ffmpeg)
        data, sr = sf.read(str(wav), dtype="float32")
        dur = len(data) / sr
        manifest[sid] = {
            "wav": wav.name,
            "duration": round(dur, 4),
            "text": s["text"],
            "scene": sc["id"],
            "voice": voice,
            "rate": rate,
            "pitch": pitch,
        }
        total += dur
        count += 1
    meta_path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")
    return {
        "ok": True,
        "project": slug,
        "sentences": count,
        "total_seconds": round(total, 3),
        "total_frames": sum(round(manifest[s["id"]]["duration"] * meta["fps"]) for _, s in projects.iter_sentences(scenes) if s["id"] in manifest),
        "manifest": str(meta_path),
        "voice": voice,
        "rate": rate,
        "pitch": pitch,
    }


def list_voices(query: str | None = None, locale: str | None = None) -> dict[str, Any]:
    voices = CURATED_VOICES
    if query:
        q = query.lower()
        voices = [v for v in voices if q in v["name"].lower() or q in v["style"].lower() or q in v["locale"].lower()]
    if locale:
        voices = [v for v in voices if v["locale"].startswith(locale)]
    return {"ok": True, "voices": voices, "note": "Any Microsoft Edge TTS voice name is accepted; this is a curated shortlist."}
