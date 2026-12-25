"""What the agents have to return, and the checks that don't trust them."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

Confidence = Literal["low", "medium", "high"]
Category = Literal[
    "code_defect",
    "timeout_setting",
    "memory_setting",
    "concurrency_limit",
    "database_capacity",
    "app_configuration",
    "iam_permission",
    "downstream_dependency",
    "other",
    "undetermined",
]
UNKNOWN = "unknown"


class Finding(BaseModel):
    statement: str = Field(description="One fact, with its exact numbers, names and times (UTC)")
    evidence: list[str] = Field(description="IDs of the tool results that show it, such as logs-2")


class SpecialistReport(BaseModel):
    """The specialist's final report."""

    summary: str = Field(description="What your data says about the incident, in two or three sentences")
    findings: list[Finding] = Field(description="The facts that matter for the cause, most important first, at most eight")
    ruled_out: list[Finding] = Field(description="Possible causes that your data speaks against, and why")
    open_questions: list[str] = Field(description="What your data can't answer")


class TimelineEntry(BaseModel):
    time: str = Field(description="HH:MM or HH:MM:SS in UTC, or 'unknown'")
    event: str
    evidence: list[str]


class Postmortem(BaseModel):
    """The final postmortem."""

    title: str
    category: Category = Field(
        description="Kind of root cause. other: the cause is known but not on the list. undetermined: the evidence doesn't settle it."
    )
    resource: str = Field(description="Name of the one resource where the root cause lies, from the given list, or 'unknown'")
    caused_by_change: bool = Field(
        description="Whether a change to the application or its settings most likely started the incident. Doubt belongs in confidence."
    )
    confidence: Confidence
    summary: str = Field(description="What happened and why, in three or four sentences")
    impact: str = Field(description="What customers noticed, with numbers and the time range")
    timeline: list[TimelineEntry] = Field(description="In order of time")
    root_cause: Finding
    contributing: list[Finding] = Field(description="Other facts that support the root cause")
    ruled_out: list[Finding] = Field(description="Other explanations that were considered, and what speaks against them")
    follow_ups: list[str] = Field(
        description="Three to six concrete actions for the engineers, most urgent first. Name the runbook file behind an action, if any."
    )
    open_questions: list[str] = Field(description="What is still unknown, including missing reports and unknown times of changes")


def known_resources(shop: str, settings: dict[str, Any]) -> dict[str, str]:
    """The names that a postmortem may blame, and what they are."""
    orders = f"{shop}-orders"
    names = {
        f"function:{orders}": "the orders function: its code, settings and reserved concurrency",
        f"table:{orders}": "the orders table",
        f"role:{orders}": "the role that holds the orders function's permissions",
    }
    if provider := settings.get("function.environment.PAYMENT_FUNCTION"):
        names[f"function:{provider}"] = "the payment provider, run by an outside company"
    return names


def report_problems(report: SpecialistReport, evidence: dict[str, Any], group: str) -> list[str]:
    own = {evidence_id for evidence_id in evidence if evidence_id.startswith(f"{group}-")}
    problems = [] if report.findings else ["findings is empty. Report at least what you checked and what it showed."]
    return problems + _evidence_problems([*report.findings, *report.ruled_out], own)


def postmortem_problems(postmortem: Postmortem, evidence: dict[str, Any], resources: dict[str, str]) -> list[str]:
    mentioned = set(re.findall(r"\b(?:logs|metrics|changes|runbooks)-\d+\b", postmortem.model_dump_json()))
    unknown = sorted(mentioned - set(evidence))
    evidence = {evidence_id for evidence_id in evidence if not evidence_id.startswith("runbooks-")}  # advice proves nothing
    problems = _evidence_problems([postmortem.root_cause, *postmortem.contributing, *postmortem.ruled_out], evidence)
    for entry in postmortem.timeline:
        problems += _evidence_problems([Finding(statement=entry.event, evidence=entry.evidence)], evidence)
    if unknown:
        problems.append(f"The text mentions evidence that doesn't exist: {', '.join(unknown)}.")
    if postmortem.resource not in {*resources, UNKNOWN}:
        problems.append(f"resource {postmortem.resource!r} is not on the list. Use one of {[*resources, UNKNOWN]}.")
    if postmortem.category == "undetermined" and postmortem.resource != UNKNOWN:
        problems.append("The category is undetermined, so resource must be 'unknown'.")
    return problems


def drop_unproven(findings: list[Finding], evidence: set[str]) -> list[Finding]:
    """Keep only findings that cite evidence, and only evidence that exists."""
    return [finding for finding in findings if finding.evidence and set(finding.evidence) <= evidence]


def limit_confidence(postmortem: Postmortem, problems: list[str]) -> tuple[Confidence, list[str]]:
    """The highest confidence that the cited evidence allows, and why it is lower than the writer's."""
    cited = {evidence_id for finding in (postmortem.root_cause, *postmortem.contributing) for evidence_id in finding.evidence}
    groups = {evidence_id.rpartition("-")[0] for evidence_id in cited} - {"runbooks"}
    limits: list[tuple[Confidence, str]] = []
    if problems:
        limits.append(("low", "the postmortem still failed its checks after a correction"))
    if len(groups) < 2:
        limits.append(("medium", "the cause is backed by evidence from only one specialist"))
    if postmortem.caused_by_change and "changes" not in groups:
        limits.append(("low", "it blames a change without citing one"))
    if postmortem.category == "undetermined":
        limits.append(("low", "the cause is undetermined"))
    order = ("low", "medium", "high")
    lowered = [(limit, reason) for limit, reason in limits if order.index(limit) < order.index(postmortem.confidence)]
    return min([postmortem.confidence, *(limit for limit, _ in lowered)], key=order.index), [reason for _, reason in lowered]


def _evidence_problems(findings: list[Finding], evidence: set[str]) -> list[str]:
    problems = []
    for finding in findings:
        unknown = sorted(set(finding.evidence) - evidence)
        if not finding.evidence:
            problems.append(f"No evidence is cited for: {finding.statement}")
        elif unknown:
            problems.append(f"{', '.join(unknown)} can't be cited. Your evidence is {sorted(evidence)}. Statement: {finding.statement}")
    return problems
