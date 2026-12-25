"""Run the crew on a recorded incident.

    python -m crew tests/recordings/timeout.json.gz [--provider openai] [--runs 1]

Costs a few cents per run. Results are saved in results/crew/.
"""

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

import boto3

from crew.investigation import Alarm, investigate
from crew.models import MODELS, REGION
from crew.render import markdown
from crew.runbooks import KnowledgeBaseRunbooks, LocalRunbooks, Runbooks
from crew.telemetry import RecordedTelemetry

# What stops working for --break, to see how the crew copes.
READS = {"logs": ["logs"], "metrics": ["metric"], "changes": ["changes", "versions", "settings"]}


def knowledge_base(profile: str) -> KnowledgeBaseRunbooks:
    session = boto3.Session(profile_name=profile, region_name=REGION)
    stack = session.client("cloudformation").describe_stacks(StackName="incident-investigator-runbooks")["Stacks"][0]
    outputs = {output["OutputKey"]: output["OutputValue"] for output in stack["Outputs"]}
    return KnowledgeBaseRunbooks(session.client("bedrock-agent-runtime"), outputs["KnowledgeBaseId"])


async def run(path: Path, provider: str, number: int, broken: list[str], runbooks: Runbooks) -> bool:
    telemetry = RecordedTelemetry(path)

    def refuse(*_):
        raise PermissionError("access denied")

    for read in (read for group in broken for read in READS[group]):
        setattr(telemetry, read, refuse)
    # The recordings were made about 90 seconds after the alarm.
    alarm = Alarm(
        name=f"{telemetry.shop}-orders-errors",
        description="The orders service failed at least 5 times in one minute.",
        fired_at=telemetry.now() - timedelta(seconds=90),
    )
    name, started = path.name.removesuffix(".json.gz"), time.monotonic()
    try:
        found = await investigate(telemetry, alarm, provider, runbooks=runbooks)
    except Exception as error:  # noqa: BLE001 - one failed run must not stop the others
        print(f"{name} #{number}: FAILED {type(error).__name__}: {str(error)[:400]}")
        return False
    folder = Path("results/crew")
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{name}-{number}"
    stem.with_suffix(".md").write_text(markdown(found), encoding="utf-8")
    data = asdict(found) | {
        "provider": provider,
        "reports": {group: report.model_dump() for group, report in found.reports.items()},
        "postmortem": found.postmortem.model_dump(),
    }
    stem.with_suffix(".json").write_text(json.dumps(data, default=str, indent=1), encoding="utf-8")
    result = found.postmortem
    print(
        f"{name} #{number}: {result.category}, {result.resource}, change: {result.caused_by_change}, confidence: {found.confidence}, "
        f"{time.monotonic() - started:.0f} s\n  root cause: {result.root_cause.statement}\n  lowered: {found.lowered_because}, "
        f"problems: {found.problems}, missing: {found.missing}\n  usage: {found.usage}\n  {stem.with_suffix('.md')}"
    )
    return True


async def run_all(paths: list[Path], provider: str, runs: int, broken: list[str], runbooks: Runbooks) -> bool:
    return all(await asyncio.gather(*(run(path, provider, number, broken, runbooks) for path in paths for number in range(1, runs + 1))))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("recordings", nargs="+", type=Path)
    parser.add_argument("--provider", choices=MODELS, default="openai")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--break", dest="broken", nargs="*", choices=READS, default=[], help="make a specialist's AWS reads fail")
    parser.add_argument("--knowledge-base", action="store_true", help="search the runbooks in AWS instead of the local files")
    parser.add_argument("--profile", default="incident-investigator-dev", help="AWS profile for --knowledge-base")
    args = parser.parse_args()
    runbooks = knowledge_base(args.profile) if args.knowledge_base else LocalRunbooks()
    return 0 if asyncio.run(run_all(args.recordings, args.provider, args.runs, args.broken, runbooks)) else 1


if __name__ == "__main__":
    sys.exit(main())
