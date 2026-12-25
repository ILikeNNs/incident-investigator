"""One investigation: three specialists at the same time, then the postmortem writer."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from strands import Agent, tool

from crew import prompts
from crew.models import MODELS, Meter, open_model
from crew.reports import (
    Confidence,
    Postmortem,
    SpecialistReport,
    drop_unproven,
    known_resources,
    limit_confidence,
    postmortem_problems,
    report_problems,
)
from crew.runbooks import LocalRunbooks, Runbooks
from crew.telemetry import Telemetry, redact
from crew.tools import Toolbox

MAX_TURNS = 12
AGENT_SECONDS = 240


@dataclass(frozen=True)
class Alarm:
    name: str
    description: str
    fired_at: datetime


@dataclass
class Investigation:
    alarm: Alarm
    models: dict[str, str]
    reports: dict[str, SpecialistReport]
    missing: dict[str, str]  # specialist: why there is no report
    postmortem: Postmortem
    confidence: Confidence  # after the limits that code sets
    lowered_because: list[str]
    problems: list[str]  # what was still wrong after the correction
    evidence: dict[str, dict[str, Any]]
    usage: dict[str, dict[str, int]] = field(default_factory=dict)


class AgentFailed(RuntimeError):
    pass


async def investigate(
    telemetry: Telemetry, alarm: Alarm, provider: str, *, runbooks: Runbooks | None = None, open_model=open_model
) -> Investigation:
    toolbox = Toolbox(telemetry, runbooks or LocalRunbooks())
    resources = known_resources(telemetry.shop, await asyncio.to_thread(_any_settings, telemetry))
    situation = _situation(alarm, telemetry, resources)
    meters = {name: Meter() for name in (*prompts.SPECIALISTS, "writer")}
    tools = {
        "logs": [toolbox.find_log_patterns, toolbox.search_logs],
        "metrics": [toolbox.read_metric],
        "changes": [toolbox.list_changes, toolbox.list_deployments, toolbox.check_settings],
    }

    async def specialist(group: str) -> SpecialistReport:
        async with asyncio.timeout(AGENT_SECONDS), open_model(provider, "specialists", meters[group]) as model:
            report, problems = await _ask(
                Agent(
                    name=group,
                    model=model,
                    tools=[tool(_safe(function, telemetry.account)) for function in tools[group]],
                    system_prompt=prompts.SPECIALISTS[group],
                    callback_handler=None,
                ),
                situation,
                SpecialistReport,
                lambda report: report_problems(report, toolbox.evidence, group),
            )
        if problems:
            own = {evidence_id for evidence_id in toolbox.evidence if evidence_id.startswith(f"{group}-")}
            report.findings, report.ruled_out = drop_unproven(report.findings, own), drop_unproven(report.ruled_out, own)
            if not report.findings:
                raise AgentFailed("no finding cites valid evidence")
        return report

    answers = await asyncio.gather(*(specialist(group) for group in prompts.SPECIALISTS), return_exceptions=True)
    reports, missing = {}, {}
    for group, answer in zip(prompts.SPECIALISTS, answers, strict=True):
        if isinstance(answer, SpecialistReport):
            reports[group] = answer
        elif isinstance(answer, Exception):
            missing[group] = redact(f"{type(answer).__name__}: {answer}"[:300], telemetry.account)
        else:  # cancelled from outside
            raise answer
    if not reports:
        raise AgentFailed(f"all specialists failed: {missing}")

    late_changes = await asyncio.to_thread(_safe(_late_changes, telemetry.account), toolbox)

    def read_evidence(evidence_id: str) -> dict:
        """Read a tool result that a specialist worked with, to check a finding before relying on it.

        Args:
            evidence_id: The ID, such as logs-2.
        """
        return toolbox.evidence.get(evidence_id) or {"error": "unknown evidence ID", "available": list(toolbox.evidence)}

    material = {
        "reports": {group: report.model_dump() for group, report in reports.items()},
        "no_report_from": missing,
        "changes_that_appeared_late": late_changes,
        "available_evidence": {key: f"{item['tool']}({json.dumps(item['arguments'])})" for key, item in toolbox.evidence.items()},
    }
    async with asyncio.timeout(AGENT_SECONDS), open_model(provider, "writer", meters["writer"]) as model:
        postmortem, problems = await _ask(
            Agent(
                name="writer",
                model=model,
                tools=[tool(read_evidence), tool(_safe(toolbox.search_runbooks, telemetry.account))],
                system_prompt=prompts.WRITER,
                callback_handler=None,
            ),
            f"{situation}\n\nThe specialists' material:\n{json.dumps(material, indent=1)}",
            Postmortem,
            lambda postmortem: postmortem_problems(postmortem, toolbox.evidence, resources),
        )
    confidence, lowered_because = limit_confidence(postmortem, problems)
    return Investigation(
        alarm=alarm,
        models=MODELS.get(provider, {}),
        reports=reports,
        missing=missing,
        postmortem=postmortem,
        confidence=confidence,
        lowered_because=lowered_because,
        problems=problems,
        evidence=toolbox.evidence,
        usage={name: meter.summary() for name, meter in meters.items()},
    )


async def _ask[T: BaseModel](agent: Agent, task: str, answer: type[T], check: Callable[[T], list[str]]) -> tuple[T, list[str]]:
    """The agent's answer, and the problems that are left after it had one chance to correct them."""
    result = await _run(agent, task, answer)
    if problems := check(result):
        listed = "\n".join(f"- {problem}" for problem in problems)
        result = await _run(agent, f"Your answer failed these checks:\n{listed}\nCorrect it and return the whole answer again.", answer)
        problems = check(result)
    return result, problems


