# Checkout failures from payment provider HTTP 503 responses

> Drafted by AI agents. Review it before you act on it. Nothing was changed.

| | |
|---|---|
| Alarm | incident-investigator-shop-1-orders-errors, 2026-12-25 10:06:43 UTC |
| Cause | downstream dependency |
| Resource | function:incident-investigator-lab-payment-provider |
| Caused by a change | no |
| Confidence | medium |

## Summary

Starting at 10:05:28 UTC, the orders Lambda logged HTTP 503 responses from the outside payment provider and raised an error at the charge step. The evidence favors a provider-side failure: release 1.0.6 went live at 10:05:07 UTC and successfully charged and confirmed orders before the first 503, with some successes continuing through 10:05:29 UTC. Payment responses got faster as errors surged, which supports fast server errors rather than timeouts. The provider's internal cause is not known, and the release's effect on payment requests has not been verified. [changes-3, logs-1, logs-4, logs-5, metrics-8, metrics-9]

## Impact

Customers whose payment calls returned 503 could not complete checkout on those attempts. Logs recorded 301 payment failures from 10:05:28 through 10:08:01 UTC, with some orders still confirmed at the start of that window. Lambda recorded 63 errors out of 118 invocations in the 10:05 UTC minute and 117 out of 117 in the 10:06 UTC minute; recent metric counts may be incomplete. These are attempts, not unique customers, and the logs do not establish whether any failed attempt resulted in a charge. Recovery was not observed in the available evidence. [logs-1, logs-3, logs-4, logs-5, metrics-2, metrics-4]

## Root cause

A server-side failure in function:incident-investigator-lab-payment-provider most likely caused payment charge calls to return HTTP 503 starting at 10:05:28 UTC, 21 seconds after release 1.0.6 went live and after that release had already charged and confirmed orders successfully. `changes-3` `logs-1` `logs-2` `logs-3` `logs-4` `logs-5` `metrics-9`

`changes-3` list_changes(minutes=120)

```
09:14:01 UpdateFunctionCode by incident-investigator-dev
09:14:03 UpdateFunctionConfiguration by incident-investigator-dev
09:14:05 UpdateAlias by incident-investigator-dev
09:14:05 PublishVersion by incident-investigator-dev
09:19:10 SetAlarmState by incident-investigator-dev
10:05:02 UpdateFunctionCode by incident-investigator-dev
10:05:07 PublishVersion by incident-investigator-dev
10:05:07 UpdateAlias by incident-investigator-dev
```

`logs-1` find_log_patterns(minutes=15)

```
301x 10:05:28-10:08:01 {"level": "ERROR", "message": "payment failed", "release": "1.0.6", "order_id": "1d644032-3806-4de2-be51-f000cb2500f5", "provider_status": 503, "latency_ms": 275}
301x 10:05:28-10:08:01 [ERROR] PaymentError: payment provider returned 503 Traceback (most recent call last): File "/var/task/app.py", line 39, in handler payment_id = charge(order_id, amount) File "/var/task/app.py", line 84, in charge rai
402x 10:04:39-10:08:01 REPORT RequestId: be35c917-e7a5-46f6-8cdb-22f217ad8070 Duration: 1768.08 ms Billed Duration: 2180 ms Memory Size: 512 MB Max Memory Used: 194 MB Init Duration: 411.02 ms
340x 10:05:08-10:08:01 {"level": "INFO", "message": "order received", "release": "1.0.6", "order_id": "6b0f7f58-2880-4dd3-8b56-b1cf849802a4", "items": 2}
340x 10:05:09-10:08:01 {"level": "INFO", "message": "payment started", "release": "1.0.6", "order_id": "6b0f7f58-2880-4dd3-8b56-b1cf849802a4", "amount_cents": 24300}
```

`logs-2` search_logs(text=payment accepted, minutes=15)

