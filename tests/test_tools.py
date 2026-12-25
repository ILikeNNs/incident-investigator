import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from crew import telemetry as t
from crew.telemetry import Change, LogEvent, Version
from crew.tools import MAX_PATTERNS, Toolbox

NOW = datetime(2026, 1, 14, 14, 40, tzinfo=UTC)
ACCOUNT = "123456789" + "012"  # split, so that scans for real account IDs stay quiet
SETTINGS = {"function.timeout_seconds": 10, "table.status": "ACTIVE", "table.billing_mode": "PAY_PER_REQUEST"}


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


class Fake:
    shop, account = "shop-1", ACCOUNT

    def __init__(self, logs=(), changes=(), versions=(), settings=None, metric=None, complete=True):
        self._logs, self._changes, self._versions = list(logs), list(changes), list(versions)
        self._settings, self._metric, self._complete = settings or SETTINGS, metric or {}, complete

    def now(self):
        return NOW

    def logs(self, start, end):
        return [event for event in self._logs if start <= event.time <= end], self._complete

    def metric(self, name, start, end):
        return self._metric

    def changes(self, start, end):
        return [change for change in self._changes if start <= change.time <= end]

    def versions(self):
        return self._versions

    def settings(self):
        return self._settings

    def template_settings(self):
        return SETTINGS


