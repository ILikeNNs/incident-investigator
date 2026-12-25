"""An investigation as a Markdown report."""

from crew.investigation import Investigation
from crew.reports import Finding

MAX_LINE = 240

NAMES = {"logs": "log analyst", "metrics": "metrics analyst", "changes": "change detective"}


def subject(investigation: Investigation) -> str:
    """One line for an email. SNS allows up to 100 plain characters."""
    category = investigation.postmortem.category.replace("_", " ")
    return f"Postmortem draft: {category} ({investigation.confidence} confidence), {investigation.alarm.name}"[:100]


def markdown(investigation: Investigation) -> str:
    result = investigation.postmortem
    confidence = investigation.confidence
    if investigation.lowered_because:
        confidence += f" (the writer said {result.confidence}; lowered because {' and '.join(investigation.lowered_because)})"
    cited = [*result.contributing, *result.timeline, *result.ruled_out]
    other = [key for key in dict.fromkeys(key for item in cited for key in item.evidence) if key not in result.root_cause.evidence]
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
        *(_excerpt(key, investigation.evidence) for key in dict.fromkeys(result.root_cause.evidence)),
        _section("What supports it", [_cited(finding) for finding in result.contributing]),
        _section("Timeline (UTC)", [f"**{entry.time}** {entry.event} {_ids(entry.evidence)}" for entry in result.timeline]),
        _section("Ruled out", [_cited(finding) for finding in result.ruled_out]),
        _section("Follow-ups", result.follow_ups),
        _section("Open questions", result.open_questions),
        _section("Checks that still fail", investigation.problems),
        "## Other evidence" if other else "",
        *(_excerpt(key, investigation.evidence) for key in other),
    ]
    return "\n\n".join(part for part in parts if part) + "\n"


def _excerpt(key: str, evidence: dict[str, dict]) -> str:
    """The data behind an evidence ID, so that a reader can check a claim without opening AWS."""
    if key not in evidence:
        return f"`{key}` doesn't exist."
    item = evidence[key]
    arguments = ", ".join(f"{name}={value}" for name, value in item["arguments"].items())
    lines = [" ".join(line.split())[:MAX_LINE].replace("```", "") for line in _lines(item["result"])]
    return "\n".join([f"`{key}` {item['tool']}({arguments})", "", "```", *lines, "```"])


def _lines(result: dict) -> list[str]:
    if "patterns" in result:
        return [f"{p['count']}x {p['first_seen']}-{p['last_seen']} {p['example']}" for p in result["patterns"][:5]]
    if "lines" in result:
        shown = result["lines"][:2] + result["lines"][2:][-1:]
        return [f"{result['count']} lines, for example:", *(f"{line['time']} {line['message']}" for line in shown)]
    if "values" in result:
        latest = list(result["values"].items())[-15:]
        return [f"{result['metric']}: " + (", ".join(f"{minute} {value:g}" for minute, value in latest) or "no data")]
    if "versions" in result:
        return [
            f"{v['published']} version {v['version']} ({v['description']}){' live' if v['live'] else ''}, changed: {v.get('changed', '-')}"
            for v in result["versions"][:3]
        ]
    if "differences" in result:
        return [f"{d['setting']}: template {d['expected']}, now {d['current']}" for d in result["differences"]] or ["no differences"]
    if "changes" in result:
        return [f"{c['time']} {c['action']} by {c['actor']}" for c in result["changes"][-8:]] or ["no changes"]
    return [str(result)]


def _section(title: str, items: list[str]) -> str:
    return f"## {title}\n\n" + "\n".join(f"- {item}" for item in items) if items else ""


def _cited(finding: Finding) -> str:
    return f"{finding.statement} {_ids(finding.evidence)}"


def _ids(evidence: list[str]) -> str:
    return " ".join(f"`{evidence_id}`" for evidence_id in evidence)
