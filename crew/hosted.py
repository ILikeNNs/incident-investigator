"""The crew on AgentCore Runtime: accepts an alarm at once, investigates in the background, and sends the report.

AgentCore calls POST /invocations with the alarm, and GET /ping to see whether the session is still busy.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from dataclasses import asdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3
from botocore.exceptions import ClientError

from crew.investigation import Alarm, Investigation, investigate
from crew.models import REGION
from crew.render import markdown, subject
from crew.runbooks import KnowledgeBaseRunbooks, LocalRunbooks
from crew.telemetry import AwsTelemetry, redact

ALARM_NAME = re.compile(r"(incident-investigator-shop-\d{1,3})-orders-(errors|throttles)")
INCIDENT_ID = re.compile(r"[\w-]{1,200}")
SETTLE_SECONDS = 75  # metrics arrive about a minute late
SPECIALISTS = ("logs", "metrics", "changes")


class Crew:
    """Everything the hosted crew touches in AWS, apart from the shop."""

    def __init__(self, settings: dict[str, str]):
        self.settings = settings
        self.session = boto3.Session(region_name=REGION)
        self.account = self.session.client("sts").get_caller_identity()["Account"]
        self.incidents = self.session.resource("dynamodb").Table(settings["INCIDENTS_TABLE"])
        self.running = 0
        self.changed_at = int(time.time())
        self._lock = threading.Lock()

    def start(self, request: dict) -> dict:
        """Check the request, claim the incident and investigate it in the background."""
        name, incident = str(request["alarm"]), str(request["incident"])
        match = ALARM_NAME.fullmatch(name)
        if not match or not INCIDENT_ID.fullmatch(incident):
            raise ValueError("unknown alarm or invalid incident")
        alarm = Alarm(name, str(request.get("description", ""))[:500], datetime.fromisoformat(request["fired_at"]))
        if not self._claim(incident):
            return {"incident": incident, "result": "already being investigated"}
        self._busy(+1)
        threading.Thread(target=self._work, args=(incident, alarm, match[1]), daemon=True).start()
        return {"incident": incident, "result": "accepted"}

    def ping(self) -> dict:
        return {"status": "HealthyBusy" if self.running else "Healthy", "time_of_last_update": self.changed_at}

    def as_role(self, group: str) -> boto3.Session:
        """A session that can only read what one specialist needs."""
        credentials = self.session.client("sts").assume_role(
            RoleArn=self.settings[f"{group.upper()}_ROLE"], RoleSessionName=f"crew-{group}", DurationSeconds=900
        )["Credentials"]
        return boto3.Session(credentials["AccessKeyId"], credentials["SecretAccessKey"], credentials["SessionToken"], region_name=REGION)

    def check_access(self) -> dict:
        """What each role may read, tried for real. Nothing that is read leaves this function."""
        shop = "incident-investigator-shop-1"
        secret = self.settings["OPENAI_SECRET"]
        attempts = {
            "openai key": lambda s: s.client("secretsmanager").get_secret_value(SecretId=secret),
            "logs": lambda s: s.client("logs").filter_log_events(logGroupName=f"/aws/lambda/{shop}-orders", limit=1),
            "metrics": lambda s: s.client("cloudwatch").list_metrics(Namespace="AWS/Lambda", MetricName="Errors"),
            "changes": lambda s: s.client("cloudtrail").lookup_events(MaxResults=1),
        }
        sessions = {"crew": self.session, **{group: self.as_role(group) for group in SPECIALISTS}}
        return {name: {what: _outcome(attempt, session) for what, attempt in attempts.items()} for name, session in sessions.items()}

    def _work(self, incident: str, alarm: Alarm, shop: str) -> None:
        started = time.monotonic()
        try:
            time.sleep(max(0.0, min(SETTLE_SECONDS, SETTLE_SECONDS - (time.time() - alarm.fired_at.timestamp()))))
            telemetry = AwsTelemetry(self.session, shop, {group: self.as_role(group) for group in SPECIALISTS})
            found = asyncio.run(investigate(telemetry, alarm, self.settings["PROVIDER"], runbooks=self._runbooks()))
            key = self._save(incident, found)
            self._finish(incident, "done", report=key, category=found.postmortem.category, resource=found.postmortem.resource)
            self._send(subject(found), f"{markdown(found)}\n---\nSaved as s3://{self.settings['REPORTS_BUCKET']}/{key}\n")
            _log(incident=incident, result="done", seconds=round(time.monotonic() - started), usage=found.usage, missing=found.missing)
        except Exception as error:  # noqa: BLE001 - whatever went wrong, people have to hear about it
            reason = redact(f"{type(error).__name__}: {error}"[:500], self.account)
            _log(incident=incident, result="failed", reason=reason)
            self._finish(incident, "failed", reason=reason)
            self._send(f"Investigation failed: {alarm.name}", f"The crew could not investigate {incident}.\n\n{reason}\n\nPlease look yourself.")
        finally:
            self._busy(-1)

    def _runbooks(self):
        knowledge_base = self.settings.get("KNOWLEDGE_BASE_ID")
        return KnowledgeBaseRunbooks(self.session.client("bedrock-agent-runtime"), knowledge_base) if knowledge_base else LocalRunbooks()

    def _claim(self, incident: str) -> bool:
        try:
            self.incidents.update_item(
                Key={"id": incident},
                UpdateExpression="SET #status = :running, started_at = :now",
                ConditionExpression="#status = :received",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":running": "running", ":received": "received", ":now": int(time.time())},
            )
            return True
        except self.incidents.meta.client.exceptions.ConditionalCheckFailedException:
            return False

    def _finish(self, incident: str, status: str, **details: str) -> None:
        values = {"status": status, "finished_at": int(time.time()), **details}
        self.incidents.update_item(
            Key={"id": incident},
            UpdateExpression="SET " + ", ".join(f"#{name} = :{name}" for name in values),
            ExpressionAttributeNames={f"#{name}": name for name in values},
            ExpressionAttributeValues={f":{name}": value for name, value in values.items()},
        )

    def _save(self, incident: str, found: Investigation) -> str:
        bucket = self.session.resource("s3").Bucket(self.settings["REPORTS_BUCKET"])
        data = asdict(found) | {
            "reports": {group: report.model_dump() for group, report in found.reports.items()},
            "postmortem": found.postmortem.model_dump(),
            "provider": self.settings["PROVIDER"],
        }
        key = f"reports/{incident}"
        bucket.put_object(Key=f"{key}.json", Body=json.dumps(data, default=str, indent=1).encode(), ContentType="application/json")
        bucket.put_object(Key=f"{key}.md", Body=markdown(found).encode(), ContentType="text/markdown; charset=utf-8")
        return f"{key}.md"

    def _send(self, title: str, text: str) -> None:
        self.session.client("sns").publish(TopicArn=self.settings["REPORTS_TOPIC"], Subject=title[:100], Message=text)

    def _busy(self, change: int) -> None:
        with self._lock:
            self.running += change
            self.changed_at = int(time.time())


def _outcome(attempt, session: boto3.Session) -> str:
    try:
        attempt(session)
        return "allowed"
    except ClientError as error:
        code = error.response["Error"]["Code"]
        return "refused" if code.startswith("AccessDenied") else code


def _log(**fields) -> None:
    print(json.dumps(fields), flush=True)


def handler_for(crew: Crew) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._answer(200, crew.ping()) if self.path == "/ping" else self._answer(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/invocations":
                return self._answer(404, {"error": "not found"})
            try:
                request = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
                answer = crew.check_access() if request.get("action") == "check-access" else crew.start(request)
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                return self._answer(400, {"error": f"invalid request: {type(error).__name__}"})
            except ClientError as error:
                _log(result="failed to start", reason=redact(str(error), crew.account))
                return self._answer(500, {"error": "could not start"})
            return self._answer(200, answer)

        def _answer(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass  # a line for every ping would hide the rest

    return Handler


def serve() -> None:
    try:
        crew = Crew(dict(os.environ))
    except Exception as error:
        _log(result="startup failed", reason=type(error).__name__)  # AgentCore only says that the process ended
        raise
    ThreadingHTTPServer(("0.0.0.0", 8080), handler_for(crew)).serve_forever()