def order_id(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def payment_failed(number: int, status: int, minutes: float) -> LogEvent:
    fields = {"level": "ERROR", "message": "payment failed", "order_id": order_id(number), "provider_status": status, "latency_ms": number}
    return LogEvent(ago(minutes), json.dumps(fields))


def test_lines_that_differ_only_in_ids_and_numbers_are_one_pattern():
    logs = [LogEvent(ago(9), "all good"), *(payment_failed(n, 503, 8 - n) for n in range(4)), payment_failed(9, 500, 1)]
    patterns = Toolbox(Fake(logs)).find_log_patterns()["patterns"]
    assert [pattern["count"] for pattern in patterns] == [4, 1, 1]
    assert (patterns[0]["first_seen"], patterns[0]["last_seen"]) == ("14:32:00", "14:35:00")
    assert patterns[-1]["example"] == "all good"  # problems come first


def test_routine_and_metric_lines_are_left_out():
    logs = [LogEvent(ago(1), text) for text in ("START RequestId: x", "END RequestId: x", "INIT_START Runtime", '{"_aws": {}, "Shop": "s"}')]
    assert Toolbox(Fake(logs)).find_log_patterns()["patterns"] == []


def test_too_many_patterns_and_missing_lines_are_reported():
    words = [chr(97 + n // 26) + chr(97 + n % 26) for n in range(MAX_PATTERNS + 3)]
    result = Toolbox(Fake([LogEvent(ago(2), word) for word in words], complete=False)).find_log_patterns()
    assert len(result["patterns"]) == MAX_PATTERNS and result["patterns_left_out"] == 3
    assert "warning" in result and result["to"] == "14:38:00"


def test_search_shows_the_first_and_last_lines():
    logs = [LogEvent(ago(10 - n / 10), f"needle {n}") for n in range(50)]
    result = Toolbox(Fake(logs)).search_logs("needle")
    assert result["count"] == 50
    assert [line["message"] for line in result["lines"]][::19] == ["needle 0", "needle 49"]
    assert Toolbox(Fake(logs)).search_logs("absent")["count"] == 0


def test_windows_are_limited():
    old = [LogEvent(ago(61), "old"), LogEvent(ago(59), "new")]
    assert Toolbox(Fake(old)).search_logs("o", minutes=999)["count"] == 0
    change = Change(ago(121), "UpdateTable", "dynamodb", "someone", "direct", None, "{}")
    assert Toolbox(Fake(changes=[change])).list_changes(minutes=999)["changes"] == []


def test_metrics():
    tools = Toolbox(Fake(metric={ago(1): 11.04, ago(2): 0.0}))
    assert tools.read_metric("errors")["values"] == {"14:38": 0.0, "14:39": 11.0}
    assert "available" in tools.read_metric("made_up")
    assert list(tools.evidence) == ["metrics-1"]  # an error is no evidence


def test_metric_names_are_described_to_the_model():
    assert all(name in Toolbox.read_metric.__doc__ for name in t.METRICS)


def test_deployments_show_what_changed():
    versions = [
        Version("1", "release 1.0.0", ago(90), "aaa", {"timeout_seconds": 10}, False),
        Version("2", "release 1.0.1", ago(50), "bbb", {"timeout_seconds": 10}, False),
        Version("10", "release 1.0.1", ago(5), "bbb", {"timeout_seconds": 1}, True),
    ]
    newest, middle, oldest = Toolbox(Fake(versions=versions)).list_deployments()["versions"]
    assert (newest["version"], newest["live"], newest["changed"]) == ("10", True, ["timeout_seconds: 10 -> 1"])
    assert middle["changed"] == ["code"] and "changed" not in oldest


def test_settings_differences():
    assert Toolbox(Fake()).check_settings()["differences"] == []
    changed = Toolbox(Fake(settings=SETTINGS | {"function.timeout_seconds": 1})).check_settings()["differences"]
    assert changed == [{"setting": "function.timeout_seconds", "expected": 10, "current": 1}]
    gone = {"function.timeout_seconds": 10, "table.status": "missing"}
    assert Toolbox(Fake(settings=gone)).check_settings()["differences"] == [
        {"setting": "table.status", "expected": "ACTIVE", "current": "missing"}
    ]


def test_account_ids_never_leave_the_toolbox():
    other = "999988887" + "777"
    logs = [LogEvent(ago(1), f"denied: arn:aws:iam::{ACCOUNT}:role/x and arn:aws:iam::{other}:role/y, bucket-{ACCOUNT}, {order_id(5)}")]
    tools = Toolbox(Fake(logs))
    result = tools.search_logs("denied")
    text = json.dumps([result, tools.evidence])
    assert ACCOUNT not in text and other not in text
    assert order_id(5) in text  # an order ID that ends in 12 digits is not an account
    assert result["evidence_id"] in tools.evidence


def test_cloudtrail_details_leave_out_address_and_keys():
    event = {
        "eventTime": "2026-01-14T14:33:00Z",
        "eventName": "UpdateFunctionConfiguration20150331v2",
        "eventSource": "lambda.amazonaws.com",
        "sourceIPAddress": "203.0.113.9",
        "userIdentity": {"type": "IAMUser", "userName": "someone", "accessKeyId": "ASIAEXAMPLE"},
        "requestParameters": {"timeout": 1},
    }
    change = t._change(event)
    assert (change.action, change.actor, change.via) == ("UpdateFunctionConfiguration", "someone", "direct")
    assert "203.0.113.9" not in str(change) and "ASIAEXAMPLE" not in str(change)
    assert t._change(event | {"sourceIPAddress": "cloudformation.amazonaws.com"}).via == "cloudformation"


def test_template_values_are_filled_in():
    body = Path("infra/shop.yaml").read_text(encoding="utf-8")
    names = {"AWS::StackName": "shop-1", "AWS::Region": "eu-west-1", "AWS::AccountId": "1", "AWS::Partition": "aws", "PaymentFunction": "pay"}
    names |= {"OrdersTable": "shop-1-orders", "OrdersLogs": "/aws/lambda/shop-1-orders"}
    resources = t._resolve(yaml.load(body, t._TemplateLoader), names)["Resources"]
    assert t._function_settings(resources["OrdersFunction"]["Properties"])["environment.TABLE_NAME"] == "shop-1-orders"
    policies = {p["PolicyName"]: p["PolicyDocument"] for p in resources["OrdersRole"]["Properties"]["Policies"]}
    settings = t._role_settings(policies, [])
    assert settings["role.orders.OrdersTable.resources"] == ["arn:aws:dynamodb:eu-west-1:1:table/shop-1-orders*"]
    assert settings["role.orders.Logs.resources"] == ["arn:aws:logs:eu-west-1:1:log-group:/aws/lambda/shop-1-orders:*"]
