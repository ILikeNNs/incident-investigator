"""Starts one investigation for an alarm. EventBridge can deliver an event twice, and an alarm can flap."""

import hashlib
import json
import os
import time
from datetime import datetime

import boto3
from botocore.exceptions import ClientError

COOLDOWN_SECONDS = int(os.environ.get("COOLDOWN_SECONDS", "1800"))
KEEP_SECONDS = 90 * 24 * 3600

incidents = boto3.resource("dynamodb").Table(os.environ["INCIDENTS_TABLE"])
agentcore = boto3.client("bedrock-agentcore")


def handler(event, _context):
    detail = event["detail"]
    alarm, fired_at = detail["alarmName"], datetime.fromisoformat(detail["state"]["timestamp"])
    incident = f"{alarm}-{fired_at:%Y%m%dT%H%M%S}"
    now = int(time.time())
    status = _record(incident, alarm, now)
    if status != "received":
        return _log(incident, f"ignored, already {status}")
    if not _claim_cooldown(alarm, incident, now):
        _set_status(incident, "skipped")
        return _log(incident, "skipped, this alarm was investigated a short time ago")

    payload = {
        "incident": incident,
        "alarm": alarm,
        "description": detail.get("configuration", {}).get("description", ""),
        "fired_at": fired_at.isoformat(),
    }
    # An error here is raised, so that Lambda tries again and in the end sends the event to the dead-letter queue.
    agentcore.invoke_agent_runtime(
        agentRuntimeArn=os.environ["RUNTIME_ARN"],
        runtimeSessionId=hashlib.sha256(incident.encode()).hexdigest(),  # must have at least 33 characters
        contentType="application/json",
        accept="application/json",
        payload=json.dumps(payload).encode(),
    )
    return _log(incident, "started")


def _record(incident: str, alarm: str, now: int) -> str:
    """The incident's status. A new incident is stored as "received"."""
    try:
        incidents.put_item(
            Item={"id": incident, "alarm": alarm, "status": "received", "received_at": now, "expires": now + KEEP_SECONDS},
            ConditionExpression="attribute_not_exists(id)",
        )
        return "received"
    except incidents.meta.client.exceptions.ConditionalCheckFailedException:
        return incidents.get_item(Key={"id": incident}, ConsistentRead=True)["Item"]["status"]


def _claim_cooldown(alarm: str, incident: str, now: int) -> bool:
    """False if another incident of the same alarm was investigated during the cooldown."""
    until = now + COOLDOWN_SECONDS
    try:
        incidents.put_item(
            Item={"id": f"cooldown#{alarm}", "incident": incident, "until": until, "expires": until},
            ConditionExpression="attribute_not_exists(id) OR #until < :now OR incident = :incident",
            ExpressionAttributeNames={"#until": "until"},
            ExpressionAttributeValues={":now": now, ":incident": incident},
        )
        return True
    except incidents.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def _set_status(incident: str, status: str) -> None:
    try:
        incidents.update_item(
            Key={"id": incident},
            UpdateExpression="SET #status = :status",
            ConditionExpression="#status = :received",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":status": status, ":received": "received"},
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def _log(incident: str, result: str) -> dict:
    print(json.dumps({"incident": incident, "result": result}))
    return {"incident": incident, "result": result}
