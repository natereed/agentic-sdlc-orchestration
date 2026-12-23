# Brownfield: changing a service that is already in use

Run `brownfield-001`, 2026-12-23. Started from the tag `greenfield-v1` and released as `brownfield-v1` (version 1.1).

[One request](../../workflows/requests/urlshortener-brownfield.md) asked for three changes to the released
[URL shortener](greenfield.md), without breaking existing clients, links or click history:

1. **Bug fix:** two URLs that differ only in their `#fragment` got the same link.
2. **Refactor:** one component should decide whether a link is active, expired or deleted.
3. **Enhancement:** links can expire when nobody uses them.

The bug wasn't planted. It came from a rule in the greenfield request, and the greenfield run had listed it as an open question. The
pull requests named here are in [the service's repository](https://github.com/natereed/url-shortener-agentic/tree/brownfield-v1).

## Result

| | |
|---|---|
| Stages | 9 of 9 completed |
| Tests at release | 438, none failed or skipped (335 before) |
| Traceability | 50 change requirements and 14 risks, each named by at least one test |
| Change to the service | Main code: 26 files, 749 lines added and 101 removed. Tests: 19 files, 2,194 added and 27 removed |
| Human decisions | 6 approvals in the run, one design turned down, and one fix reviewed outside it |
| Failed attempts | 3 (two rejected by a gate, one timeout), plus one blocked stage |
| Time | 6.5 h, of which 3.9 h was waiting for approval and 2.5 h was agents working |
| Agent cost | Estimated $28.15 at API prices, for 17 calls. The timed-out call reported no cost, so the true figure is higher |

## Decomposition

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

The main risk in a live system is breaking what works, so [this workflow](../../workflows/urlshortener-brownfield.yaml) begins
with the existing code and an impact analysis, and its gates check different things from the greenfield ones:

| Stage | What its gate proves |
|---|---|
| impact_analysis | It cites real lines of the released code |
| contract_change | Nothing that existing clients use was removed, and nothing new is required of them |
| bugfix | The regression tests fail on the released version and pass with the fix |
| refactor | No existing test was edited, and they all still pass |
| enhancement | The service matches the new contract, and earlier database migrations are untouched |
| verification | Only tests were added, every requirement and risk is tested, and Docker Compose starts a working service |

### Was the impact analysis right?

| | |
|---|---|
| Existing main-code files that changed | 16 |
| Of those, named under impacted components | 15. The exception is `application.yaml`, which holds the new setting |
| Risks identified | 14, each with a mitigation that became a test |
| Risk it got wrong | Idempotent retries between versions. It saw the risk (R-10), but the design still had a defect there (below) |

## Orchestration: what happened

| Stage | What happened |
|---|---|
| change_request, impact_analysis | The first design was turned down. The request was changed, and both stages ran again |
| impact_analysis | Ran a third time after three requirements were corrected, then was approved |
| contract_change | Passed first time |
| bugfix | PR #4. Approved |
| refactor | Rejected once: it had edited a test report outside its scope. The retry passed as PR #5 |
| enhancement | PR #6. Approved, with a defect that nobody had noticed |
| verification | Timed out once, then blocked the run because of that defect |
| (outside the run) | PR #8 fixed the defect. The orchestrator noticed the new commits and re-ran the affected stages |
| verification | Rejected once: its report contained the forbidden text `@Disabled`, in a sentence saying that no test used it. The retry passed as PR #9 |
| docs_update | Ran in parallel with verification, and again after the fix |
| release_readiness | Passed first time. Signed off |

### A person turned down a design

The first request asked that a link in use should never expire early. The agent's design met that exactly, by having
each instance of the service track what the others had saved. At the approval gate this was judged too much machinery for expiry periods of 1 to
365 days.

The request now asks for something simpler: a link stops working 10 minutes after its deadline, which leaves time for late visits to be saved.
The accepted cost is that a link in use can still expire early if visits can't be saved for about that long. That is a product
decision, and the gate is where a person got to make it, before any code was written.

### Verification stopped the release

Versions 1.0 and 1.1 can run side by side during an upgrade. Verification found this sequence:

1. Version 1.1 stores a client's idempotency key, which lets the client retry a request safely.
2. The key expires, and version 1.0 reuses it for a new request.
3. The client retries that request on version 1.1 and gets an error (422) instead of the original answer.

Version 1.0 didn't know about the new column, so it left the old value behind. An earlier impact analysis had listed this as an accepted
gap, and the review of PR #6 missed it.

The verification stage may only add tests, so it couldn't quietly patch the service. It blocked the run and opened issue #7. The
fix records which request the value belongs to. It was checked with the real 1.0 and 1.1 builds sharing a database: the retry failed before
the fix and worked after it. The issue closed itself once verification passed.

## Validation

- **The bug:** all 9 regression cases fail on version 1.0 and pass on 1.1.
- **Existing data:** tests start 1.1 on a copy of a database that 1.0 filled, and check its links, clicks and retries.
- **Side by side:** 1.0 and 1.1 ran against one database, including a return to 1.0. All 23 checks passed.
- **Large upgrade:** a database with one million links and one million clicks was upgraded and started in 4.3 seconds.
- **Can the tests fail?** Seven defects were put into a copy, one at a time. All seven were caught.
- **Docker Compose:** the service was stopped straight after 50 clicks, and all 50 were saved.

### Speed

p95 is the time within which 95% of requests finished. "Repeats" are five more rounds, run after verification on the same code.

| Load test | Target | Verification report | Repeats |
|---|---|---|---|
| Redirects, links with idle expiry, p95 | 50 ms | 3.2 ms | 3.1 to 6.3 ms |
| The same, p99 | 100 ms | 4.2 ms | 4.2 to 32.9 ms |
| Redirects, other links, p95 | 50 ms | 2.5 ms (3.2 ms on 1.0) | Not repeated |
| Creating links and reading details, p95 | 200 ms | 17.3 ms | Not repeated |
| Statistics over one million clicks, p95 | 1 s | 700.5 ms | 686 to 748 ms |

**Two targets were missed once each before the fix, and the verification report doesn't say so.** It says that no target was missed,
which is true only of its final run.

- **Redirects to links with idle expiry:** p95 95.6 ms and p99 398.5 ms, in one of four runs. The agent had started another test
  run at the same moment, so the two very likely competed for the machine.
- **Statistics:** p95 1,105 ms, in one of three runs. The cause is unknown. This target has the least room to spare.

**The first two seconds after a start are slower** and aren't counted above. For redirects to links with idle expiry, p95 in that time
was 238 to 927 ms in the repeats. Version 1.0 wasn't measured in the same way, so this may or may not be new.

Everything ran on one laptop, so these figures are indicative.

## Audit

```
$ uv run python cli.py audit verify --run-id brownfield-001
brownfield-001: OK: 101 chained events, 15 anchors in git checked
```

**One entry is wrong.** Event 40 lists commit `32f2b98` as a developer's change during this run, but it belongs to the greenfield run. A bug in
the orchestrator caused it, since fixed. The log can't be edited without breaking the chain, so the entry stays and
is explained here. For the same reason, the run's metrics count four developer commits where there were three.

## Limits of this evidence

- **The approver was also an author.** One person held every role. The fix in PR #8 was committed under the user's name, and the same person then approved PR #9
  and the release. The author check didn't catch this, because the workflow doesn't link that commit
  address to the person's GitHub login. This run therefore doesn't show full separation of duties.
- **Claude Code did more than operate the run.** It wrote the fix in PR #8 and the three corrected requirements, both committed under the user's name
  with the user's approval, and it advised on each review.
- **The threat model still describes 1.0.** No stage in this workflow may edit it, so idle expiry had no security review of its own.
  The requirements and architecture documents also describe 1.0; the changelog lists what no longer holds.
- **No vulnerability scan** of the dependencies or the container image was run.
- **One documentation error remains:** `docs/README.md` in the service repository says `compose.yaml` is in the root folder. It is in `service/`.

## What it changed in the orchestrator

- `audit verify` reported tampering that hadn't happened, because it counted another run's records in the shared history. It now
  checks a run against its own (`9cb26c2`).
- Older commits were recorded as outside changes when a pull request merged. Only the pull request's own commits count now (`2a3517b`).
- Verification gets 75 minutes instead of 45, and the documentation no longer makes claims about what was tested (`4a71da2`).

Still to do: let a stage update the threat model, link commit addresses to people so the author check works, and require
verification to report every load-test run, not only the last.
