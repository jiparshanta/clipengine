import json
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest

from clipengine.webui import list_briefs, make_server, windows_path_to_wsl


def test_windows_path_to_wsl():
    assert windows_path_to_wsl(r"C:\Users\prash\Videos\a.mp4") == "/mnt/c/Users/prash/Videos/a.mp4"
    assert windows_path_to_wsl("https://www.youtube.com/watch?v=abc") == "https://www.youtube.com/watch?v=abc"
    assert windows_path_to_wsl("/home/prash/v.mp4") == "/home/prash/v.mp4"


@pytest.fixture
def ui(tmp_path):
    briefs = tmp_path / "briefs"
    briefs.mkdir()
    (briefs / "demo-replit-podcast.yaml").write_text("campaign:\n  name: Replit demo\n")
    (briefs / "founder-podcast-b2b.yaml").write_text("campaign:\n  name: Founder B2B\n")
    out = tmp_path / "out"
    run = out / "sample-run-20261122"
    run.mkdir(parents=True)
    (run / "review.html").write_text("<html>review</html>")
    (run / "scores.json").write_text(json.dumps({
        "title": "Sample episode", "campaign": "Replit demo",
        "created": "2026-11-22T12:00:00", "clips": [{"compliance": {"status": "PASS"}}],
    }))
    stub = tmp_path / "clipengine-stub"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    from clipengine.webui import STATIC
    srv = make_server(port=0, repo=tmp_path, briefs=briefs, out=out, launcher=stub, static=STATIC)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    port = srv.server_address[1]
    try:
        yield {"port": port, "out": out, "briefs": briefs}
    finally:
        srv.shutdown()
        srv.server_close()


def _get(port, path, method="GET", body=None, headers=None):
    c = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        kw = {} if headers is None else {"headers": headers}
        if body is not None:
            c.request(method, path, body=body, headers={"Content-Type": "application/json", **(headers or {})})
        else:
            c.request(method, path, **kw)
        r = c.getresponse()
        raw = r.read()
        return r.status, r.getheader("Content-Type"), raw
    finally:
        c.close()


def test_server_starts_and_lists_briefs(ui):
    status, ctype, raw = _get(ui["port"], "/")
    assert status == 200
    assert b"Make Clips" in raw
    status, ctype, raw = _get(ui["port"], "/api/briefs")
    assert status == 200
    data = json.loads(raw)
    ids = [b["id"] for b in data["briefs"]]
    assert "demo-replit-podcast.yaml" in ids
    assert "founder-podcast-b2b.yaml" in ids
    names = {b["id"]: b["name"] for b in data["briefs"]}
    assert names["demo-replit-podcast.yaml"] == "Replit demo"


def test_lists_runs_and_serves_review(ui):
    status, _, raw = _get(ui["port"], "/api/runs")
    assert status == 200
    runs = json.loads(raw)["runs"]
    assert runs[0]["id"] == "sample-run-20261122"
    assert runs[0]["title"] == "Sample episode"
    assert runs[0]["review"] == "/runs/sample-run-20261122/review.html"
    status, _, raw = _get(ui["port"], "/runs/sample-run-20261122/review.html")
    assert status == 200 and b"review" in raw
    status, _, _ = _get(ui["port"], "/runs/../scores.json")
    assert status == 404


def test_list_briefs_helper(tmp_path):
    (tmp_path / "a.yaml").write_text("campaign:\n  name: Alpha\n")
    assert list_briefs(tmp_path)[0]["name"] == "Alpha"
    assert list_briefs(tmp_path / "missing") == []


def test_pick_requires_run(ui):
    status, _, raw = _get(ui["port"], "/api/pick", method="POST", body='{"rank":1,"title":"x"}')
    assert status == 400
    assert b"review page" in raw
