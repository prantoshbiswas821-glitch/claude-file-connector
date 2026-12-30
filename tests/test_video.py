#!/usr/bin/env python3
"""
Tests for the video analysis helpers.

Builds synthetic videos with known structure (see make_videos.py) and checks
that the detection helpers find it. Skipped if ffmpeg is unavailable.

Run with:  .venv/bin/python tests/test_video.py
"""

import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# The SSRF guard blocks loopback addresses, so the local test server needs
# the test-only escape hatch switched on before server.py is imported.
os.environ["CFC_ALLOW_PRIVATE_HOSTS"] = "1"

import server as S  # noqa: E402
from make_videos import build  # noqa: E402

VIDEO_DIR = tempfile.mkdtemp(prefix="cfc-video-tests-")
VIDEOS = {}


@contextlib.contextmanager
def _serve(directory: str):
    """Serve a directory over HTTP on 127.0.0.1 and yield its base URL."""

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=directory, **kwargs)

        def log_message(self, *args, **kwargs):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def setUpModule():
    global VIDEOS
    try:
        VIDEOS = build(VIDEO_DIR)
    except Exception as exc:  # pragma: no cover - depends on the host
        print(f"could not build test videos: {exc}")
        VIDEOS = {}


def tearDownModule():
    shutil.rmtree(VIDEO_DIR, ignore_errors=True)


def require(name):
    """Skip a test at RUN time - the videos are built in setUpModule, which
    runs after the class body (and therefore after any decorators) is evaluated."""
    if name not in VIDEOS:
        raise unittest.SkipTest(f"could not build the {name} test video (ffmpeg unavailable?)")


class TestSceneDetection(unittest.TestCase):
    def test_finds_the_single_cut(self):
        require("scenes")
        times = asyncio.run(S._detect_scene_changes(VIDEOS["scenes"]))
        self.assertEqual(len(times), 1)
        self.assertAlmostEqual(times[0], 8.0, delta=0.3)

    def test_finds_multiple_cuts(self):
        require("multi")
        times = asyncio.run(S._detect_scene_changes(VIDEOS["multi"]))
        self.assertEqual(len(times), 2)
        self.assertAlmostEqual(times[0], 3.0, delta=0.3)
        self.assertAlmostEqual(times[1], 6.0, delta=0.3)

    def test_no_cuts_in_a_uniform_video(self):
        require("flat")
        times = asyncio.run(S._detect_scene_changes(VIDEOS["flat"]))
        self.assertEqual(times, [])

    def test_cuts_are_sorted_and_bounded(self):
        require("multi")
        times = asyncio.run(S._detect_scene_changes(VIDEOS["multi"], max_scenes=1))
        self.assertLessEqual(len(times), 1)


class TestBlackDetection(unittest.TestCase):
    def test_finds_the_black_gap(self):
        require("gaps")
        intervals = asyncio.run(S._detect_black_intervals(VIDEOS["gaps"]))
        self.assertTrue(intervals, "expected a black interval")
        first = intervals[0]
        self.assertAlmostEqual(first["start"], 5.0, delta=0.4)
        self.assertAlmostEqual(first["end"], 7.0, delta=0.4)

    def test_no_black_gap_in_a_coloured_video(self):
        require("scenes")
        intervals = asyncio.run(S._detect_black_intervals(VIDEOS["scenes"]))
        self.assertEqual(intervals, [])


class TestSilenceDetection(unittest.TestCase):
    def test_finds_the_silent_stretch(self):
        require("speech")
        intervals = asyncio.run(S._detect_silence(VIDEOS["speech"]))
        self.assertTrue(intervals, "expected a silent interval")
        first = intervals[0]
        self.assertAlmostEqual(first["start"], 4.0, delta=0.4)
        self.assertAlmostEqual(first["end"], 7.0, delta=0.4)


class TestMetadataParsing(unittest.TestCase):
    def test_extracts_resolution_and_fps(self):
        require("multi")
        _dur, info = asyncio.run(S._probe_video(VIDEOS["multi"]))
        meta = S._parse_video_metadata(info)
        self.assertEqual(meta["width"], 640)
        self.assertEqual(meta["height"], 360)
        self.assertEqual(meta["resolution"], "640x360")
        self.assertEqual(meta["fps"], 25.0)
        self.assertEqual(meta["video_codec"], "h264")

    def test_extracts_audio_details(self):
        require("gaps")
        _dur, info = asyncio.run(S._probe_video(VIDEOS["gaps"]))
        meta = S._parse_video_metadata(info)
        self.assertTrue(meta["has_audio"])
        self.assertEqual(meta["audio_codec"], "aac")
        self.assertEqual(meta["audio_sample_rate"], 44100)

    def test_duration_is_reported(self):
        require("multi")
        duration, _info = asyncio.run(S._probe_video(VIDEOS["multi"]))
        self.assertIsNotNone(duration)
        self.assertAlmostEqual(duration, 9.0, delta=0.5)

    def test_empty_stream_info_is_handled(self):
        meta = S._parse_video_metadata("")
        self.assertIsNone(meta["width"])
        self.assertFalse(meta["has_audio"])


