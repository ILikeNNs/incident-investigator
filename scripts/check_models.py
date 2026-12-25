"""Can Strands drive the models the way the crew needs?

For each model this checks a structured answer after two dependent tool calls, reasoning sent back unchanged,
and the settings on every request. It costs a few cents.
Run it again before upgrading Strands or changing a model:

    python scripts/check_models.py --provider openai              reads OPENAI_API_KEY
    python scripts/check_models.py --provider bedrock [--profile NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import re
import sys
import time
from contextlib import asynccontextmanager
from typing import Literal

from pydantic import BaseModel, Field
from strands import Agent, tool

REGION = "eu-west-1"
MODELS = {
    "bedrock": {
        "specialists": "eu.anthropic.claude-haiku-5-5",
        "writer": "eu.anthropic.claude-opus-5-5",
    },
    # Used during development. OpenAI may process requests outside the EU,
    # so send it invented demo data only.
    "openai": {
        "specialists": "gpt-6-luna",
        "writer": "gpt-6.2-sol",
    },
}
MAX_TOKENS = 4_000
EFFORT = "medium"
TASK = (
    "Several alarms fired for the orders service. Work out which one fired first, then read only the metric that it watches. "
    "In which minute did the errors begin, and which of the three deployments is the most likely trigger? "
    "Deployments: v7 at 14:02, v8 at 14:21, v9 at 14:33. The metric is recorded per minute, at the start of the minute. "
    "All of these times are UTC."
)


class Diagnosis(BaseModel):
    errors_began: str = Field(description="HH:MM")
    deployment: Literal["v7", "v8", "v9", "none"]
    confidence: Literal["low", "medium", "high"]
    reasoning: str = Field(description="One or two sentences")


class RequestLog:
    """What the client underneath Strands sent and got back, so hidden retries and rejected calls count too."""

    def __init__(self):
        self.requests: list[dict] = []
        self.attempts: list[int] = []
        self.errors: list[str] = []


class Bedrock:
    """Claude through the Converse API."""

    def __init__(self, model_id: str, profile: str | None, log: RequestLog):
        self.model_id, self.profile, self.log = model_id, profile, log

    @asynccontextmanager
    async def model(self):
        import boto3
        from botocore.config import Config
        from strands.models import BedrockModel

        model = BedrockModel(
            boto_session=boto3.Session(profile_name=self.profile, region_name=REGION),
            boto_client_config=Config(read_timeout=60, retries={"max_attempts": 3, "mode": "standard"}),
            model_id=self.model_id,
            max_tokens=MAX_TOKENS,
            additional_args={"outputConfig": {"effort": EFFORT}},
        )
        events = model.client.meta.events
        events.register("before-parameter-build.bedrock-runtime", self._sent)
        events.register("needs-retry.bedrock-runtime", self._answered)
        yield model

    def _sent(self, params, **_):
        self.log.requests.append(copy.deepcopy(params))

    def _answered(self, response, **_):
        if response is None:
            self.log.errors.append("connection problem")
            return
        http, parsed = response
        self.log.attempts.append(http.status_code)
        if http.status_code >= 400:
            error = parsed.get("Error", {})
            self.log.errors.append(f"{error.get('Code')}: {error.get('Message')}")

    def request_checks(self) -> dict[str, bool]:
        requests = self.log.requests
        return {
            "EU profile on every request": all(r["modelId"] == self.model_id for r in requests),
            "effort on every request": all(r.get("outputConfig", {}).get("effort") == EFFORT for r in requests),
        }

    def replayed(self) -> list:
        return self.received(self.log.requests[-1]["messages"])

    @staticmethod
    def received(messages: list[dict]) -> list:
        blocks = [b["reasoningContent"] for m in messages for b in m["content"] if "reasoningContent" in b]
        return [
            (b.get("reasoningText", {}).get("text", ""), b.get("reasoningText", {}).get("signature"), b.get("redactedContent"))
            for b in blocks
        ]

    def tool_choices(self) -> list:
        return [r.get("toolConfig", {}).get("toolChoice") for r in self.log.requests]


class OpenAI:
    """OpenAI through the Responses API, which its reasoning models need for tool use."""

    def __init__(self, model_id: str, profile: str | None, log: RequestLog):
        self.model_id, self.log = model_id, log

    @asynccontextmanager
    async def model(self):
        import openai
        from strands.models.openai_responses import OpenAIResponsesModel

        http = openai.DefaultAsyncHttpxClient(event_hooks={"request": [self._sent], "response": [self._answered]})
        # One client for the whole run: Strands would otherwise close the logging client after each request.
        async with openai.AsyncOpenAI(http_client=http, timeout=60, max_retries=2) as client:
            yield OpenAIResponsesModel(
                client=client,
                model_id=self.model_id,
                stateful=False,
                params={"max_output_tokens": MAX_TOKENS, "reasoning": {"effort": EFFORT}},
            )

    # The hooks see every HTTP attempt. They keep the body only, never the headers, which hold the API key.
    async def _sent(self, request):
        self.log.requests.append(json.loads(request.content))

    async def _answered(self, response):
        self.log.attempts.append(response.status_code)
        if response.status_code >= 400:
            await response.aread()
            self.log.errors.append(response.text[:500])

    def request_checks(self) -> dict[str, bool]:
        requests = self.log.requests
        return {
            "expected model on every request": all(r["model"] == self.model_id for r in requests),
            "effort on every request": all(r.get("reasoning", {}).get("effort") == EFFORT for r in requests),
            "storage off on every request": all(r.get("store") is False for r in requests),
        }

    def replayed(self) -> list:
        items = [i for i in self.log.requests[-1]["input"] if i.get("type") == "reasoning"]
        return [(i.get("id"), i["encrypted_content"]) for i in items if i.get("encrypted_content")]

    @staticmethod
    def received(messages: list[dict]) -> list:
        blocks = [b["reasoningContent"] for m in messages for b in m["content"] if "reasoningContent" in b]
        data = [b["providerData"]["data"] for b in blocks if "providerData" in b]
        return [(d.get("id"), d["encrypted_content"]) for d in data if d.get("encrypted_content")]

    def tool_choices(self) -> list:
        return [r.get("tool_choice") for r in self.log.requests]


PROVIDERS = {"bedrock": Bedrock, "openai": OpenAI}


async def check(provider_name: str, role: str, model_id: str, profile: str | None) -> tuple[bool, str]:
    calls: list[str] = []

    @tool
    def get_active_alarms() -> dict:
        """Return the alarms that are firing, with the ID of the metric that each one watches."""
        calls.append("get_active_alarms")
        # The mixed time zones make the model reason before its next call, so there is reasoning to send back.
        return {
            "alarms": [
                {"name": "orders-latency", "fired_at": "2026-01-14T10:07:00-04:30", "metric_id": "m-2093"},
                {"name": "orders-throttles", "fired_at": "2026-01-14T20:08:00+05:30", "metric_id": "m-7750"},
                {"name": "orders-errors", "fired_at": "2026-01-14T15:36:00+01:00", "metric_id": "m-4417"},
            ]
        }

    @tool
    def read_metric(metric_id: str) -> dict:
        """Read a metric per minute.

        Args:
            metric_id: The metric's ID, as given by its alarm.
        """
        calls.append(f"read_metric({metric_id})")
        if metric_id != "m-4417":
            return {"error": "no data for this metric"}
        return {"errors": {"14:20": 0, "14:21": 0, "14:22": 0, "14:32": 0, "14:33": 0, "14:34": 11, "14:35": 14}}

    log = RequestLog()
    provider = PROVIDERS[provider_name](model_id, profile, log)
    title = f"{role}: {model_id} ({provider_name})"
    started = time.monotonic()
    try:
        async with provider.model() as model:
            agent = Agent(
                model=model,
                tools=[get_active_alarms, read_metric],
                system_prompt="You investigate incidents. Use the tools; never guess a value that a tool can give you.",
                callback_handler=None,
            )
            result = await agent.invoke_async(
                TASK, structured_output_model=Diagnosis, limits={"turns": 8, "structured_output_attempts": 2}
            )
    except Exception as error:
        lines = [title, f"  FAIL  {type(error).__name__}: {error}", f"  {len(log.requests)} requests, HTTP {log.attempts}"]
        return False, "\n".join(lines)
    seconds = time.monotonic() - started

    answer = result.structured_output
    # The last request must repeat all reasoning received before it, and can't include that of its own answer.
    last_answer = max(i for i, message in enumerate(agent.messages) if message["role"] == "assistant")
    received, expected = provider.received(agent.messages), provider.received(agent.messages[:last_answer])
    replayed = provider.replayed()
    usage = result.metrics.accumulated_usage
    checks: dict[str, bool | None] = {
        "two dependent tool calls": calls[:2] == ["get_active_alarms", "read_metric(m-4417)"],
        "structured answer": isinstance(answer, Diagnosis),
        "correct answer": bool(answer) and (answer.errors_began, answer.deployment) == ("14:34", "v9"),
        # None: the model didn't reason before its last answer, so this run proves nothing either way.
        "reasoning sent back unchanged": replayed == expected if expected or replayed else None,
        **provider.request_checks(),
    }
    lines = [title]
    label = {True: "ok  ", False: "FAIL", None: "????"}
    lines += [f"  {label[ok]}  {name}" for name, ok in checks.items()]
    if None in checks.values():
        lines.append("  ???? means there was nothing to test, because the model didn't reason early enough. Run it again.")
    lines += [
        f"  answer: {answer!r}",
        f"  tools: {calls}",
        f"  reasoning blocks: {len(received)} received, {len(expected)} of them before the last request, {len(replayed)} sent back in it",
        f"  tool choice per request: {provider.tool_choices()}",
        f"  {len(log.requests)} requests, HTTP {log.attempts}, {seconds:.1f} s, "
        f"{usage['inputTokens']} input and {usage['outputTokens']} output tokens",
    ]
    lines += [f"  rejected: {error}" for error in log.errors]
    return all(checks.values()), "\n".join(lines)


def redact(text: str) -> str:
    """Remove what must not end up in a pasted or saved log: API keys and AWS account IDs."""
    return re.sub(r"\b\d{12}\b", "<account>", re.sub(r"\bsk-[^\s'\",]+", "<api-key>", text))


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=PROVIDERS, required=True)
    parser.add_argument("--profile", help="AWS profile to use (bedrock only)")
    args = parser.parse_args()
    if args.profile and args.provider != "bedrock":
        parser.error("--profile only applies to --provider bedrock")
    if args.provider == "openai" and not os.environ.get("OPENAI_API_KEY"):
        parser.error("OPENAI_API_KEY is not set")

    models = MODELS[args.provider]
    results = await asyncio.gather(*(check(args.provider, *item, args.profile) for item in models.items()))
    print(redact("\n\n".join(text for _, text in results)))
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
