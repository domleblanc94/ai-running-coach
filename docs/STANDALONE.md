# Standalone canonical prerelease

Use Python 3.11–3.13 in a private virtual environment. Install the exact reviewed wheel from the candidate release, after verifying its recorded SHA-256. Do not substitute an unrelated branch HEAD. This guide does not change an existing installation.

```sh
python -m venv .venv
# Use .venv/bin/python on macOS/Linux, or .venv\Scripts\python.exe on Windows.
python -m pip install /path/to/reviewed-candidate.whl
python -m multisport_coach init --database /private/coach/database.sqlite --timezone Europe/London
python -m multisport_coach serve --database /private/coach/database.sqlite --port 8765
```

Run every command with that environment's Python. Replace the example private paths and timezone with your own. `init` refuses an existing database; it is for a fresh setup. Open `http://127.0.0.1:8765/` on the same computer. The server binds loopback, sets an HttpOnly session cookie and requires an exact Origin and CSRF token for writes. Keep it running as the sole writer and scheduler. Use the app's setup/settings controls to save profile, availability, goals, events, cost mode, credentials and budgets. Advanced is the new default; Low-token retains the same detailed canonical records.

Saved dashboards, paginated activity history, weekly evidence and detail pages are reads. Source sync/detail fetching, reviews and elevation enrichment are durable jobs with saved status. A proposal remains pending until a human explicitly Applies it in the app. Configure only credentials and external services you intend to use; saved reads require none.

The app provides named private profile/plan Markdown, calendar/PDF and explicit structured workout FIT downloads. Course GPX/FIT exports use saved course artifact identities. Text instructions do not fabricate FIT steps. Check the watch/device's acceptance yourself; synthetic export decoding does not prove device compatibility.

Course outlines and profiles work offline. The optional OpenStreetMap background is off by default. Enabling it sends map tile requests and the visible geographic area to the tile provider; the app displays attribution and retains normal browser tile caching. Raw course geometry is human-only and unavailable to MCP.

For an existing installation, follow [migration and rollback](MIGRATION.md) before running a new writer. For desktop tools, follow [the v2 connector guide](CONNECTOR_UPGRADE.md). The legacy `coach-mcp` command remains available for an unchanged legacy host. The [old standalone guide](LEGACY_STANDALONE.md) is historical.

Importing a course admits one background missing-height lookup when the upload option is selected and elevation is enabled. The upload disclosure identifies sampled locations sent to the elevation service. A complete-height GPX, an explicit opt-out, or offline/disabled elevation makes no lookup. Failed lookup admission leaves the imported course saved and available for manual retry.

An expired or rejected Garmin credential pauses source work. Connections and saved source status show the required action; host logs emit fixed guidance to check/update the Garmin key in Connections, without logging the key or provider response. Saved reads do not repeat the notification or retry authentication.

The daily review captures new or changed synced recordings without a plan-link or age requirement, up to 20 per Advanced batch or 8 per Low-token batch. Other recordings remain pending for later daily batches. Valid commentary is saved for each reviewed recording even when no plan change is proposed. Saved reads do not call a source or model; failed or uncertain submissions show a recovery status while retaining previous commentary. Identical unknown submissions require an explicit recovery decision and are never automatically replayed. Known invalid replies can retry on a later day within the existing attempt cap.
