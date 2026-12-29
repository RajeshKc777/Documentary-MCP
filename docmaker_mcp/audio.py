"""Narration placement, original score synthesis and ducked mastering."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any, Callable

import numpy as np
import soundfile as sf

from . import config, projects

SR = 48000


def _load_mono(path: Path) -> np.ndarray:
    data, sr = sf.read(str(path), dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    if sr != SR:
        x_old = np.linspace(0, 1, len(data), dtype=np.float32)
        x_new = np.linspace(0, 1, int(len(data) * SR / sr), dtype=np.float32)
        data = np.interp(x_new, x_old, data).astype(np.float32)
    return data


def _place(base: np.ndarray, clip: np.ndarray, start_s: float) -> None:
    i = int(round(start_s * SR))
    n = len(base)
    if i >= n or i + len(clip) <= 0:
        return
    if i < 0:
        clip = clip[-i:]
        i = 0
    end = min(n, i + len(clip))
    base[i:end] += clip[: end - i]


def _tone(freq: float, dur_s: float, amp: float = 0.1, fade: float = 0.05) -> np.ndarray:
    t = np.arange(int(dur_s * SR), dtype=np.float32) / SR
    x = (np.sin(2 * np.pi * freq * t) * amp).astype(np.float32)
    f = int(fade * SR)
    if f > 0 and len(x) > 2 * f:
        x[:f] *= np.linspace(0, 1, f, dtype=np.float32)
        x[-f:] *= np.linspace(1, 0, f, dtype=np.float32)
    return x


def _pad(freqs: list[float], dur_s: float, amp: float = 0.03) -> np.ndarray:
    t = np.arange(int(dur_s * SR), dtype=np.float32) / SR
    x = np.zeros_like(t)
    for i, f in enumerate(freqs):
        det = 1.0 + (i - len(freqs) / 2) * 0.002
        x += (np.sin(2 * np.pi * f * det * t) / len(freqs)).astype(np.float32)
    lfo = (0.85 + 0.15 * np.sin(2 * np.pi * 0.08 * t)).astype(np.float32)
    x = x * lfo * amp
    f = int(2.0 * SR)
    if len(x) > 2 * f:
        x[:f] *= np.linspace(0, 1, f, dtype=np.float32)
        x[-f:] *= np.linspace(1, 0, f, dtype=np.float32)
    return x.astype(np.float32)


def _pulse(bpm: float, dur_s: float, amp: float = 0.03) -> np.ndarray:
    tlen = int(dur_s * SR)
    x = np.zeros(tlen, dtype=np.float32)
    interval = int((60.0 / bpm) * SR)
    beat_len = int(0.15 * SR)
    tt = np.arange(beat_len, dtype=np.float32) / SR
    env = np.exp(-tt * 25).astype(np.float32)
    thump = (np.sin(2 * np.pi * 60 * tt) * env * amp).astype(np.float32)
    for idx in range(0, tlen, interval):
        end = min(tlen, idx + beat_len)
        n = end - idx
        if n <= 0:
            break
        x[idx:end] += thump[:n]
    return x


def _riser(dur_s: float, amp: float = 0.04) -> np.ndarray:
    n = int(dur_s * SR)
    t = np.arange(n, dtype=np.float32) / SR
    freq = (200 + 1200 * (t / max(dur_s, 0.001)) ** 2).astype(np.float32)
    phase = (2 * np.pi * np.cumsum(freq) / SR).astype(np.float32)
    env = (t / max(dur_s, 0.001)).astype(np.float32)
    x = (np.sin(phase) * amp * env).astype(np.float32)
    x += (np.sin(phase * 2.01) * amp * 0.3 * env).astype(np.float32)
    f = int(0.05 * SR)
    if len(x) > f:
        x[-f:] *= np.linspace(1, 0, f, dtype=np.float32)
    return x


def _piano_note(freq: float, dur_s: float, amp: float = 0.04) -> np.ndarray:
    t = np.arange(int(dur_s * SR), dtype=np.float32) / SR
    env = np.exp(-t * 3.5).astype(np.float32)
    x = (
        np.sin(2 * np.pi * freq * t) * 0.7
        + np.sin(2 * np.pi * freq * 2 * t) * 0.2
        + np.sin(2 * np.pi * freq * 3 * t) * 0.1
    ).astype(np.float32) * env * amp
    f = min(int(0.01 * SR), len(x))
    if f > 0:
        x[:f] *= np.linspace(0, 1, f, dtype=np.float32)
    return x


def _make_score(total_s: float, timeline: dict[str, Any], music: str) -> np.ndarray:
    n = int(round(total_s * SR))
    score = np.zeros(n, dtype=np.float32)
    t = np.arange(n, dtype=np.float32) / SR
    cinematic = music == "cinematic"

    # Low pedal drone anchors the whole film; chord pads change every 20 s so the
    # bed breathes instead of looping one static tone for the full runtime.
    score += _pad([55, 110], total_s, amp=0.025 if cinematic else 0.018)
    progression = [
        [110.0, 164.81, 220.0, 261.63],   # A minor
        [87.31, 130.81, 174.61, 220.0],   # F major
        [130.81, 196.0, 261.63, 329.63],  # C major
        [98.0, 146.83, 196.0, 246.94],    # G major
    ]
    section = 20.0
    overlap = 2.5
    chord_len = section + overlap
    sections = max(1, int(math.ceil(total_s / section)))
    for k in range(sections):
        chord = progression[k % len(progression)]
        start = k * section
        pad_amp = (0.075 if cinematic else 0.055) * (1.0 if k > 0 else 0.8)
        _place(score, _pad(chord, min(chord_len, max(1.0, total_s - start + overlap)), amp=pad_amp), start)

    if cinematic:
        pulse_full = _pulse(84, total_s, amp=0.020)
        env = np.full(n, 0.45, dtype=np.float32)
        middle = (t > 18) & (t < max(18.5, total_s - 28))
        env[middle] = 1.0
        ramp_in = t < 18
        if ramp_in.any():
            env[ramp_in] = np.linspace(0.0, 0.45, int(ramp_in.sum()), dtype=np.float32)
        ramp_out = t >= max(18.5, total_s - 28)
        if ramp_out.any():
            env[ramp_out] = np.linspace(1.0, 0.0, int(ramp_out.sum()), dtype=np.float32)
        score += (pulse_full * env).astype(np.float32)

        # Bowed/synth harmonic bed and a sparse arpeggio add motion above the pad.
        upper = _pad([329.63, 440.0, 523.25], total_s, amp=0.012)
        score += upper
        arp_notes = [261.63, 329.63, 392.0, 440.0, 523.25, 440.0, 392.0, 329.63]
        for idx, start in enumerate(np.arange(4.0, max(5.0, total_s - 8.0), 2.5)):
            note = arp_notes[idx % len(arp_notes)]
            _place(score, _piano_note(note, 1.8, amp=0.014), float(start))

    # Soft global contour: gentle opening, full middle, long tail fade.
    if n > 0:
        fade_in = min(n, int(2.5 * SR))
        score[:fade_in] *= np.linspace(0.0, 1.0, fade_in, dtype=np.float32)
        fade_out = min(n, int(3.5 * SR))
        score[-fade_out:] *= np.linspace(1.0, 0.0, fade_out, dtype=np.float32)

    chapter_times = [
        seg["start_frame"] / timeline["fps"]
        for seg in timeline["segments"]
        if (seg.get("type") == "chapter") or (seg.get("type") == "gap" and seg.get("kind") == "chapter")
    ]
    if cinematic:
        for ct in chapter_times:
            _place(score, _riser(1.0, amp=0.032), max(0, ct - 1.0))
            _place(score, _tone(55, 2.2, amp=0.045, fade=0.5), ct)
    motif = [(110, 0.8), (130.8, 0.8), (164.8, 0.8), (220, 1.2), (164.8, 0.8), (130.8, 1.2)]
    for i, (f, d) in enumerate(motif):
        _place(score, _piano_note(f, d, amp=0.032), 1.0 + i * 0.7)
    tail_start = (timeline["total_frames"] - timeline["tail_frames"]) / timeline["fps"]
    outro = [(220, 1.0), (196, 1.0), (164.8, 1.0), (130.8, 1.2), (110, 2.0)]
    for i, (f, d) in enumerate(outro):
        _place(score, _piano_note(f, d, amp=0.028), max(0, tail_start + 2.0 + i * 1.0))
    for ct in chapter_times:
        _place(score, _tone(440, 1.5, amp=0.009, fade=0.3), ct)
        _place(score, _tone(660, 1.2, amp=0.007, fade=0.3), ct + 0.05)
    # Normalize the raw bed to a predictable level; the final master gets a
    # measured linear gain (no dynamic loudnorm pumping on quiet intros).
    rms = float(np.sqrt(np.mean(score.astype(np.float64) ** 2)))
    if rms > 1e-6:
        score *= 0.10 / rms
    peak = float(np.max(np.abs(score))) if len(score) else 0.0
    if peak > 0.94:
        score *= 0.94 / peak
    return score.astype(np.float32)


def _measure_loudness(ffmpeg: str, path: Path) -> tuple[float, float]:
    """Measure integrated LUFS and true peak (dBTP) of an audio file."""
    cmd = [
        ffmpeg, "-hide_banner", "-nostats", "-i", str(path),
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-",
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    text = (r.stderr or "") + (r.stdout or "")
    start = text.rfind("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError("Could not parse loudness measurement from ffmpeg")
    try:
        data = json.loads(text[start:end + 1])
        return float(data.get("input_i", "-inf")), float(data.get("input_tp", "-inf"))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Invalid loudness measurement: {exc}") from exc


def _master_linear(ffmpeg: str, mix_wav: Path, out_master: Path, target_lufs: float) -> dict[str, float]:
    measured_i, _ = _measure_loudness(ffmpeg, mix_wav)
    if not math.isfinite(measured_i):
        measured_i = -24.0
    gain_db = max(-30.0, min(30.0, float(target_lufs) - measured_i))
    af = f"volume={gain_db:.3f}dB,alimiter=limit=0.79:attack=5:release=50:level=0:latency=1"
    r = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(mix_wav), "-af", af, "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out_master)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"audio mastering failed: {r.stderr[-800:]}")
    final_i, final_tp = _measure_loudness(ffmpeg, out_master)
    return {"gain_db": gain_db, "master_lufs": final_i, "master_tp": final_tp}


def build_audio(slug: str, music: str | None = None, progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    meta = projects.load_meta(slug)
    d = projects.project_dir(slug)
    build = d / "build"
    tl = json.loads((build / "timeline.json").read_text(encoding="utf-8"))
    manifest = json.loads((d / "cache" / "voice" / "manifest.json").read_text(encoding="utf-8"))
    ffmpeg = config.ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found. Set FFMPEG_PATH or install FFmpeg.")
    music = music or meta.get("music", "cinematic")
    if music not in ("cinematic", "ambient", "none"):
        raise ValueError("music must be 'cinematic', 'ambient' or 'none'")
    fps = int(tl["fps"])
    total_s = tl["total_frames"] / fps
    n = int(round(total_s * SR))
    if progress:
        progress(f"placing narration on {total_s:.2f}s timeline")
    voice = np.zeros(n, dtype=np.float32)
    voice_dir = d / "cache" / "voice"
    placed = 0
    for seg in tl["segments"]:
        if seg["type"] != "speech":
            continue
        info = manifest.get(seg["id"])
        if not info:
            raise KeyError(f"Missing narration for {seg['id']}")
        clip = _load_mono(voice_dir / info["wav"])
        _place(voice, clip, seg["start_frame"] / fps)
        placed += 1
    sf.write(str(build / "voice.wav"), np.stack([voice, voice], axis=1), SR, subtype="PCM_16")

    lufs = float(meta.get("lufs", -14.0))
    out_master = build / "master.wav"
    mix_wav = build / "_mix.wav"
    mix_info: dict[str, float] = {}
    try:
        if music != "none":
            if progress:
                progress(f"synthesizing {music} score")
            score = _make_score(total_s, tl, music)
            sf.write(str(build / "score.wav"), np.stack([score, score * 0.985], axis=1), SR, subtype="PCM_16")
            filter_complex = (
                "[0:a]volume=0.50[score];[1:a]volume=1.0,asplit=2[voice_sc][voice_mix];"
                "[score][voice_sc]sidechaincompress=threshold=0.025:ratio=5:attack=40:release=400:makeup=1[ducked];"
                "[ducked][voice_mix]amix=inputs=2:duration=longest:normalize=0[mix]"
            )
            cmd = [ffmpeg, "-y", "-v", "error", "-i", str(build / "score.wav"), "-i", str(build / "voice.wav"),
                   "-filter_complex", filter_complex, "-map", "[mix]", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(mix_wav)]
        else:
            cmd = [ffmpeg, "-y", "-v", "error", "-i", str(build / "voice.wav"),
                   "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(mix_wav)]
        if progress:
            progress("mixing narration and score")
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"audio mix failed: {r.stderr[-800:]}")
        if progress:
            progress("mastering with measured linear gain and limiter")
        mix_info = _master_linear(ffmpeg, mix_wav, out_master, lufs)
    finally:
        try:
            if mix_wav.exists():
                mix_wav.unlink()
        except OSError:
            pass
    return {
        "ok": True,
        "project": slug,
        "music": music,
        "sentences_placed": placed,
        "duration_seconds": round(total_s, 4),
        "master": str(out_master),
        "target_lufs": lufs,
        "master_lufs": round(mix_info.get("master_lufs", float("nan")), 2) if math.isfinite(mix_info.get("master_lufs", float("nan"))) else None,
        "master_tp": round(mix_info.get("master_tp", float("nan")), 2) if math.isfinite(mix_info.get("master_tp", float("nan"))) else None,
        "gain_db": round(mix_info.get("gain_db", 0.0), 2),
    }
