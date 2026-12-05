"""Regression tests for:

- AI chunking covering the whole Python file (module-level code, decorators);
- Full audits of small files keeping every static-analysis category;
- synchronous audit endpoints counting toward MAX_CONCURRENT_AUDITS and not
  blocking the event loop;
- one version number everywhere.
"""
import asyncio
import io
import json
import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient

from backend.app.schemas.code_file import AuditResultResponse
from backend.app.services import db, job_store
from src.agents.manager import ManagerAgent
from src.config import Config
from src.graph import finalize_node, static_node
from src.version import __version__


# --- chunking covers the whole file ------------------------------------------

def _large_module() -> str:
    functions = "\n\n".join(
        f"def f{i}():\n" + "    value = 'x' * 100\n" * 30 + "    return value\n" for i in range(6)
    )
    return (
        "#!/usr/bin/env python\n"
        "import os\n"
        'SECRET_KEY = "hardcoded-secret-value"\n\n'
        f"{functions}\n\n"
        '@app.route("/run")\n'
        "def run():\n"
        '    return "ok"\n\n'
        'if __name__ == "__main__":\n'
        "    os.system(input())\n"
    )


def test_large_python_file_chunks_include_module_level_code_and_decorators():
    code = _large_module()
    assert len(code) > ManagerAgent.CHUNK_CHARS
    chunks, total = ManagerAgent().split_code_with_stats(code)
    assert total == len(chunks) > 1
    joined = "\n".join(chunks)
    for needle in ("#!/usr/bin/env python", 'SECRET_KEY = "hardcoded-secret-value"',
                   '@app.route("/run")', "os.system(input())"):
        assert needle in joined


def test_top_level_pieces_cover_every_non_blank_line_once():
    code = _large_module()
    pieces = ManagerAgent._top_level_pieces(code)
    piece_lines = [line for piece in pieces for line in piece.splitlines() if line.strip()]
    source_lines = [line for line in code.splitlines() if line.strip()]
    assert piece_lines == source_lines


def test_decorator_stays_with_its_function():
    code = "import functools\n\n@functools.lru_cache\ndef cached():\n    return 1\n"
    pieces = ManagerAgent._top_level_pieces(code)
    assert pieces == ["import functools", "@functools.lru_cache\ndef cached():\n    return 1"]


def test_unparsable_python_falls_back_to_line_chunks():
    code = "def broken(:\n" + "x = 1\n" * 1000
    assert ManagerAgent._top_level_pieces(code) == []
    chunks = ManagerAgent().split_code(code)
    assert chunks and all(len(c) <= ManagerAgent.CHUNK_CHARS for c in chunks)


# --- small files in a Full audit ---------------------------------------------

SMALL_FILE = "import os\ntry:\n    x = 1\nexcept:\n    pass\n"


def _state(depth: str, ai: bool = True) -> dict:
    # A small file: the planner only runs the Security agent with AI.
    return {
        "original_code": SMALL_FILE,
        "file_path": "small.py",
        "depth": depth,
        "execution_plan": {"agents": ["security"], "ai": ai},
        "static_findings": [],
        "security_analysis": [],
        "performance_analysis": [],
        "quality_analysis": [],
        "final_report": "",
    }


def test_full_audit_of_small_file_keeps_quality_static_findings():
    findings = static_node(_state("full"))["static_findings"]
    assert {"F401", "E722"} <= {f["rule_id"] for f in findings if f["agent"] == "quality"}


def test_quick_audit_still_reports_security_only():
    findings = static_node(_state("quick"))["static_findings"]
    assert findings and {f["agent"] for f in findings} == {"security"}


def test_full_audit_of_small_file_is_not_described_as_quick_scan():
    state = _state("full")
    state["static_findings"] = static_node(state)["static_findings"]
    report = json.loads(finalize_node(state)["final_report"])
    assert "Quick" not in report["Executive Summary"]
    assert "Small input" in report["Executive Summary"]


def test_quick_audit_summary_unchanged():
    report = json.loads(finalize_node(_state("quick"))["final_report"])
    assert report["Executive Summary"].startswith("Quick security scan")


# --- synchronous audits and the concurrency cap -------------------------------

@pytest.fixture
def client(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="auditor_limits_")
    monkeypatch.setattr(Config, "AUDIT_DB_PATH", os.path.join(tmp, "audit.db"))
    db._initialized = False
    job_store.jobs.clear()
    from backend.app.routers import auth as auth_router
    auth_router.audit_limiter.reset()
    monkeypatch.setattr("src.llm.warm_up_model", lambda: None)
    from backend.app.main import app

    with TestClient(app) as c:
        yield c
    job_store.jobs.clear()
    db._initialized = False


def test_sync_audit_counts_as_running():
    assert job_store.running_audit_count() == 0
    with job_store.track_sync_audit():
        assert job_store.running_audit_count() == 1
        with job_store.track_sync_audit():
            assert job_store.running_audit_count() == 2
    assert job_store.running_audit_count() == 0


def test_sync_audit_released_on_error():
    with pytest.raises(RuntimeError):
        with job_store.track_sync_audit():
            raise RuntimeError("boom")
    assert job_store.running_audit_count() == 0


def test_running_sync_audit_blocks_new_audits_over_the_cap(client, monkeypatch):
    monkeypatch.setattr(Config, "MAX_CONCURRENT_AUDITS", 1)
    with job_store.track_sync_audit():
        resp = client.post("/audit/stream", json={"input_type": "paste", "code": "print('hello world')"})
    assert resp.status_code == 429 and "already running" in resp.json()["detail"]


def test_upload_audit_runs_off_the_event_loop_and_is_counted(client, monkeypatch):
    seen = {}

    def fake_run(code_files):
        try:
            asyncio.get_running_loop()
            seen["on_event_loop"] = True
        except RuntimeError:
            seen["on_event_loop"] = False
        seen["thread"] = threading.current_thread().name
        seen["running"] = job_store.running_audit_count()
        return AuditResultResponse(total_files=len(code_files), results=[])

    monkeypatch.setattr("backend.app.routers.audit.run_audit_on_files", fake_run)
    resp = client.post(
        "/audit/upload",
        files=[("files", ("a.py", io.BytesIO(b"print('hello world, this is enough code')\n"), "text/x-python"))],
    )
    assert resp.status_code == 200, resp.text
    assert seen["on_event_loop"] is False
    assert seen["running"] == 1
    assert job_store.running_audit_count() == 0


# --- one version number --------------------------------------------------------

def test_api_and_sarif_report_the_app_version(client):
    from src.sarif import to_sarif

    assert client.get("/openapi.json").json()["info"]["version"] == __version__
    assert to_sarif([])["runs"][0]["tool"]["driver"]["version"] == __version__
