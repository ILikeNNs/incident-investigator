"""Control the demo app.

    python -m lab deploy                      deploy the shared stack and shop 1
    python -m lab traffic --seconds 60        send normal orders and show the results
    python -m lab inject timeout              break the shop
    python -m lab restore                     put it back to normal
    python -m lab prove [fault ...]           check that each fault raises its alarm, three times in a row
    python -m lab delete [--all]              remove the shop (--all: the shared stack too)

--shops 1-11 applies a command to several copies at once. "prove" then spreads the faults over the copies.
"""

import argparse
import json
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from lab.faults import FAULTS
from lab.shop import REGION, ROOT, Lab, Shop
from lab.traffic import Traffic

interrupted = threading.Event()


def say(message: str) -> None:
    print(f"{datetime.now():%H:%M:%S}  {message}", flush=True)


def wait_until(condition, limit: float, pause: float = 5) -> float | None:
    """Return the seconds it took, or None when the limit passed."""
    started = time.monotonic()
    while time.monotonic() - started < limit:
        if condition():
            return time.monotonic() - started
        if interrupted.wait(pause):
            raise InterruptedError
    return None


def is_healthy(shop: Shop, traffic: Traffic) -> bool:
    recent = traffic.outcomes(time.time() - 30)
    enough = recent.total() >= 40
    return enough and set(recent) == {"ok"} and set(shop.alarm_states().values()) == {"OK"}


def for_each(shops: list[Shop], action) -> list:
    """Run an action on all shops at the same time. On Ctrl+C, let each one restore its shop first."""
    with ThreadPoolExecutor(max_workers=len(shops)) as pool:
        futures = [pool.submit(action, shop) for shop in shops]
        try:
            return [future.result() for future in futures]
        except BaseException:
            interrupted.set()
            raise


def prove(shops: list[Shop], session: boto3.Session, names: list[str], rounds: int) -> bool:
    log = ROOT / "results" / f"faults-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    log.parent.mkdir(exist_ok=True)
    traffics = {shop.name: Traffic(session, shop) for shop in shops}
    waiting, results, lock = queue.SimpleQueue(), [], threading.Lock()
    for name in names:
        waiting.put(name)

    def work(shop: Shop) -> None:
        traffic = traffics[shop.name]
        shop.restore()
        with traffic:
            try:
                while True:
                    # A fault keeps its shop for all rounds, so that its rounds really are "in a row".
                    name = waiting.get_nowait()
                    for number in range(1, rounds + 1):
                        result = {"shop": shop.name, "round": number, **prove_once(shop, traffic, name)}
                        with lock:
                            results.append(result)
                            with log.open("a", encoding="utf-8") as file:
                                file.write(json.dumps(result) + "\n")
                            say(f"{'ok  ' if result['passed'] else 'FAIL'} {name} {number}/{rounds}  {result}")
            except queue.Empty:
                pass
            finally:
                shop.restore()

    for_each(shops, work)
    say(f"{sum(result['passed'] for result in results)} of {len(names) * rounds} passed, see {log.relative_to(ROOT)}")
    return all(result["passed"] for result in results)


def prove_once(shop: Shop, traffic: Traffic, name: str) -> dict:
    fault, started = FAULTS[name], datetime.now(UTC)
    result = {"fault": name, "started": started.isoformat(timespec="seconds"), "passed": False}
    if wait_until(lambda: is_healthy(shop, traffic), 420) is None:
        return result | {"problem": f"not healthy before the fault: {traffic.outcomes(time.time() - 30)} {shop.alarm_states()}"}
    injected = time.time()
    since = datetime.now(UTC) - timedelta(seconds=1)
    try:
        fault.inject(shop)
        expected = fault.alarm(shop)
        seconds = wait_until(lambda: shop.alarm_fired(expected, since), 480)
        outcomes = dict(traffic.outcomes(injected))
        others = [alarm for alarm in shop.alarm_states() if alarm != expected and shop.alarm_fired(alarm, since)]
    finally:
        shop.restore()
    return result | {
        "passed": seconds is not None,
        "seconds_to_alarm": seconds and round(seconds),
        "outcomes": outcomes,
        "other_alarms": others,
    }


def run(args: argparse.Namespace) -> bool:
    session = boto3.Session(profile_name=args.profile, region_name=REGION)
    shops = [Shop(session, number) for number in args.shops]
    match args.command:
        case "deploy":
            Lab(session).deploy()
            say("shared stack ready")
            for_each(shops, lambda shop: (shop.deploy(), say(f"{shop.name} ready")))
        case "traffic":
            traffics = {shop.name: Traffic(session, shop, args.per_second) for shop in shops}

            def send(shop: Shop) -> bool:
                with traffics[shop.name] as traffic:
                    interrupted.wait(args.seconds)
                outcomes = traffic.outcomes(0)
                say(f"{shop.name}: {outcomes.total()} orders: {dict(outcomes)}")
                return set(outcomes) == {"ok"}

            return all(for_each(shops, send))
        case "inject":
            for_each(shops, lambda shop: (FAULTS[args.fault].inject(shop), say(f"{args.fault} injected into {shop.name}")))
        case "restore":
            for_each(shops, lambda shop: (shop.restore(), say(f"{shop.name} is back to normal")))
        case "prove":
            unknown = set(args.faults) - set(FAULTS)
            if unknown:
                raise ValueError(f"unknown faults: {', '.join(sorted(unknown))}. Known: {', '.join(FAULTS)}")
            return prove(shops, session, args.faults or list(FAULTS), args.rounds)
        case "delete":
            for_each(shops, lambda shop: (shop.delete(), say(f"{shop.name} deleted")))
            if args.all:
                Lab(session).delete()
                say("shared stack deleted")
    return True


def shop_numbers(text: str) -> range:
    first, _, last = text.partition("-")
    numbers = range(int(first), int(last or first) + 1)
    if not numbers or numbers[0] < 1:
        raise ValueError(text)
    return numbers


def main() -> int:
    parser = argparse.ArgumentParser(prog="lab", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default="incident-investigator-dev")
    parser.add_argument("--shops", type=shop_numbers, default="1", help="shop copy, or a range such as 1-11 (default 1)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("deploy")
    traffic = commands.add_parser("traffic")
    traffic.add_argument("--seconds", type=int, default=60)
    traffic.add_argument("--per-second", type=float, default=2)
    commands.add_parser("inject").add_argument("fault", choices=FAULTS)
    commands.add_parser("restore")
    proof = commands.add_parser("prove")
    proof.add_argument("faults", nargs="*", metavar="fault")
    proof.add_argument("--rounds", type=int, default=3)
    commands.add_parser("delete").add_argument("--all", action="store_true")
    try:
        return 0 if run(parser.parse_args()) else 1
    except (KeyboardInterrupt, InterruptedError):
        print("Interrupted", file=sys.stderr)
        return 130
    except (ClientError, BotoCoreError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
