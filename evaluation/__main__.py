"""How often does the crew find the injected fault?

    python -m evaluation replay                  run the crew on recorded incidents, for work on the prompts
    python -m evaluation live                    break real shops in AWS, for the numbers to publish
    python -m evaluation report results.jsonl    show the results of an earlier evaluation again

Both modes run the five tuning cases five times each and cost about $4 with OpenAI.
Live mode gives every run its own temporary shop, so no run sees traces of another, and deletes the shops afterwards.
The held-out cases need --held-out. Use it only when the prompts are final.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from crew.__main__ import knowledge_base
from crew.hosted import SETTLE_SECONDS
from crew.investigation import Alarm, investigate
from crew.models import MODELS
from crew.render import markdown
from crew.runbooks import LocalRunbooks, Runbooks
from crew.telemetry import AwsTelemetry, RecordedTelemetry, Telemetry, record
from evaluation.cases import CASES, TUNING, Answer, baseline, is_correct
from evaluation.scoring import cost, report
from lab.__main__ import interrupted, is_healthy, say, wait_until
from lab.faults import FAULTS
from lab.shop import PROJECT, REGION, ROOT, Shop
from lab.traffic import Traffic
from scripts.deploy_crew import outputs, switch

RECORDINGS = ROOT / "tests" / "recordings"
STACKS_AT_ONCE = 8  # CloudFormation refuses to create many stacks at the same moment
AT_ONCE = 5  # investigations; more would have to queue for CloudTrail, which allows two lookups per second
WAVE_SECONDS = 210  # between the starts of two rounds, so that their investigations don't overlap much

no_credit = threading.Event()  # set when the provider refuses to work because of its spending limit


class NotCounted(Exception):
    """The run says nothing about the crew. The message is the run's status."""


class Results:
    """Writes each run to disk at once, so nothing that was paid for gets lost."""

    def __init__(self, mode: str, provider: str):
        self.folder = ROOT / "results" / "evaluation" / f"{datetime.now():%Y%m%d-%H%M%S}-{provider}-{mode}"
        self.folder.mkdir(parents=True)
        self.common = {"mode": mode, "provider": provider, "models": MODELS[provider]}
        self.runs: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def add(self, case: str, number: int, result: dict[str, Any]) -> None:
        run = {"case": case, "round": number, **self.common, **result}
        with self._lock:
            self.runs.append(run)
            with (self.folder / "runs.jsonl").open("a", encoding="utf-8") as file:
                file.write(json.dumps(run) + "\n")
            mark = {True: "ok   ", False: "WRONG"}.get(run.get("correct"), "-    ")
            told = f"{run['category']}, {run['resource']}, {run['confidence']}" if run["status"] == "answered" else run.get("problem", "")
            say(f"{mark} {case} {number}: {run['status']} {told}")

    def finish(self) -> str:
        text = report(self.runs)
        (self.folder / "report.md").write_text(text, encoding="utf-8")
        return f"{text}\nSaved in {self.folder.relative_to(ROOT)}"


def score(case: str, telemetry: Telemetry, alarm: Alarm, provider: str, runbooks: Runbooks, saved_as: Path) -> dict[str, Any]:
    """Let the baseline and the crew investigate the same incident, and compare both with the truth."""
    simple = baseline(telemetry)
    result = {"shop": telemetry.shop, "baseline": asdict(simple), "baseline_correct": is_correct(case, telemetry.shop, simple)}
    started = time.monotonic()
    try:
        found = asyncio.run(investigate(telemetry, alarm, provider, runbooks=runbooks))
    except Exception as error:  # noqa: BLE001 - a crew that breaks down is a result, too
        problem = f"{type(error).__name__}: {error}"[:300]
        _stop_without_credit(problem)
        return result | {"status": "failed", "correct": False, "problem": problem}
    _stop_without_credit(str(found.missing))
    saved_as.with_suffix(".md").write_text(markdown(found), encoding="utf-8")
    answer = Answer(found.postmortem.category, found.postmortem.resource, found.postmortem.caused_by_change)
    return result | {
        "status": "answered",
        "correct": is_correct(case, telemetry.shop, answer),
        "change_correct": answer.caused_by_change == CASES[case].caused_by_change,
        **asdict(answer),
        "confidence": found.confidence,
        "writer_confidence": found.postmortem.confidence,
        "problems": found.problems,
        "missing": found.missing,
        "seconds": round(time.monotonic() - started),
        "usage": found.usage,
        "dollars": cost(provider, found.usage),
    }


