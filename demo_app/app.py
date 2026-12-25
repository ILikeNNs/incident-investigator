"""Orders service: checks an order for fraud, takes the payment and stores the order."""

import json
import os
import time
from array import array

import boto3
from botocore.config import Config

from release import RELEASE

SHOP = os.environ["SHOP_NAME"]
TABLE_NAME = os.environ["TABLE_NAME"]
PAYMENT_FUNCTION = os.environ["PAYMENT_FUNCTION"]

table = boto3.resource(
    "dynamodb", config=Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 2, "mode": "standard"})
).Table(TABLE_NAME)
payments = boto3.client("lambda", config=Config(read_timeout=60, retries={"total_max_attempts": 1}))

_risk_scores = None


class PaymentError(Exception):
    pass


def handler(event, context):
    order_id = event["order_id"]
    log("INFO", "order received", order_id=order_id, items=len(event["items"]))

    if "Item" in table.get_item(Key={"order_id": order_id}, ProjectionExpression="order_id"):
        log("INFO", "order already processed", order_id=order_id)
        return {"order_id": order_id, "status": "duplicate"}

    check_fraud(event)
    amount = total(event)
    payment_id = charge(order_id, amount)
    table.put_item(
        Item={
            "order_id": order_id,
            "customer": event["customer"],
            "items": event["items"],
            "amount_cents": amount,
            "payment_id": payment_id,
            "receipt": receipt(event, amount),
        }
    )
    log("INFO", "order confirmed", order_id=order_id, amount_cents=amount)
    return {"order_id": order_id, "status": "confirmed"}


def total(order):
    amount = sum(item["price_cents"] * item["quantity"] for item in order["items"])
    code = order.get("discount_code")
    if code:
        amount = amount * 90 // 100
    return amount


def check_fraud(order):
    """Look up the customer in the risk scores, which are held in memory (about 100 MB)."""
    global _risk_scores
    if _risk_scores is None:
        _risk_scores = array("f", [0.01]) * (25 * 1024 * 1024)
    if _risk_scores[int(order["customer"].rsplit("-", 1)[1])] > 0.9:
        raise ValueError("order rejected: customer risk is too high")


def charge(order_id, amount):
    started = time.monotonic()
    log("INFO", "payment started", order_id=order_id, amount_cents=amount)
    response = payments.invoke(
        FunctionName=PAYMENT_FUNCTION,
        Payload=json.dumps({"merchant": SHOP, "order_id": order_id, "amount_cents": amount}),
    )
    reply = json.loads(response["Payload"].read())
    status = reply.get("status", 500)
    latency = round((time.monotonic() - started) * 1000)
    record_payment(latency, failed=status != 200)
    if status != 200:
        log("ERROR", "payment failed", order_id=order_id, provider_status=status, latency_ms=latency)
        raise PaymentError(f"payment provider returned {status}")
    log("INFO", "payment accepted", order_id=order_id, latency_ms=latency)
    return reply["payment_id"]


def receipt(order, amount):
    lines = [f"{item['quantity']} x {item['name']:<60}{item['price_cents']:>12}" for item in order["items"]]
    terms = "Returns are accepted within 30 days in the original packaging. " * 150
    return "\n".join([f"Order {order['order_id']}", *lines, f"Total {amount}", terms])


def log(level, message, **fields):
    print(json.dumps({"level": level, "message": message, "release": RELEASE, **fields}))


def record_payment(latency, failed):
    """Publish metrics through the log (CloudWatch embedded metric format)."""
    metrics = [{"Name": "PaymentLatency", "Unit": "Milliseconds"}, {"Name": "PaymentFailures", "Unit": "Count"}]
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {"Namespace": "incident-investigator", "Dimensions": [["Shop"]], "Metrics": metrics}
                    ],
                },
                "Shop": SHOP,
                "PaymentLatency": latency,
                "PaymentFailures": int(failed),
            }
        )
    )
