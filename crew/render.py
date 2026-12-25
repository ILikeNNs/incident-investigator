"""An investigation as a Markdown report."""

from crew.investigation import Investigation
from crew.reports import Finding

NAMES = {"logs": "log analyst", "metrics": "metrics analyst", "changes": "change detective"}


def markdown(investigation: Investigation) -> str:
    result = investigation.postmortem
    confidence = investigation.confidence
    if investigation.lowered_because:
        confidence += f" (the writer said {result.confidence}; lowered because {' and '.join(investigation.lowered_because)})"
    parts = [
        f"# {result.title}",
        "> Drafted by AI agents. Review it before you act on it. Nothing was changed.",
        "\n".join(
            [
                "| | |",
                "|---|---|",
                f"| Alarm | {investigation.alarm.name}, {investigation.alarm.fired_at:%Y-%m-%d %H:%M:%S} UTC |",
                f"| Cause | {result.category.replace('_', ' ')} |",
                f"| Resource | {result.resource} |",
                f"| Caused by a change | {'yes' if result.caused_by_change else 'no'} |",
                f"| Confidence | {confidence} |",
            ]
        ),
    ]
    if investigation.missing:
        parts.append("\n".join(f"**No report from the {NAMES[name]}:** {why}" for name, why in investigation.missing.items()))
    parts += [
        f"## Summary\n\n{result.summary}",
        f"## Impact\n\n{result.impact}",
        f"## Root cause\n\n{_cited(result.root_cause)}",
        _section("What supports it", [_cited(finding) for finding in result.contributing]),
        _section("Timeline (UTC)", [f"**{entry.time}** {entry.event} {_ids(entry.evidence)}" for entry in result.timeline]),
        _section("Ruled out", [_cited(finding) for finding in result.ruled_out]),
        _section("Follow-ups", result.follow_ups),
        _section("Open questions", result.open_questions),
        _section("Checks that still fail", investigation.problems),
        _section("Evidence", [f"`{key}`: {item['tool']} {item['arguments'] or ''}".rstrip() for key, item in investigation.evidence.items()]),
    ]
    return "\n\n".join(part for part in parts if part) + "\n"


def _section(title: str, items: list[str]) -> str:
    return f"## {title}\n\n" + "\n".join(f"- {item}" for item in items) if items else ""


def _cited(finding: Finding) -> str:
    return f"{finding.statement} {_ids(finding.evidence)}"


def _ids(evidence: list[str]) -> str:
    return " ".join(f"`{evidence_id}`" for evidence_id in evidence)
