"""Where the investigation tools get their data: live from AWS, or from a recording."""

from __future__ import annotations

import gzip
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import boto3
import yaml
from botocore.config import Config

MAX_LOG_PAGES = 40

# name: (namespace, metric, statistic, dimension)
METRICS = {
    "invocations": ("AWS/Lambda", "Invocations", "Sum", "FunctionName"),
    "errors": ("AWS/Lambda", "Errors", "Sum", "FunctionName"),
    "throttles": ("AWS/Lambda", "Throttles", "Sum", "FunctionName"),
    "duration_avg_ms": ("AWS/Lambda", "Duration", "Average", "FunctionName"),
    "duration_max_ms": ("AWS/Lambda", "Duration", "Maximum", "FunctionName"),
    "concurrency_max": ("AWS/Lambda", "ConcurrentExecutions", "Maximum", "FunctionName"),
    "payment_latency_avg_ms": ("incident-investigator", "PaymentLatency", "Average", "Shop"),
    "payment_latency_max_ms": ("incident-investigator", "PaymentLatency", "Maximum", "Shop"),
    "payment_failures": ("incident-investigator", "PaymentFailures", "Sum", "Shop"),
    "table_write_units": ("AWS/DynamoDB", "ConsumedWriteCapacityUnits", "Sum", "TableName"),
    "table_write_throttles": ("AWS/DynamoDB", "WriteThrottleEvents", "Sum", "TableName"),
}
# Written by the platform for every new container, so they say nothing about a change.
ROUTINE_CHANGES = {"CreateLogStream"}


@dataclass(frozen=True)
class LogEvent:
    time: datetime
    message: str


@dataclass(frozen=True)
class Change:
    time: datetime
    action: str
    service: str
    actor: str
    via: str  # "direct" or the AWS service that made the call for the actor
    error: str | None
    details: str


@dataclass(frozen=True)
class Version:
    number: str
    description: str
    published: datetime
    code: str  # hash of the code package
    settings: dict[str, Any]
    live: bool


class Telemetry(Protocol):
    """Everything the tools may read about one shop. All of it is read-only."""

    shop: str
    account: str

    def now(self) -> datetime: ...
    def logs(self, start: datetime, end: datetime) -> tuple[list[LogEvent], bool]:
        """Events in order of time, and whether the list is complete."""
        ...

    def metric(self, name: str, start: datetime, end: datetime) -> dict[datetime, float]: ...
    def changes(self, start: datetime, end: datetime) -> list[Change]: ...
    def versions(self) -> list[Version]: ...
    def settings(self) -> dict[str, Any]:
        """What the shop uses right now."""
        ...

    def template_settings(self) -> dict[str, Any]:
        """The same settings as the shop's CloudFormation template defines them."""
        ...


