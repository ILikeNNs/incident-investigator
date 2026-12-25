"""Put the crew into AWS, so that an alarm of a demo shop starts it. Run scripts/deploy_runbooks.py first.

    python scripts/deploy_crew.py [--profile NAME]      deploy, or update after a change
    python scripts/deploy_crew.py --setup               first: the storage, then asks for the OpenAI key and an email address
    python scripts/deploy_crew.py --check               which role may read what, tried inside the hosted crew
    python scripts/deploy_crew.py --pause | --resume    ignore alarms, or react to them again
    python scripts/deploy_crew.py --delete              remove everything, including the reports and the key
"""

import argparse
import getpass
import hashlib
import io
import json
import shutil
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import boto3
from botocore.exceptions import ClientError

from lab.shop import PROJECT, REGION, delete_stack, deploy_stack

STACK = f"{PROJECT}-crew"
SECRET = f"{PROJECT}-openai-key"
BUILD = ROOT / "build" / "crew"


def outputs(session: boto3.Session, stack: str = STACK) -> dict[str, str]:
    description = session.client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    return {output["OutputKey"]: output["OutputValue"] for output in description.get("Outputs", [])}


def crew_package() -> bytes:
    """The crew and its dependencies for AgentCore, which runs Linux on ARM."""
    shutil.rmtree(BUILD, ignore_errors=True)
    target = ["--python-platform", "aarch64-manylinux_2_28", "--python-version", "3.12", "--only-binary=:all:", "--target", str(BUILD)]
    subprocess.run(["uv", "pip", "install", "-q", *target, "-r", str(ROOT / "requirements.txt")], check=True)
    files = {path.relative_to(BUILD).as_posix(): path for path in BUILD.rglob("*") if path.is_file()}
    files |= {f"crew/{path.name}": path for path in (ROOT / "crew").glob("*.py")}
    files |= {f"runbooks/{path.name}": path for path in (ROOT / "runbooks").glob("*.md")}
    return package(files, {"main.py": "from crew.hosted import serve\n\nserve()\n"})


def package(files: dict[str, Path], texts: dict[str, str] | None = None) -> bytes:
    """A zip that is the same for the same content, so an unchanged package isn't deployed again."""
    contents = {name: path.read_bytes() for name, path in files.items() if "__pycache__" not in name and not name.startswith("bin/")}
    contents |= {name: text.encode() for name, text in (texts or {}).items()}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name in sorted(contents):
            entry = zipfile.ZipInfo(name)
            entry.external_attr = 0o644 << 16
            entry.create_system = 3
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, contents[name])
    return buffer.getvalue()


def upload(bucket, name: str, data: bytes) -> str:
    key = f"packages/{name}-{hashlib.sha256(data).hexdigest()[:16]}.zip"
    if not any(True for _ in bucket.objects.filter(Prefix=key)):
        bucket.put_object(Key=key, Body=data)
    print(f"{key}: {len(data) / 1e6:.1f} MB", flush=True)
    return key


def deploy(session: boto3.Session, storage_only: bool = False) -> None:
    cloudformation = session.client("cloudformation")
    try:
        bucket_name = outputs(session)["Bucket"]
    except ClientError as error:
        if "does not exist" not in str(error):
            raise
        deploy_stack(cloudformation, STACK, "crew.yaml", {})
        bucket_name = outputs(session)["Bucket"]
    print("storage ready", flush=True)
    if storage_only:
        return
    bucket = session.resource("s3").Bucket(bucket_name)
    parameters = {
        "CrewPackage": upload(bucket, "crew", crew_package()),
        "TriggerPackage": upload(bucket, "trigger", package({"app.py": ROOT / "trigger" / "app.py"})),
        "KnowledgeBaseId": outputs(session, f"{PROJECT}-runbooks")["KnowledgeBaseId"],
    }
    deploy_stack(cloudformation, STACK, "crew.yaml", parameters)
    print("crew ready", flush=True)


def setup(session: boto3.Session) -> None:
    """Typed in here, the key ends up neither on the screen nor in the shell's history."""
    deploy(session, storage_only=True)
    if key := getpass.getpass("OpenAI key (hidden, Enter to skip): ").strip():
        session.client("secretsmanager").put_secret_value(SecretId=SECRET, SecretString=key)
        print("key stored in Secrets Manager")
    if address := input("Email address for the reports (Enter to skip): ").strip():
        session.client("sns").subscribe(TopicArn=outputs(session)["Topic"], Protocol="email", Endpoint=address)
        print("now click the link in the email from AWS Notifications")


def check(session: boto3.Session) -> bool:
    response = session.client("bedrock-agentcore").invoke_agent_runtime(
        agentRuntimeArn=outputs(session)["RuntimeArn"],
        runtimeSessionId=f"check-access-{uuid.uuid4()}",
        contentType="application/json",
        accept="application/json",
        payload=json.dumps({"action": "check-access"}).encode(),
    )
    access = json.loads(response["response"].read())
    expected = {
        "crew": {"openai key": "allowed", "logs": "refused", "metrics": "refused", "changes": "refused"},
        "logs": {"openai key": "refused", "logs": "allowed", "metrics": "refused", "changes": "refused"},
        "metrics": {"openai key": "refused", "logs": "refused", "metrics": "allowed", "changes": "refused"},
        "changes": {"openai key": "refused", "logs": "refused", "metrics": "refused", "changes": "allowed"},
    }
    for role, wanted in expected.items():
        for what, outcome in wanted.items():
            actual = access[role][what]
            print(f"{'ok  ' if actual == outcome else 'FAIL'} {role} role reads {what}: {actual}")
    return access == expected


def switch(session: boto3.Session, on: bool) -> None:
    events, rule = session.client("events"), outputs(session)["Rule"]
    events.enable_rule(Name=rule) if on else events.disable_rule(Name=rule)
    print("the crew reacts to alarms" if on else "the crew ignores alarms")


def delete(session: boto3.Session) -> None:
    session.resource("s3").Bucket(outputs(session)["Bucket"]).objects.all().delete()
    # Without a waiting period, so that the stack can be created again under the same name.
    session.client("secretsmanager").delete_secret(SecretId=SECRET, ForceDeleteWithoutRecovery=True)
    delete_stack(session.client("cloudformation"), STACK)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default="incident-investigator-dev")
    action = parser.add_mutually_exclusive_group()
    for name in ("setup", "check", "pause", "resume", "delete"):
        action.add_argument(f"--{name}", action="store_true")
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=REGION)
    if args.setup:
        setup(session)
        return 0
    if args.check:
        return 0 if check(session) else 1
    if args.pause or args.resume:
        switch(session, on=args.resume)
    elif args.delete:
        delete(session)
    else:
        deploy(session)
    return 0


if __name__ == "__main__":
    sys.exit(main())
