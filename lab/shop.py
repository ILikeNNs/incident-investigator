"""One copy of the demo app: deploy it, release to it, and put it back to its normal state."""

import base64
import hashlib
import io
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
REGION = "eu-west-1"
PROJECT = "incident-investigator"
LAB_STACK = f"{PROJECT}-lab"

# The normal state. Must match infra/shop.yaml.
TIMEOUT = 10
MEMORY = 512
TABLE_ACTIONS = ["dynamodb:GetItem", "dynamodb:PutItem"]

PATIENT = Config(retries={"total_max_attempts": 10, "mode": "standard"})  # many shops together reach AWS rate limits


def package(release: str, source: str | None = None) -> bytes:
    """Build the code package. The same input always gives the same bytes, so packages can be compared by hash."""
    source = source or (ROOT / "demo_app" / "app.py").read_text(encoding="utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, text in (("app.py", source), ("release.py", f'RELEASE = "{release}"\n')):
            entry = zipfile.ZipInfo(name)
            entry.external_attr = 0o644 << 16
            entry.create_system = 3
            archive.writestr(entry, text.replace("\r\n", "\n"))
    return buffer.getvalue()


def code_hash(code: bytes) -> str:
    return base64.b64encode(hashlib.sha256(code).digest()).decode()


def next_release(release: str) -> str:
    major, minor, patch = release.split(".")
    return f"{major}.{minor}.{int(patch) + 1}"


class Lab:
    """The shared stack: payment provider and package bucket."""

    def __init__(self, session: boto3.Session):
        self.session = session
        self.cloudformation = session.client("cloudformation", config=PATIENT)
        self.s3 = session.client("s3")

    def deploy(self) -> None:
        deploy_stack(self.cloudformation, LAB_STACK, "lab.yaml", {})

    def outputs(self) -> dict[str, str]:
        stack = self.cloudformation.describe_stacks(StackName=LAB_STACK)["Stacks"][0]
        return {output["OutputKey"]: output["OutputValue"] for output in stack["Outputs"]}

    def delete(self) -> None:
        bucket = self.session.resource("s3").Bucket(self.outputs()["PackageBucket"])
        bucket.objects.all().delete()
        delete_stack(self.cloudformation, LAB_STACK)


class Shop:
    def __init__(self, session: boto3.Session, number: int):
        self.name = f"{PROJECT}-shop-{number}"
        self.function = self.table_name = self.role = f"{self.name}-orders"
        self.errors_alarm = f"{self.name}-orders-errors"
        self.throttles_alarm = f"{self.name}-orders-throttles"
        self.lab = Lab(session)
        self.cloudformation = self.lab.cloudformation
        self.functions = session.client("lambda", config=PATIENT)
        self.tables = session.resource("dynamodb", config=PATIENT).meta.client
        self.iam = session.client("iam", config=PATIENT)
        self.cloudwatch = session.client("cloudwatch", config=PATIENT)

    # Stack

    def deploy(self) -> None:
        lab = self.lab.outputs()
        code = package("1.0.0")
        key = f"orders/{hashlib.sha256(code).hexdigest()}.zip"
        self.lab.s3.put_object(Bucket=lab["PackageBucket"], Key=key, Body=code)
        parameters = {"PackageBucket": lab["PackageBucket"], "PackageKey": key, "PaymentFunction": lab["ProviderFunction"]}
        deploy_stack(self.cloudformation, self.name, "shop.yaml", parameters)

    def delete(self) -> None:
        self.set_provider("normal")
        delete_stack(self.cloudformation, self.name)

    # Releases: like a simple CI pipeline, these go straight to Lambda and move the "live" alias

    def live(self) -> dict:
        return self.functions.get_function_configuration(FunctionName=self.function, Qualifier="live")

    def live_release(self) -> str:
        return re.fullmatch(r"release (\d+\.\d+\.\d+)", self.live()["Description"])[1]

    def release(self, release: str | None = None, source: str | None = None, **settings) -> str:
        """Publish a new version and make it live. Without a source, the code is the normal code."""
        release = release or next_release(self.live_release())
        self.functions.update_function_code(FunctionName=self.function, ZipFile=package(release, source))
        self._wait_updated()
        if settings:
            self.change_settings(publish=False, **settings)
        self._publish(release)
        return release

    def change_settings(self, publish: bool = True, **settings) -> None:
        self.functions.update_function_configuration(FunctionName=self.function, **settings)
        self._wait_updated()
        if publish:
            self._publish(self.live_release())

    def variables(self, **changes) -> dict:
        variables = {
            "SHOP_NAME": self.name,
            "TABLE_NAME": self.table_name,
            "PAYMENT_FUNCTION": f"{LAB_STACK}-payment-provider",
        }
        return {"Variables": variables | changes}

    def _publish(self, release: str) -> None:
        version = self.functions.publish_version(FunctionName=self.function, Description=f"release {release}")["Version"]
        self.functions.update_alias(FunctionName=self.function, Name="live", FunctionVersion=version)

    def _wait_updated(self) -> None:
        self.functions.get_waiter("function_updated_v2").wait(
            FunctionName=self.function, WaiterConfig={"Delay": 1, "MaxAttempts": 60}
        )

    # Other settings

    def set_provider(self, mode: str) -> None:
        self.tables.put_item(TableName=f"{LAB_STACK}-provider-mode", Item={"shop": self.name, "mode": mode})

    def set_table_actions(self, actions: list[str]) -> None:
        policy = self.iam.get_role_policy(RoleName=self.role, PolicyName="orders")["PolicyDocument"]
        statement = next(s for s in policy["Statement"] if s["Sid"] == "OrdersTable")
        if statement["Action"] != actions:
            statement["Action"] = actions
            self.iam.put_role_policy(RoleName=self.role, PolicyName="orders", PolicyDocument=json.dumps(policy))

    def table(self) -> dict | None:
        try:
            return self.tables.describe_table(TableName=self.table_name)["Table"]
        except self.tables.exceptions.ResourceNotFoundException:
            return None

    def set_max_writes(self, units: int) -> None:
        self.tables.update_table(TableName=self.table_name, OnDemandThroughput={"MaxWriteRequestUnits": units})
        self._wait_table()

    def _wait_table(self) -> None:
        self.tables.get_waiter("table_exists").wait(TableName=self.table_name, WaiterConfig={"Delay": 2, "MaxAttempts": 150})

    # Back to normal

    def restore(self) -> None:
        """Undo every fault, whichever one was injected. Safe to run at any time, also after a crash."""
        self.set_provider("normal")
        # Change only what differs. Needless calls would show up in CloudTrail as changes.
        if "ReservedConcurrentExecutions" in self.functions.get_function_concurrency(FunctionName=self.function):
            self.functions.delete_function_concurrency(FunctionName=self.function)
        self.set_table_actions(TABLE_ACTIONS)
        self._restore_table()

        live, release = self.live(), self.live_release()
        code_ok = live["CodeSha256"] == code_hash(package(release))
        settings_ok = (live["Timeout"], live["MemorySize"], live["Environment"]) == (TIMEOUT, MEMORY, self.variables())
        if not (code_ok and settings_ok):
            self.release(
                release if code_ok else next_release(release),
                Timeout=TIMEOUT,
                MemorySize=MEMORY,
                Environment=self.variables(),
            )

    def _restore_table(self) -> None:
        table = self.table()
        if table and table["TableStatus"] == "DELETING":
            self.tables.get_waiter("table_not_exists").wait(TableName=self.table_name, WaiterConfig={"Delay": 2, "MaxAttempts": 150})
            table = None
        if table is None:
            self.tables.create_table(
                TableName=self.table_name,
                BillingMode="PAY_PER_REQUEST",
                AttributeDefinitions=[{"AttributeName": "order_id", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "order_id", "KeyType": "HASH"}],
            )
            self._wait_table()
            return
        self._wait_table()
        if (self.table() or {}).get("OnDemandThroughput", {}).get("MaxWriteRequestUnits", -1) != -1:
            self.set_max_writes(-1)

    # Alarms

    def alarm_states(self) -> dict[str, str]:
        alarms = self.cloudwatch.describe_alarms(AlarmNames=[self.errors_alarm, self.throttles_alarm])["MetricAlarms"]
        return {alarm["AlarmName"]: alarm["StateValue"] for alarm in alarms}

    def alarm_fired(self, alarm: str, since: datetime) -> bool:
        return self.alarm_time(alarm, since) is not None

    def alarm_time(self, alarm: str, since: datetime) -> datetime | None:
        """Read from the alarm's history, so an alarm that has already cleared still counts."""
        pages = self.cloudwatch.get_paginator("describe_alarm_history").paginate(
            AlarmName=alarm, HistoryItemType="StateUpdate", StartDate=since
        )
        times = [
            item["Timestamp"]
            for page in pages
            for item in page["AlarmHistoryItems"]
            if json.loads(item["HistoryData"])["newState"]["stateValue"] == "ALARM"
        ]
        return min(times, default=None)

    def alarm_description(self, alarm: str) -> str:
        return self.cloudwatch.describe_alarms(AlarmNames=[alarm])["MetricAlarms"][0]["AlarmDescription"]


def deploy_stack(cloudformation, name: str, template: str, parameters: dict[str, str]) -> None:
    arguments = {
        "StackName": name,
        "TemplateBody": (ROOT / "infra" / template).read_text(encoding="utf-8"),
        "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()],
        "Capabilities": ["CAPABILITY_NAMED_IAM"],
        "Tags": [{"Key": "project", "Value": PROJECT}],
    }
    config = {"Delay": 5, "MaxAttempts": 120}
    try:
        cloudformation.create_stack(**arguments, OnFailure="DELETE")
        cloudformation.get_waiter("stack_create_complete").wait(StackName=name, WaiterConfig=config)
    except cloudformation.exceptions.AlreadyExistsException:
        try:
            cloudformation.update_stack(**arguments)
        except ClientError as error:
            if "No updates are to be performed" in str(error):
                return
            raise
        cloudformation.get_waiter("stack_update_complete").wait(StackName=name, WaiterConfig=config)


def delete_stack(cloudformation, name: str) -> None:
    cloudformation.delete_stack(StackName=name)
    cloudformation.get_waiter("stack_delete_complete").wait(StackName=name, WaiterConfig={"Delay": 5, "MaxAttempts": 120})
