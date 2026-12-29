# Phase 9 — Multi-alliance operations center

## UX and functionality

- `/gifts` opens the server-wide operations overview for alliances the current administrator/manager can access, rather than requiring an alliance choice first. The view defaults to an available previously validated code, permits other codes (including historical invalid codes for inspection), and displays current roster coverage and automatic-redemption status.
- Summary separates already-held (SUCCESS / already received), no records, retryable failures, unknown state, other unresolved results and explicitly uncertain transmissions. Empty alliances never count as complete.
- Filters: all alliances, not fully redeemed, auto redemption disabled, fully redeemed, and optional state. Five alliances per page; twenty codes per selector page. Incomplete alliances are prioritized. The single-alliance management center remains accessible, with a return link, as does health diagnostics.
- State filters apply to coverage only; job counts include whole matching alliances, not just individual state members. Entering an alliance returns to its full roster; redemption confirmation explicitly says the actual scope is the whole selected alliance, independent of any previous overview filter.
- The task center reads durable SQLite job records, not an in-memory queue. It shows active jobs regardless of age, attention jobs updated in the last 24 hours, due/updated timestamps (Taipei), retry counts and reason. Tasks may be filtered by selected code or across all codes. Shared validation jobs are outside this alliance-focused view. Unreadable data or a missing queue table is distinguished from zero tasks. The viewer is read-only and does not enqueue, retry, cancel or mark unknown outcomes.
- Guild and alliance access are checked at entry and after asynchronous reads. No raw payload, player FIDs, actors or cross-guild job records are displayed. Responses remain in the administrator interface; data represents local records, not live game status. Multiple database reads are not a single global atomic snapshot; refresh to see concurrent worker progress.
- In the alliance wizard, explicitly choose a local intake channel or “僅用共用碼庫”. Both modes require a usable progress channel when enabling auto redemption. Shared-only mode is represented by no local intake binding, not a new database column. It relies on at least one working shared source elsewhere; it does not silently create or change global sources, and the health warning explains the distinction. Existing configuration remains unchanged until an authorized administrator saves.

## Compatibility and verification

No schema migration, queue worker change, redemption eligibility change, schedule change, or live game call is added by the new overview. Existing persistence/deduplication protections remain. Offline suite covers current roster arithmetic, empty alliances, filters, code/alliance paging, partial and cross-guild permissions, durable active and recent attention records, read-only snapshots, navigation and explicit shared-only onboarding, in addition to earlier phase regression tests.

Before production acceptance: check source compatibility with the exact deployed Phase 8 tree and preserved VM main.py, confirm no active submissions before restarting, back up all databases and replaced sources, and verify recovery and schedule markers after restart. Exercise `/gifts` and navigation on Discord mobile, compare ARC's selected code totals against the single-alliance center, test a limited manager account, and verify settings are unchanged. A real shared intake event remains a separate acceptance criterion; a quiet log is not proof of live delivery.

## Priorities for subsequent phases

1. Consolidate progress reporting when many alliances share one channel; use code-level summary and drill-down without flooding a common channel. Keep permissions and existing reporting options intact.
2. Provide explicit source health and schedule observability (last accepted input, permission checks, last/next actual run, stale-job warnings). Do not infer API availability from a quiet queue.
3. Add scoped batch-action preview with per-alliance counts, explicit confirmation, existing success/unknown and deduplication fences, and an audit trail. Keep unknown outcomes out of automatic retries.
4. Improve member search and CSV import/export with duplicate FID preview, transfer history and access checks; strengthen audit and maintenance workflow. Multilingual UI and optional web administration are later scope.