class AwsTelemetry:
    def __init__(self, session: boto3.Session, shop: str, sessions: dict[str, boto3.Session] | None = None):
        """With "logs", "metrics" and "changes" in sessions, each kind of data is read with its own role."""
        sessions = sessions or {}
        logs, metrics, changes = (sessions.get(kind, session) for kind in ("logs", "metrics", "changes"))
        self.shop = shop
        self.function = self.table = self.role = f"{shop}-orders"
        self.account = session.client("sts").get_caller_identity()["Account"]
        # CloudTrail allows two lookups per second for the whole account, so it needs patient retries.
        patient = Config(retries={"total_max_attempts": 10, "mode": "adaptive"})
        self._trails = [changes.client("cloudtrail", region_name=r, config=patient) for r in (session.region_name, "us-east-1")]
        self._logs, self._cloudwatch = logs.client("logs"), metrics.client("cloudwatch")
        self._lambda, self._tables, self._iam, self._cloudformation = (
            changes.client(name) for name in ("lambda", "dynamodb", "iam", "cloudformation")
        )

    def now(self) -> datetime:
        return datetime.now(UTC)

    def logs(self, start, end):
        pages = self._logs.get_paginator("filter_log_events").paginate(
            logGroupName=f"/aws/lambda/{self.function}", startTime=_millis(start), endTime=_millis(end)
        )
        events, complete = [], True
        for number, page in enumerate(pages, 1):
            events += [LogEvent(_time(event["timestamp"]), event["message"]) for event in page["events"]]
            if number == MAX_LOG_PAGES and "nextToken" in page:
                complete = False
                break
        return sorted(events, key=lambda event: event.time), complete

    def metric(self, name, start, end):
        namespace, metric, statistic, dimension = METRICS[name]
        value = {"FunctionName": self.function, "TableName": self.table, "Shop": self.shop}[dimension]
        stat = {
            "Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": [{"Name": dimension, "Value": value}]},
            "Period": 60,
            "Stat": statistic,
        }
        points = {}
        for page in self._cloudwatch.get_paginator("get_metric_data").paginate(
            MetricDataQueries=[{"Id": "m", "MetricStat": stat}],
            StartTime=start.replace(second=0, microsecond=0),
            EndTime=end,
            ScanBy="TimestampAscending",
        ):
            for result in page["MetricDataResults"]:
                points.update(zip((time.astimezone(UTC) for time in result["Timestamps"]), result["Values"], strict=True))
        return points

    def changes(self, start, end):
        this_shop = re.compile(re.escape(self.shop) + r"(?!\d)")  # shop-1, but not shop-11
        found = []
        for trail in self._trails:
            pages = trail.get_paginator("lookup_events").paginate(
                LookupAttributes=[{"AttributeKey": "ReadOnly", "AttributeValue": "false"}], StartTime=start, EndTime=end
            )
            for event in pages.search("Events[]"):
                if event["EventName"] not in ROUTINE_CHANGES and this_shop.search(event["CloudTrailEvent"]):
                    found.append(_change(json.loads(event["CloudTrailEvent"])))
        return sorted(found, key=lambda change: change.time)

    def versions(self):
        live = self._lambda.get_alias(FunctionName=self.function, Name="live")["FunctionVersion"]
        pages = self._lambda.get_paginator("list_versions_by_function").paginate(FunctionName=self.function)
        return [
            Version(
                number=item["Version"],
                description=item["Description"],
                published=datetime.fromisoformat(item["LastModified"]),
                code=item["CodeSha256"][:10],
                settings=_function_settings(item),
                live=item["Version"] == live,
            )
            for item in pages.search("Versions[]")
            if item["Version"] != "$LATEST"
        ]

    def settings(self):
        function = self._lambda.get_function_configuration(FunctionName=self.function, Qualifier="live")
        concurrency = self._lambda.get_function_concurrency(FunctionName=self.function)
        policies = {
            name: self._iam.get_role_policy(RoleName=self.role, PolicyName=name)["PolicyDocument"]
            for name in self._iam.list_role_policies(RoleName=self.role)["PolicyNames"]
        }
        attached = self._iam.list_attached_role_policies(RoleName=self.role)["AttachedPolicies"]
        try:
            table = self._tables.describe_table(TableName=self.table)["Table"]
        except self._tables.exceptions.ResourceNotFoundException:
            table = None
        return {
            **{f"function.{key}": value for key, value in _function_settings(function).items()},
            "function.reserved_concurrency": concurrency.get("ReservedConcurrentExecutions", "not set"),
            **_table_settings(table),
            **_role_settings(policies, [policy["PolicyArn"] for policy in attached]),
        }

    def template_settings(self):
        body = self._cloudformation.get_template(StackName=self.shop)["TemplateBody"]
        stack = self._cloudformation.describe_stacks(StackName=self.shop)["Stacks"][0]
        names = {item["ParameterKey"]: item["ParameterValue"] for item in stack.get("Parameters", [])}
        for item in self._cloudformation.describe_stack_resources(StackName=self.shop)["StackResources"]:
            names[item["LogicalResourceId"]] = item["PhysicalResourceId"]
        names |= {
            "AWS::StackName": self.shop,
            "AWS::Region": self._cloudformation.meta.region_name,
            "AWS::AccountId": self.account,
            "AWS::Partition": "aws",
        }
        template = _resolve(yaml.load(body, _TemplateLoader) if isinstance(body, str) else body, names)
        by_type = {resource["Type"]: resource.get("Properties", {}) for resource in template["Resources"].values()}
        function, table, role = (by_type[f"AWS::{kind}"] for kind in ("Lambda::Function", "DynamoDB::Table", "IAM::Role"))
        return {
            **{f"function.{key}": value for key, value in _function_settings(function).items()},
            "function.reserved_concurrency": function.get("ReservedConcurrentExecutions", "not set"),
            **_table_settings({"TableStatus": "ACTIVE", **table}),
            **_role_settings(
                {policy["PolicyName"]: policy["PolicyDocument"] for policy in role.get("Policies", [])},
                role.get("ManagedPolicyArns", []),
            ),
        }


