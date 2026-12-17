// Runs under Node (`node --test tests/calendar/`) AND under macOS's built-in JavaScript
// engine, so it works on machines without Node (run from the repo root):
//   osascript -l JavaScript tests/calendar/calendar-ops.test.js
const IS_NODE = typeof module === 'object' && typeof require === 'function';
let C;
if (IS_NODE) {
  C = require('../../viewer/calendar-ops.js');
} else {
  ObjC.import('Foundation');
  const root = ObjC.unwrap($.NSFileManager.defaultManager.currentDirectoryPath);
  const src = ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(root + '/viewer/calendar-ops.js', 4, null));
  C = (new Function(src + '\n; return this.CalendarOps;')).call({});
}
const deepEq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const assert = {
  equal(a, b, m) { if (a !== b) throw new Error((m || 'equal') + ': expected ' + JSON.stringify(b) + ' got ' + JSON.stringify(a)); },
  deepEqual(a, b) { if (!deepEq(a, b)) throw new Error('deepEqual: expected ' + JSON.stringify(b) + ' got ' + JSON.stringify(a)); },
  throws(fn, re) { let err; try { fn(); } catch (e) { err = e; } if (!err) throw new Error('expected throw'); if (re && !re.test(err.message)) throw new Error('wrong error: ' + err.message); },
};
const results = { pass: 0, fail: 0 };
const test = IS_NODE ? require('node:test') : (name, fn) => {
  try { fn(); results.pass++; console.log('ok   - ' + name); }
  catch (e) { results.fail++; console.log('FAIL - ' + name + ' :: ' + e.message); }
};

const campaigns = [
  { id: 'ss', partner: 'State Street', series: 'From Here to There', lifecycle: 'active' },
  { id: 'ji', partner: 'Just Ingredients', series: 'Multiple Franchises', lifecycle: 'active' },
  { id: 'old', partner: 'Old Co', series: 'Done', lifecycle: 'wrapped' },
];
const refs = { ss: { episodes: [{ id: 'ep1', n: 'Ep. 01', title: 'Olivia Miles' }] } };
const NOW = '2026-12-10T12:00:00Z';
const add = (plan, op) => C.applyOp(plan, op, NOW);
const inst = (plan) => plan.deliverables.reduce((a, d) => a.concat(d.instances), []);
const last = (arr) => arr[arr.length - 1];

test('add content without a date → TBD, no date, queued', () => {
  const p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'Cutdown A', format: 'Video',
    instances: [{ platform: 'Instagram' }, { platform: 'TikTok' }] });
  assert.equal(p.deliverables.length, 1);
  assert.equal(inst(p).length, 2);
  for (const i of inst(p)) { assert.equal(i.status, 'tbd'); assert.equal(i.date, null); }
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(items.filter(C.isQueued).length, 2);
});

test('status and date are separate: a date does not imply confirmed', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'X', instances: [{ platform: 'X' }] });
  const id = inst(p)[0].id;
  p = add(p, { type: 'updateInstance', id, patch: { date: '2026-12-14' } });
  assert.equal(inst(p)[0].status, 'tentative');           // assigned a date → tentative, never confirmed
  p = add(p, { type: 'updateInstance', id, patch: { status: 'confirmed' } });
  assert.equal(inst(p)[0].status, 'confirmed');
  assert.equal(inst(p)[0].date, '2026-12-14');
});

test('move to another date keeps history: original, previous, new, reason, when', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'X', instances: [{ platform: 'X', date: '2026-12-14', status: 'confirmed' }] });
  const id = inst(p)[0].id;
  p = C.applyOp(p, { type: 'updateInstance', id, patch: { date: '2026-12-21' }, reason: 'client_delay' }, '2026-12-11T09:00:00Z');
  p = C.applyOp(p, { type: 'updateInstance', id, patch: { date: '2026-12-28' }, reason: 'creative_revisions', reasonNote: 'new cut' }, '2026-12-12T09:00:00Z');
  const i = inst(p)[0];
  assert.equal(i.originalDate, '2026-12-14');
  assert.equal(i.history.length, 2);
  assert.deepEqual([i.history[0].fromDate, i.history[0].toDate, i.history[0].reason, i.history[0].at], ['2026-12-14', '2026-12-21', 'client_delay', '2026-12-11T09:00:00Z']);
  assert.deepEqual([i.history[1].fromDate, i.history[1].toDate, i.history[1].note], ['2026-12-21', '2026-12-28', 'new cut']);
  assert.equal(i.date, '2026-12-28');
});

