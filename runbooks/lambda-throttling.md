# Lambda throttling and concurrency

For requests that are refused with `TooManyRequestsException` or HTTP 429 before the function starts. The function's own log shows nothing for these requests.

## What to look at

- Throttles, invocations and concurrent executions, minute by minute. Throttled requests don't count as invocations or as errors.
- The function's reserved concurrency. It is both a guarantee and a ceiling.
- The account's concurrency limit in the region. All functions without a reservation share it, so another function can use it up.
- The average duration. The concurrency needed is roughly requests per second times duration in seconds, so a slower function needs more of it at the same traffic.

## Get back to a working state

- If a reservation is too low, raise or remove it. The change works within seconds and needs no new version.
- If the account limit is reached, find the function that uses most of it and limit that one. A higher account limit is requested through Service Quotas and can take days.
- If the function became slower, treat that as the real problem.
- Sometimes a reservation was lowered on purpose, for example to protect a database. Ask its owner before removing it.

## After the throttling stops

- Callers with retries send a wave of repeated requests. Watch the database and the payment provider during the first minutes.
- Callers without retries have lost their requests. Collect them from the caller's log, because our log doesn't have them.
- Set an alarm on concurrency at 80 percent of the limit, so that the next case is noticed before requests are refused.
