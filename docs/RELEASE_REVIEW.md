# AI Multisport Coach release review

Status: **release 2.0.0rc6 candidate**, intended for one athlete running a personal installation. Choose the [standalone setup guide](STANDALONE.md) or the [Home Assistant app](https://github.com/domleblanc94/ha-ai-running-coach). Repository, package and runtime identifiers remain unchanged. The version does not establish universal provider, model or watch compatibility; the evidence and remaining limits are recorded below. A separate personal Linux installation was backed up, migrated and checked against the official Garmin Personal API.

## Release 2.0.0rc6 saved activities and daily commentary

- Full saved history uses bounded pagination; week recordings and stored activity details retain explicit missing-data coverage. Reads do not trigger source or model calls.
- Daily evidence includes bounded new/changed recordings independently of plan links and recording age. Validated per-recording comments persist even for no-change reviews; plan changes continue through the existing proposal policy.
- Revision-based deduplication, known-invalid next-day attempt caps, unknown submission holds, legacy review compatibility and saved recovery states are exercised with synthetic offline evidence. Live athlete coaching quality remains unverified.

## Release 1.7.0 saved activity detail and ongoing coaching

- Official original FIT files can be fetched by a separately invoked single-activity backfill. Approved numeric records retain individual laps, chronological 30-second buckets, cumulative distance, measured elevation/HR/speed and recorded timer events. GPS and arbitrary provider fields are discarded. Existing detail is retained on a failed refresh.
- Activity-recorded HR upper bounds have separate provenance from Garmin profile settings captured at sync and coach athlete.md zones. FIT zone timing arrays preserve source indices when their zone mapping is unknown. Timer running/paused state does not establish physical movement. Missing activity detail remains unknown.
- MCP can resolve either an internal ID or an unambiguous provider ID. Detail pages remain bounded and offline reads never refresh Garmin or call another AI provider.
- Calendar summaries cover 8-12 Monday–Sunday weeks, label the current partial week, and preserve separate moving/timer/elapsed time, distance, ascent, longest run, measurement coverage and sources.
- Past session reviews distinguish inferred candidates from explicit athlete confirmations. Corrections append audit history, retries are idempotent and changed plan hashes reject stale writes. No activity never means skipped automatically. Optional dated linked check-ins reuse validated RPE, recovery and fueling fields, with felt effort and limiting factor text. Daily coaching receives bounded evidence; detailed streams remain on demand.
- Offline synthetic FIT decode, projection privacy, source-policy, missing-measurement, plan cache/replay and confirmation correction tests cover these boundaries. Synthetic decoding does not verify a particular live race export or establish race readiness. Live source detail must be inspected separately before claims about an actual activity.

## Release 1.6.0 training graph

- Add a daily Week view and weekly Plan view spanning all saved plan dates. Choose kilometres, recorded Garmin load or timer minutes for a selected discipline or all sports.
- Compare explicit saved planned quantities with recorded actual values. Convert swimming metres to kilometres; keep unknown and future actual values blank, show partial-value coverage, and disclose that the plan has no comparable Garmin-load targets. No load estimates or automatic AI calls are added.
- Remember view, metric, sport, week and disclosure state using validated browser preferences, with a versioned source-checked iframe protocol for the Home Assistant shell's storage bridge. Storage restrictions do not prevent graph use.
- Offline Python and JavaScript tests cover known/missing quantities, units, saved-plan extent, graph switching, full-state reload, corrupt preferences, restricted storage and parent-message validation. Browser visual review is tracked separately before publication.

## Release 1.5.1 dashboard cleanup

- Put the weekly calendar before analytics, following upcoming workouts and a short saved coach priority or review excerpt. Keep workflow warnings, sync times and review status visible.
- Group full coaching review and priorities behind a native disclosure. Keep training phases and Advanced planning overviews accessible below the calendar.
- Collapse training trends and recorded activity totals until requested; preserve sport filters, metric controls and evidence coverage. Resize the chart after opening its section.
- Existing dashboard and calendar tests pass against fictional data. Desktop/mobile visual inspection remains pending; no live athlete data or installation was used for this change.

## Release 1.4 additions

- Add explicit Economical/Advanced planning. Economical remains the default; Advanced provides a larger bounded response budget, more activity context and up to a 28-day replacement block without changing request counts, model selection, goals, zones or availability.
- Save validated coaching overviews with dated purpose, rationale, recovery alternatives and review triggers. Preserve past guidance and last-good plans; show the overview in the training dashboard and Markdown export.
- Add an optional coach-chat MCP companion with bounded context and structured athlete reports. Chat plan suggestions become validated proposals that require separate local app approval before changing the plan; the connector cannot apply them.
- Keep credentials, raw activity streams, full databases and GPS out of the chat context. Optional connector access is separately configured and does not make provider calls or consume the training/race request allowance.

## Release 1.3 additions

- Show Home Assistant race courses on a standard interactive OpenStreetMap background, with visible attribution, origin-only referrers and local previews when tiles are unavailable.
- Automatically request missing heights from Open-Meteo/Copernicus surface data during a valid GPX import, preserve supplied heights and the original upload, and display honest incomplete coverage with an explicit retry action after failures.
- Disclose location sharing before upload and retain source, licence and derivation notices in enriched summaries and exports. Free terrain-service use is personal/noncommercial; map and terrain services have separate terms from the MIT application code.
- Bound terrain sampling and network work, cache validated complete results privately, and bind race strategies to the actual course/elevation provenance. Terrain work is separate from the AI allowance and training state.

## Release 1.2 additions

- Add optional coach-authored phase date ranges, labels and purposes across all sports. The coach chooses the stages; uncovered dates stay explicitly unspecified.
- Show the current phase, selected-week transitions and phase purposes in the dashboard, Markdown plan and HA PDF calendar/overview. Preserve safe rendering of coach-authored text.
- Keep existing labels on partial reviews, preserve historical meaning when future labels are replaced, and archive old ranges when generating a new block. Invalid phase metadata retains the last-good plan atomically.
- Keep the existing AI request/output allowance; existing unlabelled plans acquire labels at a normal successful review, without a migration call or invented phases.

## Release 1.1 additions

- Add selectable concise, standard and detailed coaching comments under the existing request/output limits; bounded multi-paragraph summaries and activity feedback remain safely rendered.
- Require complete new interval/strides prescriptions, identify incomplete saved sessions for the next review, and show saved watch steps without needing a download. Existing historical sessions remain unchanged.
- Add a private GPX race planner with measured distance/elevation summaries, two AI-authored strategies, evidence limitations and a shared daily AI allowance. Conditional ambitious pacing starts no earlier than halfway.
- Export documented GPX/FIT courses as a starting point for Garmin Connect PacePro. These are course files, not native PacePro strategies; device transfer remains unverified.

## Findings corrected

- Added an offline browser FIT-workout preview/editor/download path with explicit step durations/targets, lap-button options, and no cloud-send claim. Legacy ambiguous sessions require review rather than guessed recovery/pace or added distance.
- Replaced the previous activity connectors with the official Garmin Personal API and retained offline/manual imports; authentication and source provenance are explicit.
- Added actionable Garmin key/auth prompts in terminal and HA status, including compatibility with a retained older dashboard. The public sidecar uses fixed safe text and never publishes keys, tokens or account fingerprints. A one-year key duration is not treated as a known expiry date.
- Added isolated, resumable official historical imports with actual earliest-date discovery, bounded requests and independent top-level activity-ID verification/repair. Historical work does not mark old windows as a fresh daily sync.
- Added a first-run wizard, explicit unknown HR zones, empty database initialization and a doctor command. Setup preserves existing private files and never assigns demonstration physiology to a real athlete.
- Added a separate conspicuously synthetic offline demo and local CSV/JSON import schema. Missing values remain unknown; stable dataset IDs and backups support repeated imports.
- Added explicit Gemini/OpenAI/Anthropic adapters and custom OpenAI-compatible endpoints without automatic cross-provider fallback. Account/model selection, endpoint identity, actual request budgets and sanitized errors are retained.
- Updated new installations to the documented stable `gemini-3.5-flash-lite` default with compatible request parameters. Existing explicit model choices are preserved; the offline doctor reports the deprecated Gemini 2.5 Flash access/routing notice rather than silently migrating users.
- Added transactional replacement of future training blocks after valid AI output; past sessions and last-good recovery state are preserved.
- Made activity sync and HA publishing optional for local use. Kept delayed transient-server retries within the automatic allowance and normal publication gates.
- Hardened public packaging with an explicit source/asset/example allowlist and symlink rejection. Credentials, personal profiles, runtime plans, SQLite files, rendered real dashboards, caches and archives are excluded.
- Stored official Garmin tokens/checkpoints privately, bound imports to an explicit account/key identity, and prevented old histories being relabelled. Retained bundled upstream licenses and MIT licensing for project source.
- Added socket-blocked offline tests, configuration isolation, cold-install checks and a cross-platform CI workflow.

## Verified scope

Local verification uses Windows and CPython 3.13. The clean-source flow installs only base HTTP/dotenv dependencies in a new virtual environment, initializes without an existing profile/database/plan, runs an offline new-plan preview, imports synthetic summaries, and renders a synthetic dashboard. The final network-blocked Windows suite ran **297 tests: 294 passed and three expected checks skipped** (two private-fixture opt-ins and the Windows symlink privilege check). FIT checks use the pinned official Garmin decoder for running, cycling and metric/yard pool swimming, including signatures, CRCs, all supported target types, unchanged legacy running bytes and all five downloadable fictional sample workouts. Release 1.1 adds GPX validation/elevation coverage, race-request budget isolation and saved-plan retention, course FIT decoding, and complete interval/rich-review validation checks. Release 1.2 verifies phase-only commits, invalid-response retention, history and new-block replacement, exact transitions/gaps, safe rendering and phase exports. Release 1.3 adds mocked terrain transport, finite response and deadline checks, missing-only fill, gap preservation, non-degrading retries, cache bounds, provenance reconstruction, exact incomplete-elevation metrics, source notices and official FIT decoding of supplied plus derived heights. The public example was checked at desktop and mobile widths, including a browser-generated pool FIT download, without status or API requests. Provider protocol and failure-path tests use mocked HTTP responses; these establish request handling and validation behavior, not coaching quality.

During beta 1, one separately authorized live evaluation request to `gemini-3.5-flash-lite` succeeded with a 4096-token output cap. Provider-reported usage was 2861 input and 875 output tokens. The synthetic response contained three future calendar entries: a 30-minute easy running workout with an open/conversational target and two rest days, plus an `insufficient_evidence` trajectory. The same saved response then passed normal validation, journaled SQLite/file plan application and HTML rendering offline, without another API call. Production configuration, profile, plan and database were unchanged. This checks one account/model and a small synthetic end-to-end plan path; it does not establish free-tier eligibility, actual billed cost or coaching suitability for a real athlete.

Physical Forerunner 965 transfer/execution remains untested, so FIT export is experimental and does not claim automatic watch delivery. A personal-installation check additionally verified official Garmin authentication, current and historical sync, and Linux deployment. This is one installation, not universal account/device compatibility. OpenAI/Anthropic/custom endpoint live access, real-athlete coaching quality and provider billing remain unverified.

The GitHub Actions workflow targets Linux/Windows and Python 3.11-3.13. Check the public repository's run for the exact release commit; local results alone do not establish that a candidate has passed the public CI matrix. This is a source-checkout application: installed module wheels alone do not include adjacent dashboard/template assets. Run the supplied scripts from the extracted tree.

### Release 1.0 distribution and example

The release provides an explicitly allowlisted standalone source ZIP, a step-by-step setup guide, and links between the standalone and Home Assistant projects. Both repositories are public. Their descriptions and topics identify AI Multisport Coach and its supported sports; search-engine indexing can take time.

The [public example](https://domleblanc94.github.io/ai-running-coach/) is a fixed fictional training week, authored without personal activity data or provider calls. Its build creates a fresh temporary synthetic workspace and exports only the resulting `index.html`, with assets embedded. Pages deployment is restricted to this repository's main branch. The source workspace, database, profile, credentials and request snapshots are not part of the site artifact. The example is not an individualized training recommendation.

### Beta 2

First-plan generation and explicit plan replacement now ask for a compact seven-day block with at most seven entries and one optional structured workout. A truncated response still leaves the previous dashboard in place and reports the output limit in the status panel. The ordinary review flow and request budget are unchanged.

### Beta 3

Explicit weekly training days are validated before new coaching changes are committed. The coach still chooses the sessions; it must produce a plan that fits the athlete's saved availability. Existing historical sessions remain unchanged. The training dashboard no longer offers Table view.

### Beta 4

The normal daily coaching allowance remains two requests and can be configured from 1 to 20. A separate, explicitly confirmed manual exception permits one extra request per UTC day after that allowance is exhausted. The exception is dated, recorded in the request ledger and unavailable to scheduled runs. Failed provider attempts still count; changing an app allowance does not change a provider's quota, account access or pricing.

### Beta 5

Calendar sessions align with their actual weekdays when the first displayed week starts partway through the week. Days without an entry show **No session planned** in the Monday-to-Sunday grid, distinct from an explicit rest day, and sessions on the same date stay together. The compact mobile layout avoids empty gaps. This is a display correction; it does not change saved session dates or request a new coaching plan.

The athlete profile can specify preferred long-run days as alternatives for the coach to choose from. Future plan changes must avoid putting multiple running sessions on the same date; a run and a strength session can still share a date. Moving a run onto an occupied running day therefore requires the coach to reconcile the existing session in the same valid update. Existing plan conflicts remain visible until a valid coaching update resolves them; the software does not silently delete or move sessions.

### Beta 6

Replacement-plan requests supply clearer instructions for fresh session identifiers and explicit date/weekday availability. The replacement flow can accept redundant deletion of known future sessions while preserving checks against historical changes, reused or retired identifiers, unavailable training days and duplicate runs. Rejected responses retain the saved plan; this update does not replay an earlier response or request a new one automatically.

## Multisport beta 0.3.0b1

Running remains the default for legacy profiles, goals and plans. Explicit cycling, swimming and triathlon modes add per-sport availability, optional measured FTP/CSS/pool settings and separate zone references. One joint coach review still owns training decisions under the same budgets. The dashboard and printable calendar label sports and linked brick order; aggregate training time does not sum incompatible sport distances. Composite activities without imported legs are not expanded into invented per-sport evidence.

FIT export adds cycling power/cadence and pool stroke targets. Pool size and m/yd units are explicit; 25 yards encodes as 22.86 metres. Arbitrary prescribed swim distances remain unchanged, with a preview notice for fractional pool lengths. Ordered brick legs export separately; open water and combined multisport event export remain unsupported. Official decoder checks verify the format, not physical watch behavior.

## Beta tester path

Start with the synthetic no-call demo, then create your own offline workspace and edit the explicitly unknown profile fields. Run `setup_coach.py --doctor` and `ai_coach.py --dry-run --new-plan` before the first live request. Use your own permitted activity data and keys, inspect the automatically saved plan, and enable cron/HA publishing only after the manual flow works. Keep backups before updates. For FIT testing, manually transfer one small example and inspect the native watch steps; generating a valid file is not proof of transfer or execution. Reports should include version, OS/Python, selected provider/model and sanitized error text, without personal profiles, keys or request snapshots.

## Remaining priorities

Map and elevation tests use synthetic courses and mocked services. They verify request boundaries, parsing, provenance and recovery, not live OpenStreetMap/Open-Meteo availability or the accuracy of terrain at a particular race. Displayed terrain is a coarse surface estimate; inspect important course details against the organiser's information. The free terrain endpoint is for personal/noncommercial use.

1. Validate official Garmin Personal API access and permitted downstream AI use against your own account and applicable terms. The adapter has mocked protocol coverage and one personal-installation sync smoke check; other accounts and service variations remain unverified. It is personal access, not a multi-user commercial integration. Legacy histories must not be relabelled as new official Garmin observations. Local files must be independently entitled data.
2. Validate selected provider models and custom endpoints against actual authorized accounts, with explicit call/cost limits. Compatibility tests cannot establish account access, pricing or coaching quality.
3. Consider native FIT/GPX or a documented exporter conversion flow after source permission is settled. Current local import accepts explicitly mapped CSV/JSON summaries only.
4. Deploy athlete dashboards behind appropriate access control. The generated HTML contains personal notes/health context; HA `/local/` static paths may not require login. Serve only intended output files, never the project/data directory.
5. Replace the retained Tailwind browser runtime with compiled CSS and test supported mobile browsers when a public hosting/build workflow is chosen. Preserve the existing UI and vendored notices.

The AI still owns training decisions. Structural validation, offline checks and positive trajectory text do not certify medical suitability or race readiness.

## Activity detail read (1.5.0)

Adds a bounded, read-only MCP activity detail tool for saved measurements, HR zones, split summaries and optional 30-second stream averages. Only approved stored evidence is read; no provider or model request occurs. Coordinates and arbitrary provider fields are excluded. Current ingestion does not retain individual laps or raw sample streams; missing detail is explicit.