test('move back to TBD clears date, keeps original + history, lands in queue', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'X', instances: [{ platform: 'X', date: '2026-12-14', status: 'confirmed' }] });
  const id = inst(p)[0].id;
  p = add(p, { type: 'updateInstance', id, patch: { status: 'tbd', date: null }, reason: 'other' });
  const i = inst(p)[0];
  assert.equal(i.status, 'tbd'); assert.equal(i.date, null); assert.equal(i.time, null);
  assert.equal(i.originalDate, '2026-12-14');
  assert.equal(last(i.history).fromDate, '2026-12-14'); assert.equal(last(i.history).toDate, null);
  assert.equal(C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs }).filter(C.isQueued).length, 1);
});

test('clearing the date on a confirmed item sends it to TBD', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'X', instances: [{ platform: 'X', date: '2026-12-14', status: 'confirmed' }] });
  p = add(p, { type: 'updateInstance', id: inst(p)[0].id, patch: { date: null } });
  assert.equal(inst(p)[0].status, 'tbd');
});

test('on hold keeps its date and stays out of upcoming/confirmed counts', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'X', instances: [{ platform: 'X', date: '2026-12-14', status: 'confirmed' }] });
  p = add(p, { type: 'updateInstance', id: inst(p)[0].id, patch: { status: 'on_hold' } });
  assert.equal(inst(p)[0].date, '2026-12-14');
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  const m = C.metrics(items, '2026-12-01', '2026-12-31', '2026-12-10');
  assert.equal(m.onHold, 1); assert.equal(m.upcoming, 0); assert.equal(m.confirmed, 0);
});

test('publishing requires an actual date, kept separate from the scheduled date', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'X', instances: [{ platform: 'X' }] });
  const id = inst(p)[0].id;
  assert.throws(() => add(p, { type: 'updateInstance', id, patch: { status: 'published' } }), /actual publication date/);
  p = add(p, { type: 'updateInstance', id, patch: { date: '2026-12-14', status: 'confirmed' } });
  p = add(p, { type: 'updateInstance', id, patch: { status: 'published', actualDate: '2026-12-15' } });
  const i = inst(p)[0];
  assert.equal(i.date, '2026-12-14'); assert.equal(i.actualDate, '2026-12-15');
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(items[0].date, '2026-12-15');             // calendar position = when it actually went live
});

test('past-dated unpublished content is flagged past-due, never counted as published', () => {
  const p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'X', instances: [{ platform: 'X', date: '2026-12-01', status: 'confirmed' }] });
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(C.isPastDue(items[0], '2026-12-10'), true);
  const m = C.metrics(items, '2026-12-01', '2026-12-31', '2026-12-10');
  assert.equal(m.published, 0); assert.equal(m.pastDue, 1); assert.equal(m.upcoming, 0);
});

test('one deliverable on three platforms is ONE deliverable with three instances', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', episodeId: 'ep1', title: 'Olivia Miles', instances: [{ platform: 'Instagram', date: '2026-12-14' }] });
  const did = p.deliverables[0].id;
  p = add(p, { type: 'addInstance', deliverableId: did, instance: { platform: 'TikTok', date: '2026-12-15' } });
  p = add(p, { type: 'addInstance', deliverableId: did, instance: { platform: 'LinkedIn' } });
  assert.equal(p.deliverables.length, 1);
  assert.equal(inst(p).length, 3);
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(new Set(items.map(i => i.deliverableKey)).size, 1);
  assert.equal(new Set(items.map(i => i.deliverableId)).size, 1);
  assert.equal(items[0].episodeLabel, 'Ep. 01 — Olivia Miles');
});

