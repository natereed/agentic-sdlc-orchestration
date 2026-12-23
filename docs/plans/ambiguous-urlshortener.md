# Plan: an ambiguous request, "Make links safer"

Status: approved, with the recommendations in section 7. The workflow and the changes in
section 4 are built and tested; not yet run live. Covers the ambiguous scenario. It
starts from the brownfield release, tag `brownfield-v1` (version 1.1).

## 1. Goal

The whole request is one sentence: **"Make links safer."** It doesn't say safer for
whom, against what, or how anyone would know it worked. The scenario should show that
the orchestrator:

1. finds the different things the request could mean, instead of silently picking one;
2. grounds each in the existing code and its recorded risks;
3. stops for a person to choose, before any design or code;
4. builds only what was chosen, and can trace it back to that decision.

The request stays that short on purpose. This plan's own ideas (section 2) are kept
out of the request and the prompts, so the agent's analysis can be compared with them.

## 2. What it could mean

| Reading | Who is protected | What exists in 1.1 | Rough size |
|---|---|---|---|
| A. Links to harmful sites | Visitors | Only `http` and `https`; no check of the destination, and no way to take a link down except by its owner (threat model R-1) | Medium |
| B. Links that can be guessed | Link owners | Codes are sequential, so all destinations count as public (R-4) | Medium |
| C. Visitors can't see where a link goes | Visitors | Nothing | Small |
| D. Only some people may follow a link | Link owners | Nothing | Large |
| E. Misused API keys | The operator | Rate limits; revoking a key needs a restart and leaves its links working (R-1, R-6) | Medium |

**Where I lean:** A, in its smallest useful form. An operator can block a domain, which
stops new links to it and existing links from redirecting, and can disable a single
link. It closes the largest recorded risk, needs no outside service, and doesn't change
links that aren't blocked. A lookup against an outside reputation service would send
users' URLs to a third party and add a dependency, so it should be a separate decision.

This is only a starting point: the choice is made in the run, after reading the
agent's analysis.

## 3. Workflow (`workflows/urlshortener-ambiguous.yaml`)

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

| Stage | Output | What its gate checks |
|---|---|---|
| clarify | `options.md`: at least three readings, each with who is protected, what exists today, the smallest useful version, cost, side effects and how to measure success; a recommendation; questions for the owner | The sections and at least three options (`O-n`) are present; its code citations exist |
| **decision** | `decision.md`: the chosen option, what is excluded, answers to the questions, how success is judged | Names an `O-n` that exists in `options.md`; every question is answered; no `TBD` |
| change_request | Requirements (`SR-n`) | Each one cites the decision; what was excluded is listed as out of scope |
| impact_analysis | As in brownfield, without the bug's root cause | As in brownfield |
| contract_change | `openapi.yaml` | Existing clients still work |
| threat_model_update | `threat-model.md` | Existing mitigations are kept; new ones are numbered |
| implementation | `service/` | Full build; released migrations unedited; the service matches the contract |
| verification | Tests and a report | As in brownfield, plus the new mitigations are named by tests |
| docs_update, release_readiness | Docs, `release.json` | As in brownfield. The release must also say how the result meets the decision's measure of success |

**The decision is a stage done by a person** (`executor: human`), not an approval. An
approval can only say yes to the agent's recommendation; here the person may choose
another option, narrow it or answer the questions. The orchestrator opens an issue
with the brief, checks the written decision, and merges it through a pull request. If the
decision changes later, everything after it runs again.

## 4. Changes needed first (done)

1. **The workflow, its request and a gate** for the decision (`decision_check.py`).
2. **Recognize a person's GitHub no-reply address.** In the brownfield run, a commit
   made under the approver's name wasn't linked to them, so the author check missed
   it. The engine should read the login out of that address.
3. **Commits written by Claude Code carry its own name**, not the user's. With change 2,
   a fix under the user's name would rightly stop them approving it. The user reviews
   and approves such a fix instead.
4. **Report every load-test run.** Verification runs each load test three times and
   lists all results, misses included.
5. **Tests:** the new gate and change 2, written first; the workflow loads; and a
   simulated run on the local forge in which the person picks an option the agent didn't
   recommend, then changes the decision later.

Found while building these:

- **A person's stage couldn't check its work against its inputs.** The gate's copies of the
  inputs were only made for agents' stages, so a valid decision would have been
  refused. Fixed in the engine; the rehearsal in `tests/check_ambiguous.py` found it.
- **Repeated ids would have looked tested.** The service's tests already name `CR-1` and
  `R-1` from version 1.1, so this workflow numbers its requirements `SR-n` and its risks
  `RK-n`.
- **Accepted gaps get their own heading** in the impact analysis. In the brownfield run one
  was easy to miss, and it turned out to be a defect.

Not included: an intake step that chooses the workflow from the request. It's useful,
but it's a separate feature, and this scenario doesn't depend on it.

## 5. Running it

1. Clone the service repository, with tags, to `.orchestrator/workspace/ambiguous-001`.
2. Start the run with the one-sentence request.
3. The person:
   - reads `options.md` and writes `decision.md` on the branch the issue names;
   - approves the decision's pull request (allowed here: a decision has one owner, so
     this stage has no author check);
   - approves the impact analysis;
   - reviews the implementation and verification pull requests;
   - signs off the release.
4. Write `docs/scenarios/ambiguous.md`, comparing the agent's options with section 2.

Budget: $35 for the run, as before. The brownfield run used an estimated $28 with three code
stages and a repeated analysis; this one has a single code stage and two new
analysis stages.

## 6. Risks

| Risk | Mitigation |
|---|---|
| The agent presents one real option and two weak ones | The person can reject the analysis and re-run the stage; the write-up compares it with section 2 |
| The chosen option is too large for one stage | The decision states the smallest useful version; the impact analysis is approved before any code |
| Later stages add safety features nobody chose | Every requirement cites the decision, and exclusions are carried forward as out of scope |
| A safety check slows redirects | The existing targets apply, and the load tests run three times |
| Blocking breaks links that work today | The decision must say what happens to existing links; upgrade tests start from data written by 1.1 |
| One person holds every role | Stated in the write-up, as before |

## 7. Decisions for the reviewer

1. **Build the chosen option, or stop after the decision?** Recommended: build it. Stopping
   would show the clarification but not that the decision controls what gets built.
2. **Is a one-sentence request right?** Recommended: yes. More context would remove the ambiguity.
3. **Fix the author check first (changes 2 and 3)?** Recommended: yes. It's a real gap
   that the brownfield write-up admits.
