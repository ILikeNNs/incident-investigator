"""Steady test traffic: invented orders sent to a shop's live version."""

import ctypes
import json
import random
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError

from lab.shop import Shop

PRODUCTS = [("Desk lamp", 3_900), ("Notebook", 650), ("Office chair", 18_900), ("Monitor stand", 5_400), ("Webcam", 7_200)]


def order() -> dict:
    names = random.sample(PRODUCTS, random.randint(1, 3))
    result = {
        "order_id": str(uuid.uuid4()),
        "customer": f"customer-{random.randint(1, 9_999)}",
        "items": [{"name": name, "price_cents": price, "quantity": random.randint(1, 3)} for name, price in names],
    }
    if random.random() < 0.4:
        result["discount_code"] = "WELCOME10"
    return result


def _stay_awake() -> None:
    """Keep Windows out of standby, which would stop the orders. Holds until the calling thread ends."""
    if sys.platform == "win32":
        continuous, system_required = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(continuous | system_required))


class Traffic:
    """Use as a context manager. Sends orders in the background until the block ends."""

    def __init__(self, session: boto3.Session, shop: Shop, per_second: float = 2):
        self.function = shop.function
        self.interval = 1 / per_second
        # No retries: each order must count once, and failures are what we want to see.
        config = Config(read_timeout=30, retries={"total_max_attempts": 1}, max_pool_connections=60)
        self.client = session.client("lambda", config=config)
        self.results: list[tuple[float, str]] = []  # (time sent, "ok" or the kind of failure)
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=60)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()
        self._pool.shutdown()

    def outcomes(self, since: float) -> Counter:
        return Counter(outcome for sent, outcome in list(self.results) if sent >= since)

    def _run(self) -> None:
        _stay_awake()
        while not self._stop.wait(self.interval):
            self._pool.submit(self._send)

    def _send(self) -> None:
        sent = time.time()
        try:
            response = self.client.invoke(FunctionName=self.function, Qualifier="live", Payload=json.dumps(order()))
            with response["Payload"] as body:
                reply = json.loads(body.read())
            if "FunctionError" not in response:
                outcome = "ok"
            else:
                outcome = reply.get("errorType") or reply.get("errorMessage", "unknown error")[:80]
        except self.client.exceptions.TooManyRequestsException:
            outcome = "throttled"
        except BotoCoreError as error:  # the test computer's own connection problems, not the shop's
            outcome = f"client: {type(error).__name__}"
        except Exception as error:
            outcome = f"client: {type(error).__name__}: {error}"[:120]
        self.results.append((sent, outcome))
