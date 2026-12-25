"""The read-only tools of the investigating agents.

These are plain methods, so they work without any agent framework. Every result goes through _keep(), which
removes account IDs and gives the result an evidence ID that findings have to cite.
"""

from __future__ import annotations

import json
import re
import threading
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from crew.runbooks import Runbooks
from crew.telemetry import METRICS, LogEvent, Telemetry, redact

MAX_PATTERNS = 25
MAX_MATCHES = 20
MAX_MESSAGE = 1_200
MAX_LOG_MINUTES = 60
MAX_MINUTES = 120  # evaluation runs on the same shop are further apart than this
MAX_VERSIONS = 10
MAX_PASSAGES = 3

_ROUTINE = ("START RequestId", "END RequestId", "INIT_START")
_PROBLEM = re.compile(r"\bERROR\b|Status: (error|timeout)|timed out|Traceback", re.IGNORECASE)
_ID = re.compile(r"\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")


class Toolbox:
    def __init__(self, telemetry: Telemetry, runbooks: Runbooks | None = None):
        self.telemetry = telemetry
        self.runbooks = runbooks
        self.evidence: dict[str, dict[str, Any]] = {}
        self._numbers: Counter[str] = Counter()
        self._lock = threading.Lock()

    # Logs

    def find_log_patterns(self, minutes: int = 15) -> dict:
        """Group the orders service's log lines that differ only in IDs and numbers.

        Shows how often each pattern occurs, when it was first and last seen, and one full example. Patterns that
        look like problems come first. Routine platform lines are left out.

        Args:
            minutes: How far to look back from now, up to 60.
        """
        events, window = self._log_events(minutes)
        groups: dict[str, list[LogEvent]] = {}
        for event in events:
            groups.setdefault(_pattern(event.message), []).append(event)
        ranked = sorted(groups.values(), key=lambda group: (not _PROBLEM.search(group[0].message), -len(group)))
        patterns = [
            {
                "count": len(group),
                "first_seen": _clock(group[0].time),
                "last_seen": _clock(group[-1].time),
                "example": group[0].message.strip()[:MAX_MESSAGE],
            }
            for group in ranked[:MAX_PATTERNS]
        ]
        result = {**window, "patterns": patterns}
        if len(ranked) > MAX_PATTERNS:
            result["patterns_left_out"] = len(ranked) - MAX_PATTERNS
        return self._keep("logs", "find_log_patterns", {"minutes": minutes}, result)

    def search_logs(self, text: str, minutes: int = 15) -> dict:
        """Find log lines of the orders service that contain an exact text, for example an error name or order ID.

        Args:
            text: The text to look for. Upper and lower case matter.
            minutes: How far to look back from now, up to 60.
        """
        if not text.strip():
            return {"error": "text must not be empty"}
        events, window = self._log_events(minutes)
        found = [event for event in events if text in event.message]
        shown = found if len(found) <= MAX_MATCHES else found[: MAX_MATCHES // 2] + found[-MAX_MATCHES // 2 :]
        result = {
            **window,
            "count": len(found),
            "lines": [{"time": _clock(event.time), "message": event.message.strip()[:MAX_MESSAGE]} for event in shown],
        }
        if len(shown) < len(found):
            result["note"] = f"Only the first and last {MAX_MATCHES // 2} lines are shown."
        return self._keep("logs", "search_logs", {"text": text, "minutes": minutes}, result)

    # Metrics

    def read_metric(self, name: str, minutes: int = 30) -> dict:
        """Read one metric of the shop, one value per minute. The time is the start of the minute.

        Args:
            name: One of invocations, errors, throttles, duration_avg_ms, duration_max_ms, concurrency_max,
                payment_latency_avg_ms, payment_latency_max_ms, payment_failures, table_write_units,
                table_write_throttles.
            minutes: How far to look back from now, up to 120.
        """
        if name not in METRICS:
            return {"error": f"unknown metric {name!r}", "available": list(METRICS)}
        start, end = self._window(minutes, MAX_MINUTES)
        points = self.telemetry.metric(name, start, end)
        result = {
            "from": _clock(start),
            "to": _clock(end),
            "metric": name,
            "values": {time.strftime("%H:%M"): round(value, 1) for time, value in sorted(points.items())},
            "note": "Minutes without data are left out. The last two minutes can be incomplete.",
        }
        return self._keep("metrics", "read_metric", {"name": name, "minutes": minutes}, result)

    # Changes

    def list_changes(self, minutes: int = 120) -> dict:
        """List what was created, changed or deleted in the shop's AWS account setup, by whom, from CloudTrail.

        CloudTrail can be up to 15 minutes late, so a recent change can be missing here. check_settings has no
        such delay.

        Args:
            minutes: How far to look back from now, up to 120.
        """
        start, end = self._window(minutes, MAX_MINUTES)
        changes = [
            {"time": _clock(change.time), "action": change.action, "service": change.service, "actor": change.actor, "via": change.via}
            | ({"failed_with": change.error} if change.error else {})
            | {"details": change.details}
            for change in self.telemetry.changes(start, end)
        ]
        result = {
            "from": _clock(start),
            "to": _clock(end),
            "changes": changes,
            "note": f"CloudTrail can be 15 minutes late. Changes after {_clock(end - timedelta(minutes=15))} can still be missing.",
        }
        return self._keep("changes", "list_changes", {"minutes": minutes}, result)

    def list_deployments(self) -> dict:
        """List the published versions of the orders function, newest first, and what each one changed.

        "live" marks the version that serves customers. Has no delay.
        """
        versions = sorted(self.telemetry.versions(), key=lambda version: int(version.number))
        described = []
        for before, version in zip([None, *versions], versions, strict=False):
            entry = {
                "version": version.number,
                "description": version.description,
                "published": version.published.strftime("%Y-%m-%d %H:%M:%S"),
                "live": version.live,
                "code": version.code,
            }
            if before:
                entry["changed"] = (["code"] if version.code != before.code else []) + [
                    f"{difference['setting']}: {difference['expected']} -> {difference['current']}"
                    for difference in _differences(before.settings, version.settings)
                ]
            described.append(entry)
        result = {"now": self.telemetry.now().strftime("%Y-%m-%d %H:%M:%S"), "versions": described[: -MAX_VERSIONS - 1 : -1]}
        return self._keep("changes", "list_deployments", {}, result)

    def check_settings(self) -> dict:
        """Compare the shop's current settings with its CloudFormation template.

        Covers the live function, the orders table and the function's permissions. A difference means that someone
        changed it outside the template. It doesn't show when or by whom. Has no delay.
        """
        current = self.telemetry.settings()
        differences = _differences(self.telemetry.template_settings(), current)
        return self._keep("changes", "check_settings", {}, {"differences": differences, "current_settings": current})

    # Runbooks

    def search_runbooks(self, query: str) -> dict:
        """Search the team's runbooks for how to handle a kind of problem: safe ways back, clean-up and prevention.

        Runbooks are general advice. They say nothing about what happened in this incident.

        Args:
            query: The problem in a few words, for example "requests are refused before the function starts".
        """
        if not query.strip():
            return {"error": "query must not be empty"}
        passages = self.runbooks.search(query, MAX_PASSAGES)
        return self._keep("runbooks", "search_runbooks", {"query": query}, {"passages": passages})

    # Shared

    def _keep(self, group: str, tool: str, arguments: dict, result: dict) -> dict:
        result = redact(result, self.telemetry.account)
        with self._lock:
            self._numbers[group] += 1
            evidence_id = f"{group}-{self._numbers[group]}"
            self.evidence[evidence_id] = {"tool": tool, "arguments": arguments, "result": result}
        return {"evidence_id": evidence_id, **result}

    def _window(self, minutes: int, longest: int) -> tuple[datetime, datetime]:
        now = self.telemetry.now()
        return now - timedelta(minutes=min(max(minutes, 1), longest)), now

    def _log_events(self, minutes: int) -> tuple[list[LogEvent], dict]:
        start, end = self._window(minutes, MAX_LOG_MINUTES)
        events, complete = self.telemetry.logs(start, end)
        window = {"from": _clock(start), "to": _clock(end)}
        if not complete and events:
            window |= {"to": _clock(events[-1].time), "warning": "Too many lines, so the end is missing. Use fewer minutes."}
        # Metric lines are left out as well: read_metric covers them.
        return [event for event in events if not event.message.startswith(_ROUTINE) and '"_aws"' not in event.message], window


def _pattern(message: str) -> str:
    """The message without what changes from request to request. Keeps releases and status codes."""
    try:
        fields = json.loads(message)
    except ValueError:
        fields = None
    if isinstance(fields, dict):
        kept = {key: value if key == "release" or key.endswith("status") else _mask(str(value)) for key, value in fields.items()}
        return json.dumps(kept, sort_keys=True)
    if message.startswith("REPORT"):
        message = re.sub(r"Init Duration: [\d.]+ ms\s*", "", message)
        memory = re.search(r"Memory Size: \d+", message)
        return _mask(message) + (memory[0] if memory else "")
    return _mask(message)


def _mask(text: str) -> str:
    return re.sub(r"\d+(\.\d+)?", "<n>", _ID.sub("<id>", text)).strip()


def _differences(expected: dict[str, Any], current: dict[str, Any]) -> list[dict]:
    if current.get("table.status") == "missing":  # its other settings are gone with it
        expected = {key: value for key, value in expected.items() if not key.startswith("table.") or key == "table.status"}
    return [
        {"setting": key, "expected": expected.get(key, "not set"), "current": current.get(key, "not set")}
        for key in sorted(expected | current)
        if expected.get(key, "not set") != current.get(key, "not set")
    ]


def _clock(time: datetime) -> str:
    return time.strftime("%H:%M:%S")