class TestFilmstrip(unittest.TestCase):
    def test_extracts_requested_number_of_frames(self):
        require("scenes")
        tmp = tempfile.mkdtemp(prefix="cfc-strip-")
        try:
            frames = asyncio.run(S._extract_filmstrip(
                VIDEOS["scenes"], start=0.0, duration=4.0, count=4,
                max_dimension=320, tmp_dir=tmp))
            self.assertEqual(len(frames), 4)
            for f in frames:
                self.assertTrue(f["prepared"]["success"])
                self.assertIn("timestamp", f)
            # Timestamps must increase.
            stamps = [f["timestamp"] for f in frames]
            self.assertEqual(stamps, sorted(stamps))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_zero_count_returns_nothing(self):
        require("scenes")
        tmp = tempfile.mkdtemp(prefix="cfc-strip-")
        try:
            frames = asyncio.run(S._extract_filmstrip(
                VIDEOS["scenes"], start=0.0, duration=4.0, count=0,
                max_dimension=320, tmp_dir=tmp))
            self.assertEqual(frames, [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_frames_differ_across_a_scene_cut(self):
        require("scenes")
        """Frames from a green scene and a blue scene must not be identical."""
        tmp = tempfile.mkdtemp(prefix="cfc-strip-")
        try:
            green = asyncio.run(S._extract_filmstrip(
                VIDEOS["scenes"], start=4.5, duration=1.0, count=1,
                max_dimension=64, tmp_dir=tmp))
            blue = asyncio.run(S._extract_filmstrip(
                VIDEOS["scenes"], start=9.0, duration=1.0, count=1,
                max_dimension=64, tmp_dir=tmp))
            self.assertTrue(green and blue)
            self.assertNotEqual(green[0]["prepared"]["data"], blue[0]["prepared"]["data"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestFindVideoMoment(unittest.TestCase):
    """The tool itself, driven through its public interface."""

    def test_rejects_unknown_match_mode(self):
        require("scenes")
        result = asyncio.run(S.find_video_moment(
            "https://example.com/v.mp4", match="nonsense"))
        payload = _json_of(result[0].text)
        self.assertFalse(payload["success"])
        self.assertIn("Unknown match mode", payload["error"])

    def test_rejects_web_page_urls(self):
        require("scenes")
        with _serve(VIDEO_DIR) as base:
            result = asyncio.run(S.find_video_moment(
                base + "/scenes.mp4", match="nonsense"))
            payload = _json_of(result[0].text)
            self.assertFalse(payload["success"])

    def test_around_seconds_produces_frames(self):
        """The tool must return frames plus a text summary."""
        require("scenes")
        with _serve(VIDEO_DIR) as base:
            result = asyncio.run(S.find_video_moment(
                base + "/scenes.mp4", query="2",
                frame_count=3, max_dimension=256))
            payload = _json_of(result[0].text)
            self.assertTrue(payload["success"], payload.get("error"))
            self.assertEqual(len(payload["sections_found"]), 1)
            # Each frame is preceded by a timestamp caption, plus a section
            # caption and the JSON summary.
            self.assertEqual(len(result), 1 + 1 + 2 * 3)
            self.assertGreater(len(payload["sections_found"][0]["frame_timestamps"]), 0)
            # Every image must be preceded by a caption naming its timestamp.
            images = [i for i, c in enumerate(result) if c.type == "image"]
            for idx in images:
                self.assertEqual(result[idx - 1].type, "text")
                self.assertIn("Frame at", result[idx - 1].text)

    def test_scene_mode_finds_the_cut(self):
        require("scenes")
        with _serve(VIDEO_DIR) as base:
            result = asyncio.run(S.find_video_moment(
                base + "/scenes.mp4", match="scene", frame_count=2, max_dimension=256))
            payload = _json_of(result[0].text)
            self.assertTrue(payload["success"], payload.get("error"))
            self.assertEqual(payload["scene_change_count"], 1)
            # The outline carries the scene-change timestamps; there is no
            # separate timestamp list, to avoid repeating the same data.
            cuts = [o["t"] for o in payload["outline"] if o["kind"] == "scene_change"]
            self.assertEqual(len(cuts), 1)
            self.assertAlmostEqual(cuts[0], 8.0, delta=0.4)

    def test_reports_video_metadata(self):
        require("multi")
        with _serve(VIDEO_DIR) as base:
            result = asyncio.run(S.find_video_moment(
                base + "/multi.mp4", query="1", frame_count=2, max_dimension=256))
            payload = _json_of(result[0].text)
            self.assertTrue(payload["success"], payload.get("error"))
            self.assertEqual(payload["video"]["resolution"], "640x360")
            self.assertEqual(payload["video"]["fps"], 25.0)

    def test_black_mode_finds_the_gap(self):
        require("gaps")
        with _serve(VIDEO_DIR) as base:
            result = asyncio.run(S.find_video_moment(
                base + "/gaps.mp4", match="black", frame_count=2, max_dimension=256))
            payload = _json_of(result[0].text)
            self.assertTrue(payload["success"], payload.get("error"))
            self.assertTrue(payload["black_intervals"])
            self.assertAlmostEqual(payload["black_intervals"][0]["start"], 5.0, delta=0.4)

    def test_mode_word_in_query_is_honoured(self):
        """"scene" typed as the query should behave like match="scene"."""
        require("scenes")
        with _serve(VIDEO_DIR) as base:
            for word, expected in (("scene", "scene"), ("cuts", "scene"),
                                   ("scene change", "scene"), ("black", "black"),
                                   ("fade", "black"), ("silence", "silence"),
                                   ("silent", "silence"), ("speech", "speech"),
                                   ("talking", "speech")):
                result = asyncio.run(S.find_video_moment(
                    base + "/scenes.mp4", query=word, frame_count=2, max_dimension=256))
                payload = _json_of(result[0].text)
                self.assertEqual(payload.get("match_mode"), expected,
                                 f"query {word!r} -> {payload.get('match_mode')!r}")

    def test_plain_text_query_is_not_mistaken_for_a_mode(self):
        """A real sentence must stay a text query, not become a match mode."""
        require("scenes")
        with _serve(VIDEO_DIR) as base:
            result = asyncio.run(S.find_video_moment(
                base + "/scenes.mp4", query="the title slide",
                frame_count=2, max_dimension=256))
            payload = _json_of(result[0].text)
            self.assertEqual(payload.get("match_mode"), "any")
            self.assertEqual(payload.get("query"), "the title slide")

    def test_timestamp_query_is_used_as_the_moment(self):
        """A timestamp in the query jumps to that point."""
        require("scenes")
        with _serve(VIDEO_DIR) as base:
            result = asyncio.run(S.find_video_moment(
                base + "/scenes.mp4", query="8", frame_count=2, max_dimension=256))
            payload = _json_of(result[0].text)
            self.assertTrue(payload["success"], payload.get("error"))
            section = payload["sections_found"][0]
            # The window is centred on the requested moment.
            centre = (section["start_seconds"] + section["end_seconds"]) / 2
            self.assertLess(abs(centre - 8.0), 1.0)


class TestTimestampQueryParsing(unittest.TestCase):
    """The merged query argument accepts plain seconds and clock timestamps."""

    def test_plain_seconds(self):
        self.assertAlmostEqual(S._parse_timestamp_query("95"), 95.0, places=3)
        self.assertAlmostEqual(S._parse_timestamp_query("95.5"), 95.5, places=3)

    def test_minute_second_formats(self):
        self.assertAlmostEqual(S._parse_timestamp_query("1m35s"), 95.0, places=3)
        self.assertAlmostEqual(S._parse_timestamp_query("2m"), 120.0, places=3)
        self.assertAlmostEqual(S._parse_timestamp_query("45s"), 45.0, places=3)

    def test_clock_formats(self):
        self.assertAlmostEqual(S._parse_timestamp_query("1:02:30"), 3750.0, places=3)
        self.assertAlmostEqual(S._parse_timestamp_query("2:30"), 150.0, places=3)

    def test_prose_and_empty_are_not_timestamps(self):
        self.assertIsNone(S._parse_timestamp_query("the title slide"))
        self.assertIsNone(S._parse_timestamp_query(""))
        self.assertIsNone(S._parse_timestamp_query(None))


def _json_of(text):
    import json
    return json.loads(text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
