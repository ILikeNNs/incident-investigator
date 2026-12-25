"""Do the investigation tools report the right facts? Breaks one shop in every way and compares.

    python scripts/check_tools.py [fault ...] [--shop 1] [--record code-defect timeout]

Takes about six minutes per fault, one after the other. No model is called.
"""

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import boto3

from crew.telemetry import AwsTelemetry, record
from crew.tools import Toolbox
from lab.__main__ import is_healthy, say, wait_until
from lab.faults import FAULTS
from lab.shop import REGION, Shop
from lab.traffic import Traffic


@dataclass(frozen=True)
class Expected:
    log: str | None = None  # text in a log pattern
    metric: tuple[str, float] | None = None  # metric that reaches a value
    settings: dict = field(default_factory=dict)  # setting: current value that differs from the template
    settings_at_once: dict | None = None  # the same straight after the change, if AWS needs a moment
    deployment: str | None = None  # what the live version changed
    action: str | None = None  # CloudTrail action


EXPECTED = {
    "code-defect": Expected("KeyError: 'discount_code'", ("errors", 5), deployment="code", action="UpdateFunctionCode"),
    "timeout": Expected(
        "Status: timeout",
        ("errors", 5),
        {"function.timeout_seconds": 1},
        deployment="timeout_seconds: 10 -> 1",
        action="UpdateFunctionConfiguration",
    ),
    "concurrency": Expected(None, ("throttles", 5), {"function.reserved_concurrency": 0}, action="PutFunctionConcurrency"),
    "table-capacity": Expected("ThrottlingException", ("table_write_throttles", 1), {"table.max_write_units": 1}, action="UpdateTable"),
    "payment-down": Expected('"provider_status": 503', ("payment_failures", 5)),
    "wrong-table": Expected(
        "ResourceNotFoundException",
        ("errors", 5),
        {"function.environment.TABLE_NAME": "{shop}-orders-v2"},
        deployment="environment.TABLE_NAME: {shop}-orders -> {shop}-orders-v2",
        action="UpdateFunctionConfiguration",
    ),
    "memory": Expected(
        "Runtime.OutOfMemory",
        ("errors", 5),
        {"function.memory_mb": 128},
        deployment="memory_mb: 512 -> 128",
        action="UpdateFunctionConfiguration",
    ),
    "permission": Expected(
        "AccessDeniedException", ("errors", 5), {"role.orders.OrdersTable.actions": ["dynamodb:GetItem"]}, action="PutRolePolicy"
    ),
    "payment-slow": Expected("Status: timeout", ("payment_latency_max_ms", 6_000)),
    "table-deleted": Expected(
        "ResourceNotFoundException", ("errors", 5), {"table.status": "missing"}, {"table.status": "DELETING"}, action="DeleteTable"
    ),
    "false-alarm": Expected(action="SetAlarmState"),
}


