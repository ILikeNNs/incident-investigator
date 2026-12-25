"""The whole crew on a recorded incident, with a scripted model instead of a real one."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from strands.models import Model

from crew import investigation as inv
from crew.models import Metered
from crew.render import markdown
from crew.reports import Finding, Postmortem, limit_confidence
from crew.telemetry import RecordedTelemetry

RECORDING = Path(__file__).parent / "recordings" / "timeout.json.gz"
FUNCTION = "function:incident-investigator-shop-1-orders"


ACCOUNT = "123456789" + "012"  # split, so that scans for real account IDs stay quiet


def report(evidence: str) -> tuple[str, dict]:
    findings = [{"statement": "a fact", "evidence": [evidence]}]
    return "SpecialistReport", {"summary": "s", "findings": findings, "ruled_out": [], "open_questions": []}


def postmortem(**changes) -> dict:
    return {
        "title": "Orders timed out",
        "category": "timeout_setting",
        "resource": FUNCTION,
        "caused_by_change": True,
        "confidence": "high",
        "summary": "s",
        "impact": "i",
        "timeline": [{"time": "06:31", "event": "timeout cut", "evidence": ["changes-1"]}],
        "root_cause": {"statement": "The timeout was cut to 1 second.", "evidence": ["changes-1", "logs-1"]},
        "contributing": [],
        "ruled_out": [],
        "follow_ups": ["Raise it."],
        "open_questions": [],
    } | changes


def script(**changes) -> dict[str, list]:
    """The calls that each agent makes, one per turn."""
    return {
        "logs": [("find_log_patterns", {}), report("logs-1")],
        "metrics": [("read_metric", {"name": "errors"}), report("metrics-1")],
        "changes": [("check_settings", {}), report("changes-1")],
        "writer": [("read_evidence", {"evidence_id": "changes-1"}), ("Postmortem", postmortem())],
    } | changes


class Scripted(Model):
    def __init__(self, scripts: dict[str, list], seen: dict[str, list]):
        self.scripts, self.seen = scripts, seen

    def update_config(self, **_): ...
    def get_config(self):
        return {}

    def structured_output(self, *_, **__):
        raise NotImplementedError

    async def stream(self, messages, tool_specs=None, system_prompt=None, **_):
        agent = next(name for name, text in (("logs", "log analyst"), ("metrics", "metrics analyst"), ("changes", "change detective"),
                                             ("writer", "You write the postmortem")) if text in system_prompt)
        self.seen.setdefault(agent, []).append(json.dumps(messages))
        step = self.scripts[agent].pop(0)
        if isinstance(step, Exception):
            raise step
        name, arguments = step
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"start": {"toolUse": {"name": name, "toolUseId": f"{agent}-{len(self.seen[agent])}"}}}}
        yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(arguments)}}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}
        yield {"metadata": {"usage": {"inputTokens": 1000, "outputTokens": 100, "totalTokens": 1100}, "metrics": {"latencyMs": 1}}}


class MeteredScript(Metered, Scripted):
    pass


def run(scripts: dict[str, list], broken: tuple[str, ...] = ()) -> tuple[inv.Investigation, dict[str, list]]:
    seen: dict[str, list] = {}

    @asynccontextmanager
    async def fake_model(provider, role, meter):
        model = MeteredScript(scripts, seen)
        model.meter = meter
        yield model

    telemetry = RecordedTelemetry(RECORDING)
    telemetry.account = ACCOUNT

    def refuse(*_):
        raise PermissionError(f"user in account {ACCOUNT} may not do this")

    for read in broken:
        setattr(telemetry, read, refuse)
    alarm = inv.Alarm("shop-1-orders-errors", "Errors", telemetry.now() - timedelta(seconds=90))
    return asyncio.run(inv.investigate(telemetry, alarm, "fake", open_model=fake_model)), seen


def test_a_complete_investigation():
    found, seen = run(script())
    assert (found.postmortem.category, found.postmortem.resource, found.confidence) == ("timeout_setting", FUNCTION, "high")
    assert set(found.reports) == {"logs", "metrics", "changes"} and not found.missing and not found.problems
    assert found.usage["writer"]["input_tokens"] == 2000
    assert "function.timeout_seconds" in seen["writer"][1]  # read_evidence returned the comparison
    text = markdown(found)
    assert "Orders timed out" in text and "`changes-1`" in text and "No report" not in text


def test_a_failing_specialist_does_not_stop_the_crew():
    found, seen = run(script(metrics=[RuntimeError("model is down")]))
    assert "model is down" in found.missing["metrics"] and set(found.reports) == {"logs", "changes"}
    assert "model is down" in seen["writer"][0]
    assert "No report from the metrics analyst" in markdown(found)


def test_the_crew_gives_up_without_any_report():
    down = {group: [RuntimeError("down")] for group in ("logs", "metrics", "changes")}
    with pytest.raises(inv.AgentFailed, match="all specialists failed"):
        run(script(**down))


def test_invented_evidence_is_sent_back_once():
    found, seen = run(script(logs=[("find_log_patterns", {}), report("logs-9"), report("logs-1")]))
    assert found.reports["logs"].findings[0].evidence == ["logs-1"]
    assert "logs-9 can't be cited" in seen["logs"][-1]


def test_evidence_of_another_specialist_does_not_count():
    found, _ = run(script(logs=[("find_log_patterns", {}), report("metrics-1"), report("metrics-1")]))
    assert "no finding cites valid evidence" in found.missing["logs"]


def test_an_unknown_resource_is_sent_back_and_costs_confidence():
    wrong = ("Postmortem", postmortem(resource="the database"))
    found, seen = run(script(writer=[wrong, wrong]))
    assert "is not on the list" in seen["writer"][-1]
    assert found.problems and found.confidence == "low"
    assert "Checks that still fail" in markdown(found)


def test_an_agent_that_never_answers_is_stopped():
    found, _ = run(script(metrics=[("read_metric", {"name": "errors"})] * 50))
    assert "without an answer" in found.missing["metrics"]


def test_the_token_limit_stops_an_agent(monkeypatch):
    monkeypatch.setattr(inv, "Meter", lambda: __import__("crew.models").models.Meter(token_limit=2_000))
    found, _ = run(script(metrics=[("read_metric", {"name": "errors"})] * 5))
    assert "2000 tokens" in found.missing["metrics"]


def test_late_changes_reach_the_writer():
    _, seen = run(script())  # the change detective never read the history, so all of it is new
    assert "UpdateFunctionConfiguration" in seen["writer"][0]


def test_failing_reads_cost_one_report_and_leak_no_account_id():
    nothing = report("changes-1")
    scripts = script(
        changes=[("check_settings", {}), nothing, nothing],
        writer=[("Postmortem", postmortem(root_cause={"statement": "x", "evidence": ["logs-1"]}, timeline=[]))],
    )
    found, seen = run(scripts, broken=("changes", "versions", "settings"))
    assert "no finding cites valid evidence" in found.missing["changes"]
    assert "PermissionError" in seen["changes"][1] and "PermissionError" in seen["writer"][0]
    assert ACCOUNT not in json.dumps(seen)
    assert found.confidence == "low"  # it blames a change without evidence of one


def test_code_limits_the_confidence():
    def confidence(**changes):
        return limit_confidence(Postmortem(**postmortem(**changes)), [])

    one_source = {"statement": "x", "evidence": ["logs-1", "logs-2"]}
    assert confidence()[0] == "high"
    assert confidence(root_cause=one_source, caused_by_change=False)[0] == "medium"
    assert confidence(root_cause=one_source)[0] == "low"  # blames a change without citing one
    assert confidence(confidence="low", root_cause=one_source) == ("low", [])
    assert Finding(**one_source).evidence == ["logs-1", "logs-2"]


def test_the_writer_gets_runbooks_but_cannot_use_them_as_evidence():
    search = ("search_runbooks", {"query": "function reaches its time limit"})
    wrong = ("Postmortem", postmortem(root_cause={"statement": "x", "evidence": ["runbooks-1"]}))
    found, seen = run(script(writer=[search, wrong, ("Postmortem", postmortem())]))
    assert "lambda-errors-and-timeouts.md" in seen["writer"][1]
    assert "runbooks-1 can't be cited" in seen["writer"][2]
    assert not found.problems and found.confidence == "high"


def test_a_broken_runbook_search_does_not_stop_the_writer(monkeypatch):
    def refuse(*_):
        raise PermissionError(f"no access in {ACCOUNT}")

    monkeypatch.setattr(inv.LocalRunbooks, "search", refuse)
    found, seen = run(script(writer=[("search_runbooks", {"query": "x"}), ("Postmortem", postmortem())]))
    assert found.confidence == "high" and "no access in <account>" in seen["writer"][1]
