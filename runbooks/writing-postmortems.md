# Writing postmortems

For the engineer or agent who drafts the postmortem.

## Principles

- Blameless: describe what the system allowed, not who made a mistake. Name releases and settings, not people.
- Every claim needs a source, such as a log line, a metric or a recorded change. Mark what is assumed.
- Write for a colleague who wasn't there. Give times in UTC, and real numbers.

## Impact

- Say what customers noticed, for how long, and how many requests failed out of how many.
- Failed requests are not the same as affected customers. One customer may have tried several times.
- Say clearly whether money or data is affected, and what is still being checked.

## Follow-up actions

- Each action needs an owner, a date and a way to see that it is done. Leave the owner open in a draft.
- Sort them: first stop the damage, then repair what was left behind, then prevent it from happening again, then notice it sooner.
- Prefer actions that change the system over reminders to be careful.
- Three to six actions are enough. A long list doesn't get done.

## Open questions

- List what is unknown and how it could be found out.
- If the cause isn't certain, say so in the summary as well, not only at the end.
