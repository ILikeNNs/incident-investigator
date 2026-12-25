"""Does a real alarm lead to a postmortem without anyone's help? Breaks one shop and watches the hosted crew.

    python scripts/check_hosted.py [--fault payment-down] [--shop 1]

Takes about six minutes and pays for one investigation. Restores the shop at the end.
"""

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import boto3

from evaluation.cases import TUNING
from lab.__main__ import say
from lab.faults import FAULTS
from lab.shop import PROJECT, REGION, Shop
from scripts.demo import correct, newest, run_incident, show
from scripts.deploy_crew import outputs


def check(session: boto3.Session, shop: Shop, fault: str) -> bool:
    run = run_incident(session, shop, fault)
    print(show(run))
    crew = outputs(session)
    table = session.resource("dynamodb").Table(crew["Table"])
    return cooldown_works(session, crew, table, FAULTS[fault].alarm(shop)) and correct(run)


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
    parser.add_argument("--fault", choices=TUNING, default="payment-down")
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
