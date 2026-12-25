# Payment provider problems

For failed, rejected or slow payments. The provider is an outside company, so we see only our own calls to it.

## Is it the provider or us?

- Answers in the 500 range mean that the provider failed. Answers in the 400 range mean that it rejected what we sent.
- Compare our payment latency and failures with the time before the incident.
- Check whether we released something that touches the payment request. If the same version made successful payments before, a release is an unlikely cause.
- Look at the provider's status page, and ask its support line. Give them a time range in UTC and a few order IDs.

## While the provider has problems

- Tell the shop team, so that customers see a clear message instead of an endless wait.
- Don't roll back our service if it isn't the cause. It costs time and hides the evidence.
- Don't retry in a tight loop. It adds load to a provider that is already struggling. Retry later, with growing pauses and a fixed maximum.
- If the outage lasts, accept orders without payment and collect the payment later, if the business agrees.

## Reconcile payments afterwards

- A failed or cut-off call doesn't prove that no money was taken. The provider may have finished the payment after we stopped waiting.
- Export the provider's transactions for the time range and match them with our stored orders by order ID.
- Charged but not stored: store the order, or refund it. Stored but not charged: ask the customer to pay again.
- Before repeating orders, make sure that each payment request carries the order ID as an idempotency key. Otherwise customers can be charged twice.

## Prevent the next one

- Set a time limit on the payment call that is shorter than the function's own time limit, so that the function can still record what happened.
- Add a circuit breaker that stops calling the provider after repeated failures.