test('measured posts group with planned instances under the same episode deliverable (no duplicate)', () => {
  const p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', episodeId: 'ep1', title: 'Olivia Miles', instances: [{ platform: 'TikTok', date: '2026-12-20' }] });
  const posts = { ss: [{ title: 'Olivia clip', platform: 'Instagram', distKind: 'organic+boosted', postedAt: '2026-12-05T09:00:00-08:00', url: 'https://i/1', epId: 'ep1' }] };
  const items = C.buildItems({ campaigns, postsByCampaign: posts, plan: p, refs });
  assert.equal(items.length, 2);
  assert.equal(new Set(items.map(i => i.deliverableKey)).size, 1);
});

test('a planned instance linked by URL replaces the measured post (no double count)', () => {
  const p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'Clip', instances: [{ platform: 'Instagram', date: '2026-12-05', status: 'published', actualDate: '2026-12-05', postUrl: 'https://i/1' }] });
  const posts = { ss: [{ title: 'Clip', platform: 'Instagram', distKind: 'organic', postedAt: '2026-12-05T09:00:00-08:00', url: 'https://i/1' }] };
  const items = C.buildItems({ campaigns, postsByCampaign: posts, plan: p, refs });
  assert.equal(items.length, 1);
  assert.equal(C.metrics(items, '2026-12-01', '2026-12-31', '2026-12-10').published, 1);
});

test('published metric counts only actually-published (measured + manually marked); TBD/tentative/canceled excluded', () => {
  let p = C.emptyPlan();
  p = add(p, { type: 'addDeliverable', campaignId: 'ss', title: 'A', instances: [
    { platform: 'X', date: '2026-12-20', status: 'confirmed' },
    { platform: 'TikTok', date: '2026-12-21', status: 'tentative' },
    { platform: 'Facebook' },                                                // TBD
    { platform: 'LinkedIn', date: '2026-12-22', status: 'confirmed' },
    { platform: 'Instagram', date: '2026-12-02', status: 'published', actualDate: '2026-12-03' },
  ] });
  p = add(p, { type: 'updateInstance', id: p.deliverables[0].instances[3].id, patch: { status: 'canceled' } });
  const posts = { ss: [{ title: 'Live', platform: 'YouTube Shorts', distKind: 'organic+boosted', postedAt: '2026-12-04T10:00:00-08:00', url: 'u1' },
                       { title: 'Ads line', platform: 'YouTube Pre-roll', distKind: 'paid', postedAt: '2026-12-04T10:00:00-08:00', url: 'u2' }],
                 old: [{ title: 'wrapped', platform: 'X', distKind: 'organic', postedAt: '2026-12-04T10:00:00-08:00', url: 'u3' }] };
  const items = C.buildItems({ campaigns, postsByCampaign: posts, plan: p, refs });
  const m = C.metrics(items, '2026-12-01', '2026-12-31', '2026-12-10');
  assert.equal(m.published, 2);        // Instagram (manual) + YouTube Shorts (measured); pre-roll + wrapped campaign excluded
  assert.equal(m.confirmed, 1); assert.equal(m.tentative, 1); assert.equal(m.unscheduled, 1); assert.equal(m.upcoming, 2);
  assert.equal(m.clients, 1); assert.equal(m.campaigns, 1);
  assert.equal(items.filter(i => i.title === 'Live')[0].platform, 'YouTube');
});

test('filters combine (multiple clients + platforms + status) and canceled is hidden by default', () => {
  let p = C.emptyPlan();
  p = add(p, { type: 'addDeliverable', campaignId: 'ss', title: 'A', instances: [{ platform: 'X', date: '2026-12-20' }, { platform: 'TikTok', date: '2026-12-20' }] });
  p = add(p, { type: 'addDeliverable', campaignId: 'ji', title: 'B', instances: [{ platform: 'X', date: '2026-12-20', status: 'confirmed' }, { platform: 'Instagram', date: '2026-12-20' }] });
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  const f = Object.assign(C.emptyFilters(), { clients: ['State Street', 'Just Ingredients'], platforms: ['X', 'Instagram'] });
  assert.equal(C.applyFilters(items, f).length, 3);
  assert.equal(C.applyFilters(items, Object.assign({}, f, { statuses: ['confirmed'] })).length, 1);
  assert.equal(C.applyFilters(items, Object.assign(C.emptyFilters(), { q: 'b x' })).length, 1);
  assert.equal(C.applyFilters(items, C.emptyFilters()).length, 4);
});

