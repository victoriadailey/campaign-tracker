"""Content Calendar plumbing: plan file → data.js snapshot, bundle inlining, and
the JS logic/function suites (run via Node or macOS JavaScript when available)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.viewer import refresh
from app.viewer.render import _emit

ROOT = Path(__file__).resolve().parents[2]


def test_plan_file_is_valid_and_empty_by_default_shape():
    plan = json.loads((ROOT / "config" / "content_calendar.json").read_text())
    assert plan["version"] == 1 and isinstance(plan["deliverables"], list)


def test_build_content_calendar_has_plan_and_episode_refs(tmp_path, monkeypatch):
    f = tmp_path / "plan.json"
    f.write_text(json.dumps({"version": 1, "deliverables": [{"id": "d1", "campaignId": "x", "title": "T", "instances": []}]}))
    monkeypatch.setattr(refresh, "CONTENT_CALENDAR_PATH", f)
    cfg = {"campaigns": [
        {"id": "x", "episodes": [{"id": "ep1", "n": "Ep. 01", "title": "One"}, {"title": "no id → skipped"}]},
        {"id": "y"},
    ]}
    out = refresh.build_content_calendar(cfg)
    assert out["plan"]["deliverables"][0]["id"] == "d1"
    assert out["refs"]["x"]["episodes"] == [{"id": "ep1", "n": "Ep. 01", "title": "One"}]
    assert out["refs"]["y"]["episodes"] == []


def test_corrupt_plan_file_does_not_break_refresh(tmp_path, monkeypatch):
    f = tmp_path / "plan.json"
    f.write_text("{ not json")
    monkeypatch.setattr(refresh, "CONTENT_CALENDAR_PATH", f)
    out = refresh.build_content_calendar({"campaigns": []})
    assert out["plan"] == {"version": 1, "deliverables": []}


def test_content_calendar_emitted_verbatim_camelcase():
    js = _emit("CONTENT_CALENDAR", {"plan": {"version": 1, "deliverables": [{"campaignId": "state_street", "episodeId": None}]}, "refs": {"state_street": {"episodes": []}}})
    assert js.startswith("window.CONTENT_CALENDAR = ")
    assert '"campaignId"' in js and '"state_street"' in js      # no snake→camel mangling of keys


def test_bundle_inlines_calendar_ops(tmp_path):
    from app.viewer import bundle
    out = tmp_path / "standalone.html"
    bundle.build_standalone(bundle.VIEWER_DIR / "index.html", out)
    html = out.read_text()
    assert 'src="calendar-ops.js"' not in html and "window.CalendarOps" in html or "root.CalendarOps" in html
    assert "function ContentCalendar(" in html
    assert re.search(r"https://unpkg\.com/react@", html)          # CDN scripts untouched


@pytest.mark.skipif(not (shutil.which("node") or shutil.which("osascript")), reason="needs node or macOS osascript")
@pytest.mark.parametrize("suite", ["calendar-ops.test.js", "calendar-function.test.js"])
def test_js_suites(suite):
    path = f"tests/calendar/{suite}"
    cmd = ["node", "--test", path] if shutil.which("node") else ["osascript", "-l", "JavaScript", path]
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=120)
    out = r.stdout + r.stderr
    assert "FAIL" not in out and r.returncode == 0, out[-2000:]
