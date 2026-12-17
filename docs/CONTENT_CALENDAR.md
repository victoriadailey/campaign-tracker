# Content Calendar (Overview tab)

A live planning + publishing calendar across every **active** client/campaign.

## Model — Client → Campaign → Deliverable → Publishing instances
| Level | Source |
|---|---|
| Client | `campaigns.yaml` → `partner` |
| Campaign | `campaigns.yaml` → campaign `id` / `series` |
| Deliverable | a configured `episodes:` entry (`episodeId`) **or** a standalone planned deliverable |
| Publishing instance | one platform's slot: platform, date, time, **status**, paid / organic+boosted, actual publication date, history |


> A deliverable's campaign is **optional**. Content added before anyone knows the client (`campaignId: null`) shows under a grey placeholder client, **Unassigned › No campaign yet**, on the calendar, queue and filters. Open its card and pick a client · campaign to assign it later (changing the campaign unlinks any episode). The placeholder isn't counted in the "clients / campaigns active" header tiles.

* **Published posts are never copied.** They are read from `POSTS_BY_CAMPAIGN` (the same data the campaign pages use) and grouped under their deliverable via `epId`, so reporting and calendar can't drift. YouTube pre-roll rows (Google Ads lines, not posts) are skipped.
* **Only the plan is stored**: `config/content_calendar.json` — planned deliverables and their instances. Edit it from the dashboard; hand-edits are fine too (it is plain JSON).
* **Date and status are separate fields.** Statuses: TBD · Tentative · Confirmed · Published · On hold (+ Canceled, hidden by default). TBD never has a date; clearing a date on a Tentative/Confirmed item sends it back to TBD; assigning a date never confirms or publishes anything. Content dated in the past but not marked published is flagged *"past date, unconfirmed"* — never counted as published.
* **Published** counts only (a) posts present in reporting data and (b) planned instances a person marked Published (with their own *actual publication date*, kept apart from the scheduled date). Link such an instance to its live post URL so it isn't double-counted once reporting picks the post up.
* **History is append-only**: every date/status/time change stores from → to, when, and an optional reason (client delay, creative revisions, campaign timing, scheduling conflict, other). The original planned date is retained.

## How edits are saved
`viewer/calendar.jsx` → `POST /.netlify/functions/calendar` (same shared team password as the upload form) → the function applies small **operations** (`viewer/calendar-ops.js`, shared with the browser) to the **latest** `config/content_calendar.json` in GitHub and commits it. Two people editing at once don't overwrite each other (stale-sha retry). The commit does **not** trigger a refresh or a Netlify deploy; the page re-reads the live plan on load, on focus and every 60s. If saving fails (offline / wrong password) changes are kept on the device and a banner offers *Retry save*.

`data.js` also carries a snapshot (`window.CONTENT_CALENDAR`: `plan` + per-campaign episode `refs`) for first paint and read-only/offline use; it updates on the normal refresh.

## Tests
```
osascript -l JavaScript tests/calendar/calendar-ops.test.js        # or: node --test tests/calendar/
osascript -l JavaScript tests/calendar/calendar-function.test.js   # Netlify function vs. a fake GitHub API
pytest tests/test_viewer/test_content_calendar.py
```
