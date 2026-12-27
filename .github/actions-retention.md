# Actions storage (#1148)

Only release pushes to main/develop export BuildKit `mode=min` to the default `gha` scope, isolated by GitHub ref. Both validation builds import that scope but never export. This bounds writers and scope count, not bytes: cached blobs can outlive an index. Existing layer bypasses, npm/pip caches, release publication and artifact expiry periods are unchanged.

## Preview and activation

Run `python3 -IB .github/scripts/retention.py` with authenticated `gh` (Actions and pull requests read). Run offline tests with `python3 -IB -m unittest discover -s .github/scripts`. Manual dispatch on main is always preview. Counts and bytes are full candidate totals, not reclaimed space or one batch.

Merging into develop alone does not install a scheduled workflow. Separately review and promote the workflow and script together to the default main branch. Check the preview there, token policy, hosted minutes and authorization for irreversible deletion **before** setting repository variable `ACTIONS_RETENTION_ENABLED=true`. No PAT is needed. Only first-attempt scheduled jobs can apply. No PR checkout, artifact download, PR event or caller-supplied path is used. Do not replay old runs to recover a failure.

## Semantics and recovery

Four repository workflow IDs are allowlisted. Two highest completed run numbers per workflow, source repository ID and exact head branch are protected, even without artifacts. Re-runs share a number. Existing expiry can leave fewer than two. Unknown or deleted sources are skipped. The test workflow's `backend-base-coverage` is left to its existing one-day expiry even on older completed runs: rerunning only Backend Tests can still require the earlier upload. Before each artifact deletion both newer runs and then the target must still be completed on the same attempt. Only exact PR merge refs with a freshly confirmed closed PR in this repository qualify for cache deletion. GitHub has no transactional run/PR-state check coupled to DELETE: a re-run or reopen after the last check remains a race. If an expired or removed baseline is required, rerun all jobs, not just failed jobs.

Every six hours a serialized pass removes at most 30 caches and 40 artifacts by ID. A changing page count, duplicate ID or API failure aborts; transient GETs have limited retries, but HTTP 403 or 429 aborts immediately regardless of rate-limit headers. DELETEs are never retried within a pass. After failure the next schedule inventories from scratch. Check failures, backlog and total cache bytes; compare repeated main/develop imports and PR exports in build logs. Do not infer free-tier headroom from candidate counts.

To stop, disable the variable and cancel any in-flight cleanup. Revert the retention change on each affected branch to restore previous workflows and tests. Deleted artifacts cannot be undeleted; save required evidence before enabling. Rebuild caches on demand. No release assets or workflow runs are deletion targets.
