"""Offline regressions for video viewer fallback extraction and repeated-failure circuit-breaker."""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("muse_engine_viewer_test", ROOT / "engine.py")
engine_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine_module)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


# 1. Viewer fallback: when <video> metadata never loads within 25s, fall back to raw <video> src without closing dialog
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    closed = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._close_viewer = lambda: closed.append(clock.now)

    def js_with_fallback(script):
        if "map(function(v)" in script:
            return "[]"
        if "no-poster" in script:
            return "clicked"
        if "v.videoWidth>0" in script:
            return "null"
        if "var found=null" in script:
            return json.dumps({"src": "blob:https://muse.ai/slow-video-mp4", "w": 0, "h": 0})
        raise AssertionError(f"unexpected script: {script[:80]}")

    e.page = SimpleNamespace(js=js_with_fallback)
    with patch.object(engine_module, "time", clock):
        res = e._open_video_viewer("blob:https://muse.ai/poster-img", timeout=5.0)
    assert res == {"src": "blob:https://muse.ai/slow-video-mp4", "w": 0, "h": 0}, res
    assert closed == [], "Dialog must remain open so extract_bytes can fetch the video before finally closes it"
print("PASS: viewer falls back to unready <video> src instead of discarding finished video")


# 2. Viewer truly empty: closes dialog and returns None
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    closed = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._close_viewer = lambda: closed.append(clock.now)

    def js_empty(script):
        if "map(function(v)" in script:
            return "[]"
        if "no-poster" in script:
            return "clicked"
        return "null"

    e.page = SimpleNamespace(js=js_empty)
    with patch.object(engine_module, "time", clock):
        res = e._open_video_viewer("blob:https://muse.ai/poster-img", timeout=5.0)
    assert res is None, res
    assert len(closed) == 1
print("PASS: empty viewer still closes dialog and returns None")


# 3. Circuit-breaker: 4 consecutive viewer failures for the same poster raise retryable MuseGenerationError fast (not 1800s!)
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    dumps = []
    viewer_calls = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._scroll_bottom = lambda: None
    e._debug_dump = lambda tag: dumps.append(tag)
    e.page = SimpleNamespace(js=lambda _: json.dumps({
        "cnt": 1,
        "txt": "做好了：16:9 横屏、1920×1080、严格 15.000 秒",
        "stop": False,
        "tail": "",
        "path": "/thread/123",
    }))
    e.attachments = lambda: [{
        "tid": "hatch-chat-attachment-presentation-video",
        "src": "blob:https://muse.ai/poster-stuck",
        "vSrc": "",
        "hasVideo": False,
        "w": 1920,
        "h": 1080,
        "videoWrapper": True,
    }]

    def stuck_viewer(_poster):
        viewer_calls.append(clock.now)
        clock.sleep(25.0)
        return None

    e._open_video_viewer = stuck_viewer
    with patch.object(engine_module, "time", clock):
        try:
            e._wait_attachment("", 1800, "video")
        except engine_module.MuseGenerationError as exc:
            assert type(exc) is engine_module.MuseGenerationError, type(exc)
            assert "连续 4 次" in str(exc), str(exc)
            assert len(viewer_calls) == 4, len(viewer_calls)
            assert clock.now < 200.0, f"Expected circuit-breaker under 200s, took {clock.now}s"
            assert dumps == ["viewer-fail"], dumps
        else:
            raise AssertionError("Stuck video viewer waited for full 1800s timeout instead of breaking after 4 attempts")
print("PASS: stuck video viewer breaks after 4 failures (~160s) with retryable MuseGenerationError instead of hanging 1800s")


# 4. Real CDP mouse click fallback when JS .click() fails to open any dialog/lightbox container
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    sent_events = []
    closed = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._close_viewer = lambda: closed.append(clock.now)

    def js_needs_real_click(script):
        if "map(function(v)" in script:
            return "[]"
        if "no-poster" in script:
            return json.dumps({"state": "clicked", "x": 412.5, "y": 530.0})
        if script == engine_module.MuseEngine._DIALOG_OPEN_JS:
            return bool(sent_events)
        if "v.videoWidth>0" in script:
            if len(sent_events) >= 2:
                return json.dumps({"src": "blob:https://muse.ai/lightbox-vid", "w": 720, "h": 1280, "area": 921600, "dur": 18.0})
            return "null"
        return "null"

    e.page = SimpleNamespace(
        js=js_needs_real_click,
        send=lambda method, params: sent_events.append((method, params)),
    )
    with patch.object(engine_module, "time", clock):
        res = e._open_video_viewer("blob:https://muse.ai/poster-img", timeout=10.0)
    assert res and res["src"] == "blob:https://muse.ai/lightbox-vid", res
    assert [m for m, _ in sent_events] == ["Input.dispatchMouseEvent", "Input.dispatchMouseEvent"], sent_events
    assert [p["type"] for _, p in sent_events] == ["mousePressed", "mouseReleased"], sent_events
    assert closed == [], closed
print("PASS: viewer dispatches real CDP mouse click when JS click does not open lightbox")


# 5. Pre-close viewer diagnostics are captured before _close_viewer() and included in debug-viewer-fail.json
with tempfile.TemporaryDirectory() as profile:
    clock = FakeClock()
    events = []
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, data_dir=profile))
    e._close_viewer = lambda: events.append("close")

    def js_diag(script):
        if "viewerVideos" in script:
            events.append("diag")
            return json.dumps({
                "containers": 1,
                "viewerVideos": [{"src": "", "w": 0, "h": 0, "dur": None, "rs": 0, "ns": 3, "err": 4}],
                "allVideos": [],
                "viewerButtons": ["Download", "Close"],
                "viewerText": "media-generation-dragon-af1.mp4",
            })
        if "map(function(v)" in script:
            return "[]"
        if "no-poster" in script:
            return json.dumps({"state": "clicked", "x": 100, "y": 200})
        if "agentHtml" in script:
            return json.dumps({"atts": [], "buttons": [], "agentHtml": "", "dialogs": 0, "tail": ""})
        return "null"

    e.page = SimpleNamespace(js=js_diag)
    with patch.object(engine_module, "time", clock):
        res = e._open_video_viewer("blob:https://muse.ai/poster-img", timeout=2.0)
    assert res is None
    assert events == ["diag", "close"], f"Diagnostic snapshot must run BEFORE _close_viewer(): {events}"
    e._debug_dump("viewer-fail")
    dumped = json.loads((Path(profile) / "debug-viewer-fail.json").read_text(encoding="utf-8"))
    assert dumped["viewerDiag"]["containers"] == 1, dumped
    assert dumped["viewerDiag"]["viewerButtons"] == ["Download", "Close"], dumped
print("PASS: pre-close viewer diagnostics captured before closing and written into debug-viewer-fail.json")


# 6. Lightbox container selector parity across all viewer JS snippets
for name in ("_VIEWER_VIDEO_JS", "_VIEWER_VIDEO_FALLBACK_JS", "_DIALOG_VIDEO_SRCS_JS",
             "_CLOSE_VIEWER_BTN_JS", "_DIALOG_OPEN_JS", "_VIEWER_DIAG_JS"):
    val = getattr(engine_module.MuseEngine, name)
    assert "data-hatch-media-lightbox" in val, f"{name} missing data-hatch-media-lightbox"
assert "staleAll" in engine_module.MuseEngine._VIEWER_VIDEO_FALLBACK_JS
print("PASS: all viewer JS selectors include [data-hatch-media-lightbox] and new-page-video fallback")
