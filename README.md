# AI Multisport Coach — canonical prerelease

RC6 adds full paginated saved activity history and per-activity commentary from the daily review. Newly synced recordings enter bounded batches independently of plan links or calendar age; no-change reviews still save commentary. Unknown submissions remain held for explicit recovery while unrelated recordings can still be reviewed.

**2.0.0rc6** is the canonical major-version candidate. It is a prerelease under review; published package/image versions remain authoritative. Install or update manually after reviewing the candidate and verifying migration of your current installation.

RC4 adds an explicit, default-off MCP auto-approval policy for new future plan/session proposals from capable desktop clients, a separate scheduled-review mode, and sanitized writer-failure diagnostics. Existing pending proposals and athlete settings remain manual; schedules and saved modes are preserved.

Use one canonical host for saved training, activity details, feedback, race courses, budgets and proposal history. The standalone app and Home Assistant app compose the same core. A desktop MCP connector talks to the running host; it never opens a second database writer.

| Start here | Path |
| --- | --- |
| Standalone installation and first setup | [Standalone guide](docs/STANDALONE.md) |
| Existing installation and rollback | [Migration guide](docs/MIGRATION.md) |
| Desktop connector migration | [Protocol-v2 connector guide](docs/CONNECTOR_UPGRADE.md) |
| Home Assistant | [App repository](https://github.com/domleblanc94/ha-ai-running-coach) |
| Historical fictional static preview | [Demo](https://domleblanc94.github.io/ai-running-coach/) — this shows the legacy interface |

New setups default to Advanced mode. Low-token mode uses the same detailed database, receipts and explicit structured workouts; it reduces model evidence/context rather than deleting observations. Saved reads do not call a model, source or elevation service. Source/detail/review/enrichment work is explicitly admitted to a durable queue. Paid model submissions have a shared ledger; uncertain provider outcomes remain unknown rather than being silently resubmitted. Only the human app may Apply a pending proposal.

The app holds source/model credentials privately on its host. Enter them through the authenticated settings flow, never a proposal, URL, repository or chat. Official Garmin Personal API summaries and supported original FIT details are the integrated source; account/API availability and backfill completeness remain visible. Other source adapters are not implied by a source label. Unknown metrics remain unknown, with source and revision coverage retained.

Synthetic offline tests exercise canonical state, auth, migration preservation, exports and native MCP parity. They do not establish current private-data migration, real-athlete coaching quality, live provider/elevation behavior, watch/device acceptance or native PacePro creation. Course GPX/FIT timing can be an estimated starter for manual PacePro setup, not a validated execution prescription. Keep the release a candidate until the documented rehearsal and architecture-image evidence are complete.

Course outlines and profiles work offline. The optional OpenStreetMap background is off by default. Enabling it sends map tile requests and the visible geographic area to the tile provider; the app displays attribution and retains normal browser tile caching. Raw course geometry is human-only and unavailable to MCP.

Previous versions are documented in the [historical legacy reference](docs/LEGACY_README.md).