class RecordedTelemetry:
    """Replays a recording, frozen at the moment it was made."""

    def __init__(self, path: Path):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            data = json.load(file)
        self.shop, self.account = data["shop"], data["account"]
        self._now = datetime.fromisoformat(data["now"])
        self._logs = [LogEvent(datetime.fromisoformat(time), message) for time, message in data["logs"]]
        self._logs_complete = data["logs_complete"]
        self._metrics = {
            name: {datetime.fromisoformat(time): value for time, value in points.items()} for name, points in data["metrics"].items()
        }
        self._changes = [Change(**item | {"time": datetime.fromisoformat(item["time"])}) for item in data["changes"]]
        self._versions = [Version(**item | {"published": datetime.fromisoformat(item["published"])}) for item in data["versions"]]
        self._settings, self._template_settings = data["settings"], data["template_settings"]
        # Older recordings don't say which alarm fired. They were all made about 90 seconds after the errors alarm.
        alarm = data.get("alarm") or {
            "name": f"{self.shop}-orders-errors",
            "description": "The orders service failed at least 5 times in one minute.",
            "fired_at": (self._now - timedelta(seconds=90)).isoformat(),
        }
        self.alarm = alarm | {"fired_at": datetime.fromisoformat(alarm["fired_at"])}

    def now(self):
        return self._now

    def logs(self, start, end):
        return [event for event in self._logs if start <= event.time <= end], self._logs_complete

    def metric(self, name, start, end):
        start = start.replace(second=0, microsecond=0)
        return {time: value for time, value in self._metrics[name].items() if start <= time <= end}

    def changes(self, start, end):
        return [change for change in self._changes if start <= change.time <= end]

    def versions(self):
        return self._versions

    def settings(self):
        return self._settings

    def template_settings(self):
        return self._template_settings


def record(telemetry: Telemetry, path: Path, log_minutes: int = 10, alarm: dict[str, Any] | None = None) -> None:
    """Save what the tools could read right now, and the alarm's name, description and fired_at. Account IDs are removed."""
    now = telemetry.now()
    two_hours_ago = now - timedelta(hours=2)
    events, complete = telemetry.logs(now - timedelta(minutes=log_minutes), now)
    data = {
        "shop": telemetry.shop,
        "account": telemetry.account,
        "now": now,
        "logs": [[event.time, event.message] for event in events],
        "logs_complete": complete,
        "metrics": {
            name: {time.isoformat(): value for time, value in telemetry.metric(name, two_hours_ago, now).items()} for name in METRICS
        },
        "changes": [asdict(change) for change in telemetry.changes(two_hours_ago, now)],
        "versions": [asdict(version) for version in telemetry.versions()],
        "settings": telemetry.settings(),
        "template_settings": telemetry.template_settings(),
        "alarm": alarm,
    }
    text = json.dumps(redact(data, telemetry.account), default=lambda value: value.isoformat())
    path.write_bytes(gzip.compress(text.encode(), mtime=0))


def redact(value: Any, account: str) -> Any:
    """Replace AWS account IDs, wherever they are in the value."""
    if isinstance(value, str):
        value = value.replace(account, "<account>")
        return re.sub(r"(arn:aws[\w-]*:[\w-]*:[\w-]*:)\d{12}(?=:)", r"\1<account>", value)
    if isinstance(value, dict):
        return {redact(key, account): redact(item, account) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact(item, account) for item in value]
    return value


