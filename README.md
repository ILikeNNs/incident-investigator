# AWS incident investigator

When a CloudWatch alarm fires, a crew of AI agents investigates it. They read the logs, metrics and recent changes, find the likely root cause and draft a postmortem for an engineer to review. They never change anything themselves.

> **Status:** everything below works, with OpenAI models standing in for Claude while this AWS account waits for Bedrock access. The final evaluation on six held-out faults follows with Claude.

**See it without AWS:** after [step 1](#try-it-yourself), `python scripts/demo.py --recorded` shows a real run, and [this is the postmortem](docs/sample-postmortem.md) that the crew wrote.

## How it works

```mermaid
flowchart LR
    shop["Demo shop<br/>Lambda + DynamoDB"] --> alarm["CloudWatch<br/>alarm"] --> bus["EventBridge"] --> trigger["Trigger<br/>Lambda"]
    trigger --> crew
    trigger -. "not delivered" .-> dlq["Dead-letter<br/>queue"]
    subgraph crew ["Crew on AgentCore Runtime"]
        logs["Log analyst"] --> writer["Postmortem<br/>writer"]
        metrics["Metrics analyst"] --> writer
        changes["Change detective"] --> writer
    end
    logs -. "read only" .-> cwl["CloudWatch Logs"]
    metrics -. "read only" .-> cwm["CloudWatch metrics"]
    changes -. "read only" .-> trail["CloudTrail and<br/>current settings"]
    writer -.-> kb["Runbooks in a<br/>Knowledge Base"]
    writer --> report["Report in S3<br/>and by email"]
```

- **Trigger:** each alarm is recorded once, and a cooldown of 30 minutes keeps a flapping alarm from paying for repeated investigations. Alarms that can't be delivered go to a dead-letter queue.
- **Hosting:** the crew accepts the alarm at once and investigates in the background. The report goes to S3 and by email, with the log lines and metrics behind each claim.
- **Agents** are built with [Strands](https://strandsagents.com). The target is Claude on Amazon Bedrock. OpenAI models are used during development, and the provider is a single setting.
- **Least privilege:** each specialist reads AWS with its own role, limited to its kind of data. Only the crew's main role can read the OpenAI key, and that role can't read any logs, metrics or changes. A permissions boundary caps every role in the project. `scripts/deploy_crew.py --check` tries all of this from inside the hosted crew.
- **Evidence:** every claim in a postmortem has to cite a log line, metric or change that the tools returned.

## Demo

`python scripts/demo.py` sends normal orders, publishes a harmless release as a distraction, takes the payment provider down and waits for the hosted crew. Then it shows the injected fault next to the crew's answer, and restores the shop:

```
Injected       Payment provider returns 503
Crew's answer  downstream dependency, function:incident-investigator-lab-payment-provider, not caused by a change
Result         CORRECT
Confidence     medium
Root cause     A server-side failure in function:incident-investigator-lab-payment-provider most likely caused
               payment charge calls to return HTTP 503 starting at 10:05:28 UTC, 21 seconds after release 1.0.6
               went live and after that release had already charged and confirmed orders successfully.
First action   Now: Check the provider status page and open a support case with the observed UTC window and sample
               order IDs. Ask for the cause and scope of the 503s and record the provider's response. (payment-
               provider.md)
Time           alarm 76 s after the fault, report 149 s after the alarm
Models         gpt-6-luna, gpt-6.2-sol
Success rate   25 of 25 in the live evaluation of 2026-12-25 on 5 faults (95% interval 87% to 100%)
Full report    docs/sample-postmortem.md
```

It worked three times in a row, with the right answer each time. The one above is the first of them, and the one behind `--recorded`.

## The demo shop

An orders service takes a payment from a simulated card provider and stores the order. The `lab` command breaks it in one way at a time and repairs it again.

Each fault was injected three times under steady traffic, and raised the right alarm every time:

| Fault | Time until the alarm |
|---|---|
| Timeout too short, too little memory, wrong table name, table deleted | About 1 minute |
| Payment provider down or slow, defective release, concurrency set to 0, database write limit | 1 to 2 minutes |
| Write permission removed | About 5 minutes, because AWS applies IAM changes with a delay |

## The investigation tools

The agents can only look at a shop through six read-only tools:

| Tool | What it returns |
|---|---|
| `find_log_patterns` | Similar log lines grouped together, with counts and first and last time |
| `search_logs` | Log lines that contain an exact text |
| `read_metric` | One of 11 approved metrics, minute by minute |
| `list_changes` | Who changed what, from CloudTrail |
| `list_deployments` | Published versions, and what each one changed |
| `check_settings` | Current settings that differ from the CloudFormation template |

- **Tested on real faults:** `scripts/check_tools.py` breaks a shop in all 11 ways and compares what the tools report with what was really changed. Every tool reported every case correctly.
- **Faster than CloudTrail:** CloudTrail can be up to 15 minutes late. `check_settings` read the current settings in about 5 seconds, and found all seven faults that change a setting before CloudTrail showed them.
- **Private data stays out:** AWS account IDs are replaced in every result, and IP addresses and access key IDs from CloudTrail are left out.
- **Works offline:** all AWS reads sit behind one interface, so the tests replay recordings of real faults.

## The agents

Three specialists work at the same time and don't see each other's reports. The writer then weighs their reports against each other, and can look up any tool result to check a claim.

Code checks the agents' answers, so nothing depends on their word alone:

- **Evidence:** a finding that cites no tool result, or one that doesn't exist, is sent back once. If it's still wrong, a specialist's finding is dropped, and a postmortem is marked as low confidence with the failed checks listed.
- **Confidence:** "high" needs evidence from at least two specialists, and blaming a change needs a cited change. Otherwise the code lowers the confidence and the report says why.
- **Failures:** if a specialist fails, the others carry on and the report says what is missing.
- **Limits:** each agent has a cap on turns, time and tokens.

## The runbooks

The writer searches five short runbooks for what to do about an incident: safe ways back, clean-up such as finding orders that were charged but not stored, and prevention. They are general advice, so they don't count as evidence for a cause, and they don't list the injected faults.

There are two sources with the same search tool: a Bedrock Managed Knowledge Base, and the local files for tests. Both return the right runbook first for all 11 test questions.

## Evaluation

`python -m evaluation live` breaks real shops in AWS and lets the crew investigate. Every run gets its own temporary shop, with a harmless release 20 seconds before the fault as a distraction. An answer is correct only if both the kind of cause and the responsible resource match. Plain code does the scoring, not a model.

**Tuning results, 25 December 2026, OpenAI models** (`gpt-6-luna` for the specialists, `gpt-6.2-sol` for the writer):

| Injected fault | Crew | Baseline |
|---|---|---|
| Release that crashes on some orders | 5 of 5 | 5 of 5 |
| Function timeout cut to 1 second | 5 of 5 | 5 of 5 |
| Reserved concurrency set to 0 | 5 of 5 | 5 of 5 |
| Table's write limit set to 1 | 5 of 5 | 5 of 5 |
| Payment provider down | 5 of 5 | 0 of 5 |
| **All** | **25 of 25** (95% interval 87% to 100%) | **20 of 25** (61% to 91%) |

- **Misses:** none in this run. The crew was "medium" confident in 6 answers, 5 of them about the payment provider, and "high" in the other 19.
- **Per investigation:** about 2 minutes and $0.13 at list prices.
- **Replay mode** runs the agents on one recording per fault instead: also 25 of 25, against 20 of 25 for the baseline. It is meant for work on the instructions, not for the numbers to publish.

How to read this:

- **These are tuning results, not a final accuracy.** The agents' instructions were written with three of these five faults at hand. Six more faults are held out: the command refuses to run them until the instructions are final.
- **The baseline is strong here.** It always blames the latest change, and four of the five faults are changes. The crew's advantage is the payment outage, where it didn't blame the innocent release.
- **The runs are similar to each other.** It is one small app with invented faults, so the interval says little about other systems.
- The agents ran on a local computer with the hosted crew's code, so that 25 runs didn't send 25 emails.

Every single run is in [`evaluation/results/`](evaluation/results/). `python -m evaluation report <file>` prints the tables again.

## Known limits

- **One small app with invented faults.** The results say little about larger systems, or about incidents with several causes.
- **The results so far are tuning results.** The six held-out faults, including a false alarm, have not been run yet.
- **Code checks that evidence exists, not that it supports the claim.** The report shows the data next to each cause, but a person has to judge it.
- **CloudTrail can be 15 minutes late.** The crew then still sees that a setting is wrong, but maybe not who changed it and when.
- **Only the demo shops are covered.** The tools know the shape of this app: one function, one table, one role.
- **The crew suggests, people act.** It can't repair anything, on purpose.

## Try it yourself

You need an AWS account, Python 3.12, [uv](https://docs.astral.sh/uv/), the AWS CLI 2.32 or later, and an OpenAI key. The region is `eu-west-1`. Run everything in the repository's folder.

**1. Install and test.** This needs no AWS account:

```
uv venv --python 3.12
uv pip install -r requirements-dev.txt
uv run --no-project pytest
uv run --no-project python scripts/demo.py --recorded
```

**2. Create the restricted user.** Run this as an administrator. Then give the user `incident-investigator-dev` a console password and MFA in the AWS console:

```
aws cloudformation deploy --region eu-west-1 --stack-name incident-investigator-access --template-file infra/iam-access.yaml --capabilities CAPABILITY_NAMED_IAM
```

**3. Sign in as that user and deploy.** Setup asks for the OpenAI key and your email address. Click the link in the email that AWS sends you:

```
aws configure set region eu-west-1 --profile incident-investigator-dev
aws login --profile incident-investigator-dev
uv run --no-project python -m lab deploy
uv run --no-project python scripts/deploy_runbooks.py
uv run --no-project python scripts/deploy_crew.py --setup
uv run --no-project python scripts/deploy_crew.py
uv run --no-project python scripts/deploy_crew.py --check
```

**4. Run the demo.** From now on, every alarm of a demo shop starts an investigation for about $0.15. `scripts/deploy_crew.py --pause` stops that:

```
uv run --no-project python scripts/demo.py
```

**5. Run the evaluation.** Each mode costs about $3.50. It needs the OpenAI key in the environment variable `OPENAI_API_KEY`. Live mode takes about 25 minutes:

```
uv run --no-project python -m evaluation replay
uv run --no-project python -m evaluation live
```

**6. Remove everything,** including the reports and the stored key. Before the last command, delete the user's password and MFA device in the AWS console, and sign in as the administrator:

```
uv run --no-project python scripts/deploy_crew.py --delete
uv run --no-project python scripts/deploy_runbooks.py --delete
uv run --no-project python -m lab delete --all
aws cloudformation delete-stack --region eu-west-1 --stack-name incident-investigator-access
```

More commands: `python -m lab --help` breaks and restores shops by hand, and `python -m crew tests/recordings/timeout.json.gz` runs the crew on one recorded incident.

## Repository

| Path | Contents |
|---|---|
| `crew/` | The agents, their tools and checks, and the live and recorded data behind them |
| `demo_app/` | The orders service |
| `infra/` | CloudFormation templates for access, the shop, the payment provider, the Knowledge Base and the hosted crew |
| `trigger/` | The Lambda function that turns an alarm into one investigation |
| `evaluation/` | Runs the crew on many incidents, compares it with a baseline, and holds the results |
| `lab/` | Deploys shops, sends traffic, injects faults and restores the shop |
| `runbooks/` | What the writer can look up |
| `scripts/deploy_runbooks.py`, `scripts/check_runbooks.py` | Creates or removes the Knowledge Base, and checks its answers |
| `scripts/demo.py` | The demo, live or recorded |
| `scripts/deploy_crew.py`, `scripts/check_hosted.py` | Hosts the crew, and tests the way from a real alarm to the report |
| `docs/` | A complete sample run: the postmortem, and all data behind it |
| `scripts/check_models.py` | Checks that Strands can drive the chosen models with tools and structured output |
| `scripts/check_tools.py` | Breaks a shop in every way and checks what the tools report |
| `tests/` | Unit tests, template checks, and recordings of real faults |

## License

[MIT](LICENSE)
