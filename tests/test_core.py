"""Unit tests for docmaker-mcp core modules (no network, no ffmpeg required)."""
import concurrent.futures as cf
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

# isolate test state before importing the package
_TMP = tempfile.mkdtemp(prefix="docmaker-tests-")
os.environ["DOCMAKER_HOME"] = str(Path(_TMP) / "home")
os.environ["DOCMAKER_PROJECTS_DIR"] = str(Path(_TMP) / "projects")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from docmaker_mcp import assets, audio, build as build_mod, config, entity_photos, jobs, planner, profiling, projects, providers, render, runtime, timeline  # noqa: E402


class ScriptParsingTests(unittest.TestCase):
    def test_markdown_chapters_and_sentences(self):
        script = "# Origins\nEvery city wakes before the sun. Light spills across the streets.\n\n## Night\nThe roads become rivers of gold.\n"
        scenes = projects.parse_script(script)
        self.assertEqual([s["chapter"] for s in scenes], ["Origins", "Night"])
        self.assertEqual(len(scenes[0]["sentences"]), 2)
        self.assertEqual(scenes[1]["sentences"][0]["text"], "The roads become rivers of gold.")

    def test_scene_objects(self):
        scenes = projects.parse_script([
            {"chapter": "Idea", "sentences": [{"text": "A machine learns to see.", "query": "neural network"}, "It remembers."]},
        ])
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0]["sentences"][0]["query"], "neural network")
        self.assertEqual(scenes[0]["sentences"][1]["text"], "It remembers.")

    def test_flat_list(self):
        scenes = projects.parse_script(["First sentence here.", "Second sentence follows."])
        self.assertEqual(len(scenes), 1)
        self.assertEqual(len(scenes[0]["sentences"]), 2)

    def test_auto_query_strips_stopwords(self):
        q = projects.auto_query("The history of the artificial intelligence is a story of ideas.")
        self.assertNotIn("the", q.split())
        self.assertIn("history", q)
        self.assertLessEqual(len(q.split()), 5)
        self.assertEqual(projects.auto_query("the and of"), "cinematic abstract")

    def test_normalize_scenes_ids(self):
        scenes = projects.normalize_scenes(projects.parse_script("One. Two.\n\n# Two\nThree."))
        ids = [s["id"] for sc in scenes for s in sc["sentences"]]
        self.assertEqual(ids, ["s01", "s02", "s03"])
        self.assertEqual([sc["id"] for sc in scenes], ["sc1", "sc2"])


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.slug = "timeline-unit"
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / self.slug
        if d.exists():
            shutil.rmtree(d)
        projects.create_project(
            title="Timeline Unit", script="# A\nAlpha one. Alpha two.\n\n# B\nBeta three.", slug=self.slug,
            fps=24, intro_seconds=2.0, title_seconds=5.0, sentence_gap=0.25, chapter_break=1.0,
            target_seconds=30.0, tail_seconds=5.0,
        )
        vd = d / "cache" / "voice"
        vd.mkdir(parents=True, exist_ok=True)
        manifest = {f"s0{i}": {"duration": 2.0, "wav": f"s0{i}.wav"} for i in (1, 2, 3)}
        (vd / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def test_target_frames_and_gaps(self):
        tl = timeline.compute_timeline(self.slug)
        self.assertEqual(tl["fps"], 24)
        self.assertEqual(tl["intro_frames"], 48)
        self.assertEqual(tl["title_frames"], 120)
        self.assertEqual(tl["speech_total_frames"], 6 * 24)
        # gaps: s01->s02 sentence gap 6 frames, s02->s03 chapter break 24 frames
        self.assertEqual(tl["gap_total_frames"], 30)
        self.assertEqual(tl["target_frames"], 720)
        self.assertEqual(tl["tail_frames"], 720 - (48 + 120 + 144 + 30))
        self.assertEqual(tl["total_frames"], 720)
        self.assertEqual(tl["segments"][-1]["type"], "tail")
        self.assertEqual(sum(s["frames"] for s in tl["segments"]), 720)

    def test_too_short_target_raises(self):
        meta = projects.load_meta(self.slug)
        meta["target_frames"] = 10
        projects.save_meta(self.slug, meta)
        with self.assertRaises(ValueError):
            timeline.compute_timeline(self.slug)

    def tearDown(self):
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / self.slug
        if d.exists():
            shutil.rmtree(d)


class ProviderAndAssetTests(unittest.TestCase):
    def test_orientation_match(self):
        self.assertTrue(providers._matches_orientation(1920, 1080, "landscape"))
        self.assertFalse(providers._matches_orientation(1080, 1920, "landscape"))
        self.assertTrue(providers._matches_orientation(1080, 1920, "portrait"))
        self.assertTrue(providers._matches_orientation(1080, 1080, "square"))

    def test_safe_filename(self):
        self.assertEqual(providers.safe_filename("a/b c:d"), "a_b_c_d")
        self.assertEqual(providers.safe_filename(""), "clip")

    def test_provider_status_keys(self):
        from docmaker_mcp import config

        st = providers.provider_status()
        blob = json.dumps(st)
        for name in ("pexels", "pixabay", "coverr", "nasa", "wikimedia", "archive", "openverse"):
            self.assertIn(name, st)
            self.assertTrue(st[name]["watermark_free"])
        # env names may be reported, but secret values must never appear
        for env_name in ("PEXELS_API_KEY", "PIXABAY_API_KEY", "COVERR_API_KEY"):
            val = config.env(env_name)
            if val and len(val) > 6:
                self.assertNotIn(val, blob)

    def test_auto_grade(self):
        self.assertEqual(render._auto_grade("The History of Computing"), "sepia")
        self.assertEqual(render._auto_grade("Promise and Future"), "warm")
        self.assertEqual(render._auto_grade("Risk and Danger"), "cool_dark")
        self.assertEqual(render._auto_grade("How AGI Works"), "cool")

    def test_title_card_portrait(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "title.png"
            meta = {"width": 1080, "height": 1920, "title": "A Very Long Documentary Title That Wraps Across Lines", "subtitle": "Sub"}
            assets.make_title_card(meta, out)
            with Image.open(out) as img:
                size = img.size
            self.assertEqual(size, (1080, 1920))

    def test_score_length(self):
        tl = {"fps": 24, "total_frames": 240, "tail_frames": 48, "segments": [{"type": "gap", "kind": "chapter", "start_frame": 120}]}
        score = audio._make_score(10.0, tl, "cinematic")
        self.assertEqual(len(score), 10 * audio.SR)
        self.assertGreater(float(abs(score).max()), 0.0)
        score_none = audio._make_score(2.0, {"fps": 24, "total_frames": 48, "tail_frames": 0, "segments": []}, "ambient")
        self.assertEqual(len(score_none), 2 * audio.SR)


class CachedSegmentTests(unittest.TestCase):
    """Issue 3: changing a shot's source must invalidate cached rendered segments."""

    def setUp(self):
        self.slug = "audit-cache"
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / self.slug
        if d.exists():
            shutil.rmtree(d)
        projects.create_project(
            title="Cache Audit", script="# A\nCity lights glow. Rivers run dark.", slug=self.slug,
            width=320, height=180, fps=24, sentence_gap=0.25, chapter_break=0.75,
        )
        vd = d / "cache" / "voice"
        vd.mkdir(parents=True, exist_ok=True)
        (vd / "manifest.json").write_text(json.dumps({
            "s01": {"duration": 1.0, "wav": "s01.wav"},
            "s02": {"duration": 1.0, "wav": "s02.wav"},
        }), encoding="utf-8")
        timeline.compute_timeline(self.slug)

    def tearDown(self):
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / self.slug
        if d.exists():
            shutil.rmtree(d)

    def _paths_for_second_source(self, source_second: dict):
        d = projects.project_dir(self.slug)
        meta = projects.load_meta(self.slug)
        scenes = projects.load_scenes(self.slug)
        tl = json.loads((d / "build" / "timeline.json").read_text(encoding="utf-8"))
        speech = [s for s in tl["segments"] if s["type"] == "speech"]
        plan = {
            "shots": [
                {"type": "speech", "id": speech[0]["id"], "start_frame": speech[0]["start_frame"], "source": {
                    "type": "pexels", "provider": "pexels", "id": "1", "kind": "video",
                    "url": "https://cdn.example/a.mp4", "local": "footage/pexels_1.mp4",
                }},
                {"type": "speech", "id": speech[1]["id"], "start_frame": speech[1]["start_frame"], "source": source_second},
            ]
        }
        entries = render._segment_entries(self.slug, meta, tl, plan, scenes, d / "build" / "segments")
        return tl, entries

    def test_source_change_invalidates_segment_and_adjacent_crossfade_gap(self):
        first = {"type": "pexels", "provider": "pexels", "id": "2", "kind": "video",
                 "url": "https://cdn.example/b.mp4", "local": "footage/pexels_2.mp4"}
        second = {"type": "pixabay", "provider": "pixabay", "id": "99", "kind": "video",
                  "url": "https://cdn.example/new.mp4", "local": "footage/pixabay_99.mp4"}
        tl1, entries1 = self._paths_for_second_source(first)
        _, entries2 = self._paths_for_second_source(second)
        paths1 = [e["path"].name for e in entries1]
        paths2 = [e["path"].name for e in entries2]
        speech_indices = [i for i, s in enumerate(tl1["segments"]) if s["type"] == "speech"]
        s2_index = speech_indices[1]
        gap_index = next(i for i in range(speech_indices[0] + 1, s2_index) if tl1["segments"][i]["type"] == "gap")
        self.assertNotEqual(paths1[s2_index], paths2[s2_index])
        self.assertNotEqual(paths1[gap_index], paths2[gap_index])
        # deterministic cache hit when nothing changed
        _, entries3 = self._paths_for_second_source(first)
        self.assertEqual(paths1, [e["path"].name for e in entries3])


class ConcatFrameTests(unittest.TestCase):
    """Issue 5: concat must not append the final (tail) segment a second time."""

    def test_concat_list_has_each_file_once_and_no_duration_lines(self):
        paths = [Path("C:/tmp/a.mp4"), Path("C:/tmp/b.mp4"), Path("C:/tmp/tail.mp4")]
        text = render._concat_list_text(paths)
        lines = [l for l in text.splitlines() if l.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(sum(1 for l in lines if "tail.mp4" in l), 1)
        self.assertTrue(all(l.startswith("file '") for l in lines))
        self.assertNotIn("duration", text)

    def test_concat_with_120_frame_tail_is_exact(self):
        ffmpeg = config.ffmpeg_path()
        if not ffmpeg or not config.ffprobe_path():
            self.skipTest("ffmpeg/ffprobe not available")
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            specs = [("a.mp4", "red", 10), ("b.mp4", "green", 8), ("tail.mp4", "blue", 120)]
            paths = []
            for name, color, frames in specs:
                p = td / name
                subprocess.run([
                    ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=24",
                    "-frames:v", str(frames), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                    "-pix_fmt", "yuv420p", "-an", str(p),
                ], check=True, capture_output=True, text=True)
                paths.append(p)
            concat_list = td / "concat.txt"
            concat_list.write_text(render._concat_list_text(paths), encoding="utf-8")
            out = td / "out.mp4"
            subprocess.run([
                ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c:v", "copy", "-an", str(out),
            ], check=True, capture_output=True, text=True)
            info = render._probe_frames(out)
            self.assertEqual(int(info.get("nb_frames") or 0), 10 + 8 + 120)


class PinCreditsTests(unittest.TestCase):
    """Issue 6: pinned title/author/license survive into plan and credits."""

    def setUp(self):
        self.slug = "audit-pin"
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / self.slug
        if d.exists():
            shutil.rmtree(d)
        projects.create_project(
            title="Pin Audit", script="# Origins\nAurora lights dance.", slug=self.slug,
            width=320, height=180, fps=24,
        )
        vd = d / "cache" / "voice"
        vd.mkdir(parents=True, exist_ok=True)
        (vd / "manifest.json").write_text(json.dumps({"s01": {"duration": 2.0, "wav": "s01.wav"}}), encoding="utf-8")
        timeline.compute_timeline(self.slug)

    def tearDown(self):
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / self.slug
        if d.exists():
            shutil.rmtree(d)

    def test_pin_metadata_kept_in_plan_and_credits(self):
        for sid, title, author, lic in (
            ("s01", "Aurora Over Ice", "Jane Doe", "CC BY 4.0"),
            ("intro", "Polar Night", "Intro Author", "Pexels License"),
        ):
            res = planner.set_sentence_source(
                self.slug, sid, provider="wikimedia", id=f"clip-{sid}", url="https://cdn.example/clip.jpg",
                kind="image", title=title, duration=4.2, width=1920, height=1080,
                page_url=f"https://commons.example/{sid}", license=lic, author=author,
            )
            self.assertEqual(res["source"]["title"], title)
            self.assertEqual(res["source"]["author"], author)
            self.assertEqual(res["source"]["license"], lic)
        saved = planner.load_sources(self.slug)["s01"]
        self.assertEqual((saved["title"], saved["author"], saved["license"]), ("Aurora Over Ice", "Jane Doe", "CC BY 4.0"))

        plan_res = planner.auto_plan(self.slug, providers_order=["none"], use_cache=False)
        self.assertEqual(plan_res["warnings"], [])
        rows = {r["id"]: r for r in planner.get_plan(self.slug)["shots"] if r["type"] == "speech"}
        row = rows["s01"]
        self.assertEqual(row["title"], "Aurora Over Ice")
        self.assertEqual(row["author"], "Jane Doe")
        self.assertEqual(row["license"], "CC BY 4.0")
        self.assertTrue(row["pinned"])

        credits = render.write_credits(self.slug)["text"]
        self.assertIn("Aurora Over Ice", credits)
        self.assertIn("Jane Doe", credits)
        self.assertIn("CC BY 4.0", credits)

        sheet = planner.make_contact_sheet(self.slug)
        self.assertGreaterEqual(sheet["pages"], 1)
        self.assertTrue(Path(sheet["path"]).exists())


class ProviderAuditTests(unittest.TestCase):
    """Issue 7: Pexels orientation='any' support and retry/backoff for 429/busy errors."""

    class DummyResponse:
        def __init__(self, status, payload=None, headers=None, text=""):
            self.status_code = status
            self._payload = payload or {}
            self.headers = headers or {}
            self.text = text

        def json(self):
            return self._payload

    def test_relevance_ranking_prefers_matching_clip_and_rejects_weak_match(self):
        strong = {
            "provider": "pexels", "id": "strong", "kind": "video", "watermark_free": True,
            "title": "City skyline glowing at night", "description": "night skyline city lights",
            "url": "https://cdn.example/city-skyline-night.mp4", "page_url": "https://pexels.com/video/city-skyline-night-1/",
            "duration": 8.0, "width": 1920, "height": 1080,
        }
        weak = {
            "provider": "pixabay", "id": "weak", "kind": "video", "watermark_free": True,
            "title": "Underwater coral reef", "description": "tropical fish",
            "url": "https://cdn.example/coral.mp4", "page_url": "https://pixabay.com/videos/coral-2/",
            "duration": 20.0, "width": 1920, "height": 1080,
        }
        chosen = planner._pick([weak, strong], set(), "landscape", 5.0, "A city skyline glows at night.", "city skyline night")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["id"], "strong")
        self.assertIsNone(planner._pick([weak], set(), "landscape", 5.0, "A city skyline glows at night.", "city skyline night"))

    def test_pexels_orientation_any_uses_all_for_rea_client(self):
        calls = []

        class FakeRea:
            def search_videos(self, query, orientation="portrait", per_page=15, page=1):
                calls.append(orientation)
                return [{
                    "id": 42, "title": "City Lights", "duration": 5.0, "width": 1920, "height": 1080,
                    "mp4_url": "https://cdn.example/42.mp4", "mp4_links": [],
                    "thumbnail": "https://cdn.example/42.jpg", "page_url": "https://pexels.com/video/42",
                }]

        with mock.patch.object(providers.config, "env", side_effect=lambda k, d=None: "" if k == "PEXELS_API_KEY" else d), \
                mock.patch.object(providers, "_load_pexels_rea", return_value=FakeRea()):
            out = providers.search_pexels("city lights", orientation="any", per_page=5)
        self.assertEqual(calls, ["all"])
        self.assertEqual(out[0]["id"], "42")

    def test_pexels_orientation_any_official_api_omits_filter(self):
        captured = {}

        def fake_get_json(url, params=None, headers=None, timeout=None, retries=4):
            captured["params"] = dict(params or {})
            return {"videos": [{
                "id": 7, "user": {"name": "Jane Doe"}, "url": "https://www.pexels.com/video/city-lights-7/",
                "duration": 5.0, "width": 1920, "height": 1080,
                "video_files": [{"width": 1920, "height": 1080, "link": "https://cdn.example/7.mp4"}],
                "video_pictures": [{"picture": "https://cdn.example/7.jpg"}],
            }]}

        with mock.patch.object(providers.config, "env", side_effect=lambda k, d=None: "key" if k == "PEXELS_API_KEY" else d), \
                mock.patch.object(providers, "_get_json", side_effect=fake_get_json):
            out = providers.search_pexels("city lights", orientation="any")
        self.assertNotIn("orientation", captured["params"])
        self.assertEqual(out[0]["title"], "City Lights")
        self.assertEqual(out[0]["author"], "Jane Doe")

    def test_get_json_retries_429_and_503_with_backoff_and_retry_after(self):
        sleeps = []
        responses = [
            self.DummyResponse(429, headers={"Retry-After": "2"}),
            self.DummyResponse(503),
            self.DummyResponse(200, {"ok": True}),
        ]
        with mock.patch.object(providers._http, "get", side_effect=responses) as get_mock, \
                mock.patch.object(providers.time, "sleep", side_effect=sleeps.append), \
                mock.patch.object(providers.random, "uniform", return_value=0.0):
            data = providers._get_json("https://example.test/api", retries=4)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(get_mock.call_count, 3)
        self.assertEqual(sleeps, [2.0, 1.6])

    def test_rea_pexels_busy_429_is_retried(self):
        class BusyThenOk:
            def __init__(self):
                self.calls = 0

            def search_videos(self, query, orientation="portrait", per_page=15, page=1):
                self.calls += 1
                if self.calls == 1:
                    err = RuntimeError("Pexels returned HTTP 429")
                    err.status_code = 429
                    raise err
                return [{
                    "id": 9, "title": "Busy Recovered", "duration": 3.0, "width": 1280, "height": 720,
                    "mp4_url": "https://cdn.example/9.mp4", "mp4_links": [],
                    "thumbnail": "https://cdn.example/9.jpg", "page_url": "https://pexels.com/video/9",
                }]

        mod = BusyThenOk()
        sleeps = []
        with mock.patch.object(providers.config, "env", side_effect=lambda k, d=None: "" if k == "PEXELS_API_KEY" else d), \
                mock.patch.object(providers, "_load_pexels_rea", return_value=mod), \
                mock.patch.object(providers.time, "sleep", side_effect=sleeps.append), \
                mock.patch.object(providers.random, "uniform", return_value=0.0):
            out = providers.search_pexels("city lights", orientation="any")
        self.assertEqual(mod.calls, 2)
        self.assertEqual(sleeps, [0.8])
        self.assertEqual(out[0]["id"], "9")


def _make_perf_project(slug: str, sentences: list[str], duration: float = 6.0) -> Path:
    d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / slug
    if d.exists():
        shutil.rmtree(d)
    script = "# Perf\n" + " ".join(sentences)
    projects.create_project(title="Perf Test", script=script, slug=slug, width=320, height=180, fps=24)
    scenes = projects.load_scenes(slug)
    manifest = {}
    for _, s in projects.iter_sentences(scenes):
        manifest[s["id"]] = {"duration": duration, "wav": f"{s['id']}.wav"}
    vd = d / "cache" / "voice"
    vd.mkdir(parents=True, exist_ok=True)
    (vd / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    timeline.compute_timeline(slug)
    return d


def _fake_status(active: set[str]) -> dict:
    out = {}
    for name in ("pixabay", "coverr", "pexels", "nasa", "wikimedia", "archive", "openverse"):
        out[name] = {
            "enabled": name in active,
            "search_mode": "official_api" if name == "pexels" else ("rea_web_api" if name == "pexels" else "direct_api"),
            "fallback_only": name == "pexels",
            "reason": "" if name in active else "test-disabled",
        }
    return out


def _fake_video(provider: str, ident: str, title: str) -> dict:
    return {
        "provider": provider,
        "id": ident,
        "kind": "video",
        "watermark_free": True,
        "title": title,
        "description": title,
        "url": f"https://cdn.example/{ident}.mp4",
        "page_url": f"https://example.test/{ident}",
        "duration": 10.0,
        "width": 1920,
        "height": 1080,
    }


class RuntimeAndProfilerTests(unittest.TestCase):
    def test_stage_profiler_records_stages(self):
        prof = profiling.StageProfiler()
        with prof.stage("alpha"):
            time.sleep(0.01)
        with prof.stage("alpha"):
            time.sleep(0.01)
        with prof.stage("beta"):
            pass
        snap = prof.snapshot()
        self.assertEqual(snap["stages"]["alpha"]["calls"], 2)
        self.assertGreaterEqual(snap["stages"]["alpha"]["total_seconds"], 0.015)
        self.assertEqual(snap["stages"]["beta"]["calls"], 1)
        self.assertGreaterEqual(snap["wall_seconds"], snap["stages"]["alpha"]["total_seconds"])

    def test_emit_progress_legacy_and_structured(self):
        legacy = []
        runtime.emit_progress(legacy.append, "hello", fraction=0.5, eta_seconds=2, stage="x")
        self.assertEqual(legacy, ["hello"])
        events = []
        runtime.emit_progress(
            lambda msg, **kw: events.append((msg, kw)), "hi", fraction=1.5, eta_seconds=-2, stage="plan"
        )
        self.assertEqual(events[0][0], "hi")
        self.assertEqual(events[0][1]["fraction"], 1.0)
        self.assertEqual(events[0][1]["eta_seconds"], 0.0)
        self.assertEqual(events[0][1]["stage"], "plan")


class CacheAndProviderResilienceTests(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="docmaker-perf-test-"))
        providers.reset_provider_circuits()

    def tearDown(self):
        providers.reset_provider_circuits()
        shutil.rmtree(self.td, ignore_errors=True)

    def test_cache_key_normalizes_query_order_and_punctuation(self):
        k1 = planner._cache_key("pixabay", "City Lights at Night!", "video", "landscape", 6)
        k2 = planner._cache_key("pixabay", "night city lights", "video", "landscape", 6)
        k3 = planner._cache_key("pixabay", "night city lights", "image", "landscape", 6)
        k4 = planner._cache_key("pixabay", "night city lights", "video", "landscape", 4)
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)
        self.assertNotEqual(k1, k4)

    def test_shared_search_cache_reuses_results_and_tracks_hits(self):
        cache_dir = self.td / "search"
        stats: dict = {}
        calls = []
        item = _fake_video("pixabay", "7", "City lights at night")

        def fake_search(*args, **kwargs):
            calls.append((args, kwargs))
            return [item]

        with mock.patch.object(providers, "search_provider_checked", side_effect=fake_search):
            r1 = planner._cached_search(
                "pixabay", "City Lights at Night!", "video", "landscape", 6,
                cache_dir=cache_dir, use_cache=True, stats=stats, timeout=2,
            )
            r2 = planner._cached_search(
                "pixabay", "night city lights", "video", "landscape", 6,
                cache_dir=cache_dir, use_cache=True, stats=stats, timeout=2,
            )
            r3 = planner._cached_search(
                "pixabay", "night city lights", "video", "landscape", 4,
                cache_dir=cache_dir, use_cache=True, stats=stats, timeout=2,
            )
        self.assertEqual(r1, [item])
        self.assertEqual(r2, [item])
        self.assertEqual(r3, [item])
        self.assertEqual(len(calls), 2)
        self.assertEqual(stats.get("network_calls"), 2)
        self.assertEqual(stats.get("cache_hits"), 1)

    def test_inflight_identical_searches_make_one_network_call(self):
        cache_dir = self.td / "search-inflight"
        stats: dict = {}
        called = threading.Event()
        calls = 0

        def slow_search(*args, **kwargs):
            nonlocal calls
            calls += 1
            called.set()
            time.sleep(0.35)
            return [_fake_video("pixabay", "8", "Alpha beta")]

        with mock.patch.object(providers, "search_provider_checked", side_effect=slow_search):
            with cf.ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(
                    planner._cached_search, "pixabay", "alpha beta", "video", "landscape", 6,
                    cache_dir, True, stats, 2,
                )
                self.assertTrue(called.wait(2))
                f2 = ex.submit(
                    planner._cached_search, "pixabay", "beta! alpha", "video", "landscape", 6,
                    cache_dir, True, stats, 2,
                )
                r1 = f1.result(timeout=3)
                r2 = f2.result(timeout=3)
        self.assertEqual(calls, 1)
        self.assertEqual(r1, r2)
        self.assertGreaterEqual(stats.get("inflight_hits", 0), 1)

    def test_search_budget_prevents_unbounded_retry_sleep(self):
        with mock.patch.object(providers._http, "get", side_effect=requests.Timeout("slow")) as get_mock, \
                mock.patch.object(providers, "_backoff_seconds", return_value=1.5):
            with providers.search_budget("wikimedia", timeout=0.25):
                with self.assertRaises(RuntimeError):
                    providers._get_json("https://example.test/api", retries=4)
        self.assertEqual(get_mock.call_count, 1)

    def test_timeout_opens_circuit_and_skips_followup_provider_call(self):
        with mock.patch.object(providers, "search_provider", side_effect=RuntimeError("request timeout")) as search_mock:
            with self.assertRaises(RuntimeError):
                providers.search_provider_checked("wikimedia", "ancient rome", timeout=1)
            self.assertIsNotNone(providers.provider_circuit_open("wikimedia"))
            with self.assertRaises(providers.ProviderUnavailable):
                providers.search_provider_checked("wikimedia", "ancient rome", timeout=1)
        self.assertEqual(search_mock.call_count, 1)


class PlannerPerformanceTests(unittest.TestCase):
    def _cleanup(self, slug: str) -> None:
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / slug
        if d.exists():
            shutil.rmtree(d)

    def test_planner_runs_shots_concurrently_and_skips_fallback_when_fast_relevant(self):
        slug = "perf-plan-concurrent"
        self._cleanup(slug)
        sentences = [
            "Ancient Roman aqueducts carried water across valleys.",
            "Medieval windmills ground grain for villagers.",
            "Steam engines powered early factories.",
            "Electric telegraphs sent coded messages.",
        ]
        _make_perf_project(slug, sentences)
        lock = threading.Lock()
        active = {"now": 0, "max": 0}
        calls: list[str] = []

        def fake_search(name, query, kind="video", orientation="landscape", per_page=12, page=1, timeout=None):
            with lock:
                calls.append(name)
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.18)
            with lock:
                active["now"] -= 1
            if kind == "video":
                ident = f"{name}-{abs(hash(query)) % 100000}"
                return [_fake_video(name, ident, query)]
            return []

        events = []
        try:
            with mock.patch.object(providers, "provider_status", return_value=_fake_status({"pixabay", "wikimedia"})), \
                    mock.patch.object(providers, "search_provider_checked", side_effect=fake_search), \
                    mock.patch.dict(os.environ, {"DOCMAKER_PLAN_WORKERS": "4", "DOCMAKER_SEARCH_WORKERS": "8"}):
                t0 = time.perf_counter()
                res = planner.auto_plan(
                    slug, per_sentence_results=2, use_cache=False,
                    progress=lambda msg, **kw: events.append((msg, kw)),
                )
                elapsed = time.perf_counter() - t0
            self.assertTrue(res["ok"])
            self.assertEqual(res["counts"].get("pixabay"), 5)
            self.assertEqual(res["warnings"], [])
            self.assertGreaterEqual(active["max"], 2)
            self.assertLess(elapsed, 0.58)
            self.assertIn("pixabay", calls)
            self.assertNotIn("wikimedia", calls)
            self.assertEqual(res["stats"]["tier1_relevant"], 5)
            self.assertEqual(res["profile"]["providers"]["pixabay"]["calls"], 5)
            self.assertGreaterEqual(res["profile"]["stages"]["resolve_candidates"]["calls"], 1)
            self.assertTrue(events)
            self.assertTrue(any(kw.get("fraction") is not None for _, kw in events))
            self.assertTrue(any(kw.get("eta_seconds") is not None for _, kw in events))
            saved = json.loads((Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / slug / "plan.json").read_text(encoding="utf-8"))
            self.assertIn("profile", saved)
            self.assertEqual(saved["stats"]["tasks"], 5)  # 4 sentences + intro
        finally:
            self._cleanup(slug)

    def test_planner_uses_fallback_wave_when_fast_results_are_irrelevant(self):
        slug = "perf-plan-fallback"
        self._cleanup(slug)
        _make_perf_project(slug, ["Ancient Roman aqueducts carried water across valleys."])
        calls: list[str] = []

        def fake_search(name, query, kind="video", orientation="landscape", per_page=12, page=1, timeout=None):
            calls.append(name)
            if name == "pixabay":
                return [_fake_video("pixabay", "weak", "Underwater coral reef")]
            if kind == "video":
                return [_fake_video("wikimedia", f"wm-{len(query)}", query)]
            return []

        try:
            with mock.patch.object(providers, "provider_status", return_value=_fake_status({"pixabay", "wikimedia"})), \
                    mock.patch.object(providers, "search_provider_checked", side_effect=fake_search):
                res = planner.auto_plan(slug, per_sentence_results=2, use_cache=False)
            self.assertTrue(res["ok"])
            self.assertIn("pixabay", calls)
            self.assertIn("wikimedia", calls)
            speech = next(r for r in res["sources"] if r["id"] == "s01")
            self.assertEqual(speech["source"], "wikimedia")
            self.assertGreaterEqual(speech["relevance"], planner.MIN_RELEVANCE)
            self.assertGreaterEqual(res["stats"]["fallback_waves"], 1)
        finally:
            self._cleanup(slug)


class JobManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="docmaker-jobs-test-"))
        self.patcher = mock.patch.object(config, "JOBS_DIR", self.tmp_dir)
        self.patcher.start()
        self.jm = jobs.JobManager(max_workers=1)

    def tearDown(self):
        self.jm.close()
        self.patcher.stop()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_duplicate_returns_existing_and_conflicting_project_job_raises(self):
        gate = threading.Event()
        started = threading.Event()

        def slow(progress):
            started.set()
            gate.wait(3)
            return {"ok": True}

        info1 = self.jm.submit_with_info(
            "build", "p1", slow, dedupe_key="build:p1", exclusive_project=True
        )
        self.assertTrue(started.wait(2))
        info2 = self.jm.submit_with_info(
            "build", "p1", slow, dedupe_key="build:p1", exclusive_project=True
        )
        self.assertFalse(info1["duplicate"])
        self.assertTrue(info2["duplicate"])
        self.assertEqual(info1["job_id"], info2["job_id"])
        with self.assertRaises(jobs.JobConflictError) as cm:
            self.jm.submit_with_info("plan", "p1", lambda progress: {"ok": True}, exclusive_project=True)
        self.assertEqual(cm.exception.job["id"], info1["job_id"])
        gate.set()
        final = self.jm.wait(info1["job_id"], timeout=3)
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["result"], {"ok": True})

    def test_queued_job_cancels_immediately_and_running_job_stops_cooperatively(self):
        gate = threading.Event()
        started = threading.Event()

        def blocker(progress):
            started.set()
            gate.wait(3)
            return {"ok": True}

        b = self.jm.submit_with_info("build", "p1", blocker, exclusive_project=True)
        self.assertTrue(started.wait(2))
        q = self.jm.submit_with_info("build", "p2", lambda progress: {"ok": True}, exclusive_project=True)
        cancel_q = self.jm.cancel(q["job_id"])
        self.assertEqual(cancel_q["status"], "cancelled")
        self.assertEqual(self.jm.get(q["job_id"])["status"], "cancelled")
        gate.set()
        self.assertEqual(self.jm.wait(b["job_id"], timeout=3)["status"], "done")

        ticks = threading.Event()

        def looping(progress):
            for i in range(100):
                time.sleep(0.02)
                progress(f"tick {i}", fraction=i / 100.0, eta_seconds=5)
                ticks.set()
            return {"ok": True}

        r = self.jm.submit_with_info("build", "p3", looping, exclusive_project=True)
        self.assertTrue(ticks.wait(2))
        cancel_r = self.jm.cancel(r["job_id"])
        self.assertTrue(cancel_r["ok"])
        final = self.jm.wait(r["job_id"], timeout=3)
        self.assertEqual(final["status"], "cancelled")
        self.assertTrue(final["cancel_requested"])

    def test_progress_percent_stage_eta_are_exposed(self):
        gate = threading.Event()
        reported = threading.Event()

        def with_progress(progress):
            progress("half done", fraction=0.5, eta_seconds=12.5, stage="planning")
            reported.set()
            gate.wait(3)
            return {"ok": True}

        info = self.jm.submit_with_info("plan", "p4", with_progress, exclusive_project=True)
        self.assertTrue(reported.wait(2))
        mid = self.jm.get(info["job_id"])
        self.assertEqual(mid["status"], "running")
        self.assertEqual(mid["progress_percent"], 50.0)
        self.assertEqual(mid["eta_seconds"], 12.5)
        self.assertEqual(mid["stage"], "planning")
        self.assertEqual(mid["last_progress"], "half done")
        self.assertEqual(mid["progress_tail"][-1]["fraction"], 0.5)
        gate.set()
        final = self.jm.wait(info["job_id"], timeout=3)
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["progress_percent"], 100.0)
        self.assertEqual(final["eta_seconds"], 0.0)

    def test_stale_jobs_are_reaped_as_timed_out(self):
        now = time.time()
        stale = {
            "id": "job_stale_running",
            "kind": "plan",
            "project": "px",
            "status": "running",
            "created_at": int(now - 2000),
            "started_at": int(now - 2000),
            "finished_at": None,
            "updated_at": int(now - 2000),
            "heartbeat_at": now - 2000,
            "last_progress_at": now - 2000,
            "progress": [],
            "progress_percent": 10.0,
            "meta": {},
        }
        expired = {
            "id": "job_stale_queued",
            "kind": "build",
            "project": "py",
            "status": "queued",
            "created_at": int(now - 2000),
            "started_at": None,
            "finished_at": None,
            "updated_at": int(now - 2000),
            "heartbeat_at": now - 2000,
            "last_progress_at": now - 2000,
            "progress": [],
            "progress_percent": 0.0,
            "meta": {},
        }
        with self.jm._lock:
            self.jm._jobs["job_stale_running"] = stale
            self.jm._jobs["job_stale_queued"] = expired
        self.jm._reap_stale()
        a = self.jm.get("job_stale_running", progress_tail=0)
        b = self.jm.get("job_stale_queued", progress_tail=0)
        self.assertEqual(a["status"], "timed_out")
        self.assertTrue(a["stale"])
        self.assertEqual(b["status"], "timed_out")
        self.assertTrue(b["stale"])

    def test_restart_marks_orphaned_active_jobs_interrupted_on_disk(self):
        path = self.tmp_dir / "job_orphan.json"
        path.write_text(
            json.dumps({
                "id": "job_orphan", "kind": "build", "project": "pz", "status": "running",
                "created_at": int(time.time()) - 10, "started_at": int(time.time()) - 9,
                "finished_at": None, "updated_at": int(time.time()) - 9,
                "progress": [], "result": None, "error": None,
            }),
            encoding="utf-8",
        )
        jm2 = jobs.JobManager(max_workers=1)
        try:
            view = jm2.get("job_orphan")
            self.assertEqual(view["status"], "interrupted")
            self.assertTrue(view["interrupted"])
            persisted = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["status"], "interrupted")
        finally:
            jm2.close()

    def test_different_project_jobs_run_concurrently(self):
        jm = jobs.JobManager(max_workers=2)
        gate = threading.Event()
        both_started = threading.Event()
        lock = threading.Lock()
        started: list[str] = []

        def make_slow(name: str):
            def slow(progress):
                with lock:
                    started.append(name)
                    if len(started) >= 2:
                        both_started.set()
                gate.wait(3)
                return {"ok": True, "project": name}
            return slow

        try:
            info_a = jm.submit_with_info("build", "project-a", make_slow("project-a"), exclusive_project=True)
            info_b = jm.submit_with_info("build", "project-b", make_slow("project-b"), exclusive_project=True)
            self.assertTrue(both_started.wait(2), "two different-project jobs must execute at the same time")
            self.assertEqual(sorted(started), ["project-a", "project-b"])
            running = [j for j in jm.list() if j["status"] == "running"]
            self.assertEqual(len(running), 2)
            gate.set()
            self.assertEqual(jm.wait(info_a["job_id"], timeout=3)["status"], "done")
            self.assertEqual(jm.wait(info_b["job_id"], timeout=3)["status"], "done")
        finally:
            gate.set()
            jm.close()


