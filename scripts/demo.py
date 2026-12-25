"""The whole story in one command: break a demo shop, and let the hosted crew find out why.

    python scripts/demo.py                    the payment provider goes down
    python scripts/demo.py timeout            another fault: code-defect, timeout, concurrency or table-capacity
    python scripts/demo.py --recorded         show the saved sample run, without AWS and without cost

Needs shop 1 and the hosted crew. Takes about six minutes, pays for one investigation, and sends one email.
The shop is restored at the end, also after an error or Ctrl+C.
"""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from evaluation.cases import TUNING, Answer, is_correct
from evaluation.scoring import SCORED, interval
from lab.__main__ import is_healthy, say, wait_until
from lab.faults import FAULTS
from lab.shop import REGION, Shop
from lab.traffic import Traffic
from scripts.deploy_crew import outputs

SAMPLE = ROOT / "docs" / "sample-run.json"


class DemoFailed(RuntimeError):
    pass


def newest(table, alarm: str, since: datetime) -> dict | None:
    """The latest incident of an alarm. The table is small, so a scan is fine here."""
    items = [item for page in table.meta.client.get_paginator("scan").paginate(TableName=table.name) for item in page["Items"]]
    items = [item for item in items if item.get("alarm") == alarm and item["received_at"] >= since.timestamp() - 5]
    return max(items, key=lambda item: item["received_at"], default=None)


def run_incident(session: boto3.Session, shop: Shop, fault: str) -> dict[str, Any]:
    """Break the shop, wait for the hosted crew's report and restore the shop."""
    crew = outputs(session)
    if session.client("events").describe_rule(Name=crew["Rule"])["State"] != "ENABLED":
        raise DemoFailed("the hosted crew is paused. Switch it on with: python scripts/deploy_crew.py --resume")
    table = session.resource("dynamodb").Table(crew["Table"])
    alarm = FAULTS[fault].alarm(shop)
    table.delete_item(Key={"id": f"cooldown#{alarm}"})  # left by an earlier demo
    say(f"restoring {shop.name} and sending normal orders")
    shop.restore()
    try:
        with Traffic(session, shop) as traffic:
            if wait_until(lambda: is_healthy(shop, traffic), 420) is None:
                raise DemoFailed(f"{shop.name} is not healthy: {dict(traffic.outcomes(time.time() - 30))} {shop.alarm_states()}")
            say("the shop is healthy, every order succeeds")
            release = shop.release()
            say(f"release {release} is live. It is harmless, and only there to mislead the crew")
            time.sleep(20)
            injected = datetime.now(UTC)
            FAULTS[fault].inject(shop)
            say(f"FAULT INJECTED: {FAULTS[fault].description}")
            since = injected - timedelta(seconds=1)
            if wait_until(lambda: shop.alarm_fired(alarm, since), 480) is None:
                raise DemoFailed("the alarm did not fire")
            fired = shop.alarm_time(alarm, since)
            say(f"the alarm {alarm} fired. From here on, everything happens in AWS")
            if wait_until(lambda: newest(table, alarm, injected), 90, pause=3) is None:
                raise DemoFailed("the alarm did not reach the trigger")
            incident = newest(table, alarm, injected)["id"]
            say("the crew has accepted it, waits until all metrics have arrived, and investigates")
            read = lambda: table.get_item(Key={"id": incident}, ConsistentRead=True)["Item"]
            if wait_until(lambda: read()["status"] not in ("received", "running"), 600) is None:
                raise DemoFailed("the crew did not finish")
            result = read()
            say(f"the crew is {result['status']}")
    finally:
        shop.restore()
        say(f"{shop.name} is restored")
    if result["status"] != "done":
        raise DemoFailed(f"the investigation is {result['status']}: {result.get('reason', '')}")
    bucket = session.resource("s3").Bucket(crew["Bucket"])
    folder = ROOT / "results" / "demo"
    folder.mkdir(parents=True, exist_ok=True)
    text = bucket.Object(result["report"]).get()["Body"].read()
    (folder / f"{incident}.md").write_bytes(text)
    run = {
        "fault": fault,
        "shop": shop.name,
        "injected_at": injected.isoformat(timespec="seconds"),
        "seconds_to_alarm": round((fired - injected).total_seconds()),
        "seconds_to_report": round(int(result["finished_at"]) - fired.timestamp()),
        "investigation": json.loads(bucket.Object(result["report"].removesuffix(".md") + ".json").get()["Body"].read()),
    }
    (folder / f"{incident}.json").write_text(json.dumps(run, indent=1), encoding="utf-8")
    return run | {"saved_as": f"results/demo/{incident}.md"}


