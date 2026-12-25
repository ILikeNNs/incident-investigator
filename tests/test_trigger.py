import importlib.util
import json
from pathlib import Path

import boto3
import pytest


class Conflict(Exception):
    pass


class Table:
    """Just enough of DynamoDB for the trigger's three conditions."""

    class meta:
        class client:
            class exceptions:
                ConditionalCheckFailedException = Conflict

    def __init__(self):
        self.items = {}

    def put_item(self, Item, ConditionExpression, ExpressionAttributeValues=None, **_):
        old = self.items.get(Item["id"])
        if old and "until" not in ConditionExpression:
            raise Conflict
        if old and not (old["until"] < ExpressionAttributeValues[":now"] or old["incident"] == ExpressionAttributeValues[":incident"]):
            raise Conflict
        self.items[Item["id"]] = Item

    def get_item(self, Key, **_):
        return {"Item": self.items[Key["id"]]}

    def update_item(self, Key, ExpressionAttributeValues, **_):
        self.items[Key["id"]]["status"] = ExpressionAttributeValues[":status"]


class AgentCore:
    def __init__(self):
        self.calls, self.fail = [], False

    def invoke_agent_runtime(self, **call):
        if self.fail:
            raise ConnectionError("not reachable")
        self.calls.append(call)


@pytest.fixture
def trigger(monkeypatch):
    for name, value in {"INCIDENTS_TABLE": "t", "RUNTIME_ARN": "arn", "AWS_DEFAULT_REGION": "eu-west-1"}.items():
        monkeypatch.setenv(name, value)
    table, agentcore = Table(), AgentCore()
    monkeypatch.setattr(boto3, "resource", lambda _: type("R", (), {"Table": lambda self, name: table})())
    monkeypatch.setattr(boto3, "client", lambda _: agentcore)
    spec = importlib.util.spec_from_file_location("trigger_app", Path("trigger/app.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def event(time: str = "2026-01-14T14:35:10.123+0000", alarm: str = "incident-investigator-shop-1-orders-errors") -> dict:
    return {"detail": {"alarmName": alarm, "state": {"value": "ALARM", "timestamp": time}, "configuration": {"description": "Errors"}}}


def test_an_alarm_starts_one_investigation(trigger):
    assert trigger.handler(event(), None)["result"] == "started"
    [call] = trigger.agentcore.calls
    assert len(call["runtimeSessionId"]) >= 33
    payload = json.loads(call["payload"])
    assert payload["incident"] == "incident-investigator-shop-1-orders-errors-20260114T143510" and payload["description"] == "Errors"


def test_a_repeated_event_is_ignored_once_the_crew_has_it(trigger):
    incident = trigger.handler(event(), None)["incident"]
    trigger.incidents.items[incident]["status"] = "running"  # set by the crew
    assert "ignored" in trigger.handler(event(), None)["result"]
    assert len(trigger.agentcore.calls) == 1


def test_a_failed_start_is_raised_and_can_be_retried(trigger):
    trigger.agentcore.fail = True
    with pytest.raises(ConnectionError):
        trigger.handler(event(), None)
    trigger.agentcore.fail = False
    assert trigger.handler(event(), None)["result"] == "started"


def test_a_flapping_alarm_pays_once(trigger, monkeypatch):
    trigger.handler(event(), None)
    second = trigger.handler(event("2026-01-14T14:40:00.000+0000"), None)
    assert "skipped" in second["result"] and trigger.incidents.items[second["incident"]]["status"] == "skipped"
    assert trigger.handler(event(alarm="incident-investigator-shop-2-orders-errors"), None)["result"] == "started"
    later = trigger.time.time() + trigger.COOLDOWN_SECONDS + 1
    monkeypatch.setattr(trigger.time, "time", lambda: later)
    assert trigger.handler(event("2026-01-14T15:20:00.000+0000"), None)["result"] == "started"
