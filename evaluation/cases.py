"""The right answer for every fault, and the baseline that the crew has to beat."""

from __future__ import annotations

from dataclasses import dataclass

from crew.telemetry import Telemetry
from crew.tools import Toolbox

PROVIDER = "function:incident-investigator-lab-payment-provider"


@dataclass(frozen=True)
class Case:
    category: str
    resource: str  # {shop} stands for the shop's name
    caused_by_change: bool
    held_out: bool = False  # not used while the prompts can still change


@dataclass(frozen=True)
class Answer:
    category: str
    resource: str
    caused_by_change: bool


FUNCTION, TABLE, ROLE = "function:{shop}-orders", "table:{shop}-orders", "role:{shop}-orders"
CASES = {
    "code-defect": Case("code_defect", FUNCTION, True),
    "timeout": Case("timeout_setting", FUNCTION, True),
    "concurrency": Case("concurrency_limit", FUNCTION, True),
    "table-capacity": Case("database_capacity", TABLE, True),
    "payment-down": Case("downstream_dependency", PROVIDER, False),
    "wrong-table": Case("app_configuration", FUNCTION, True, held_out=True),
    "memory": Case("memory_setting", FUNCTION, True, held_out=True),
    "permission": Case("iam_permission", ROLE, True, held_out=True),
    "payment-slow": Case("downstream_dependency", PROVIDER, False, held_out=True),
    "table-deleted": Case("other", TABLE, True, held_out=True),
    "false-alarm": Case("undetermined", "unknown", False, held_out=True),
}
TUNING = [name for name, case in CASES.items() if not case.held_out]


def is_correct(name: str, shop: str, answer: Answer) -> bool:
    """Both the category and the resource have to match."""
    case = CASES[name]
    return (answer.category, answer.resource) == (case.category, case.resource.format(shop=shop))


# What the baseline blames for each setting, by the start of the setting's name.
BLAME = {
    "function.timeout_seconds": "timeout_setting",
    "function.memory_mb": "memory_setting",
    "function.reserved_concurrency": "concurrency_limit",
    "function.environment.": "app_configuration",
    "table.max_": "database_capacity",
    "role.": "iam_permission",
}


def baseline(telemetry: Telemetry) -> Answer:
    """Always blames the latest change: a setting that differs from the template, or else the newest release.

    It uses the crew's own tools, so it knows about changes before CloudTrail does.
    """
    tools = Toolbox(telemetry)
    for difference in tools.check_settings()["differences"]:
        setting = difference["setting"]
        category = next((blamed for start, blamed in BLAME.items() if setting.startswith(start)), "other")
        return Answer(category, f"{setting.split('.')[0]}:{telemetry.shop}-orders", caused_by_change=True)
    return Answer("code_defect", FUNCTION.format(shop=telemetry.shop), caused_by_change=True)