class ParallelDownloadRenderTests(unittest.TestCase):
    def test_download_footage_runs_workers_concurrently(self):
        slug = "parallel-downloads"
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / slug
        if d.exists():
            shutil.rmtree(d)
        projects.create_project(title="Parallel Downloads", script="One sentence.", slug=slug)
        shots = []
        for n in range(4):
            shots.append({
                "type": "speech",
                "id": f"s{n + 1:02d}",
                "query": f"clip {n}",
                "source": {
                    "type": "pixabay",
                    "provider": "pixabay",
                    "id": str(1000 + n),
                    "kind": "video",
                    "local": f"footage/clip_{n}.mp4",
                    "url": f"https://example.test/{n}.mp4",
                },
            })
        (d / "plan.json").write_text(json.dumps({"shots": shots}), encoding="utf-8")
        lock = threading.Lock()
        active = {"now": 0, "max": 0}

        def fake_download(item, dest_dir, filename=None, **kw):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.15)
            dest = Path(dest_dir) / filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"0" * 6000)
            with lock:
                active["now"] -= 1
            return dest

        events = []
        try:
            with mock.patch.object(render.providers, "download_item", side_effect=fake_download), \
                    mock.patch.dict(os.environ, {"DOCMAKER_DOWNLOAD_WORKERS": "4"}):
                res = render.download_footage(slug, progress=lambda msg, **kw: events.append((msg, kw)))
            self.assertTrue(res["ok"])
            self.assertEqual(res["downloaded"], 4)
            self.assertEqual(res["errors"], [])
            self.assertGreaterEqual(active["max"], 2, "downloads must overlap in parallel workers")
            self.assertTrue(events)
            self.assertTrue(any(kw.get("fraction") is not None for _, kw in events))
            for n in range(4):
                self.assertGreater((d / f"footage/clip_{n}.mp4").stat().st_size, 5000)
        finally:
            if d.exists():
                shutil.rmtree(d)

    def test_render_segments_runs_passes_concurrently(self):
        slug = "parallel-render"
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / slug
        if d.exists():
            shutil.rmtree(d)
        projects.create_project(
            title="Parallel Render", script="# One\nFirst sentence. Second sentence.", slug=slug,
            width=320, height=180, fps=24, sentence_gap=0.25, chapter_break=0.75,
        )
        vd = d / "cache" / "voice"
        vd.mkdir(parents=True, exist_ok=True)
        (vd / "manifest.json").write_text(json.dumps({
            "s01": {"duration": 1.0, "wav": "s01.wav"},
            "s02": {"duration": 1.0, "wav": "s02.wav"},
        }), encoding="utf-8")
        timeline.compute_timeline(slug)
        (d / "plan.json").write_text(json.dumps({"shots": []}), encoding="utf-8")
        lock = threading.Lock()
        active = {"now": 0, "max": 0}
        calls: list[int] = []

        def fake_render_one(slug_arg, i, seg, source, proj_dir, out, meta, chapter_by_scene, ffmpeg, force, prev_out=None, next_out=None):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
                calls.append(i)
            time.sleep(0.08)
            with lock:
                active["now"] -= 1
            return out

        try:
            with mock.patch.object(render, "_render_one", side_effect=fake_render_one), \
                    mock.patch.object(render.config, "ffmpeg_path", return_value="ffmpeg"), \
                    mock.patch.dict(os.environ, {"DOCMAKER_RENDER_WORKERS": "3"}):
                res = render.render_segments(slug)
            tl = json.loads((d / "build" / "timeline.json").read_text(encoding="utf-8"))
            self.assertTrue(res["ok"])
            self.assertEqual(res["segments"], len(tl["segments"]))
            self.assertEqual(len(calls), len(tl["segments"]))
            self.assertGreaterEqual(active["max"], 2, "render segments must overlap in parallel workers")
            self.assertEqual(res["workers"], 3)
        finally:
            if d.exists():
                shutil.rmtree(d)


