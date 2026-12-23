# Plan: greenfield URL shortener, built by the orchestrator

Status: done. Run `greenfield-001` completed on 2026-12-22; see [the write-up](../scenarios/greenfield.md). Section 11 is the handoff from before the run. Covers the greenfield scenario of the assignment
(section 5, "Three scenarios"). The brownfield and ambiguous scenarios build on
its output and get their own plans.

## 1. Goal

The orchestrator takes one written request and, through its workflow, produces a
runnable URL shortener: requirements, design, API contract, threat model, code,
tests, docs and a release decision. Agents do the work as the GitHub App's bot;
a person approves the design, reviews the code PRs and signs off the release.
The evidence (gates, retries, reviews, approvals, metrics, audit log) is the
point as much as the service.

## 2. Target

- A new, empty, private repository (proposed: `natereed/url-shortener-agentic`)
  with the GitHub App installed. Greenfield means no prior history; the
  orchestrator's GitHub forge also expects to create the history itself.
- `natereed/urlshortener` was practice and is not used as input: its design
  (random ids, serverless) is replaced by the one below.

## 3. Stack

| Part | Choice | Why |
|---|---|---|
| Language, framework | Java 25 (LTS), Spring Boot 4.x, Maven | Conventions reviewers can judge quickly: validation, Actuator, springdoc, Flyway |
| Database | PostgreSQL 17 in Docker Compose | Multiple instances can share it; the database enforces uniqueness |
| Migrations | Flyway | Schema changes are versioned and reviewed like code |
| API docs | springdoc-openapi | The service publishes its own spec, which a gate compares with the contract |
| Rate limiting | Bucket4j, in memory | Per API key and per IP; one-node only, stated as a limitation |
| Tests | JUnit 5, Spring Boot Test, Testcontainers (Postgres), MockMvc | Integration tests use the real database, not H2 |
| Ops | Actuator liveness/readiness, Micrometer Prometheus, JSON logs with request ids, Dockerfile | Runnable and observable with `docker compose up` |

Left out of greenfield on purpose: Redis, a message broker, a UI, user accounts.

## 4. The request (`workflows/requests/urlshortener-greenfield.md`)

The request settles the obvious questions so the agents don't each settle them
differently. The requirements agent must still list what remains open.

**API (all JSON, versioned under `/api/v1`)**
- `POST /api/v1/links {url, alias?, expiresAt?}` returns 201 with `code`,
  `shortUrl`, `expiresAt`. The same normalized URL without an alias returns the
  existing link (200). An `Idempotency-Key` header makes retries safe.
- `GET /{code}` redirects with **302**: 301 is cached by browsers, which hides
  clicks. Unknown code 404; expired or deleted 410.
- `GET /api/v1/links/{code}`, `DELETE /api/v1/links/{code}` (soft delete).
- `GET /api/v1/links/{code}/stats?from&to`: total clicks, clicks per day, top
  referrers, unique visitors.
- Errors use RFC 9457 problem details.

**Codes**: a unique counter, base62-encoded (`0-9A-Za-z`). The counter is a
Postgres sequence, so every instance gets a distinct value with no retry loop
and no collision check; codes grow with the count (62^6 ≈ 57 billion links fit
in 6 characters, 62^7 ≈ 3.5 trillion in 7). The sequence starts at 62^3, so counter
codes are at least 4 characters and never clash with 3-character aliases. Aliases match `[A-Za-z0-9_-]{3,32}` and share the `code` column's
unique constraint with counter codes: if an encoded value is already taken by
an alias, the service takes the next value. Reserved words (`api`, `health`,
`actuator`, ...) cannot be aliases.

Known issue, called out and not fixed here: the sequence lives in one database,
so the counter is a single point of failure and a write bottleneck once the
service runs in several regions. Scaling it needs a global counter; options for
the write-up are block leasing (each instance reserves a range of ids from a
coordinator, such as 10,000 at a time, and hands them out locally), a
coordination service (ZooKeeper, etcd), or splitting the id into region and
local-counter bits. Each trades away strict ordering or density for
availability.

Counter codes are sequential, so anyone can walk them and find every link. The
request makes that an explicit assumption (links are not secret, as with most
public shorteners) and lists two mitigations for later: a reversible scramble
of the counter before encoding, which keeps it collision-free but no longer in
order, or longer random codes for private links.

**Analytics and privacy**: a redirect never waits on analytics. Clicks go to a
bounded in-memory queue; a batch writer inserts them. A full queue drops the
click and counts the drop. Unique visitors use a salted hash of the IP and user
agent; raw IPs are never stored.

**Security**: an API key (hashed at rest) for create, read-metadata, delete and
stats; redirects are public. Only `http`/`https`, at most 2048 characters, no
userinfo, no links to the service's own host. Rate limits return 429 with
`Retry-After`.

**Reliability**: graceful shutdown drains the click queue; readiness fails when
the database is unreachable; a configurable default expiry; connection pool and
timeouts set explicitly.

