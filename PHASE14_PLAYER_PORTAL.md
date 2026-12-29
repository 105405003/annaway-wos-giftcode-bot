# Phase 14 — 本人玩家中心、身分審核與兌換紀錄

Production baseline observed: Phase 12, a450f49a6b1d. Phase 13 5ed365d8c80d is prepared on development branch (not yet confirmed deployed). Deployment may use one cumulative, strictly pinned installer from either coherent baseline.

## 玩家 UI（私密）
- `/player` opens a personal Discord-only portal. My roles, Registration, Applications, and Reward history are private responses. No arbitrary FID lookup and no public history.
- Choose one of the current server's alliances, then enter FID, actual state and game nickname. Submitting does not look up the existence of another FID or change an existing roster. An admin must independently confirm the requester owns the game account and belongs to that alliance/state. Approval creates a new roster row only for an absent FID; existing roster rows must already match alliance and state.
- Review state and withdraw pending requests; expiry seven days, max five pending and ten new requests per rolling 24h per Discord account (including across guilds). Up to ten verified FIDs/account. Existing legacy /add semantics remain unchanged; using /add does not establish identity/lookup rights.
- Once approved, view up to the latest 50 catalogue codes for that FID. Success history from prior verified alliance/state persists. Uncertain sends are not labeled as success and no retry is triggered. Filter All / Unconfirmed / Received; invalid-code entries do not dilute the validated-code completion ratio. A new approved member is eligible for subsequent existing scheduled redemption, not an immediate game request.
- User can revoke a binding with explicit FID confirmation; no roster/history deletion. A transfer, state change, removal or legacy replacement of the roster revokes the link atomically by additive SQLite triggers, even if the FID is later inserted again. Nickname-only change does not revoke. Re-approval is required after state/alliance changes. Discord identity ownership is manually verified, not proved by a game API or by FID knowledge.

## 管理員 UI（私密、同伺服器及聯盟權限）
- /player_review or /members → 審核中心 → 玩家身分審核.
- Pending, Active links, Review history (latest 50 scoped resolutions). Admin sees submitted FID/state/name and requester Discord ID. Confirm exact FID after verifying ownership independently. Requester cannot approve own request; another authorized manager must do so. A second requester cannot overwrite an active global FID link. Rejection and unlink preserve roster/claims. No cross-guild identity information.
- Moving an existing FID between alliances or changing its state is not silently done by the player portal; reuse the pre-existing authorized roster transfer or two-side move approval. Scope checks re-run for interactions/modals and writes. Old UI interactions are rejected after a newer screen.
- The two new tables and three triggers reside in users.sqlite. They are additive; no existing roster, giftcode, queue or schedule records are changed during initialization. If initialization fails the existing roster remains usable, player portal reports unavailable. Request history retains the local Discord IDs needed for identity review; no public publication or extra third-party requests.
- No game/API calls or real player data in tests. Verify /player, /player_review in Discord after deployment (command sync and mobile visuals require live verification). Use a genuine consenting player, do not insert imaginary FIDs into the production roster, and never send a game redemption solely for testing.

## Deployment gate
Cumulative installer checks a complete, coherent Phase 12 or Phase 13 baseline, unchanged source, runtime, core databases, current ARC records, disk, inactive queues, verified local backup, and the new metadata tables and triggers; it does not automatically restart when run in verify mode. If any mixed or unknown base appears, stop without file changes. No automatic restoration of old data after new service startup.
