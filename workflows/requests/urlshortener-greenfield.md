# Request: URL shortener service (greenfield)

Build a URL shortener service from scratch: an HTTP API that turns long URLs
into short codes, redirects visitors, and reports click analytics. It must be
production-grade: secure by default, observable, tested against a real
database, and runnable locally with one command.

## Goals

1. Create short links for long URLs, optionally with a custom alias and an
   expiry time.
2. Redirect visitors from a short link to its long URL quickly and reliably.
3. Record clicks and report analytics per link.
4. Let the API key that owns a link read its details, delete it and read its
   statistics.

## Fixed technical decisions

These are decided; carry them into the requirements as constraints rather than
reopening them.

- **Stack:** Java 25, Spring Boot 4.x, Maven, PostgreSQL 17.
- **Schema:** managed by Flyway migrations. Hibernate must not create or alter
  the schema (`ddl-auto` set to `validate` or `none`).
- **Local run:** `docker compose up` starts Postgres and the service.
- **Tests:** JUnit 5. Integration tests use Testcontainers with a real Postgres,
  not H2 or another in-memory stand-in.
- **API docs:** the service publishes its OpenAPI document with springdoc.
- **Operations:** health, liveness and readiness come from Spring Boot Actuator;
  metrics are exposed in Prometheus format; logs are structured JSON and carry a
  request id.
- **Errors:** every error response uses RFC 9457 problem details
  (`application/problem+json`).

## API

All management endpoints are JSON under `/api/v1`. They are the minimum; the
contract may add fields, headers or error responses, but not change these.

| Operation | Behaviour |
|---|---|
| `POST /api/v1/links` | Body `{url, alias?, expiresAt?}`. Returns 201 with `code`, `shortUrl`, `url`, `createdAt`, `expiresAt`. If the same API key already shortened the same normalized URL with no alias and the link is still active, return that link with 200 instead of creating another. Supports an `Idempotency-Key` header, so a client can safely retry. |
| `GET /{code}` | Public. Redirects with **302 Found** to the long URL. 404 if the code doesn't exist; **410 Gone** if the link expired or was deleted. |
| `GET /api/v1/links/{code}` | The link's details. |
| `DELETE /api/v1/links/{code}` | Soft-deletes the link: afterwards `GET /{code}` returns 410. Returns 204. |
| `GET /api/v1/links/{code}/stats?from=&to=` | Total clicks, clicks per day, top referrers and unique visitors for the period (default: the last 30 days). |

Use 302 rather than 301: browsers cache a 301 indefinitely, which would hide
later clicks and make a deleted or expired link keep working for anyone who has
visited it.

## Short codes

- Codes come from a **unique counter, base62-encoded** (`0-9`, `A-Z`, `a-z`).
  The counter is a Postgres sequence, so every instance of the service gets a
  distinct value without a retry loop or a collision check.
- The sequence starts at 62^3 = 238,328, so counter codes are at least four
  characters long, and lengthen as the count grows: six characters hold about
  57 billion links.
- Custom aliases match `[A-Za-z0-9_-]{3,32}`. Aliases and counter codes share one
  unique column. If an encoded counter value is already taken by an alias, the
  service takes the next value.
- Aliases may not be reserved words that clash with the service's own routes or
  likely future ones (at least `api`, `actuator`, `health`, `metrics`, `docs`,
  `swagger-ui`, `v3`, `static`, `admin`, `login`). Comparison ignores case.
- **Known issue: the counter doesn't scale across regions.** The sequence lives
  in one database, so it is a single point of failure and a write bottleneck
  once the service runs in several regions. Don't fix this now, but have the
  architecture explain it and the options for a global counter: leasing blocks
  of ids to each instance, a coordination service, or ids built from region bits
  plus a local counter.
- **Assumption: links are public.** Counter codes are sequential, so anyone can
  step through them. Treat links as public, as most shorteners do, and record
  this assumption. Later fixes, if links need to be private, are a reversible
  scramble of the counter before encoding, or longer random codes for private
  links.

## URL validation

- Only `http` and `https` URLs, at most 2,048 characters, with a host.
- Reject URLs with user information (`user:pass@host`), and links to the
  service's own host (a redirect loop).
- Normalize before comparing for duplicates: lower-case the scheme and host,
  drop a default port and the fragment. Keep the path and query as given.

## Analytics and privacy

- A redirect must never wait on analytics. Each redirect puts a click event on a
  bounded in-memory queue; a background writer inserts clicks into Postgres in
  batches.
- If the queue is full, drop the click and count the drop in a metric, rather
  than slow down or fail the redirect.
- On shutdown, drain the queue before exiting.
- Unique visitors are counted from a salted hash of the client IP and user
  agent. **Never store raw IP addresses.** The salt comes from configuration.
- Store the referrer's host, not its full URL.

## Security

- API keys authenticate every `/api/v1` endpoint; redirects are public. Keys are
  stored hashed. Provision keys through configuration or a Flyway seed for local
  use; a key-management API is out of scope.
- A link belongs to the key that created it. Other keys get 404 for its details,
  deletion and statistics, not 403, so they can't probe which codes exist.
- Rate limits: per API key on the management API, and per client IP on
  redirects. Exceeding one returns 429 with `Retry-After`. Limits are held in
  memory, per instance (a stated limitation).
- No secrets in the repository. Configuration reads them from environment
  variables; `compose.yaml` may set local-only development values.

## Reliability

- Readiness fails while the database is unreachable; liveness doesn't.
- The default expiry for links without `expiresAt` is configurable (default
  none).
- Set connection-pool size and timeouts explicitly, not left at defaults.
- Expired and deleted links stay in the database (for statistics and audit);
  they just stop redirecting.

## Out of scope

Saved for later work on this codebase:

- a global counter for multi-region operation;
- refreshing a link's expiry when it's used (idle expiry);
- durable click delivery (for example an outbox) instead of the in-memory queue;
- a web UI, user accounts and key management;
- custom domains, QR codes, and malicious-URL detection.

## Done when

- `mvn verify` passes, including the Testcontainers integration tests.
- The OpenAPI document the service generates covers every operation in the
  agreed contract.
- Every functional requirement and every threat mitigation is covered by a test
  that names it.
- `docker compose up` starts the service, and the documentation's example
  requests work against it.
