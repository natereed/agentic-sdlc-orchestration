# Plan: brownfield URL shortener, version 1.1

Status: done. Run `brownfield-001` completed on 2026-12-23, starting from the greenfield
release (tag `greenfield-v1`); see [the write-up](../scenarios/brownfield.md). Covers the brownfield scenario: a bug fix, a refactor
and an enhancement to a system in use, plus test and documentation improvements.

## 1. What changes, and why these

The request is `workflows/requests/urlshortener-brownfield.md`.

1. **Bug: URLs that differ only in their `#fragment` share a link.** The greenfield
   request told the service to drop the fragment before comparing URLs, so the second
   of two links to one page returns the first. It's a real defect in our own
   specification, not a planted one. Rows created earlier hold hashes made under the
   old rule, so fixing the code alone leaves them wrong: the impact analysis should
   find that. The request reports only the symptom.
2. **Refactor: one owner for a link's state** (active, expired, deleted), before the
   expiry rules change. Existing tests must pass unedited.
3. **Enhancement: idle expiry** (`idleExpiryDays`). It crosses the contract, schema,
   create, redirect, click writer and docs, and it conflicts with an existing design
   rule: a redirect never waits for a write, and clicks may be dropped.
4. **Tests and docs:** upgrade tests on existing data, the load tests that the
   greenfield gate leaves out, and updated documents.

The first impact analysis met the enhancement's rules exactly, by having instances
track what the others had stored and hold back uncertain visits. At the approval gate
that was judged too much machinery for periods of 1 to 365 days. The request now asks
for a fixed grace period instead, and accepts expiry a few minutes late.

No defects were planted. If the bug can't be reproduced on `greenfield-v1`, use a
defect found in review instead; planting one is the last resort, on its own branch
and disclosed in the write-up.

## 2. Workflow (`workflows/urlshortener-brownfield.yaml`)

```mermaid
flowchart LR
  B[(baseline<br/>greenfield-v1)] -.-> R
  R[change_request] --> I[impact_analysis<br/>approval]
  I --> C[contract_change]
  I --> F[bugfix<br/>PR]
  F --> X[refactor<br/>PR]
  X --> E[enhancement<br/>PR]
  C --> E
  E --> V[verification<br/>PR]
  E --> D[docs_update]
  V --> RR[release_readiness<br/>approval]
  D --> RR
```

| Stage | What its gate proves |
|---|---|
| impact_analysis | At least 10 `path:line` citations, all of which exist in the released code |
| contract_change | Existing clients still work: nothing removed, nothing newly required |
| bugfix | The regression tests fail on the released code, on an assertion, and pass with the fix; released migrations are unedited; the API is unchanged |
| refactor | Only main code changed; no existing test was edited; the build passes |
| enhancement | The service publishes the new contract; earlier migrations are unedited |
| verification | Only tests were added; every `CR-n` and `R-n` is named by a test; load-test results are reported; `docker compose up` starts a service that reports ready |

The regression test is part of the bugfix stage rather than a stage of its own:
merging failing tests first would leave the main branch broken between two PRs.

## 3. Orchestrator changes

- `workflow.baseline` and `baseline: true` (README, "Changing an existing codebase"):
  without them, analysis stages couldn't see the existing code, and earlier commits
  would have counted as outside changes and as authorship.
- Gates: `cited_refs.py`, `openapi_compat.py`, `fails_on_baseline.py`, and
  `--allow-added` / `--freeze` for `unchanged_outside.py`.
- Found by the live greenfield run: gates and agents got relative paths that didn't
  resolve inside a stage's folder. The engine now uses absolute paths.
- Also from that run: its release review refused the release because nothing showed
  that `docker compose up` works, so verification now runs it, and its gate does too
  (`compose_up.py`).

## 4. Running it

1. Finish `greenfield-001`, then tag its release `greenfield-v1` and push the tag.
2. Clone the service repository, with tags, to `.orchestrator/workspace/brownfield-001`.
3. Reproduce the fragment bug on it by hand (`docker compose up` and two `curl`s).
4. ```bash
   uv run python cli.py run --live --workflow workflows/urlshortener-brownfield.yaml \
     --run-id brownfield-001 --requested-by natereed \
     --request-file workflows/requests/urlshortener-brownfield.md
   ```
5. People: approve the impact analysis; review four PRs; sign off the release.
6. Write `docs/scenarios/brownfield.md`: the impact analysis against what the changes
   really touched, each gate failure, review rounds, metrics and the audit check.

## 5. Risks

| Risk | Mitigation |
|---|---|
| The bug isn't in the released code | Step 3 checks before the run |
| `fails_on_baseline.py` is slow (a second Maven build with Testcontainers) | It runs only the regression tests; 15-minute gate limit |
| Old and new instances disagree on hashes during a deployment | The impact analysis must cover it; reviewed at the approval |
| Verification may not add production code, so load tests need the profile greenfield built | Architecture task T-15; if it's missing, that's a finding for the release decision |
