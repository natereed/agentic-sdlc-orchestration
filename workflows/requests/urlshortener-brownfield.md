# Request: URL shortener 1.1 (brownfield)

Improve the URL shortener that is already released and in use. Existing clients,
links and click history must keep working throughout: this is a change to a
running system, not a rewrite.

## 1. Bug: links to different sections of a page get mixed up

Reported by a user of the API:

> I shortened `https://docs.example.com/guide#install` and shared it. Later I
> shortened `https://docs.example.com/guide#troubleshooting` with the same key and
> got the *first* link back (200, same code). Everyone I sent the second one to
> lands on the install section. In our single-page app it's worse: `#/orders` and
> `#/invoices` are different screens.

URLs that differ in their fragment must get different links. Shortening exactly
the same URL again, fragment included, must still return the existing link.

This has to hold for links created before the fix, too, not only for new ones.
Links already handed out keep their codes and destinations.

## 2. Refactor: one place that decides a link's state

Whether a link is active, expired or deleted matters to several parts of the
service. Before changing the expiry rules (item 3), make one component own that
decision and have everything else ask it. Behaviour must not change: the existing
tests pass as they are, unedited.

If the code already has a single owner for the rule, say so in the impact analysis,
and use this step for whatever preparation item 3 does need.

## 3. Enhancement: links that expire when nobody uses them

`POST /api/v1/links` accepts an optional `idleExpiryDays` (a whole number, 1 to
365). Such a link expires once that many days pass without a visit; every visit
starts the period again. Link details show the setting and when the link will
expire if it isn't used.

- Without `idleExpiryDays`, links behave exactly as they do today.
- With `expiresAt` as well, the link expires at whichever comes first: a visit never
  extends a link past its `expiresAt`.
- An expired link stays expired. A later visit gets 410 and doesn't revive it.
- A redirect still never waits for a write.
- A link that is in use must not expire because click events were dropped or a
  write was delayed. Say how the design ensures this, and what an instance crash
  can still lose.
- Expiring a few minutes late is fine; expiring early is not. So keep it simple: a
  link stops working a fixed grace period after its idle deadline (configurable,
  10 minutes by default), which leaves time for late visits to be stored. Don't have
  instances track each other or what the others have stored. Link details show the
  deadline without the grace period. Accept, and document, that a link in use can
  expire early if visits can't be stored for longer than the grace period.

## 4. Tests and documentation

- Cover the changes, including upgrading a database that already holds data.
- Run the load tests that the ordinary build leaves out, and report the measured
  redirect latency against its target, before and after item 3 where possible.
- Update the README, the operations guide and the API contract to match.
- The contract contradicts itself about paths with an encoded slash, such as
  `/a%2Fb`: a value that can't be a code "gets 404, not 400", but an invalid request
  gets 400. The service answers 400, to block path tricks. Keep that behaviour, and
  say so in the contract and the README.

## Constraints

- The stack, and every decision in the original architecture that this request
  doesn't change, stay as they are.
- API changes are backward compatible: no operation, field or success status is
  removed or changes meaning, and nothing new is required of clients.
- Released Flyway migrations are never edited. Schema and data changes are new
  migrations, safe on a database with existing links and clicks.
- Prefer the smallest change that solves the problem. Don't tidy unrelated code.

## Out of scope

- Durable click delivery (an outbox) in place of the in-memory queue.
- A global counter for multi-region operation.
- Editing links, private links, a UI, or key management.

## Done when

- A regression test reproduces the reported bug on the released version, and passes
  with the fix.
- `mvn verify` passes, including tests that upgrade a database with existing data.
- Each numbered requirement and each risk's mitigation is covered by a named test.
- The documentation's examples work against `docker compose up`.
