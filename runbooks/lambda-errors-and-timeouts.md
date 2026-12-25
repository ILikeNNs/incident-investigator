# Lambda errors and timeouts

For a function that fails or is cut off while it works. If requests are refused before the function starts, see the Lambda throttling runbook.

## Tell errors and timeouts apart

- An error raised by the code leaves an exception with a traceback in the log. The last line of the traceback inside our own code shows the step that failed.
- A timeout leaves no exception. The platform's REPORT line ends with `Status: timeout`, and the duration equals the configured limit.
- A function that is stopped by the platform for another reason also has no traceback. The REPORT line names the reason.
- Compare the duration with the time before the incident. A sudden flat line at one value points to a limit. A slow rise points to something that the function waits for.

## Get back to a working state

- If the failure began with a new version, move the `live` alias back to the last version that worked. This takes seconds and needs no build.
- Roll back first and look for the defect afterwards. Keep the failing version, because it is needed to reproduce the problem.
- If a setting was changed, publish a new version with the old value and move the alias. Editing the unpublished version alone changes nothing for customers.
- Don't raise the timeout to hide a slow dependency. Callers then wait longer, and more copies of the function run at the same time.

## After the errors stop

- Watch errors and duration for at least 15 minutes, at normal traffic.
- Find the requests that failed halfway. An order may have been charged but not stored. See the payment provider runbook for how to reconcile them.
- Bring the CloudFormation template and the real settings back in line, or the next deployment brings the problem back.
- Add a test that fails on the old code, and a canary that sends a real order after each release.