test('invariants: TBD never has a date; invalid dates rejected; ops do not mutate input', () => {
  const p0 = C.emptyPlan();
  const p1 = add(p0, { type: 'addDeliverable', campaignId: 'ss', title: 'A', instances: [{ platform: 'X', date: '2026-12-20', status: 'tbd' }] });
  assert.equal(p0.deliverables.length, 0);
  assert.equal(inst(p1)[0].date, null);
  assert.throws(() => add(p1, { type: 'updateInstance', id: inst(p1)[0].id, patch: { date: '2026-13-45' } }), /Invalid date/);
  assert.throws(() => add(p1, { type: 'updateInstance', id: 'nope', patch: {} }), /not found/);
  assert.throws(() => add(p1, { type: 'bogus' }), /Unknown op/);
});

test('date helpers: no timezone drift; month/week math', () => {
  assert.equal(C.addDays('2026-12-31', 1), '2027-01-01');
  assert.equal(C.startOfWeek('2026-12-10'), '2026-12-06');
  assert.equal(C.endOfMonth('2026-02-10'), '2026-02-28');
  assert.equal(C.addMonths('2026-12-10', 1), '2027-01-01');
  assert.equal(C.fmtTime('13:05'), '1:05 PM');
});

test('client colours are stable and distinct', () => {
  const a = C.clientColors(campaigns), b = C.clientColors(campaigns.slice().reverse());
  assert.deepEqual(a, b);
  assert.equal(new Set(Object.values(a)).size, Object.keys(a).length);
});


test('cross-posts of one published post collapse into one card (display only); data/metrics stay per-platform', () => {
  const mk = (platform, time, title) => ({ title: title === undefined ? 'Same text 🎙️' : title, platform, distKind: 'organic', postedAt: '2026-12-07T' + time + ':00-08:00', url: 'u-' + platform + time });
  const posts = { ss: [mk('X', '07:29'), mk('Threads', '07:30'), mk('LinkedIn', '07:11'), mk('X', '12:30', 'Different post'),
    mk('X', '08:00', ''), mk('Instagram Stories', '08:00', ''),            // untitled posts are never merged
    Object.assign(mk('X', '07:30'), { postedAt: '2026-12-08T07:30:00-08:00', url: 'next-day' })] };   // same text, other day
  const items = C.buildItems({ campaigns, postsByCampaign: posts, plan: C.emptyPlan(), refs });
  const day = items.filter(i => i.date === '2026-12-07');
  const cards = C.groupDay(day);
  assert.equal(day.length, 6);                       // instances untouched
  assert.equal(cards.length, 4);                     // 3 cross-posts → 1 card; different post + 2 untitled stay
  const g = cards.filter(c => c.group)[0];
  assert.deepEqual(g.platforms, ['LinkedIn', 'X', 'Threads']);   // time-ordered
  assert.equal(g.group.length, 3);
  assert.equal(C.groupDay(items.filter(i => i.date === '2026-12-08')).length, 1);   // other day not merged
  assert.equal(C.metrics(items, '2026-12-01', '2026-12-31', '2026-12-10').published, 7);   // still per-platform
});

test('planned instances of one deliverable on the same day merge into one card; instances stay separate', () => {
  const p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'A', instances: [{ platform: 'X', date: '2026-12-20' }, { platform: 'TikTok', date: '2026-12-20' }, { platform: 'YouTube', date: '2026-12-20' }] });
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  const cards = C.groupDay(items);
  assert.equal(items.length, 3);                       // underlying instances untouched
  assert.equal(cards.length, 1);
  assert.deepEqual(cards[0].platforms, ['X', 'TikTok', 'YouTube']);
  assert.equal(cards[0].group.length, 3);
});

