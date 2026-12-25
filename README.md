# AWS incident investigator

When a CloudWatch alarm fires, a crew of AI agents investigates it. They read the logs, metrics and recent changes, find the likely root cause and draft a postmortem for an engineer to review. They never change anything themselves.

> **Status: in progress.** A real alarm in AWS now leads to an emailed postmortem draft with no manual step, and a first evaluation is done. The demo is next, and the final evaluation on held-out faults follows when the instructions are final.

| Part | State |
|---|---|
| Restricted AWS access | Done |
| Demo app with 10 injectable faults and a false alarm | Done |
| Read-only investigation tools | Done |
| Agents: log analyst, metrics analyst, change detective, postmortem writer | Done |
| Runbooks in a Bedrock Knowledge Base | Done |
| Hosting on AgentCore Runtime, started by the alarm | Done |
| Evaluation on the five tuning faults | Done |
| Demo command | Next |
| Evaluation on the six held-out faults, with Claude | Waits for Bedrock access |

## How it works

```
Demo shop (Lambda + DynamoDB) ──> CloudWatch alarm ──> EventBridge ──> trigger Lambda
                                                                            │
                                                                            ▼
                       ┌─ Log analyst ──────┐                       AgentCore Runtime
                       ├─ Metrics analyst ──┼──> Postmortem writer ──> report by email
                       └─ Change detective ─┘      (with runbooks)
```

- **Trigger:** each alarm is recorded once, and a cooldown of 30 minutes keeps a flapping alarm from paying for repeated investigations. Alarms that can't be delivered go to a dead-letter queue.
- **Hosting:** the crew accepts the alarm at once and investigates in the background. The report goes to S3 and by email, with the log lines and metrics behind each claim.
- **Agents** are built with [Strands](https://strandsagents.com). The target is Claude on Amazon Bedrock. OpenAI models are used during development, and the provider is a single setting.
- **Least privilege:** each specialist reads AWS with its own role, limited to its kind of data. Only the crew's main role can read the OpenAI key, and that role can't read any logs, metrics or changes. A permissions boundary caps every role in the project. `scripts/deploy_crew.py --check` tries all of this from inside the hosted crew.
- **Evidence:** every claim in a postmortem has to cite a log line, metric or change that the tools returned.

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

4. Run the crew on a recorded incident. This needs an OpenAI key in `OPENAI_API_KEY` but no AWS account, and costs about $0.16:

   ```
   uv run --no-project python -m crew tests/recordings/payment-down.json.gz
   ```

5. Optional: put the runbooks into a Knowledge Base, check it, and let the crew search there:

   ```
   uv run --no-project python scripts/deploy_runbooks.py
   uv run --no-project python scripts/check_runbooks.py
   uv run --no-project python -m crew tests/recordings/payment-down.json.gz --knowledge-base
   ```

6. Optional: host the crew. This needs the Knowledge Base from step 5. Create the storage, enter the OpenAI key and your email address, then deploy:

   ```
   uv run --no-project python scripts/deploy_crew.py --storage
   aws secretsmanager put-secret-value --secret-id incident-investigator-openai-key --secret-string <key> --profile incident-investigator-dev
   aws sns subscribe --topic-arn <Topic output of the stack> --protocol email --notification-endpoint <address> --profile incident-investigator-dev
   uv run --no-project python scripts/deploy_crew.py
   uv run --no-project python scripts/deploy_crew.py --check
   uv run --no-project python scripts/check_hosted.py
   ```

   From then on, every alarm of a demo shop starts a paid investigation. `scripts/deploy_crew.py --pause` stops that.

7. Optional: run the evaluation. Each mode costs about $3.50 with OpenAI. Live mode takes about 25 minutes and needs steps 3 and 5:

   ```
   uv run --no-project python -m evaluation replay
   uv run --no-project python -m evaluation live
   ```

8. Remove everything except the restricted user. Leave out what you didn't deploy:

   ```
   uv run --no-project python scripts/deploy_crew.py --delete
   uv run --no-project python scripts/deploy_runbooks.py --delete
   uv run --no-project python -m lab delete --all
   ```

`python -m lab --help` lists all commands.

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
| `scripts/deploy_crew.py`, `scripts/check_hosted.py` | Hosts the crew, and tests the way from a real alarm to the report |
| `scripts/check_models.py` | Checks that Strands can drive the chosen models with tools and structured output |
| `scripts/check_tools.py` | Breaks a shop in every way and checks what the tools report |
| `tests/` | Unit tests, and recordings of real faults |