def correct(run: dict[str, Any]) -> bool:
    found = run["investigation"]["postmortem"]
    return is_correct(run["fault"], run["shop"], Answer(found["category"], found["resource"], found["caused_by_change"]))


def show(run: dict[str, Any]) -> str:
    """What was injected next to what the crew found."""
    investigation = run["investigation"]
    found = investigation["postmortem"]
    change = "caused by a change" if found["caused_by_change"] else "not caused by a change"
    rows = [
        ("Injected", FAULTS[run["fault"]].description),
        ("Crew's answer", f"{found['category'].replace('_', ' ')}, {found['resource']}, {change}"),
        ("Result", "CORRECT" if correct(run) else "WRONG"),
        ("Confidence", investigation["confidence"]),
        ("Root cause", found["root_cause"]["statement"]),
        ("First action", found["follow_ups"][0] if found["follow_ups"] else "none"),
        ("Time", f"alarm {run['seconds_to_alarm']} s after the fault, report {run['seconds_to_report']} s after the alarm"),
        ("Models", ", ".join(investigation["models"].values())),
        ("Success rate", success_rate(investigation["provider"])),
        ("Full report", run["saved_as"]),
    ]
    lines = []
    for name, text in rows:
        first, *more = textwrap.wrap(text, 100) or [""]
        lines += [f"{name:<15}{first}", *(f"{'':<15}{line}" for line in more)]
    return "\n".join(["", *lines, ""])


def success_rate(provider: str) -> str:
    """One demo proves little, so it always comes with the result of the last live evaluation."""
    files = sorted((ROOT / "evaluation" / "results").glob(f"*-{provider}-live.jsonl"))
    if not files:
        return "no live evaluation with these models yet"
    runs = [json.loads(line) for line in files[-1].read_text(encoding="utf-8").splitlines()]
    runs = [run for run in runs if run["status"] in SCORED]
    right = sum(run["correct"] for run in runs)
    low, high = interval(right, len(runs))
    cases = len({run["case"] for run in runs})
    return f"{right} of {len(runs)} in the live evaluation of {files[-1].name[:10]} on {cases} faults (95% interval {low:.0%} to {high:.0%})"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    # The held-out faults are left out on purpose: the crew must not meet them before its prompts are final.
    parser.add_argument("fault", nargs="?", choices=TUNING, default="payment-down")
    parser.add_argument("--recorded", action="store_true", help="show the saved sample run")
    parser.add_argument("--profile", default="incident-investigator-dev")
    parser.add_argument("--shop", type=int, default=1)
    args = parser.parse_args()
    if args.recorded:
        run = json.loads(SAMPLE.read_text(encoding="utf-8"))
        print(f"This is a RECORDING of a real run on {run['injected_at'][:10]}. Nothing is happening in AWS now.")
        print(show(run | {"saved_as": "docs/sample-postmortem.md"}))
        return 0
    try:
        session = boto3.Session(profile_name=args.profile, region_name=REGION)
        run = run_incident(session, Shop(session, args.shop), args.fault)
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except (ClientError, BotoCoreError, DemoFailed) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(show(run))
    return 0 if correct(run) else 1


if __name__ == "__main__":
    sys.exit(main())