def _stop_without_credit(text: str) -> None:
    if "insufficient_quota" in text or "billing" in text.lower():
        no_credit.set()
        raise NotCounted("no credit")


def _guarded(results: Results, case: str, number: int, run) -> None:
    """One run. Whatever happens to it, the others go on."""
    try:
        if no_credit.is_set():
            raise NotCounted("no credit")
        result = run()
    except NotCounted as reason:
        result = {"status": str(reason)}
    except InterruptedError:
        raise
    except Exception as error:  # noqa: BLE001 - a problem of the lab; the crew's own are handled in score()
        result = {"status": "lab problem", "problem": f"{type(error).__name__}: {error}"[:300]}
        say(f"{case} {number}: {result['problem']}")
        result["problem"] = type(error).__name__  # AWS messages can hold the account ID, so they stay out of the file
    results.add(case, number, result)


def replay(names: list[str], rounds: int, provider: str) -> str:
    paths = {name: RECORDINGS / f"{name}.json.gz" for name in names}
    if absent := [name for name, path in paths.items() if not path.exists()]:
        raise ValueError(f"no recording of {', '.join(absent)}. Live mode makes them with --record.")
    results = Results("replay", provider)

    def run(name: str, number: int) -> None:
        telemetry = RecordedTelemetry(paths[name])
        saved_as = results.folder / f"{name}-{number}"
        _guarded(results, name, number, lambda: score(name, telemetry, Alarm(**telemetry.alarm), provider, LocalRunbooks(), saved_as))

    with ThreadPoolExecutor(max_workers=2 * AT_ONCE) as pool:  # no AWS involved, so more can run at once
        list(pool.map(lambda job: run(*job), [(name, number) for number in range(1, rounds + 1) for name in names]))
    return results.finish()


def live(session: boto3.Session, names: list[str], rounds: int, provider: str, profile: str, recording: bool) -> str:
    results, runbooks = Results("live", provider), knowledge_base(profile)
    jobs = [(name, number) for number in range(1, rounds + 1) for name in names]
    first = _unused_number(session)
    shops = [Shop(session, first + index) for index in range(len(jobs))]
    say(f"creating shops {first}-{first + len(shops) - 1}. If this program is killed, delete them with:")
    say(f"  python -m lab --shops {first}-{first + len(shops) - 1} delete")
    stacks = threading.BoundedSemaphore(STACKS_AT_ONCE)
    clients = threading.Lock()  # a boto3 session must not create clients in several threads at once
    begin = time.monotonic() + 75  # by then, the shops exist

    def run(shop: Shop, name: str, number: int) -> None:
        _guarded(results, name, number, lambda: investigated(shop, name, number))

    def investigated(shop: Shop, name: str, number: int) -> dict[str, Any]:
        with stacks:
            _pause(0.01)  # stops here after an interruption
            shop.deploy()
        with clients:
            telemetry, traffic = AwsTelemetry(session, shop.name), Traffic(session, shop)
        _pause(begin + (number - 1) * len(names) / AT_ONCE * WAVE_SECONDS - time.monotonic())
        with traffic:
            if wait_until(lambda: is_healthy(shop, traffic), 420) is None:
                raise NotCounted("never healthy")
            shop.release()  # harmless, to tempt the crew
            _pause(20)
            injected = datetime.now(UTC) - timedelta(seconds=1)
            FAULTS[name].inject(shop)
            alarm = FAULTS[name].alarm(shop)
            if wait_until(lambda: shop.alarm_fired(alarm, injected), 480) is None:
                raise NotCounted("no alarm")
            fired = Alarm(alarm, shop.alarm_description(alarm), shop.alarm_time(alarm, injected).astimezone(UTC))
            _pause(SETTLE_SECONDS - (datetime.now(UTC) - fired.fired_at).total_seconds())  # as the hosted crew does
            if recording and number == 1:
                record(telemetry, results.folder / f"{name}.json.gz", 10, asdict(fired))
            return score(name, telemetry, fired, provider, runbooks, results.folder / f"{name}-{number}")

    with _hosted_crew_paused(session), ThreadPoolExecutor(max_workers=len(shops)) as pool:
        try:
            futures = [pool.submit(run, shop, *job) for shop, job in zip(shops, jobs, strict=True)]
            for future in futures:
                future.result()
        except BaseException:
            interrupted.set()
            raise
        finally:
            say("deleting the temporary shops")
            with ThreadPoolExecutor(max_workers=STACKS_AT_ONCE) as deleting:
                for shop, error in zip(shops, deleting.map(_delete, shops), strict=True):
                    if error:
                        say(f"could not delete {shop.name}: {error}")
    return results.finish()


