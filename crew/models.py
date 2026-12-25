"""The model setup. Nothing outside this module knows which provider is used."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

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
EFFORT = "medium"
MAX_OUTPUT_TOKENS = 8_000  # per request, including reasoning
TOKEN_LIMIT = 200_000  # per agent and investigation, input and output together


class TokenLimitExceeded(RuntimeError):
    pass


class Meter:
    """Counts what one agent really sent and used, below Strands, so hidden retries count too."""

    def __init__(self, token_limit: int = TOKEN_LIMIT):
        self.token_limit = token_limit
        self.requests = self.rejected = self.input_tokens = self.output_tokens = 0

    def sent(self, body: dict) -> None:
        self.requests += 1

    def answered(self, status: int, error: str | None) -> None:
        if error:
            self.rejected += 1

    def check(self) -> None:
        if self.input_tokens + self.output_tokens >= self.token_limit:
            raise TokenLimitExceeded(f"the limit of {self.token_limit} tokens is used up")

    def summary(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in ("requests", "rejected", "input_tokens", "output_tokens")}


class Metered:
    """Mixed into a Strands model: stops at the token limit, and counts the tokens of every call."""

    meter: Meter

    async def stream(self, *args, **kwargs):
        self.meter.check()
        async for event in super().stream(*args, **kwargs):
            if "metadata" in event:
                usage = event["metadata"]["usage"]
                self.meter.input_tokens += usage["inputTokens"]
                self.meter.output_tokens += usage["outputTokens"]
            yield event


@asynccontextmanager
async def open_model(provider: str, role: str, meter: Meter, profile: str | None = None) -> AsyncIterator:
    """A Strands model for a role, "specialists" or "writer"."""
    opened = {"bedrock": _bedrock, "openai": _openai}[provider]
    async with opened(MODELS[provider][role], meter, profile) as model:
        model.meter = meter
        yield model


@asynccontextmanager
async def _bedrock(model_id: str, meter: Meter, profile: str | None):
    """Claude through the Converse API."""
    import boto3
    from botocore.config import Config
    from strands.models import BedrockModel

    class Model(Metered, BedrockModel):
        pass

    def answered(response, **_):
        if response is None:
            meter.answered(0, "connection problem")
            return
        http, parsed = response
        error = parsed.get("Error", {})
        meter.answered(http.status_code, f"{error.get('Code')}: {error.get('Message')}" if http.status_code >= 400 else None)

    model = Model(
        boto_session=boto3.Session(profile_name=profile, region_name=REGION),
        boto_client_config=Config(read_timeout=60, retries={"max_attempts": 3, "mode": "standard"}),
        model_id=model_id,
        max_tokens=MAX_OUTPUT_TOKENS,
        additional_args={"outputConfig": {"effort": EFFORT}},
    )
    events = model.client.meta.events
    events.register("before-parameter-build.bedrock-runtime", lambda params, **_: meter.sent(params))
    events.register("needs-retry.bedrock-runtime", answered)
    yield model


def _openai_key() -> str:
    """From Secrets Manager when hosted, otherwise from the environment. It is only ever kept in memory."""
    if secret := os.environ.get("OPENAI_SECRET"):
        import boto3

        key = boto3.client("secretsmanager", region_name=REGION).get_secret_value(SecretId=secret)["SecretString"]
    else:
        key = os.environ.get("OPENAI_API_KEY", "")
    if not key.strip():
        raise RuntimeError("the OpenAI key is not set")
    return key.strip()


@asynccontextmanager
async def _openai(model_id: str, meter: Meter, profile: str | None):
    """OpenAI through the Responses API, which its reasoning models need for tool use."""
    import openai
    from strands.models.openai_responses import OpenAIResponsesModel

    key = _openai_key()

    class Model(Metered, OpenAIResponsesModel):
        pass

    # The hooks see every HTTP attempt. They pass on the body only, never the headers, which hold the API key.
    async def sent(request):
        meter.sent(json.loads(request.content))

    async def answered(response):
        if response.status_code >= 400:
            await response.aread()
        meter.answered(response.status_code, response.text[:500] if response.status_code >= 400 else None)

    http = openai.DefaultAsyncHttpxClient(event_hooks={"request": [sent], "response": [answered]})
    # One client for the whole run: Strands would otherwise close it after each request.
    async with openai.AsyncOpenAI(api_key=key, http_client=http, timeout=60, max_retries=2) as client:
        yield Model(
            client=client,
            model_id=model_id,
            stateful=False,
            params={"max_output_tokens": MAX_OUTPUT_TOKENS, "reasoning": {"effort": EFFORT}},
        )