def check(shop: Shop, traffic: Traffic, telemetry: AwsTelemetry, name: str, recording: bool, distract: bool) -> dict:
    expected = json.loads(json.dumps(EXPECTED[name].__dict__).replace("{shop}", shop.name))
    if wait_until(lambda: is_healthy(shop, traffic), 420) is None:
        raise RuntimeError(f"{shop.name} is not healthy")
    if distract:
        shop.release()
        time.sleep(20)
    injected = datetime.now(UTC)
    try:
        FAULTS[name].inject(shop)
        tools, asked = Toolbox(telemetry), time.monotonic()
        differences = _settings(tools)
        settings_seconds = time.monotonic() - asked
        early_actions = _actions(tools, injected)
        if wait_until(lambda: shop.alarm_fired(FAULTS[name].alarm(shop), injected - timedelta(seconds=1)), 480) is None:
            raise RuntimeError(f"{name} raised no alarm")
        time.sleep(75)  # an investigation starts after the alarm, and metrics arrive a minute late

        minutes = math.ceil((datetime.now(UTC) - injected).total_seconds() / 60)
        examples = [pattern["example"] for pattern in tools.find_log_patterns(minutes)["patterns"]]
        live = next(version for version in tools.list_deployments()["versions"] if version["live"])
        live_is_new = datetime.fromisoformat(live["published"] + "+00:00") >= injected - timedelta(seconds=5)
        checks = {
            "settings, straight after the change": differences == (expected["settings_at_once"] or expected["settings"]),
            "settings, later": _settings(tools) == expected["settings"],
        }
        if expected["log"]:
            checks["log pattern"] = any(expected["log"] in example for example in examples)
            checks["log search"] = tools.search_logs(expected["log"], minutes)["count"] >= 5
        else:
            checks["no problems in the logs"] = not any("ERROR" in example for example in examples)
        if expected["metric"]:
            metric, least = expected["metric"]
            checks[f"metric {metric}"] = max(tools.read_metric(metric, minutes)["values"].values(), default=0) >= least
        else:
            checks["no errors in the metrics"] = max(tools.read_metric("errors", minutes)["values"].values(), default=0) == 0
        checks["deployment"] = (live["changed"] == [expected["deployment"]] and live_is_new) if expected["deployment"] else not live_is_new
        checks["no account ID in any result"] = telemetry.account not in json.dumps(tools.evidence)
        if recording:
            record(telemetry, ROOT / "tests" / "recordings" / f"{name}.json.gz", minutes + 3)
    finally:
        shop.restore()
    return {
        "fault": name,
        "injected": injected,
        "action": expected["action"],
        "checks": checks,
        "settings_seconds": round(settings_seconds, 1),
        "cloudtrail_had_it_at_once": expected["action"] in early_actions,
        "differences": differences,
        "examples": examples[:3],
    }


def _settings(tools: Toolbox) -> dict:
    return {item["setting"]: item["current"] for item in tools.check_settings()["differences"]}


def _actions(tools: Toolbox, since: datetime) -> list[str]:
    changes = tools.telemetry.changes(since - timedelta(seconds=2), datetime.now(UTC))
    return [change.action for change in changes]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("faults", nargs="*", metavar="fault", default=list(EXPECTED))
    parser.add_argument("--profile", default="incident-investigator-dev")
    parser.add_argument("--shop", type=int, default=1)
    parser.add_argument("--record", nargs="*", default=[], metavar="fault")
    parser.add_argument("--distract", action="store_true", help="publish a harmless release 20 seconds before each fault")
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=REGION)
    shop = Shop(session, args.shop)
    telemetry = AwsTelemetry(session, shop.name)
    results, failed = [], False
    shop.restore()
    with Traffic(session, shop) as traffic:
        for name in args.faults:
            try:
                result = check(shop, traffic, telemetry, name, name in args.record, args.distract)
            except RuntimeError as error:
                say(f"FAIL {name}: {error}")
                failed = True
                continue
            results.append(result)
            wrong = [text for text, ok in result["checks"].items() if not ok]
            failed |= bool(wrong)
            say(
                f"{'FAIL' if wrong else 'ok  '} {name}: {len(result['checks']) - len(wrong)} of {len(result['checks'])}"
                f"{f', wrong: {wrong}' if wrong else ''}; settings read in {result['settings_seconds']} s, "
                f"already in CloudTrail then: {result['cloudtrail_had_it_at_once'] if result['action'] else 'nothing to find'}"
            )
            if wrong:
                say(f"     differences: {result['differences']}  examples: {result['examples']}")

    say("waiting for CloudTrail to show every change")
    late = {result["fault"]: result for result in results if result["action"]}

    def all_there() -> bool:
        for name, result in list(late.items()):
            changes = telemetry.changes(result["injected"] - timedelta(seconds=2), result["injected"] + timedelta(seconds=30))
            if any(change.action == result["action"] and not change.error for change in changes):
                say(f"ok   {name}: CloudTrail shows {result['action']}")
                del late[name]
        return not late

    wait_until(all_there, 1_200, pause=30)
    for name, result in late.items():
        say(f"FAIL {name}: CloudTrail doesn't show {result['action']}")
    return 1 if failed or late else 0


if __name__ == "__main__":
    sys.exit(main())
