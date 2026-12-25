"""The faults of the evaluation. Each one breaks a shop in one way; Shop.restore() undoes all of them."""

from collections.abc import Callable
from dataclasses import dataclass

from lab.shop import ROOT, TABLE_ACTIONS, Shop


@dataclass(frozen=True)
class Fault:
    description: str
    inject: Callable[[Shop], object]
    throttles: bool = False  # raises the throttles alarm instead of the errors alarm

    def alarm(self, shop: Shop) -> str:
        return shop.throttles_alarm if self.throttles else shop.errors_alarm


def defective_source() -> str:
    source = (ROOT / "demo_app" / "app.py").read_text(encoding="utf-8")
    good, bad = 'order.get("discount_code")', 'order["discount_code"]'
    if source.count(good) != 1:
        raise RuntimeError("the defect no longer fits demo_app/app.py")
    return source.replace(good, bad)


def raise_false_alarm(shop: Shop) -> None:
    shop.cloudwatch.set_alarm_state(
        AlarmName=shop.errors_alarm, StateValue="ALARM", StateReason="Threshold Crossed: 1 datapoint was greater than the threshold."
    )


FAULTS = {
    "code-defect": Fault("New version crashes on orders without a discount code", lambda s: s.release(source=defective_source())),
    "timeout": Fault("Function timeout cut to 1 second", lambda s: s.change_settings(Timeout=1)),
    "concurrency": Fault(
        "Reserved concurrency set to 0",
        lambda s: s.functions.put_function_concurrency(FunctionName=s.function, ReservedConcurrentExecutions=0),
        throttles=True,
    ),
    "table-capacity": Fault("Table's maximum write throughput set to 1", lambda s: s.set_max_writes(1)),
    "payment-down": Fault("Payment provider returns 503", lambda s: s.set_provider("unavailable")),
    "wrong-table": Fault(
        "Wrong table name in an environment variable",
        lambda s: s.change_settings(Environment=s.variables(TABLE_NAME=f"{s.table_name}-v2")),
    ),
    "memory": Fault("Function memory cut to 128 MB", lambda s: s.change_settings(MemorySize=128)),
    "permission": Fault(
        "Write permission removed from the role",
        lambda s: s.set_table_actions([a for a in TABLE_ACTIONS if a != "dynamodb:PutItem"]),
    ),
    "payment-slow": Fault("Payment provider becomes slow", lambda s: s.set_provider("slow")),
    "table-deleted": Fault("Table deleted", lambda s: s.tables.delete_table(TableName=s.table_name)),
    "false-alarm": Fault("Alarm triggered by hand, nothing is wrong", raise_false_alarm),
}
