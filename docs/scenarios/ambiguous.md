# Ambiguous: "Make links safer"

Run `ambiguous-001`, 2026-12-23. Started from the tag `brownfield-v1` and released as `ambiguous-v1` (version 1.2).

[The whole request](../../workflows/requests/urlshortener-ambiguous.md) was one sentence: **"Make links safer."** It doesn't say safer
for whom, against what, or how anyone would know it worked. The run had to find out what it could mean, stop for a person to choose,
and then build only that.

The person chose to let operators of the [URL shortener](brownfield.md) block harmful links. The service is in
[its own repository](https://github.com/natereed/url-shortener-agentic/tree/ambiguous-v1).

## Result

| | |
|---|---|
| Stages | 10 of 10 completed |
| Tests at release | 539, none failed or skipped (438 before) |
| Traceability | 23 requirements, 17 risks and 42 new threat mitigations, each named by at least one test |
| Change to the service | Main code: 30 files, 1,167 lines added and 40 removed. Tests: 18 files, 3,812 added and 27 removed |
| Human decisions | A written choice, 5 approvals, and the acceptance of missed load targets and known risks |
| Failed attempts | 2: the release check refused twice |
| Time | 4.2 h, of which 1.5 h was waiting for approval and 2.3 h was agents working |
| Agent cost | Estimated $25.40 at API prices, for 11 calls |

**Load targets were missed in five of the six full rounds on 1.2.** The release went ahead because the service owner accepted that. See
[Speed](#speed).

## Decomposition

```mermaid
flowchart LR
  B[(baseline<br/>brownfield-v1)] -.-> K
  K[clarify] --> H[decision<br/>a person]
  H --> R[change_request]
  R --> I[impact_analysis<br/>approval]
  I --> C[contract_change]
  I --> T[threat_model_update]
  C --> M[implementation<br/>PR]
  T --> M
  M --> V[verification<br/>PR]
  M --> D[docs_update]
  V --> RR[release_readiness<br/>approval]
  D --> RR
```

The main risk with a vague request is building the wrong thing well. So [this workflow](../../workflows/urlshortener-ambiguous.yaml)
starts with two stages the others don't have:

| Stage | What its gate proves |
|---|---|
| clarify | At least three readings are set out, and what they say about today's service cites real lines |
| **decision** | A person chose an option that exists, ruled on the others and answered every question |
| change_request | Every requirement names the part of the decision it comes from |
| threat_model_update | No existing mitigation was lost |
| release_readiness | The decision's own measure of success is met |

The remaining gates are much like the [brownfield](brownfield.md) ones. The decision is work done by a person, not an approval: an approval can only
say yes to what an agent proposes.

### What the request could mean

[The plan](../plans/ambiguous-urlshortener.md) listed five readings before the run. They were kept out of the request and the prompts, so
that the agent's analysis could be compared with them.

| Plan's reading | What the agent did with it |
|---|---|
| A. Links to harmful sites | Split it in two: **O-1**, operators block links (recommended), and **O-2**, automatic screening |
| B. Links that can be guessed | **O-3**, unguessable links |
| C. Visitors can't see where a link goes | **O-4**, a preview page |
| D. Only some people may follow a link | Not an option. It only says that O-3 is not access control |
| E. Misused API keys | Named, but not developed. O-1 does cover part of it: blocking everything a key has created |

- **Splitting A helped.** The two halves differ in cost, outside dependencies and who has to act.
- **D is the real omission.** It is a fair reading of the sentence, and the brief doesn't say why it was left out.
- **The options were real ones.** Each had evidence, a smallest useful version, ways it could do harm, and a measure of success. The brief also
  said what would change its recommendation.

### What the person decided

[The decision](https://github.com/natereed/url-shortener-agentic/blob/ambiguous-v1/changes/v1.2/decision.md) chose O-1, gave a reason for turning down
each other option and answered seven questions. Several answers shaped the design:

| Decision | Effect on what was built |
|---|---|
| A block covers a link or a key, not a whole site | No list of blocked sites. The plan had leaned towards one |
| Only a separate operator credential may block | Its own keys and security rules. An API key can never block or unblock |
| Visitors get the existing 410 without a reason | A blocked link looks the same as a deleted one. Only its owner sees `blocked` |
| No URLs go to an outside service | No calls to other systems |

## Orchestration: what happened

| Stage | What happened |
|---|---|
| clarify | Passed first time |
| decision | Assigned as issue #10, delivered and approved as [PR #11](https://github.com/natereed/url-shortener-agentic/pull/11) |
| change_request | Passed first time |
| impact_analysis | Passed first time. Approved |
| contract_change, threat_model_update | Ran in parallel. Both passed first time |
| implementation | [PR #12](https://github.com/natereed/url-shortener-agentic/pull/12). Approved |
| verification | [PR #13](https://github.com/natereed/url-shortener-agentic/pull/13). Approved, with missed load targets in its report |
| docs_update | Ran in parallel with verification. Passed first time |
| release_readiness | Refused twice, which stopped the run. Passed after the evidence was completed. Signed off |

### The release was refused

Verification reported its missed load targets openly, and its pull request was approved. The release check still said no, for these
reasons:

1. No load-test run on 1.2 had met every target.
2. The documentation understated how long a very large unblock takes, and didn't warn that it can affect other visitors.
3. Nothing recorded that the service owner accepted this, or the known risks.

The orchestrator's automatic retry told the agent that `ready` had to be true. The agent answered that this
"brought no new evidence, so the result stands". That is the behaviour a release gate needs.

The gate wasn't changed or bypassed. More load tests were run, the documents were corrected, and the owner's acceptance was written down
([`25fd08e`](https://github.com/natereed/url-shortener-agentic/commit/25fd08e)). The orchestrator noticed the commit and repeated only the release check.

### A question the threat model sent back

The threat model stage found two ways round a link block that the approved design hadn't listed. The owner can delete the blocked link,
or wait for its expiry date, and then shorten the same URL again. The stage left it for the owner to decide and didn't add a requirement of its own.
It was accepted, because blocking the key stops both.

### Was the impact analysis right?

| | |
|---|---|
| Existing main-code files that changed | 18 |
| Of those, named in the analysis | 15. In the other three, only the API's descriptive text changed |
| Risks identified | 17, each with a mitigation that became a test |
| Risk it missed | A very large unblock might disturb other visitors. It had foreseen only that the unblock could exceed its time limit (RK-9) |

## Validation

**The measure of success is met.** Once a block is confirmed, no copy of 1.2 redirects the link. An operator can block without the database, and
unblocking restores the link.

- **Two copies at once:** a link blocked through one copy stopped on the other, while visitors kept following it.
- **Who may block:** no key, an API key and a wrong key were always refused, for real and made-up links. Altered paths didn't get through either.
- **1.1 beside 1.2:** the real builds shared one database, through an upgrade, a rollback and a second upgrade. All 38 of the agent's checks passed, and so did a separate
  set run while reviewing PR #12.
- **Can the tests fail?** Eight defects were put into temporary copies, one at a time. All eight were caught.
- **Docker Compose:** the README's examples worked, and blocks held on two copies.

### Speed

p95 and p99 are the times within which 95% and 99% of requests finished. Everything ran on one laptop, which also ran the test client and the database.

| Round | Run by | Missed |
|---|---|---|
| 1 | Verification | Some redirects failed (503) during the unblock of a key with one million idle links |
| 2 | Verification | The same, and statistics p95 1,077 ms (target 1,000) |
| 3 | Verification | Statistics p95 1,075 ms |
| 4 | Follow-up | Nothing |
| 5 | Follow-up | Redirects p95 111 ms and p99 200 ms (targets 50 and 100) |
| 6 | Follow-up | Redirects p99 438 ms (target 100) |

- **1.2 is probably no slower than 1.1.** The two took turns on one database for 14 short runs. All met the redirect targets, with overlapping
  figures. Version 1.1 also missed the statistics target once.
- **The cause isn't proven.** The laptop is the likely one. It doesn't fully explain rounds 5 and 6, which ran with few other programs active, or one stall in which 905 of
  5,000 redirects failed with nothing being unblocked.
- **A very large unblock can exceed its time limit.** One million idle links took 59 to 121 seconds, and the default limit is 60. The key then
  stays blocked, and the operations guide says what to do.

The owner accepted the misses because of the limits of the test hardware. The targets are unchanged. **The load tests must be repeated on production-like hardware
before a public deployment.**

## Audit

```
$ uv run python cli.py audit verify --run-id ambiguous-001
ambiguous-001: OK: 72 chained events, 10 anchors in git checked
```

The last event, `WORKFLOW_COMPLETED`, appears twice. Approving the release finished the run, and a further `run` command recorded it again.

## Limits of this evidence

- **One person held every role,** as in the other runs, so this doesn't show separation of duties.
- **Claude Code did more than operate the run.** It drafted the decision and the acceptance of the risks, and the person agreed to them. It also ran
  the follow-up load tests and advised on every approval. Its commits now carry its own name.
- **The corrections after the refusal didn't go through a pull request.** They were approved in conversation and pushed to the main branch. They changed documents, not
  code.
- **The load targets are unproven,** as described above.
- **Nobody has carried out the operations runbook in full.** The operator operations and README examples were tested.
- **No vulnerability scan** of the dependencies or the container image was run.
- **`requirements.md` and `architecture.md` still describe 1.0.** The changelog lists what no longer holds.

## What it changed in the orchestrator

- A person's stage is now checked against its inputs. Without this, a valid decision would have been refused (`43c75e1`). A rehearsal of the
  workflow found it before the live run.
- Commits made with a GitHub no-reply address are linked to the person, so the author check catches them (`0b4d42f`).
- A stage updates the threat model, and verification must report every load-test run, misses included (`1965334`). The brownfield run had shown the need for both.

Still to do: record `WORKFLOW_COMPLETED` only once, and have the brief say which readings it left out and why.
