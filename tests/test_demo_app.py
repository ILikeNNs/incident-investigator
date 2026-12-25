import io
import json
import sys
import types
from pathlib import Path

import pytest

from lab import faults, shop, traffic

ORDER = {"order_id": "o-1", "customer": "customer-7", "items": [{"name": "Webcam", "price_cents": 1_000, "quantity": 2}]}


class Table:
    def __init__(self):
        self.items = {}

    def get_item(self, Key, **_):
        return {"Item": self.items[Key["order_id"]]} if Key["order_id"] in self.items else {}

    def put_item(self, Item):
        self.items[Item["order_id"]] = Item


class Payments:
    reply = {"status": 200, "payment_id": "p-1"}

    def invoke(self, **_):
        return {"Payload": io.BytesIO(json.dumps(self.reply).encode())}


def load(monkeypatch, source=None):
    for name in ("SHOP_NAME", "TABLE_NAME", "PAYMENT_FUNCTION"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    monkeypatch.setitem(sys.modules, "release", types.SimpleNamespace(RELEASE="1.0.0"))
    app = types.ModuleType("app")
    exec(source or Path("demo_app/app.py").read_text(encoding="utf-8"), app.__dict__)
    app.table, app.payments = Table(), Payments()
    return app


def test_order_is_stored_once(monkeypatch):
    app = load(monkeypatch)
    assert app.handler(ORDER, None)["status"] == "confirmed"
    assert app.handler(ORDER, None)["status"] == "duplicate"
    stored = app.table.items["o-1"]
    assert stored["amount_cents"] == 2_000
    assert len(stored["receipt"]) > 8_000  # large enough for the table capacity fault


def test_discount(monkeypatch):
    app = load(monkeypatch)
    app.handler(ORDER | {"discount_code": "WELCOME10"}, None)
    assert app.table.items["o-1"]["amount_cents"] == 1_800


def test_provider_failure_is_an_error_and_a_metric(monkeypatch, capsys):
    app = load(monkeypatch)
    app.payments.reply = {"status": 503}
    with pytest.raises(app.PaymentError, match="503"):
        app.handler(ORDER, None)
    assert not app.table.items
    assert '"PaymentFailures": 1' in capsys.readouterr().out


def test_defect_only_hits_orders_without_a_code(monkeypatch):
    app = load(monkeypatch, faults.defective_source())
    assert app.handler(ORDER | {"discount_code": "WELCOME10"}, None)["status"] == "confirmed"
    with pytest.raises(KeyError):
        app.handler(ORDER | {"order_id": "o-2"}, None)


def test_packages_are_reproducible():
    assert shop.package("1.0.0") == shop.package("1.0.0") != shop.package("1.0.1")
    assert shop.next_release("1.0.9") == "1.0.10"


def test_traffic_orders_fit_the_app(monkeypatch):
    app = load(monkeypatch)
    for _ in range(20):
        assert app.handler(traffic.order(), None)["status"] == "confirmed"