class BuildProfileTests(unittest.TestCase):
    def test_full_build_emits_global_progress_and_persists_profile(self):
        slug = "perf-build-profile"
        d = Path(os.environ["DOCMAKER_PROJECTS_DIR"]) / slug
        if d.exists():
            shutil.rmtree(d)
        projects.create_project(title="Build Profile", script="# One\nA single sentence.", slug=slug, width=320, height=180, fps=24)
        events = []

        def fake_run_step(slug_arg, step, force=False, providers_order=None, plan_mode="auto", progress=None):
            if progress is not None:
                progress(f"working {step}", fraction=0.5, eta_seconds=2.0, stage=step)
            if step == "plan":
                return {"ok": True, "profile": {"wall_seconds": 0.1, "providers": {}}}
            if step == "verify":
                return {"ok": True, "path": str(d / "out" / f"{slug}.mp4")}
            return {"ok": True}

        try:
            with mock.patch.object(build_mod, "run_step", side_effect=fake_run_step):
                res = build_mod.full_build(
                    slug,
                    progress=lambda msg, **kw: events.append((msg, kw)),
                )
            self.assertTrue(res["ok"])
            self.assertTrue(Path(res["profile_path"]).exists())
            prof = json.loads(Path(res["profile_path"]).read_text(encoding="utf-8"))
            self.assertEqual(set(prof["stages"].keys()), set(build_mod.STEPS))
            self.assertIn("plan", prof)
            self.assertEqual(res["profile"]["wall_seconds"], prof["wall_seconds"])
            final_fracs = [kw.get("fraction") for _, kw in events if kw.get("fraction") is not None]
            self.assertTrue(final_fracs)
            self.assertAlmostEqual(final_fracs[-1], 1.0, places=3)
            self.assertTrue(all(b >= a - 1e-6 for a, b in zip(final_fracs, final_fracs[1:])))
            self.assertTrue(any(kw.get("eta_seconds") is not None for _, kw in events))
        finally:
            if d.exists():
                shutil.rmtree(d)


