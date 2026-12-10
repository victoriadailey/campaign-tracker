// Netlify Function: read / edit the Content Calendar plan.
//
// The plan lives in the repo at config/content_calendar.json — the same
// "dashboard edit → GitHub commit" pattern as wrap-campaign / upload-csv, so there
// is no separate database to maintain. The file holds ONLY what isn't published yet
// (planned deliverables + their per-platform publishing instances); published posts
// are read from the existing reporting data and never copied here.
//
//   GET   → { ok, plan, sha }                      (no password — same visibility as data.js)
//   POST  → { password, ops: [...] }               edits; returns { ok, plan, sha }
//
// Edits are sent as small OPERATIONS (see viewer/calendar-ops.js), not whole files.
// The function applies them to the LATEST file in the repo, so two people editing
// different items at once never overwrite each other; a sha conflict is retried.
//
// Commits only touch config/content_calendar.json, which is not a refresh/deploy
// trigger — edits are visible to everyone on their next load/sync without spending
// a Netlify deploy per drag.
//
// Env vars (already set for the other functions):
//   GITHUB_TOKEN, GITHUB_REPO, GITHUB_BRANCH (default main), UPLOAD_PASSWORD

const CalendarOps = require('../../viewer/calendar-ops.js');

const PLAN_PATH = 'config/content_calendar.json';
const MAX_OPS = 25;
const MAX_RETRIES = 4;

const json = (statusCode, body) => ({
  statusCode,
  headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
  body: JSON.stringify(body),
});

const b64decode = (s) => (typeof Buffer !== 'undefined'
  ? Buffer.from(s, 'base64').toString('utf8')
  : decodeURIComponent(escape(atob(s.replace(/\n/g, '')))));
const b64encode = (s) => (typeof Buffer !== 'undefined'
  ? Buffer.from(s, 'utf8').toString('base64')
  : btoa(unescape(encodeURIComponent(s))));

function describeOps(ops) {
  const n = ops.length;
  const first = ops[0] || {};
  const what = {
    addDeliverable: 'add deliverable', updateDeliverable: 'edit deliverable', deleteDeliverable: 'delete deliverable',
    addInstance: 'add instance', updateInstance: 'update instance', deleteInstance: 'delete instance',
  }[first.type] || 'update';
  return `Calendar: ${what}${n > 1 ? ` (+${n - 1} more)` : ''}`;
}

async function readPlan(apiUrl, ghHeaders, branch) {
  const res = await fetch(`${apiUrl}?ref=${encodeURIComponent(branch)}`, { headers: ghHeaders });
  if (res.status === 404) return { plan: CalendarOps.emptyPlan(), sha: null };
  if (res.status !== 200) throw Object.assign(new Error(`GitHub GET failed (${res.status})`), { status: 502 });
  const j = await res.json();
  let plan;
  try { plan = JSON.parse(b64decode(j.content)); } catch { plan = CalendarOps.emptyPlan(); }
  if (!plan || !Array.isArray(plan.deliverables)) plan = CalendarOps.emptyPlan();
  return { plan, sha: j.sha };
}

exports.handler = async (event) => {
  const { GITHUB_TOKEN, GITHUB_REPO, GITHUB_BRANCH = 'main', UPLOAD_PASSWORD } = process.env;
  if (!GITHUB_TOKEN || !GITHUB_REPO) return json(500, { error: 'Server not configured. Missing env vars.' });

  const apiUrl = `https://api.github.com/repos/${GITHUB_REPO}/contents/${PLAN_PATH}`;
  const ghHeaders = { Authorization: `Bearer ${GITHUB_TOKEN}`, Accept: 'application/vnd.github+json' };

  try {
    if (event.httpMethod === 'GET') {
      const { plan, sha } = await readPlan(apiUrl, ghHeaders, GITHUB_BRANCH);
      return json(200, { ok: true, plan, sha });
    }
    if (event.httpMethod !== 'POST') return json(405, { error: 'GET or POST only' });
    if (!UPLOAD_PASSWORD) return json(500, { error: 'Server not configured. Missing env vars.' });

    let body;
    try { body = JSON.parse(event.body || '{}'); } catch { return json(400, { error: 'Invalid JSON' }); }
    if (body.password !== UPLOAD_PASSWORD) return json(401, { error: 'Wrong password' });
    const ops = body.ops;
    if (!Array.isArray(ops) || ops.length === 0 || ops.length > MAX_OPS) {
      return json(400, { error: `ops must be an array of 1–${MAX_OPS} edits` });
    }

    for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
      const { plan, sha } = await readPlan(apiUrl, ghHeaders, GITHUB_BRANCH);
      let next;
      try { next = CalendarOps.applyOps(plan, ops, new Date().toISOString()); }
      catch (e) { return json(422, { error: e.message }); }

      const putRes = await fetch(apiUrl, {
        method: 'PUT',
        headers: { ...ghHeaders, 'Content-Type': 'application/json' },
        body: JSON.stringify({
          message: describeOps(ops),
          content: b64encode(JSON.stringify(next, null, 2) + '\n'),
          branch: GITHUB_BRANCH,
          ...(sha ? { sha } : {}),
        }),
      });
      if (putRes.status >= 200 && putRes.status < 300) {
        const j = await putRes.json();
        return json(200, { ok: true, plan: next, sha: j.content && j.content.sha });
      }
      // 409 / 422: someone else committed first (stale sha) — re-read and re-apply.
      if (putRes.status === 409 || putRes.status === 422) continue;
      return json(putRes.status, { error: `GitHub PUT failed: ${await putRes.text()}` });
    }
    return json(409, { error: 'The calendar changed while saving — please try again.' });
  } catch (e) {
    return json(e.status || 502, { error: e.message });
  }
};