async def _run[T: BaseModel](agent: Agent, task: str, answer: type[T]) -> T:
    limits = {"turns": MAX_TURNS, "structured_output_attempts": 3}
    result = await agent.invoke_async(task, structured_output_model=answer, limits=limits)
    if not isinstance(result.structured_output, answer):
        raise AgentFailed(f"{agent.name} stopped without an answer ({result.stop_reason})")
    return result.structured_output


def _situation(alarm: Alarm, telemetry: Telemetry, resources: dict[str, str]) -> str:
    lines = [
        f"The alarm {alarm.name} fired at {alarm.fired_at:%Y-%m-%d %H:%M:%S} UTC.",
        f"Its description: {alarm.description}",
        f"It is now {telemetry.now():%Y-%m-%d %H:%M:%S} UTC.",
        f"The shop is {telemetry.shop}. Its resources:",
        *(f"- {name}: {what}" for name, what in resources.items()),
    ]
    return redact("\n".join(lines), telemetry.account)


def _safe(function: Callable[..., dict], account: str) -> Callable[..., dict]:
    """The same function, but an error becomes a result. AWS error messages can contain the account ID."""

    @functools.wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception as error:  # noqa: BLE001 - whatever failed, the agent should hear about it and go on
            return {"error": redact(f"{type(error).__name__}: {error}"[:500], account)}

    return call


def _any_settings(telemetry: Telemetry) -> dict[str, Any]:
    """The current settings, or else those of the template. Only used to list the resources."""
    for read in (telemetry.settings, telemetry.template_settings):
        with contextlib.suppress(Exception):  # the change detective reports the error, if it lasts
            return read()
    return {}


def _late_changes(toolbox: Toolbox) -> dict:
    """Changes that CloudTrail shows now, but didn't show yet when the change detective looked."""
    seen = [item["result"]["changes"] for item in toolbox.evidence.values() if item["tool"] == "list_changes"]
    known = [change for changes in seen for change in changes]
    latest = toolbox.list_changes()
    return {"evidence_id": latest["evidence_id"], "changes": [change for change in latest["changes"] if change not in known]}
