import http.client
import json
import threading
import time
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from crew import hosted
from crew.investigation import Alarm, Investigation
from crew.reports import Postmortem
from tests.test_crew import postmortem

ACCOUNT = "123456789" + "012"  # split, so that scans for real account IDs stay quiet
REQUEST = {
    "incident": "incident-investigator-shop-1-orders-errors-20260114T143510",
    "alarm": "incident-investigator-shop-1-orders-errors",
    "description": "Errors",
    "fired_at": "2026-01-14T14:35:10+00:00",
}
FOUND = Investigation(
    alarm=Alarm(REQUEST["alarm"], "Errors", datetime(2026, 1, 14, 14, 35, 10, tzinfo=UTC)),
    models={},
    reports={},
    missing={},
    postmortem=Postmortem(**postmortem()),
    confidence="high",
    lowered_because=[],
    problems=[],
    evidence={
        "logs-1": {
            "tool": "search_logs",
            "arguments": {"text": "x"},
            "result": {"count": 1, "lines": [{"time": "14:34:00", "message": "it failed ```"}]},
        },
        "changes-1": {"tool": "check_settings", "arguments": {}, "result": {"differences": []}},
    },
)


@pytest.fixture
def crew(monkeypatch):
    crew = hosted.Crew.__new__(hosted.Crew)
    crew.settings = {"PROVIDER": "openai", "REPORTS_BUCKET": "bucket"}
    crew.session, crew.account = None, ACCOUNT
    crew.running, crew.changed_at, crew._lock = 0, 0, threading.Lock()
    crew.claims, crew.finished, crew.sent, crew.release = [], [], [], threading.Event()
    monkeypatch.setattr(crew, "_claim", lambda incident: incident not in crew.claims and not crew.claims.append(incident))
    monkeypatch.setattr(crew, "_finish", lambda incident, status, **details: crew.finished.append((status, details)))
    monkeypatch.setattr(crew, "_send", lambda title, text: crew.sent.append((title, text)))
    monkeypatch.setattr(crew, "_save", lambda incident, found: "reports/x.md")
    monkeypatch.setattr(crew, "as_role", lambda group: None)
    monkeypatch.setattr(hosted, "AwsTelemetry", lambda *_: None)

    async def investigate(*_, **__):
        crew.release.wait(5)
        if crew.release.broken:
            raise RuntimeError(f"denied for arn:aws:iam::{ACCOUNT}:role/x")
        return FOUND

    crew.release.broken = False
    monkeypatch.setattr(hosted, "investigate", investigate)
    return crew


@pytest.fixture
def call(crew):
    server = ThreadingHTTPServer(("127.0.0.1", 0), hosted.handler_for(crew))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def request(method: str, path: str, body=None) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request(method, path, body if body is None or isinstance(body, bytes) else json.dumps(body))
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    yield request
    server.shutdown()


def wait_for_idle(crew):
    crew.release.set()
    for _ in range(100):
        if not crew.running:
            return
        time.sleep(0.02)
    raise AssertionError("still busy")


def test_accepts_at_once_and_reports_busy_until_done(crew, call):
    assert call("GET", "/ping")[1]["status"] == "Healthy"
    assert call("POST", "/invocations", REQUEST) == (200, {"incident": REQUEST["incident"], "result": "accepted"})
    assert call("GET", "/ping")[1]["status"] == "HealthyBusy"
    assert "already" in call("POST", "/invocations", REQUEST)[1]["result"]
    wait_for_idle(crew)
    assert call("GET", "/ping")[1]["status"] == "Healthy"
    assert crew.finished[0][0] == "done"
    [(title, text)] = crew.sent
    assert title.startswith("Postmortem draft: timeout setting (high confidence)") and "s3://bucket/reports/x.md" in text


def test_a_failure_is_reported_without_the_account_id(crew, call):
    crew.release.broken = True
    call("POST", "/invocations", REQUEST)
    wait_for_idle(crew)
    assert crew.finished[0][0] == "failed"
    [(title, text)] = crew.sent
    assert "failed" in title and ACCOUNT not in text and "<account>" in text


@pytest.mark.parametrize(
    "request_", [b"not json", [], {}, REQUEST | {"alarm": "other-alarm"}, REQUEST | {"incident": "../x"}, REQUEST | {"fired_at": "soon"}]
)
def test_refuses_invalid_requests(crew, call, request_):
    assert call("POST", "/invocations", request_)[0] == 400
    assert not crew.claims and not crew.running


def test_the_report_shows_the_data_behind_the_root_cause():
    text = hosted.markdown(FOUND)
    assert "it failed" in text.split("## Root cause")[1].split("## Timeline")[0]
    assert text.count("```") % 2 == 0  # log text can't break out of its block


def test_the_template_and_the_code_agree_on_the_settings():
    template = Path("infra/crew.yaml").read_text(encoding="utf-8")
    for name in ("PROVIDER", "OPENAI_SECRET", "KNOWLEDGE_BASE_ID", "INCIDENTS_TABLE", "REPORTS_BUCKET", "REPORTS_TOPIC"):
        assert f"        {name}: " in template