def _delete(shop: Shop) -> str | None:
    try:
        shop.delete()
    except (ClientError, BotoCoreError) as error:
        return type(error).__name__
    return None


def _pause(seconds: float) -> None:
    if seconds > 0 and interrupted.wait(seconds):
        raise InterruptedError


def _unused_number(session: boto3.Session) -> int:
    """CloudTrail remembers deleted shops, so a number is never used twice. CloudFormation lists them for 90 days."""
    names = session.client("cloudformation").get_paginator("list_stacks").paginate().search("StackSummaries[].StackName")
    used = [int(match[1]) for name in names if (match := re.fullmatch(rf"{PROJECT}-shop-(\d+)", name))]
    return max(used, default=0) + 1


@contextmanager
def _hosted_crew_paused(session: boto3.Session) -> Iterator[None]:
    """Otherwise it would investigate the same alarms, at the same price, and send an email for each."""
    try:
        rule = outputs(session)["Rule"]
    except ClientError:  # not deployed
        yield
        return
    was_on = session.client("events").describe_rule(Name=rule)["State"] == "ENABLED"
    if was_on:
        switch(session, on=False)
    try:
        yield
    finally:
        if was_on:
            switch(session, on=True)


def main() -> int:
    parser = argparse.ArgumentParser(prog="evaluation", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for mode in ("replay", "live"):
        command = commands.add_parser(mode)
        command.add_argument("cases", nargs="*", metavar="case", help=f"default: {' '.join(TUNING)}")
        command.add_argument("--rounds", type=int, default=5)
        command.add_argument("--provider", choices=MODELS, default="openai")
        command.add_argument("--held-out", action="store_true", help="allow the held-out cases. Only when the prompts are final")
    command.add_argument("--profile", default="incident-investigator-dev")
    command.add_argument("--record", action="store_true", help="save the first round's incidents, for replay mode")
    commands.add_parser("report").add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "report":
            print(report([json.loads(line) for line in args.file.read_text(encoding="utf-8").splitlines()]))
            return 0
        names = args.cases or (list(CASES) if args.held_out else TUNING)
        if unknown := set(names) - set(CASES):
            raise ValueError(f"unknown cases: {', '.join(sorted(unknown))}")
        if not args.held_out and (kept := [name for name in names if CASES[name].held_out]):
            raise ValueError(f"held out until the prompts are final: {', '.join(kept)}")
        if args.provider == "openai" and not os.environ.get("OPENAI_API_KEY", "").strip():
            raise ValueError("OPENAI_API_KEY is not set")
        if args.command == "replay":
            print(replay(names, args.rounds, args.provider))
        else:
            session = boto3.Session(profile_name=args.profile, region_name=REGION)
            print(live(session, names, args.rounds, args.provider, args.profile, args.record))
        return 1 if no_credit.is_set() else 0
    except (KeyboardInterrupt, InterruptedError):
        print("Interrupted", file=sys.stderr)
        return 130
    except (ClientError, BotoCoreError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
