// Exercises netlify/functions/calendar.js against an in-memory fake of the GitHub
// contents API (no network, no credentials). Runs under Node or macOS JXA:
//   osascript -l JavaScript tests/calendar/calendar-function.test.js     (from repo root)
const IS_NODE = typeof module === 'object' && typeof require === 'function';
const results = { pass: 0, fail: 0 };
const note = (ok, name, msg) => { ok ? results.pass++ : results.fail++; console.log((ok ? 'ok   - ' : 'FAIL - ') + name + (msg ? ' :: ' + msg : '')); };
const eq = (a, b, m) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error((m || 'eq') + ': expected ' + JSON.stringify(b) + ' got ' + JSON.stringify(a)); };

// ---- tiny base64 (works without Buffer/atob) ----
const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
const toB64 = (str) => { const u = unescape(encodeURIComponent(str)); let o = '', i = 0; for (; i < u.length; i += 3) { const a = u.charCodeAt(i), b = u.charCodeAt(i + 1), c = u.charCodeAt(i + 2); o += B64[a >> 2] + B64[((a & 3) << 4) | (b >> 4 || 0)] + (isNaN(b) ? '=' : B64[((b & 15) << 2) | (c >> 6 || 0)]) + (isNaN(c) ? '=' : B64[c & 63]); } return o; };
const fromB64 = (s) => { let o = ''; s = s.replace(/[^A-Za-z0-9+/]/g, ''); for (let i = 0; i < s.length; i += 4) { const n = [0, 1, 2, 3].map(k => B64.indexOf(s[i + k])); o += String.fromCharCode((n[0] << 2) | (n[1] >> 4)); if (n[2] >= 0) o += String.fromCharCode(((n[1] & 15) << 4) | (n[2] >> 2)); if (n[3] >= 0) o += String.fromCharCode(((n[2] & 3) << 6) | n[3]); } return decodeURIComponent(escape(o)); };

let CalendarOps, handler;
const env = { GITHUB_TOKEN: 't', GITHUB_REPO: 'o/r', UPLOAD_PASSWORD: 'pw' };
if (IS_NODE) {
  CalendarOps = require('../../viewer/calendar-ops.js');
  Object.assign(process.env, env);
  handler = require('../../netlify/functions/calendar.js').handler;
} else {
  ObjC.import('Foundation');
  const root = ObjC.unwrap($.NSFileManager.defaultManager.currentDirectoryPath);
  const read = (p) => ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(root + '/' + p, 4, null));
  CalendarOps = (new Function(read('viewer/calendar-ops.js') + '\n; return this.CalendarOps;')).call({});
  const exp = {};
  (new Function('require', 'exports', 'process', 'atob', 'btoa', read('netlify/functions/calendar.js')))(
    () => CalendarOps, exp, { env }, fromB64, toB64);
  handler = exp.handler;
}

// ---- fake GitHub contents API ----
let store, commits, beforePut;
const reset = (initial) => { store = initial ? { content: toB64(JSON.stringify(initial)), sha: 'sha0' } : null; commits = []; beforePut = null; };
const fakeFetch = (url, opts) => {
  opts = opts || {};
  const res = (status, body) => Promise.resolve({ status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
  if (!opts.method || opts.method === 'GET') return store ? res(200, { content: store.content, sha: store.sha }) : res(404, {});
  const b = JSON.parse(opts.body);
  if (beforePut) { const f = beforePut; beforePut = null; f(); }
  if ((store && b.sha !== store.sha) || (!store && b.sha)) return res(409, { message: 'sha mismatch' });
  store = { content: b.content, sha: 'sha' + (commits.length + 1) };
  commits.push(b.message);
  return res(200, { content: { sha: store.sha } });
};
if (IS_NODE) global.fetch = fakeFetch; else this.fetch = fakeFetch;
const call = (method, body) => handler({ httpMethod: method, body: body ? JSON.stringify(body) : null }).then(r => ({ status: r.statusCode, body: JSON.parse(r.body) }));
const stored = () => JSON.parse(fromB64(store.content));

const run = [];
const t = (name, fn) => run.push(() => Promise.resolve().then(fn).then(() => note(true, name), (e) => note(false, name, e.message)));
const add = (extra) => ({ type: 'addDeliverable', campaignId: 'ss', title: 'Clip', instances: [{ platform: 'X' }], ...(extra || {}) });

t('GET with no file yet returns an empty plan', async () => {
  reset(null);
  const r = await call('GET'); eq(r.status, 200); eq(r.body.plan.deliverables, []);
});
t('POST with wrong password is rejected and writes nothing', async () => {
  reset(CalendarOps.emptyPlan());
  const r = await call('POST', { password: 'nope', ops: [add()] }); eq(r.status, 401); eq(commits.length, 0);
});
t('POST creates the file on first edit and commits the new plan', async () => {
  reset(null);
  const r = await call('POST', { password: 'pw', ops: [add()] });
  eq(r.status, 200); eq(stored().deliverables.length, 1); eq(commits[0], 'Calendar: add deliverable');
});
t('invalid op → 422 with a readable message, nothing committed', async () => {
  reset(CalendarOps.emptyPlan());
  const r = await call('POST', { password: 'pw', ops: [{ type: 'updateInstance', id: 'nope', patch: {} }] });
  eq(r.status, 422); eq(commits.length, 0);
});
t('concurrent edit: stale sha is retried against the latest file — both edits survive', async () => {
  reset(CalendarOps.emptyPlan());
  beforePut = () => {   // someone else commits between our read and our write
    const other = CalendarOps.applyOp(CalendarOps.emptyPlan(), add({ title: 'Other person' }), 'x');
    store = { content: toB64(JSON.stringify(other)), sha: 'shaX' };
  };
  const r = await call('POST', { password: 'pw', ops: [add({ title: 'Mine' })] });
  eq(r.status, 200);
  eq(stored().deliverables.map(d => d.title).sort(), ['Mine', 'Other person']);
});
t('rejects empty / oversized op lists', async () => {
  reset(CalendarOps.emptyPlan());
  eq((await call('POST', { password: 'pw', ops: [] })).status, 400);
  eq((await call('POST', { password: 'pw', ops: Array(26).fill(add()) })).status, 400);
});
t('only config/content_calendar.json is addressed (no other path)', async () => {
  reset(null);
  let seen = [];
  const orig = IS_NODE ? global.fetch : this.fetch;
  const spy = (u, o) => { seen.push(u); return orig(u, o); };
  if (IS_NODE) global.fetch = spy; else this.fetch = spy;
  await call('POST', { password: 'pw', ops: [add()] });
  if (IS_NODE) global.fetch = orig; else this.fetch = orig;
  eq(seen.every(u => u.indexOf('/contents/config/content_calendar.json') > 0), true);
});

run.reduce((p, f) => p.then(f), Promise.resolve()).then(() => { console.log('\n' + results.pass + ' passed, ' + results.fail + ' failed'); });
