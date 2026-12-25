"""The tools on recordings of real faults, without AWS."""

import gzip
import re
from pathlib import Path

import pytest

from crew.telemetry import RecordedTelemetry
from crew.tools import Toolbox

RECORDINGS = Path(__file__).parent / "recordings"


def tools(name: str) -> Toolbox:
    return Toolbox(RecordedTelemetry(RECORDINGS / f"{name}.json.gz"))


def test_code_defect():
    box = tools("code-defect")
    worst = box.find_log_patterns()["patterns"][0]
    assert "KeyError: 'discount_code'" in worst["example"] and worst["count"] >= 5
    assert max(box.read_metric("errors")["values"].values()) >= 5
    newest = box.list_deployments()["versions"][0]
    assert newest["live"] and newest["changed"] == ["code"]
    assert box.check_settings()["differences"] == []


def test_timeout():
    box = tools("timeout")
    assert any("Status: timeout" in pattern["example"] for pattern in box.find_log_patterns()["patterns"])
    assert box.check_settings()["differences"] == [{"setting": "function.timeout_seconds", "expected": 10, "current": 1}]


def test_payment_down():
    box = tools("payment-down")
    assert any('"provider_status": 503' in pattern["example"] for pattern in box.find_log_patterns()["patterns"])
    assert max(box.read_metric("payment_failures")["values"].values()) >= 5
    assert box.check_settings()["differences"] == []
    newest = box.list_deployments()["versions"][0]  # the harmless release before the outage
    assert newest["live"] and newest["changed"] == ["code"]


@pytest.mark.parametrize("path", sorted(RECORDINGS.glob("*.json.gz")), ids=lambda path: path.name)
def test_recordings_hold_no_private_data(path):
    text = gzip.decompress(path.read_bytes()).decode()
    assert not re.search(r"arn:aws[\w-]*:[\w-]*:[\w-]*:\d{12}:", text)
    assert not re.search(r"\b(AKIA|ASIA)[A-Z0-9]{12,}|[\w.+-]+@[\w-]+\.[a-z]{2,}", text)
    assert not re.search(r"\b(?!0\.0\.0\.0|127\.)\d{1,3}(\.\d{1,3}){3}\b", text)