class EntityPhotoTests(unittest.TestCase):
    def test_extract_entities_names_products_and_hints(self):
        cases = [
            ("In 1950, British mathematician Alan Turing published a paper.", "Alan Turing", "alan turing"),
            ("In 2012, a deep neural network called AlexNet achieved a breakthrough.", "image recognition", "alexnet"),
            ("IBM's Deep Blue defeated world chess champion Garry Kasparov.", "Deep Blue chess", "garry kasparov"),
            ("Google's AlphaGo defeated legendary Go player Lee Sedol.", "AlphaGo game", "lee sedol"),
            ("At Dartmouth College in the United States.", "Dartmouth campus", "dartmouth college"),
            ("Researchers introduced the Transformer architecture.", "network design", "transformer"),
        ]
        for text, query, expected in cases:
            with self.subTest(expected=expected):
                found = [e.lower() for e in entity_photos.extract_entities(text, query)]
                self.assertIn(expected, found)
        # A generic sentence with no proper named entity should not trigger lookup.
        self.assertEqual(entity_photos.extract_entities("These earliest researchers built simple prototypes.", "vintage computer lab"), [])

    def test_providers_metadata_and_archive_periscope_filter(self):
        meta = providers.PROVIDERS_META["wikipedia"]
        self.assertEqual(meta["priority"], 9)
        self.assertTrue(meta["watermark_free"])
        fake = {
            "response": {
                "docs": [
                    {
                        "identifier": "pf-bad",
                        "title": "1960 Census Film",
                        "creator": "PeriscopeFilm",
                        "uploader": "contact@periscopefilm.com",
                        "collection": ["PeriscopeFilm", "ephemera"],
                        "description": "Old film with watermark",
                    },
                    {
                        "identifier": "clean-good",
                        "title": "Early Computer Documentary",
                        "creator": "Public Domain Archive",
                        "uploader": "archive-user",
                        "collection": ["computers"],
                        "description": "Clean film",
                    },
                ]
            }
        }
        with mock.patch.object(providers, "_get_json", return_value=fake):
            items = providers.search_archive("early computer", per_page=10)
        self.assertEqual([i["id"] for i in items], ["clean-good"])

    def test_lookup_batch_fallback_and_cache(self):
        tmp = tempfile.TemporaryDirectory(prefix="entity-cache-")
        self.addCleanup(tmp.cleanup)
        cache_root = Path(tmp.name) / "entity_cache"
        cache_root.mkdir(parents=True, exist_ok=True)
        calls = []

        def fake_wiki(params, host, timeout):
            calls.append((host, params))
            prop = params.get("prop", "")
            titles = str(params.get("titles") or "")
            if prop == "pageimages|info|extracts":
                pages = []
                for title in titles.split("|"):
                    if title == "Alan Turing":
                        pages.append({
                            "pageid": 1208,
                            "title": "Alan Turing",
                            "pageimage": "Alan_turing_header.jpg",
                            "thumbnail": {"source": "https://upload.wikimedia.org/alan.jpg", "width": 752, "height": 1002},
                            "extract": "Alan Turing was an English mathematician.",
                            "fullurl": "https://en.wikipedia.org/wiki/Alan_Turing",
                        })
                    elif title == "Dartmouth College":
                        pages.append({
                            "pageid": 8418,
                            "title": "Dartmouth College",
                            "pageimage": "Dartmouth_College_shield.svg",
                            "thumbnail": {"source": "https://upload.wikimedia.org/shield.png", "width": 1920, "height": 1440},
                            "extract": "Dartmouth College is an Ivy League university.",
                            "fullurl": "https://en.wikipedia.org/wiki/Dartmouth_College",
                        })
                return {"query": {"pages": pages}}
            if prop == "images":
                self.assertEqual(titles, "Dartmouth College")
                return {
                    "query": {
                        "pages": [
                            {
                                "title": "Dartmouth College",
                                "images": [
                                    {"title": "File:Dartmouth_College_shield.svg"},
                                    {"title": "File:Dartmouth_College_campus_2007-06-23_Lord_Hall.JPG"},
                                ],
                            }
                        ]
                    }
                }
            if prop == "imageinfo":
                self.assertEqual(host, "commons.wikimedia.org")
                pages = []
                if "Alan_turing_header.jpg" in titles:
                    pages.append({
                        "title": "File:Alan turing header.jpg",
                        "imageinfo": [{
                            "thumburl": "https://upload.wikimedia.org/alan.jpg",
                            "thumbwidth": 752,
                            "thumbheight": 1002,
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Alan_turing_header.jpg",
                            "extmetadata": {
                                "LicenseShortName": {"value": "Public domain"},
                                "Artist": {"value": "<a href='x'>Photo Author</a>"},
                                "ImageDescription": {"value": "Portrait"},
                            },
                        }],
                    })
                if "Dartmouth_College_campus_2007-06-23_Lord_Hall.JPG" in titles:
                    pages.append({
                        "title": "File:Dartmouth College campus 2007-06-23 Lord Hall.JPG",
                        "imageinfo": [{
                            "thumburl": "https://thumb.wikimedia.org/campus.jpg",
                            "thumbwidth": 1920,
                            "thumbheight": 1440,
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Dartmouth_College_campus_2007-06-23_Lord_Hall.JPG",
                            "extmetadata": {
                                "LicenseShortName": {"value": "CC BY-SA 3.0"},
                                "Artist": {"value": "Campus Photographer"},
                                "ImageDescription": {"value": "Lord Hall"},
                            },
                        }],
                    })
                return {"query": {"pages": pages}}
            raise AssertionError(f"unexpected API call: {prop}")

        cases = [
            ("turing", "In 1950 Alan Turing proposed a test.", "Alan Turing"),
            ("dartmouth", "Researchers gathered at Dartmouth College.", "Dartmouth College"),
        ]
        with mock.patch.object(entity_photos, "_cache_dir", side_effect=lambda: cache_root), \
                mock.patch.object(entity_photos, "_wiki_api", side_effect=fake_wiki), \
                mock.patch.dict(entity_photos._ENTITY_STATE, {"failures": 0, "open_until": 0.0}):
            got = entity_photos.lookup_many(cases, timeout=5.0)
            self.assertEqual(len(got["turing"]), 1)
            t = got["turing"][0]
            self.assertEqual(t["entity"], "Alan Turing")
            self.assertEqual(t["provider"], "wikipedia")
            self.assertEqual(t["kind"], "image")
            self.assertEqual((t["width"], t["height"]), (752, 1002))
            self.assertIn("Public domain", t["license"])
            self.assertEqual(t["author"], "Photo Author")
            self.assertIn("commons.wikimedia.org", t["page_url"])
            self.assertEqual(len(got["dartmouth"]), 1)
            d = got["dartmouth"][0]
            self.assertEqual(d["entity"], "Dartmouth College")
            self.assertEqual(d["url"], "https://thumb.wikimedia.org/campus.jpg")
            self.assertNotIn("shield", d["url"])
            self.assertIn("CC BY-SA", d["license"])
            # Main pageimages query was one batch request, not one per case.
            page_calls = [c for c in calls if c[1].get("prop") == "pageimages|info|extracts"]
            self.assertEqual(len(page_calls), 1)
            # A second run must be served from disk cache without API calls.
            before = len(calls)
            again = entity_photos.lookup_many(cases, timeout=5.0)
            self.assertEqual(len(calls), before)
            self.assertEqual(again["turing"][0]["id"], t["id"])
            self.assertEqual(again["dartmouth"][0]["url"], d["url"])

    def test_entity_relevance_boost_and_portrait_composition(self):
        item = {"provider": "wikipedia", "title": "Alan Turing", "entity": "Alan Turing"}
        rel = planner.relevance_score(item, "British mathematician Alan Turing published a paper.", "Alan Turing")
        self.assertAlmostEqual(rel, 0.9, places=3)

        try:
            from PIL import Image
        except Exception:
            self.skipTest("Pillow unavailable")
        with tempfile.TemporaryDirectory(prefix="compose-") as td:
            root = Path(td)
            portrait = root / "portrait.jpg"
            Image.new("RGB", (400, 600), (190, 40, 40)).save(portrait)
            out = root / "seg" / "s01.png"
            composed = render._compose_still_frame(portrait, out, 640, 360)
            self.assertIsNotNone(composed)
            self.assertTrue(composed.exists())
            with Image.open(composed) as im:
                self.assertEqual(im.size, (640, 360))
                center = im.getpixel((320, 180))
                self.assertGreater(center[0], 150)
                self.assertLess(center[1], 80)
            diagram = root / "diagram.png"
            dg = Image.new("RGBA", (200, 400), (0, 0, 0, 0))
            for y in range(120, 280):
                dg.putpixel((100, y), (0, 0, 0, 255))
            dg.save(diagram)
            composed_diagram = render._compose_still_frame(diagram, root / "seg" / "s03.png", 640, 360)
            self.assertIsNotNone(composed_diagram)
            with Image.open(composed_diagram) as im:
                self.assertEqual(im.size, (640, 360))
                corner = im.getpixel((4, 4))
                self.assertGreater(corner[0], 230)
            landscape = root / "landscape.jpg"
            Image.new("RGB", (1280, 720), (20, 120, 200)).save(landscape)
            self.assertIsNone(render._compose_still_frame(landscape, root / "seg" / "s02.png", 640, 360))


if __name__ == "__main__":
    unittest.main()
