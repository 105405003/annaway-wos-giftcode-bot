# Phase 7 — production compatibility

The production environment may contain legitimate local alterations from an
earlier deployment. Do not overwrite unknown source or assume its files match
the public repository. Match the exact reviewed production fingerprint, make
offline verified DB and program backups, preserve the deployed main.py and
its existing schema migrations, and require idle queues and operator approval.

Generic compatibility improvements:
- retain the existing alliance_list.kid reference state; add it only when
  absent, and allow administrators to set it without changing member states;
- retain legacy state/FID channel input, or FID-only acknowledgement if that
  FID is already in the same alliance. No guessed state, external lookup,
  or incomplete transfer. A new explicit state+FID registration has a clearly
  marked placeholder nickname. Full registration and approved transfers remain
  available through /add and /members;
- surface reference state in the member center as a hint, not a fallback;
- old external state scanning, legacy periodic player lookup, and deletion by
  API error remain disabled. Unknown states and unknown redemption outcomes
  require explicit review. No old bot in-memory job can be migrated reliably.
- keep old settings and databases, including old success cache, unchanged.
  The validated roster-derived FID preference replaces a hardcoded external
  test FID. Do not enable auto-redemption across other alliances implicitly.

Availability of the original local bespoke code must not be confused with
full behavior parity: the former batch add and legacy state-search workflows
are not automatically re-created. Keep local backup for review, and verify
actual Discord behavior before declaring rollout successful.

Tests: 96 offline feature tests (including 8 compatibility tests); all use
local fixtures and mocked APIs. Live server cutover requires the separate
verified production installer and operator confirmation.