def _change(event: dict) -> Change:
    # Only these fields: the full event also holds the caller's IP address and access key ID.
    identity = event["userIdentity"]
    source = event.get("sourceIPAddress", "")
    return Change(
        time=datetime.fromisoformat(event["eventTime"]),
        action=re.sub(r"\d{8}(v\d+)?$", "", event["eventName"]),  # Lambda adds an API version, as in UpdateAlias20150331
        service=event["eventSource"].removesuffix(".amazonaws.com"),
        actor=identity.get("userName")
        or identity.get("sessionContext", {}).get("sessionIssuer", {}).get("userName")
        or identity.get("invokedBy")
        or identity["type"],
        via=source.removesuffix(".amazonaws.com") if source.endswith(".amazonaws.com") else "direct",
        error=event.get("errorCode"),
        details=json.dumps(event.get("requestParameters") or {})[:1_500],
    )


def _function_settings(function: dict) -> dict[str, Any]:
    variables = function.get("Environment", {}).get("Variables", {})
    return {
        "timeout_seconds": function["Timeout"],
        "memory_mb": function["MemorySize"],
        "runtime": function["Runtime"],
        "handler": function["Handler"],
        **{f"environment.{name}": value for name, value in sorted(variables.items())},
    }


def _table_settings(table: dict | None) -> dict[str, Any]:
    if table is None:
        return {"table.status": "missing"}
    limits = table.get("OnDemandThroughput", {})
    limit = lambda name: "not set" if limits.get(name, -1) == -1 else limits[name]
    return {
        "table.status": table["TableStatus"],
        "table.billing_mode": table.get("BillingModeSummary", table).get("BillingMode", "PROVISIONED"),
        "table.max_write_units": limit("MaxWriteRequestUnits"),
        "table.max_read_units": limit("MaxReadRequestUnits"),
    }


def _role_settings(policies: dict[str, dict], attached: list[str]) -> dict[str, Any]:
    settings: dict[str, Any] = {"role.attached_policies": sorted(attached)}
    for name, document in policies.items():
        for number, statement in enumerate(document["Statement"], 1):
            key = f"role.{name}.{statement.get('Sid', number)}"
            settings[f"{key}.actions"] = sorted(_as_list(statement["Action"]))
            settings[f"{key}.resources"] = sorted(_as_list(statement["Resource"]))
    return settings


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value]


class _TemplateLoader(yaml.SafeLoader):
    """Reads CloudFormation's short forms, such as !Sub, as {"Fn::Sub": ...}."""


def _short_form(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> dict:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {"Ref" if suffix == "Ref" else f"Fn::{suffix}": value}


_TemplateLoader.add_multi_constructor("!", _short_form)


def _resolve(value: Any, names: dict[str, str]) -> Any:
    """Fill in Ref, Sub and the ARN of a log group. Other functions stay as they are."""
    if isinstance(value, list):
        return [_resolve(item, names) for item in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"Ref"}:
        return names.get(value["Ref"], value)
    if set(value) == {"Fn::Sub"} and isinstance(value["Fn::Sub"], str):
        return re.sub(r"\$\{([\w:]+)\}", lambda match: names.get(match[1], match[0]), value["Fn::Sub"])
    if set(value) == {"Fn::GetAtt"}:
        name, _, attribute = ".".join(_as_list(value["Fn::GetAtt"])).partition(".")
        if attribute == "Arn" and names.get(name, "").startswith("/aws/lambda/"):
            return f"arn:aws:logs:{names['AWS::Region']}:{names['AWS::AccountId']}:log-group:{names[name]}:*"
        return value
    return {key: _resolve(item, names) for key, item in value.items()}


def _millis(time: datetime) -> int:
    return int(time.timestamp() * 1000)


def _time(millis: int) -> datetime:
    return datetime.fromtimestamp(millis / 1000, UTC)
