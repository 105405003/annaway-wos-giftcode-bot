# Phase 8 – Alliance onboarding

- Creating an alliance now asks for basic information (name, optional reference state), then explicitly guides the administrator through intake and progress channels and the automatic-redemption choice. The obsolete sync interval is hidden during creation. Cancel/timeout does not create an alliance.
- Both channel selectors allow the administrator to use the current usable text channel, or different channels. An intake channel cannot belong to a second alliance; the progress channel can be shared. The wizard checks guild scope, bot and administrator channel permissions, and the administrator's current authorization again before saving.
- Saving disabled is explicit and supports missing channels. Saving enabled in the wizard requires both usable channels. No global channel is silently inherited or modified. Existing alliances are never enabled or reconfigured automatically.
- Existing alliances can open the wizard via Gift Center → Redemption Settings or Health → Channel Settings. Stale settings cannot overwrite a concurrent change. SQLite transaction rolls back on normal write errors; cross-file crash-atomicity is not claimed (gift DB may use WAL).
- The wizard changes configuration only: no member, redemption record, durable job, retry schedule, or game request mutations. Existing queued/submitted requests retain current behavior.
- Offline coverage includes staged creation, separate/same channels, explicit off, duplicate names, intake collisions, missing channels, stale writes, permissions, foreign guilds, cancellation, and preservation of existing data.
- Deployment: apply only after checking the running durable worker. Existing ARC's current auto switch and channels remain unchanged until an administrator explicitly saves them.
