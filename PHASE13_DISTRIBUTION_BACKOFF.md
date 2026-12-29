# Phase 13 — durable catalogue publication backoff

Production baseline: Phase 12, release a450f49a6b1d, installed and read-only verified on 2026-12-29 (Taipei). Phase 13 is a separate pending deployment.

## Upstream review and scope
The upstream whiteout-project/bot change bfb7b85cf4fe9e9ca23f1fe9f8efac11494e8d5d introduces a one-hour in-memory cooldown for failed gift-code pushes. This implementation adopts the idea independently and extends it with a durable SQLite reservation, explicit remote existence checks, and monitoring. Existing attribution/license records are preserved; only the Annaway user-facing branding is used.

- The existing external shared catalogue service is distinct from the game redemption API. Only locally validated codes may be published; pending/invalid codes or uncertain remote lookup results are not posted.
- Before an outbound lookup or POST, persist a per-code reservation in the existing giftcode database. Only the token owner can finish it. A cancellation, crash, transport failure, malformed response or rejection retains at least a one-hour hold. A later attempt first checks remote existence. Successful confirmations are throttled too.
- An explicit HTTP 429 or HTTP 503 with a Retry-After header pauses new outbound publication attempts across codes, persisting the larger of one hour or the indicated delay. Already in-flight requests cannot be cancelled retroactively. This gate does not pause inbound catalogue polling or game redemption.
- External rejection is not evidence of game-code invalidity. The publication path does not modify local gift-code validation, game claim history, FIDs, alliance settings, or durable game-job records.
- System monitor > 收碼來源 shows aggregate catalogue publication holds and earliest eligibility (not a guaranteed scheduled execution time), no member/codes/credentials. It is a read-only local diagnostic, not an API health probe.
- No new dependencies. New table is additive. Existing endpoint/authentication configuration and inbound/cleanup logic are otherwise retained; malformed catalogue list payload is rejected before processing. Review legacy transport/security configuration separately, rather than change live integration in this release.
- Offline tests cover races, restart, cancellation, validation changes, malformed results, rate limits, read-only summaries, and existing feature regressions. No real Discord or game/external catalogue requests are made. Remote response contracts and live UI still need production observation. The API has no guaranteed idempotency key; this guard reduces repeat external submissions but does not assert exactly-once remote delivery.