**Out of scope (later scenarios)**: a global counter for multi-region, idle-expiry
refresh, durable click delivery (outbox) (brownfield); "make links safer" with no further detail
(ambiguous).

## 5. Workflow (`workflows/urlshortener.yaml`)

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

Two fan-outs with joins (contract and threat model; testing and docs), two
human checkpoints and three reviewed PRs.

| Stage | Output | Exit gate (run by the orchestrator, not reported by the agent) |
|---|---|---|
| requirements | `requirements.md` | `FR-n` / `NFR-n` ids; `## Assumptions` and `## Open questions` present; no `TBD` |
| architecture | `architecture.md` | Components, data model, trade-offs, failure modes, a `## Scaling` section on the global counter, and `## Task breakdown` (T-n with dependencies). An architect approves |
| api_contract | `openapi.yaml` | Parses as OpenAPI 3.1; every path from section 4 present; every operation has error responses |
| threat_model | `threat-model.md` | STRIDE table; each threat has a mitigation `M-n` |
| implementation_core | `service/` (links, redirects, persistence, security, Flyway) | `mvn -q verify` passes; the generated spec covers every core path in `openapi.yaml`; policy checks. Reviewed as a PR |
| implementation_analytics | `service/` (click queue, writer, stats) | As above, for the stats paths; the redirect latency test still passes. Reviewed as a PR |
| testing | `service/src/test/...` integration, contract and security tests | `mvn -q verify`; no `@Disabled`; every `FR-n` and `M-n` named by a test. Reviewed as a PR |
| documentation | `README.md`, `docs/operations.md` | Setup, run, configuration, every API path, the runbook |
| release_readiness | `release.json` | `ready: true` with a checklist that cites the gate results. A release manager approves |

implementation_core, implementation_analytics and testing all write `service/`,
each building on the one before (`extends:`, section 6). Testing's gate also
checks it changed only `src/test/**` (`unchanged_outside.py`), so it can't
make tests pass by changing the code under test.

Controls per stage: retries 2; fallback to a stronger model on
implementation; rollback to the last good version when the testing gate fails
twice; `stage_timeout` 45m; budgets about $12 per implementation stage and $35
for the run. `allowed_tools` for implementation and testing add `Bash`, limited
by the prompt to `mvn`, `docker` and `git status`.

## 6. Orchestrator changes needed first (done)

1. **`extends:`** so implementation_core, implementation_analytics and testing
   can build on one `service/` folder in turn. Without it, each later stage's
   work looked like a change to the earlier stage's output and re-ran the line.
   Each stage's output is now its own accepted commit; developers' commits go to
   the stage whose work the folder holds; rollback refuses to undo a later
   stage's work. Overlapping outputs without `extends` are refused at load time.
2. **Gate placeholders `{inputs_dir}` and `{workflow_dir}`**, so gates can read
   the stage's inputs and helper scripts kept beside the workflow.
3. **Gate helpers** in `workflows/gates/`: `openapi_coverage.py` (contract vs.
   the spec the service generates), `trace_ids.py` (`FR-n` and `M-n` referenced
   by tests), `unchanged_outside.py` (testing may only add tests). Required
   headings use the existing `must_match`, so no Markdown helper was needed.
4. **`requires:`** checks before a stage starts (Docker running): a failure
   stops the stage with a clear message and spends no agent attempt.
5. **`!` patterns in `include`** (`"!target/**"`), so Maven's build output is
   never part of an artifact.
6. Tests: `tests/check_extends.py` (42 checks), `tests/check_gates.py` (28).
   The gate timeout is already configurable (`exit_gate.timeout`).

Not done: teaching the simulator these stages. Its canned outputs would have
to be a real Maven project to pass the gates, so the offline evidence is the
engine tests above; the workflow itself is exercised by the live run.

## 7. Running it

1. Start Docker; create the empty repository; install the App on it.
2. `cli.py run --workflow workflows/urlshortener.yaml --request ... --run-id greenfield-001`.
3. Human steps:
   - approve the architecture;
   - review the core PR, requesting changes once on purpose, to show the
     revision loop;
   - review the analytics and testing PRs;
   - sign off the release.
4. Afterwards, `metrics`, `audit verify` and `history` for the write-up.

Estimate: 1.5–3 hours of agent time and $20–35 API-equivalent (the plan is
fixed-price, so the cost is a size measure, not a bill).

## 8. Evidence (`docs/scenarios/greenfield.md`)

The DAG; the request and the resolved assumptions and open questions; each gate
that failed and why; retries and fallbacks; PR links and review rounds;
approvals, including any refused; `metrics` output; `audit verify` against the
anchors; and a `docker compose up` plus `curl` session against the finished
service.

## 9. Risks

