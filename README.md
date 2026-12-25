# AWS incident investigator

When a CloudWatch alarm fires, a crew of AI agents investigates it. They read the logs, metrics and recent changes, find the likely root cause and draft a postmortem for an engineer to review. They never change anything themselves.

> **Status: in progress.** The demo app and the fault tests work. The agents are next.

| Part | State |
|---|---|
| Restricted AWS access | Done |
| Demo app with 10 injectable faults and a false alarm | Done |
| Read-only investigation tools | Next |
| Agents: log analyst, metrics analyst, change detective, postmortem writer | Planned |
| Runbooks in a Bedrock Knowledge Base | Planned |
| Hosting on AgentCore Runtime, started by the alarm | Planned |
| Evaluation: how often does the crew find the injected fault? | Planned |

## How it will work

```
Demo shop (Lambda + DynamoDB) ──> CloudWatch alarm ──> EventBridge ──> trigger Lambda
                                                                            │
                                                                            ▼
                       ┌─ Log analyst ──────┐                       AgentCore Runtime
                       ├─ Metrics analyst ──┼──> Postmortem writer ──> report by email
                       └─ Change detective ─┘      (with runbooks)
```

- **Agents** are built with [Strands](https://strandsagents.com). The target is Claude on Amazon Bedrock. OpenAI models are used during development, and the provider is a single setting.
- **Least privilege:** each agent gets its own read-only role, and a permissions boundary caps every role in the project.
- **Evidence:** every claim in a postmortem has to cite a log line, metric or change that the tools returned.

## The demo shop

An orders service takes a payment from a simulated card provider and stores the order. The `lab` command breaks it in one way at a time and repairs it again.

Each fault was injected three times under steady traffic, and raised the right alarm every time:

| Fault | Time until the alarm |
|---|---|
| Timeout too short, too little memory, wrong table name, table deleted | About 1 minute |
| Payment provider down or slow, defective release, concurrency set to 0, database write limit | 1 to 2 minutes |
| Write permission removed | About 5 minutes, because AWS applies IAM changes with a delay |

## Try it

You need an AWS account, Python 3.12, [uv](https://docs.astral.sh/uv/) and the AWS CLI 2.32 or later. The region is `eu-west-1`.

1. Install the dependencies and run the tests:

   ```
   uv venv --python 3.12
   uv pip install -r requirements-dev.txt
   uv run --no-project pytest
   ```

2. As an administrator, create the project's restricted user, then give it a console password and MFA:

   ```
   aws cloudformation deploy --region eu-west-1 --stack-name incident-investigator-access --template-file infra/iam-access.yaml --capabilities CAPABILITY_NAMED_IAM
   ```

3. Sign in as that user, then deploy the shop and break it:

   ```
   aws login --profile incident-investigator-dev
   uv run --no-project python -m lab deploy
   uv run --no-project python -m lab traffic --seconds 60
   uv run --no-project python -m lab prove timeout --rounds 1
   ```

4. Remove the shop and the payment provider:

   ```
   uv run --no-project python -m lab delete --all
   ```

`python -m lab --help` lists all commands.

## Repository

| Path | Contents |
|---|---|
| `demo_app/` | The orders service |
| `infra/` | CloudFormation templates for access, the shop and the payment provider |
| `lab/` | Deploys shops, sends traffic, injects faults and restores the shop |
| `scripts/check_models.py` | Checks that Strands can drive the chosen models with tools and structured output |
| `tests/` | Unit tests |