```
101 lines, for example:
10:04:39 {"level": "INFO", "message": "payment accepted", "release": "1.0.5", "order_id": "cb7ca9bd-52b9-4e53-a72c-87d3da1bad6d", "latency_ms": 1542}
10:04:39 {"level": "INFO", "message": "payment accepted", "release": "1.0.5", "order_id": "d914d642-733a-48a7-a533-26a725efc409", "latency_ms": 1511}
10:05:29 {"level": "INFO", "message": "payment accepted", "release": "1.0.6", "order_id": "7fbd1025-04af-459c-ac11-39816eb81368", "latency_ms": 1224}
```

`logs-3` search_logs(text=order confirmed, minutes=15)

```
101 lines, for example:
10:04:39 {"level": "INFO", "message": "order confirmed", "release": "1.0.5", "order_id": "cb7ca9bd-52b9-4e53-a72c-87d3da1bad6d", "amount_cents": 28650}
10:04:39 {"level": "INFO", "message": "order confirmed", "release": "1.0.5", "order_id": "d914d642-733a-48a7-a533-26a725efc409", "amount_cents": 29850}
10:05:29 {"level": "INFO", "message": "order confirmed", "release": "1.0.6", "order_id": "7fbd1025-04af-459c-ac11-39816eb81368", "amount_cents": 67200}
```

`logs-4` search_logs(text=payment failed, minutes=15)

```
301 lines, for example:
10:05:28 {"level": "ERROR", "message": "payment failed", "release": "1.0.6", "order_id": "1d644032-3806-4de2-be51-f000cb2500f5", "provider_status": 503, "latency_ms": 275}
10:05:29 {"level": "ERROR", "message": "payment failed", "release": "1.0.6", "order_id": "3eccdb86-42af-48ae-9a11-c3724e2048bf", "provider_status": 503, "latency_ms": 301}
10:08:01 {"level": "ERROR", "message": "payment failed", "release": "1.0.6", "order_id": "19a9ff17-0896-4efd-882b-4970b8d32913", "provider_status": 503, "latency_ms": 166}
```

`logs-5` search_logs(text=payment provider returned 503, minutes=15)

```
301 lines, for example:
10:05:28 [ERROR] PaymentError: payment provider returned 503 Traceback (most recent call last): File "/var/task/app.py", line 39, in handler payment_id = charge(order_id, amount) File "/var/task/app.py", line 84, in charge raise PaymentErro
10:05:29 [ERROR] PaymentError: payment provider returned 503 Traceback (most recent call last): File "/var/task/app.py", line 39, in handler payment_id = charge(order_id, amount) File "/var/task/app.py", line 84, in charge raise PaymentErro
10:08:01 [ERROR] PaymentError: payment provider returned 503 Traceback (most recent call last): File "/var/task/app.py", line 39, in handler payment_id = charge(order_id, amount) File "/var/task/app.py", line 84, in charge raise PaymentErro
```

`metrics-9` read_metric(name=payment_failures, minutes=30)

```
payment_failures: 10:04 0, 10:05 62, 10:06 118, 10:07 117
```

## What supports it

- The orders Lambda raised PaymentError in charge() at app.py line 84, so the affected attempts failed at payment rather than at the order-store step. `logs-5`
- From 10:04 to 10:06 UTC, recorded payment failures rose from 0 to 118 while average payment latency fell from 1,478.3 ms to 218.3 ms, consistent with the provider returning errors quickly. `metrics-8` `metrics-9` `logs-4`

## Timeline (UTC)

- **10:04** Baseline minute: 46 Lambda invocations, no Lambda errors, and no recorded payment failures. `metrics-2` `metrics-4` `metrics-9`
- **10:05:02** The orders function code was updated; version 17 (release 1.0.6) differed from version 16 only in code. `changes-1` `changes-3`
- **10:05:07** The live alias moved to version 17. `changes-3`
- **10:05:10** First logged payment acceptance and order confirmation on release 1.0.6. `logs-1`
- **10:05:28** First logged provider 503 and PaymentError at the charge step. Release 1.0.6 still confirmed some orders at 10:05:28 and 10:05:29. `logs-1` `logs-3` `logs-4` `logs-5`
- **10:06:43** Reported alarm time. In the 10:06 minute, Lambda recorded 117 errors out of 117 invocations. `metrics-2` `metrics-4`
- **10:08:01** Latest observed payment 503 in the logs; this does not establish when the incident ended. `logs-1` `logs-4` `logs-5`