| Risk | Mitigation |
|---|---|
| A stage is too much for one agent pass | Implementation split into two stages; fallback model; the review loop |
| Gates are slow (Maven, Testcontainers) | Longer timeout; dependencies cached after the first run |
| Docker not running | Checked before the run; gate reports it clearly |
| Agent drifts from the stack | Stack fixed in the request; gates fail on a missing `pom.xml` or Flyway migration |
| Single Postgres sequence limits scale-out and is a single point of failure | Called out as a known issue with the global-counter options; not fixed in greenfield |
| Sequential codes can be enumerated | Stated assumption that links are public; scramble or random private codes listed as follow-ups |
| In-memory click queue loses clicks on a crash | Stated trade-off; durable delivery is a brownfield follow-up |
| One person plays every role | Approval rules relaxed for this run and said so (decided: section 10) |

## 10. Decisions

1. Target repository: a new empty private repo, `natereed/url-shortener-agentic`.
2. Approvals with one person: one approver per checkpoint, separated only from
   the output's author; the workflow's comments say how to restore the stricter
   rules, and the write-up states it.

## 11. Status and handoff

Updated 2026-12-22. The run moves to another machine, because Docker can't run
on the one used so far.

**Done (all on `main`):**
- the orchestrator changes in section 6 (`98ed6e6`);
- `workflows/urlshortener.yaml`, the request, the required-operations contract
  and `gates/quiet.py` (`0a1fbdc`); `tests/run_all.py` passes (13 scripts);
- the GitHub App (`codemonkeynlfqarthvqqlyhs`, App ID 6333631) verified live
  on another repository (`app-001` on `natereed/orchestrator-app-test`);
- `natereed/url-shortener-agentic` created: private and empty.

**Before the first run, on the machine that runs it:**
1. Tools: git, `gh` logged in as `natereed`, Python 3.13 with `uv`, `openssl`,
   Java 25, Maven 3.9+, Docker running (`docker info` succeeds), and Claude
   Code logged in.
2. Clone `natereed/agentic-sdlc-orchestration`; `uv sync`.
3. The app's private key at `~/.config/sdlc-orchestrator/app.pem`, mode 600
   (preferably a new key generated for that machine on the app's settings
   page), or `ORCHESTRATOR_GITHUB_APP_KEY` pointing at it. Never commit it.
4. The app installed on `natereed/url-shortener-agentic` (GitHub settings,
   Applications, the app, Configure: add the repository). Not done yet as of
   this update. To check access:
   ```bash
   uv run python -c "from orchestrator.github_app import GitHubAppAuth as A; \
   a = A({'app_id': 6333631, 'private_key': '~/.config/sdlc-orchestrator/app.pem'}, \
   lambda: 'https://github.com/natereed/url-shortener-agentic.git'); a.token(); print('ok', a.identity())"
   ```
5. The run workspace, with the repository as its remote:
   ```bash
   git init -b main .orchestrator/workspace/greenfield-001
   git -C .orchestrator/workspace/greenfield-001 remote add origin \
     https://github.com/natereed/url-shortener-agentic.git
   ```
6. `uv run python tests/run_all.py` passes there too.

**The run:**
```bash
uv run python cli.py run --live --workflow workflows/urlshortener.yaml \
  --run-id greenfield-001 --request-file workflows/requests/urlshortener-greenfield.md
```
It stops at each human step; after each, continue with the command it names.
- **Architecture:** read `architecture.md` in the workspace, then
  `uv run python cli.py approve --live --workflow workflows/urlshortener.yaml
  --run-id greenfield-001 --node architecture --approver natereed`
  (`--approver natereed`: the workflow lists the GitHub login, not an email).
- **implementation_core PR:** review it on GitHub as `natereed`. Request
  changes once on purpose, to show the revision loop; approve the revision.
  Then `run` again (the same command as above) so the orchestrator merges it
  and goes on. Reviews are polled, not pushed.
- **implementation_analytics and testing PRs:** review and approve each on
  GitHub, then `run` again.
- **Release:** read `release.json`, then `approve ... --node release_readiness
  --approver natereed`.
- `uv run python cli.py status --workflow workflows/urlshortener.yaml --run-id
  greenfield-001` shows where it is and what each gate still needs.

If a stage fails: `status` gives the error. Docker down shows as a failed
entry gate; start Docker, then `cli.py rerun --live --workflow
workflows/urlshortener.yaml --run-id greenfield-001 --node <stage>`. A usage
limit pauses the run; `run` again after it resets.

**Afterwards:** `metrics --run-id greenfield-001`, `audit verify --run-id
greenfield-001` and `history --run-id greenfield-001`, then write
`docs/scenarios/greenfield.md` (section 8).

**Notes for whoever picks this up:**
- Commit or push only when asked; branch first when on `main`. Commit messages
  end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- This repository is public: keep emails and keys out of committed files.
- Don't run tests against `natereed/urlshortener` (a practice repository the
  app is also installed on).
- `natereed/orchestrator-app-test` holds the earlier live app test; it can be
  deleted once it's no longer needed (needs the `delete_repo` scope).
