# DynamoDB errors

For a service that can't read from or write to its table.

## What to look at

- The exact exception name and the operation. Reads and writes have separate limits and separate permissions, so it matters whether one or both fail.
- The table's status and its capacity settings: provisioned or on demand, and a maximum throughput if one is set.
- Consumed capacity and throttle events per minute. A write uses one unit for each started kilobyte, so larger items use more.
- Whether the load is spread over many keys. One busy key can be throttled while the table as a whole has room.

## Get back to a working state

- For capacity limits, raise the limit first and optimise later. The change takes effect within minutes while the table stays available.
- For a sudden rise in load, slow down the sender or put a queue in between.
- For access errors, compare the service's role, its settings and the table with the CloudFormation template, and restore what differs.
- For lost or damaged data, stop the writers first. Then restore a backup or a point in time into a new table, and check it before switching over.

## After the errors stop

- The AWS SDK retries throttled calls by itself. Failures that reach the log are those that were still throttled after all retries, so the real number of throttled calls is higher.
- Check which requests did part of their work before the failed write, above all payments that were taken. See the payment provider runbook.
- Add an alarm on throttled requests, and one on consumed capacity compared with the limit.
