"""Put the runbooks into the Knowledge Base, or remove it.

    python scripts/deploy_runbooks.py [--profile NAME] [--delete]

Safe to run again after a runbook has changed. Takes about five minutes.
"""

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import boto3

from lab.shop import PROJECT, REGION, delete_stack, deploy_stack

STACK = f"{PROJECT}-runbooks"


def outputs(session: boto3.Session) -> dict[str, str]:
    stack = session.client("cloudformation").describe_stacks(StackName=STACK)["Stacks"][0]
    return {output["OutputKey"]: output["OutputValue"] for output in stack["Outputs"]}


def deploy(session: boto3.Session) -> None:
    started = time.monotonic()
    deploy_stack(session.client("cloudformation"), STACK, "runbooks.yaml", {})
    print(f"stack ready after {time.monotonic() - started:.0f} s", flush=True)
    stack = outputs(session)
    bucket = session.resource("s3").Bucket(stack["Bucket"])
    files = {path.name: path for path in (ROOT / "runbooks").glob("*.md")}
    for name, path in files.items():
        bucket.put_object(Key=name, Body=path.read_bytes(), ContentType="text/markdown")
    for item in bucket.objects.all():
        if item.key not in files:
            item.delete()

    agent = session.client("bedrock-agent")
    source = {"knowledgeBaseId": stack["KnowledgeBaseId"], "dataSourceId": stack["DataSourceId"]}
    job = agent.start_ingestion_job(**source)["ingestionJob"]
    while job["status"] not in ("COMPLETE", "FAILED", "STOPPED"):
        time.sleep(5)
        job = agent.get_ingestion_job(**source, ingestionJobId=job["ingestionJobId"])["ingestionJob"]
    print(f"ingestion {job['status']} after {time.monotonic() - started:.0f} s: {job.get('statistics')}", flush=True)
    if job["status"] != "COMPLETE":
        raise RuntimeError(f"the runbooks were not read: {job.get('failureReasons')}")


def delete(session: boto3.Session) -> None:
    session.resource("s3").Bucket(outputs(session)["Bucket"]).objects.all().delete()
    delete_stack(session.client("cloudformation"), STACK)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default="incident-investigator-dev")
    parser.add_argument("--delete", action="store_true")
    args = parser.parse_args()
    (delete if args.delete else deploy)(boto3.Session(profile_name=args.profile, region_name=REGION))
    return 0


if __name__ == "__main__":
    sys.exit(main())
