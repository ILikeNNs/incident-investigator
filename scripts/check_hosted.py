"""Does a real alarm lead to a postmortem without anyone's help? Breaks one shop and watches the hosted crew.

    python scripts/check_hosted.py [--fault timeout] [--shop 1]

Takes about five minutes and pays for one investigation. Restores the shop at the end.
"""

import argparse
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import boto3

from lab.__main__ import is_healthy, say, wait_until
from lab.faults import FAULTS
from lab.shop import PROJECT, REGION, Shop
from lab.traffic import Traffic
from scripts.deploy_crew import outputs


def newest(table, alarm: str, since: datetime) -> dict | None:
    """The latest incident of an alarm. The table is small, so a scan is fine here."""
    items = [item for page in table.meta.client.get_paginator("scan").paginate(TableName=table.name) for item in page["Items"]]
    items = [item for item in items if item.get("alarm") == alarm and item["received_at"] >= since.timestamp() - 5]
    return max(items, key=lambda item: item["received_at"], default=None)


def check(session: boto3.Session, shop: Shop, fault: str) -> bool:
    crew = outputs(session)
    table = session.resource("dynamodb").Table(crew["Table"])
    alarm = FAULTS[fault].alarm(shop)
    table.delete_item(Key={"id": f"cooldown#{alarm}"})  # left by an earlier test
    shop.restore()
    try:
        with Traffic(session, shop) as traffic:
            if wait_until(lambda: is_healthy(shop, traffic), 420) is None:
                raise RuntimeError(f"{shop.name} is not healthy")
            injected = datetime.now(UTC)
            FAULTS[fault].inject(shop)
            say(f"{fault} injected")
            if wait_until(lambda: shop.alarm_fired(alarm, injected - timedelta(seconds=1)), 480) is None:
                raise RuntimeError("no alarm")
            say("alarm fired")
            if wait_until(lambda: newest(table, alarm, injected), 90, pause=3) is None:
                raise RuntimeError("the alarm did not reach the trigger")
            first = newest(table, alarm, injected)
            say(f"incident {first['id']}: {first['status']}")
            read = lambda: table.get_item(Key={"id": first["id"]}, ConsistentRead=True)["Item"]
            wait_until(lambda: read()["status"] in ("done", "failed"), 420, pause=5)
            result = read()
            say(f"finished as {result['status']}: {({k: str(v) for k, v in result.items() if k in ('category', 'resource', 'report', 'reason')})}")
    finally:
        shop.restore()
    if result["status"] != "done":
        return False

    report = session.resource("s3").Object(crew["Bucket"], result["report"].replace(".md", ".json")).get()["Body"].read()
    data = json.loads(report)
    print(f"  confidence {data['confidence']}, missing reports: {data['missing']}, root cause: {data['postmortem']['root_cause']['statement']}")
    say(f"alarm to report: {int(result['finished_at'] - result['received_at'])} s")

    return cooldown_works(session, crew, table, alarm)


def cooldown_works(session: boto3.Session, crew: dict[str, str], table, alarm: str) -> bool:
    """Send the trigger a later event of the same alarm. It must not pay for a second investigation."""
    again = datetime.now(UTC)
    detail = {"alarmName": alarm, "state": {"value": "ALARM", "timestamp": again.isoformat()}, "configuration": {}}
    answer = session.client("lambda").invoke(FunctionName=f"{PROJECT}-crew-trigger", Payload=json.dumps({"detail": detail}))
    say(f"repeated alarm: {answer['Payload'].read().decode()}")
    second = newest(table, alarm, again)

    queue = session.client("sqs")
    url = queue.get_queue_url(QueueName=crew["Queue"].rsplit("/", 1)[-1])["QueueUrl"]
    lost = queue.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]
    say(f"alarms that were not delivered: {lost['ApproximateNumberOfMessages']}")
    return bool(second) and second["status"] == "skipped" and lost["ApproximateNumberOfMessages"] == "0"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fault", choices=FAULTS, default="timeout")
    parser.add_argument("--profile", default="incident-investigator-dev")
    parser.add_argument("--shop", type=int, default=1)
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=REGION)
    started = time.monotonic()
    ok = check(session, Shop(session, args.shop), args.fault)
    say(f"{'ok' if ok else 'FAIL'} after {time.monotonic() - started:.0f} s")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