test('planned instances do not merge across deliverables, days, statuses, times or when canceled', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', title: 'A', instances: [{ platform: 'X', date: '2026-12-20' }, { platform: 'TikTok', date: '2026-12-21' }, { platform: 'YouTube', date: '2026-12-20', status: 'confirmed' }, { platform: 'Instagram', date: '2026-12-20', time: '09:00' }] });
  p = add(p, { type: 'addDeliverable', campaignId: 'ss', title: 'A', instances: [{ platform: 'X', date: '2026-12-20' }] });   // same title, different deliverable
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(C.groupDay(items).length, 5);
});

test('a tentative card needs no campaign: it is stored, shown under Unassigned and queued/scheduled like any other', () => {
  const p = add(C.emptyPlan(), { type: 'addDeliverable', title: 'Mystery clip', campaignId: null,
    instances: [{ platform: 'X', date: '2026-12-22', status: 'tentative' }, { platform: 'Instagram' }] });
  assert.equal(p.deliverables[0].campaignId, null);
  const items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(items.length, 2);
  for (const it of items) { assert.equal(it.client, C.UNASSIGNED_CLIENT); assert.equal(it.campaignId, C.UNASSIGNED_ID); }
  assert.equal(items.filter(C.isQueued).length, 1);                       // the undated Instagram one
  assert.equal(items.find(i => i.platform === 'X').status, 'tentative');
  // the placeholder is not counted as a real client / campaign in the header metrics
  const m = C.metrics(items, '2026-12-01', '2026-12-31', '2026-12-17');
  assert.equal(m.tentative, 1); assert.equal(m.clients, 0); assert.equal(m.campaigns, 0);
  // omitting campaignId entirely works too, and an empty title is still rejected
  add(C.emptyPlan(), { type: 'addDeliverable', title: 'No key at all', instances: [] });
  assert.throws(() => add(C.emptyPlan(), { type: 'addDeliverable', title: '   ' }), /title/i);
});

test('a campaign can be assigned (or changed / cleared) later; changing it drops the episode link', () => {
  let p = add(C.emptyPlan(), { type: 'addDeliverable', title: 'Later', instances: [{ platform: 'X' }] });
  const id = p.deliverables[0].id;
  p = add(p, { type: 'updateDeliverable', id, patch: { campaignId: 'ss' } });
  let items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(items[0].client, 'State Street'); assert.equal(items[0].campaignId, 'ss');
  assert.equal(C.queueTree(items)['State Street'].ss.campaign, 'From Here to There');
  // episode-linked deliverable moved to another campaign → episode cleared
  p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', episodeId: 'ep1', title: 'Olivia', instances: [{ platform: 'X' }] });
  p = add(p, { type: 'updateDeliverable', id: p.deliverables[0].id, patch: { campaignId: 'ji' } });
  assert.equal(p.deliverables[0].campaignId, 'ji'); assert.equal(p.deliverables[0].episodeId, null);
  // same campaign re-sent: episode untouched
  p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'ss', episodeId: 'ep1', title: 'Olivia', instances: [{ platform: 'X' }] });
  p = add(p, { type: 'updateDeliverable', id: p.deliverables[0].id, patch: { campaignId: 'ss' } });
  assert.equal(p.deliverables[0].episodeId, 'ep1');
  // clearing goes back to Unassigned
  p = add(p, { type: 'updateDeliverable', id: p.deliverables[0].id, patch: { campaignId: '' } });
  items = C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs });
  assert.equal(items[0].client, C.UNASSIGNED_CLIENT);
});

test('a deliverable pointing at a campaign that left the config is still skipped (unchanged)', () => {
  const p = add(C.emptyPlan(), { type: 'addDeliverable', campaignId: 'gone', title: 'Orphan', instances: [{ platform: 'X' }] });
  assert.equal(C.buildItems({ campaigns, postsByCampaign: {}, plan: p, refs }).length, 0);
});

if (!IS_NODE) console.log('\n' + results.pass + ' passed, ' + results.fail + ' failed');
