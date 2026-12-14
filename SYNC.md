# Danbo forward sync

The existing daily service continues to run `topup.py` until an operator changes
its command. The new commands use the archive specified by `DANBO_DB` or
`--db`. They require an existing database built from `schema.sql`. Run them
under the service account and the same SQLite runtime as the existing job.
All commands below assume the archive directory is the working directory.

## Before cutover

- Check that the archive backup can be restored. Record the current service
  configuration and last successful sync. Wait until the old writer has stopped.
  The new lock excludes other sync.py and reconcile_counts.py writers. The
  older topup.py and crawl.py do not acquire this lock.
- Check the storage guard, pause flags, free space and SQLite WAL observation
  capability. Keep the existing watchdog and resource limits. Do not initialize
  on an unsupported runtime.
- Run `python3 -B -m unittest test_sync test_crawl_upsert`. The sync tests use
  temporary databases, mock HTTP at the network boundary and simulate a crash.
- Run `python3 sync.py status` and `python3 reconcile_counts.py --report`.
  Without `--apply`, sync.py only reports current state. The report performs
  local counts. It does not establish upstream completeness.

## One-time cutover after approval

1. Install the reviewed files together in the existing service directory.
   Preserve its paths, including the storage guard flag directory. Confirm
   the pinned SQLite library is active before invoking any writer.
2. Run `python3 sync.py init --apply` once. This snapshots the current local
   maximum ID as an **unaudited baseline**. A second init leaves all cursors
   unchanged. A previous experimental ledger needs separate review.
3. Run `python3 sync.py run --apply --max-ranges 1`, then inspect status.
   New ranges start at baseline + 1. A zero verified_through means no forward
   range has committed yet. A growing remote head appends disjoint ranges.
4. After validation, replace only the command in the existing
   `danbo-sync.service` with `/usr/bin/python3 -B /srv/hermes-workspace/danbo/sync.py run --apply`.
   Preserve the unit's environment, lock location and the existing 4 AM
   America/New_York timer. Do not run a second scheduled writer. Confirm
   the next run's exit status, pending ranges and verified_through.

## Verification and maintenance

- Each range commits posts, FTS triggers, local tag increments, measured
  coverage counts, temporary absences, range completion and forward progress
  in one transaction. It never overwrites posts, tag categories or global
  tag counts. Existing local tag drift requires a separate recount.
- A list omission triggers a direct post lookup. Only a structured
  record-not-found response for that ID records a temporary absence.
  Ambiguous responses fail the range. Review persistent errors before retrying.
  After 30 days a record is eligible for rechecking. Each daily run revisits
  up to 100 of the oldest due IDs by default. Monitor `due` and adjust
  `--recheck-limit` for a backlog. A zero limit skips rechecks.
- To check older gaps separately, use `python3 sync.py history --apply --chunk 2000 --max-ranges 1`
  during a quiet interval. The descending cursor, history_next, is independent
  of daily progress. Only missing IDs are fetched. Dense history is inexpensive,
  but an empty chunk can take 2,000 HTTP requests. One history chunk is the
  default per invocation. No new timer is installed. A zero cursor means the
  baseline sweep finished. This checks missing IDs, not edits to existing posts.
- `python3 reconcile_counts.py --repair-counts` is a separate, explicit
  maintenance operation. It takes the same writer lock, checks storage safety
  and only corrects drifted counters and their timestamps. It never changes
  completion flags or the legacy last_id. The daily writer measures affected
  bands and records their lowest stored ID. Counts alone never grant completion.
- Exit codes are 0 for success, 1 for a failed operation, 2 for invalid
  arguments, 3 for guard refusal and 4 for lock contention. An interrupted
  range can be retried. Guard refusal requires investigating the underlying
  condition, not removing flags automatically.

## Rollback

Wait for the writer to exit and restore the previous service command and
code. Leave the additive ledger tables and recovered archive data intact.
The previous top-up can continue to append data. To return to this version,
resume from its saved progress and let it check intervening IDs. Do not
reset the baseline, drop tables, or infer full historical coverage from MAX(id).