## Ruled out

- A release-wide payment regression is unlikely: release 1.0.6 logged 39 payment acceptances and 39 order confirmations from 10:05:10 to 10:05:29 UTC, both before and just after the first HTTP 503 at 10:05:28 UTC. `changes-3` `logs-1` `logs-2` `logs-3` `logs-4`
- Lambda timeouts do not explain the observed errors: the timeout was 10 seconds, the 10:06 UTC maximum function duration was 326.6 ms, and the tracebacks show a provider 503 raised in charge(). `changes-1` `changes-2` `metrics-1` `logs-5`
- Recorded Lambda throttling does not explain the surge: the function reported zero throttles in every minute from 10:04 through 10:07 UTC. `metrics-5`

## Follow-ups

- Now: Check the provider status page and open a support case with the observed UTC window and sample order IDs. Ask for the cause and scope of the 503s and record the provider's response. (payment-provider.md)
- While failures continue: Coordinate a clear checkout message with the shop team and avoid tight retry loops. Do not roll back release 1.0.6 on timing alone. (payment-provider.md)
- Before replaying orders: Match provider transactions to stored orders by order ID, resolve charges without orders, and verify that every replay uses the original order ID as an idempotency key. (payment-provider.md)
- Before closing the investigation: Review the version 16-to-17 diff for changes to payment requests and record whether it changes the provider-side assessment. Confirm recovery using fresh payment and checkout metrics. (payment-provider.md; writing-postmortems.md)
- For prevention: Add a circuit breaker with bounded backoff, and test that repeated provider 503s stop further calls temporarily without allowing duplicate charges. (payment-provider.md)

## Open questions

- No provider-side report is available. What caused the 503s, when did the underlying provider issue or any provider-side change begin, and did it affect other customers? [logs-4, logs-5, changes-3, changes-4]
- Did release 1.0.6 alter any payment request fields or behavior? The deployment record identifies a code change but does not include a diff, and the later change-history read found no additional event while still warning of possible delivery lag. [changes-1, changes-3, changes-4]
- When did checkout recover, how many distinct customers were affected, and were any payments captured without a stored order? The latest logs still show failures, and recent metrics are provisional. [logs-1, logs-4, metrics-2, metrics-4, metrics-9]
- The table-write-throttles query returned no datapoints, so it cannot establish whether any unrelated write throttling occurred. [metrics-11]

## Other evidence

`metrics-8` read_metric(name=payment_latency_avg_ms, minutes=30)

```
payment_latency_avg_ms: 10:04 1478.3, 10:05 802.3, 10:06 218.3, 10:07 224.3
```

`metrics-2` read_metric(name=errors, minutes=30)

```
errors: 10:04 0, 10:05 63, 10:06 117, 10:07 84
```

`metrics-4` read_metric(name=invocations, minutes=30)

```
invocations: 10:04 46, 10:05 118, 10:06 117, 10:07 84
```

`changes-1` list_deployments()

```
2026-12-25 10:05:02 version 17 (release 1.0.6) live, changed: ['code']
2026-12-25 09:14:03 version 16 (release 1.0.5), changed: ['timeout_seconds: 1 -> 10']
2026-12-25 09:10:38 version 15 (release 1.0.5), changed: ['timeout_seconds: 10 -> 1']
```

`changes-2` check_settings()

```
no differences
```

`metrics-1` read_metric(name=duration_max_ms, minutes=30)

```
duration_max_ms: 10:04 2524.6, 10:05 1892.5, 10:06 326.6, 10:07 321.7
```

`metrics-5` read_metric(name=throttles, minutes=30)

```
throttles: 10:04 0, 10:05 0, 10:06 0, 10:07 0
```
