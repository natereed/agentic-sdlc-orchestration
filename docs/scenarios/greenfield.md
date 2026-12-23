# Greenfield: a URL shortener from one written request

Run `greenfield-001`, 2026-12-22. Released as tag `greenfield-v1`.

The orchestrator took [one request](../../workflows/requests/urlshortener-greenfield.md) and produced a
running service: requirements, architecture, API contract, threat model, code, tests, documentation and a release
decision. Agents did the work. A person approved the design, reviewed three pull requests and signed off the release.

The service is Java 25, Spring Boot and PostgreSQL. It lives in [its own repository](https://github.com/natereed/url-shortener-agentic/tree/greenfield-v1),
where the pull requests named here can be read. The follow-up is the [brownfield run](brownfield.md).

## Result

| | |
|---|---|
| Stages | 9 of 9 completed |
| Tests at release | 335, none failed or skipped |
| Traceability | 56 functional requirements and 66 threat mitigations, each named by at least one test |
| Human decisions | 5 approvals, and changes requested once |
| Failed attempts | 7, all rejected by a stage's gate |
| Time | 5.9 h, of which 4.1 h was waiting for approval and 81.5 min was agents working |
| Agent cost | Estimated $19.05 at API prices, for 19 calls. The runs used a subscription, so this is a measure of size, not a bill |

## Decomposition

```mermaid
flowchart LR
  R[requirements] --> A[architecture<br/>approval]
  A --> C[api_contract]
  A --> T[threat_model]
  C --> I1[implementation_core<br/>PR]
  T --> I1
  I1 --> I2[implementation_analytics<br/>PR]
  I2 --> Q[testing<br/>PR]
  I2 --> D[documentation]
  Q --> RR[release_readiness<br/>approval]
  D --> RR
```

The [workflow](../../workflows/urlshortener.yaml) splits the work so that each stage has one kind of output and a
check that suits it. The contract and the threat model come before the code, so the code is built and tested against both.
Implementation is two stages, to keep each pull request reviewable.

### Assumptions and open questions

The request left gaps. The requirements stage wrote down its assumptions and ten open questions, each with a working
answer, instead of filling the gaps silently. Three examples:

| Open question | Working answer |
|---|---|
| Should URLs that differ only in their `#fragment` share a link? | Yes, as the request's rule implies, though it "may surprise users of single-page applications" |
| How long should click data be kept? | Indefinitely, but this needs a privacy review |
| What traffic and latency should the service support? | 500 redirects per second, 95% of them within 50 ms |

The first answer turned out to be wrong for users. It became the bug that the brownfield run fixed.

## Orchestration: what happened

| Stage | What happened |
|---|---|
| requirements, architecture | Passed first time. The architecture was approved by a person |
| api_contract, threat_model | Started in parallel. The run was then stopped on purpose, which cancelled both agents, and resumed later |
| api_contract | Rejected three times and rolled back. The fault was the orchestrator's, not the agent's (below) |
| implementation_core | PR #1. The reviewer requested changes, the agent revised it, and it was approved |
| implementation_analytics | PR #2. Approved first time |
| documentation | Rejected once: two API paths in the README didn't match the contract. The retry passed |
| testing | Rejected once: the text `@Disabled`, which the gate forbids, was in the output. The retry passed as PR #3 |
| release_readiness | Refused the release twice for lack of evidence. Passed after the evidence was added |

### Three moments worth a closer look

**The review loop.** The plan was to request changes once, to exercise the loop, but the finding was real. The
hourly cleanup of expired idempotency keys used one large delete. If that took longer than the 2-second query
timeout it would be rolled back, fail again every hour, and the table would only grow. The agent changed it to delete in
batches and added a test with a backlog larger than one batch.

**A fault in the orchestrator.** Gates were given relative paths, which didn't resolve inside a stage's folder. The contract
check therefore couldn't find a file, and correct work was rejected three times. The retry limit stopped the
stage instead of letting it loop. The engine now passes absolute paths (`725f523`).

**The release gate said no.** The release agent found no evidence that `docker compose up` worked, which the
requirements demand, and set `ready: false` on both attempts. The check was then done on a clean clone and recorded in the
test report. It also turned up a small deviation from the contract, which was recorded as a known limitation. Only then did the release pass.

## Validation

Each stage's gate is run by the orchestrator. It doesn't rely on what the agent says about its own work.

- **Contract:** the API description that the service generates is compared with the agreed one.
- **Code:** the full build runs with a real PostgreSQL database in a container.
- **Tests:** the testing stage may change only tests, so it can't alter the service to make a test pass. A check fails if a
  requirement or mitigation isn't named by a test.
- **Can the tests fail?** The testing agent put seven defects into a copy, one at a time. All seven were caught.

| Load test, one run | Target | Measured |
|---|---|---|
| Redirects at 500 per second, p95 and p99 | 50 and 100 ms | 3.2 and 7.9 ms |
| Creating links and reading details, p95 | 200 ms | 17.2 ms |
| Statistics over one million clicks, p95 | 1 s | 665 ms |

p95 is the time within which 95% of requests finished. The client, service and database shared one laptop, and the first two
seconds after a start aren't counted, so these figures are indicative.

**The running service**, checked by hand with Docker Compose on a clean clone:

| Step | Result |
|---|---|
| Create a link with an alias | 201 |
| Follow it | 302 to the long URL |
| Read details and statistics | 200, and the click was counted |
| Stop the service straight after 40 more clicks | All 41 clicks were in the database |
| Delete the link, then follow it | 204, then 410 |

## Audit

```
$ uv run python cli.py audit verify --run-id greenfield-001
greenfield-001: OK: 95 chained events, 10 anchors in git checked
```

Each audit event includes the hash of the one before, and the orchestrator's commits record the latest hash. Changing or removing an
event therefore shows up. `cli.py history` lists who made each change.

## Limits of this evidence

- **One person held every role.** The rules asked for one approver who hadn't committed to the output. A team should
  restore the stricter rules described in the workflow's comments.
- **Claude Code operated the run.** It started and resumed the orchestrator, and did the Docker check that the release needed. That
  commit is under the user's name, and the test report says who ran the check.
- **The service has known limits**, listed in its release decision. The main ones are that link codes can be guessed, clicks
  still in memory are lost in a crash, and no vulnerability scan was run.

## What it changed in the orchestrator

- Gates and agents get absolute paths (`725f523`).
- Agents' summaries are posted on pull requests in full. They were being cut off (`937603d`).
- Reviews are requested automatically from the people who can approve (`ea51862`).
- The brownfield workflow checks Docker Compose in a gate, so that evidence can't be missing again (`40bf158`).
