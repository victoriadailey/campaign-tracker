/* Content Calendar — pure logic (no DOM, no React).
 *
 * Shared by the dashboard (loaded as a plain <script>, exposes window.CalendarOps)
 * and the Netlify function (require()d), so the browser and the server apply
 * exactly the same edit rules. Unit-tested in tests/calendar/calendar-ops.test.js.
 *
 * Data model — Client → Campaign → Deliverable → Publishing instances
 *   • Client      = CAMPAIGNS[].partner      (existing)
 *   • Campaign    = CAMPAIGNS[].id           (existing)
 *   • Deliverable = a config `episodes:` entry (episodeId) OR a standalone planned
 *                   deliverable.  Plan file: config/content_calendar.json
 *   • Instance    = one platform's publishing slot for a deliverable. Published posts
 *                   already in POSTS_BY_CAMPAIGN are read-only instances derived at
 *                   load time — never copied into the plan file.
 *
 * Dates are plain "YYYY-MM-DD" strings and times "HH:MM" (no Date/timezone math),
 * so a date never shifts by timezone.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CalendarOps = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  // ---------------------------------------------------------------- constants
  const STATUSES = ['tbd', 'tentative', 'confirmed', 'published', 'on_hold', 'canceled'];
  const STATUS_LABEL = {
    tbd: 'TBD', tentative: 'Tentative', confirmed: 'Confirmed',
    published: 'Published', on_hold: 'On hold', canceled: 'Canceled',
  };
  const STATUS_HELP = {
    tbd: 'Planned, no publishing date yet',
    tentative: 'Target date, subject to change',
    confirmed: 'Date agreed',
    published: 'Actually live',
    on_hold: 'Paused',
    canceled: 'Dropped',
  };
  const PLATFORMS = ['Instagram', 'TikTok', 'X', 'LinkedIn', 'Facebook', 'YouTube', 'Threads', 'Snapchat'];
  const DISTRIBUTIONS = ['paid', 'organic+boosted', 'organic'];
  const DIST_LABEL = { 'paid': 'Paid only', 'organic+boosted': 'Organic + boosted', 'organic': 'Organic only' };
  const FORMATS = ['Video', 'Static post', 'Carousel', 'Short-form video', 'Longform video', 'Story', 'Text post', 'Other'];
  const REASONS = [
    { id: 'client_delay', label: 'Client delay' },
    { id: 'creative_revisions', label: 'Creative revisions' },
    { id: 'campaign_timing', label: 'Campaign timing' },
    { id: 'scheduling_conflict', label: 'Internal scheduling conflict' },
    { id: 'other', label: 'Other' },
  ];
  const REASON_LABEL = Object.fromEntries(REASONS.map(r => [r.id, r.label]));

  // ---------------------------------------------------------------- date utils
  const pad = (n) => String(n).padStart(2, '0');
  const isDate = (s) => {
    if (typeof s !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
    const t = new Date(Date.UTC(+s.slice(0, 4), +s.slice(5, 7) - 1, +s.slice(8, 10)));
    return t.toISOString().slice(0, 10) === s;            // rejects roll-overs like 2026-13-45 or 02-30
  };
  const isTime = (s) => typeof s === 'string' && /^([01]\d|2[0-3]):[0-5]\d$/.test(s);
  const toISO = (y, m, d) => `${y}-${pad(m + 1)}-${pad(d)}`;          // m is 0-based
  const parts = (iso) => [+iso.slice(0, 4), +iso.slice(5, 7) - 1, +iso.slice(8, 10)];
  const addDays = (iso, n) => {
    const [y, m, d] = parts(iso);
    const t = new Date(Date.UTC(y, m, d + n));
    return toISO(t.getUTCFullYear(), t.getUTCMonth(), t.getUTCDate());
  };
  const weekday = (iso) => { const [y, m, d] = parts(iso); return new Date(Date.UTC(y, m, d)).getUTCDay(); }; // 0 = Sun
  const startOfWeek = (iso) => addDays(iso, -weekday(iso));              // Sunday-start
  const startOfMonth = (iso) => iso.slice(0, 8) + '01';
  const endOfMonth = (iso) => { const [y, m] = parts(iso); return toISO(y, m, new Date(Date.UTC(y, m + 1, 0)).getUTCDate()); };
  const addMonths = (iso, n) => { const [y, m] = parts(iso); const t = new Date(Date.UTC(y, m + n, 1)); return toISO(t.getUTCFullYear(), t.getUTCMonth(), 1); };
  const todayISO = (now) => { const d = now || new Date(); return toISO(d.getFullYear(), d.getMonth(), d.getDate()); };
  const cmpDate = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  const fmtShort = (iso) => { if (!isDate(iso)) return ''; const [, m, d] = parts(iso); return `${MONTHS[m].slice(0, 3)} ${d}`; };
  const fmtLong = (iso) => { if (!isDate(iso)) return ''; const [y, m, d] = parts(iso); return `${MONTHS[m].slice(0, 3)} ${d}, ${y}`; };
  const fmtTime = (t) => { if (!isTime(t)) return ''; const h = +t.slice(0, 2); return `${((h + 11) % 12) + 1}:${t.slice(3)} ${h < 12 ? 'AM' : 'PM'}`; };

  // ------------------------------------------------------------------ ids
  let _seq = 0;
  const newId = (prefix) => `${prefix}_${Date.now().toString(36)}${(_seq++).toString(36)}${Math.random().toString(36).slice(2, 6)}`;

  // A deliverable doesn't have to belong to a campaign yet: planned content is often
  // added before anyone knows which client it's for. Those items live under this
  // placeholder client/campaign until one is assigned (updateDeliverable → campaignId).
  const UNASSIGNED_ID = '__none';
  const UNASSIGNED_CLIENT = 'Unassigned';
  const UNASSIGNED_CAMPAIGN = 'No campaign yet';

  // ---------------------------------------------------------- plan normalising
  const emptyPlan = () => ({ version: 1, deliverables: [] });

  /** Enforce the status/date invariants on one instance (mutates + returns it).
   *   • TBD never has a date.            • No date ⇒ cannot be tentative/confirmed (falls back to TBD).
   *   • A date with status TBD ⇒ tentative.   • Published needs an actual date; the scheduled date is kept apart.
   *   • Time without a date is dropped.  */
  function normalizeInstance(i) {
    if (!STATUSES.includes(i.status)) i.status = i.date ? 'tentative' : 'tbd';
    if (!isDate(i.date)) i.date = null;
    if (!isTime(i.time)) i.time = null;
    if (!DISTRIBUTIONS.includes(i.distribution)) i.distribution = null;
    if (i.status === 'tbd') { i.date = null; }
    if (!i.date) {
      i.time = null;
      if (i.status === 'tentative' || i.status === 'confirmed') i.status = 'tbd';
    } else if (i.status === 'tbd') {
      i.status = 'tentative';
    }
    if (i.status === 'published') {
      if (!isDate(i.actualDate)) i.actualDate = i.date || null;   // caller supplies one; fall back to scheduled
    } else {
      i.actualDate = null;
    }
    if (!Array.isArray(i.history)) i.history = [];
    if (!i.originalDate && i.date) i.originalDate = i.date;
    return i;
  }

  function findDeliverable(plan, id) { return plan.deliverables.find(d => d.id === id) || null; }
  function findInstance(plan, id) {
    for (const d of plan.deliverables) {
      const i = d.instances.find(x => x.id === id);
      if (i) return { d, i };
    }
    return null;
  }

  const clean = (s, max) => (typeof s === 'string' ? s.trim().slice(0, max || 300) : '');

  function mkInstance(src, nowISO) {
    const inst = {
      id: src.id || newId('i'),
      platform: clean(src.platform, 40) || null,
      date: src.date || null,
      time: src.time || null,
      status: src.status || null,
      distribution: src.distribution || null,
      actualDate: src.actualDate || null,
      postUrl: clean(src.postUrl, 500) || null,
      note: clean(src.note, 500),
      originalDate: null,
      history: [],
    };
    normalizeInstance(inst);
    inst.createdAt = nowISO;
    return inst;
  }

  /** Append a history row describing a date and/or status change. */
  function logChange(inst, before, op, nowISO) {
    const dateChanged = before.date !== inst.date;
    const statusChanged = before.status !== inst.status;
    const timeChanged = before.time !== inst.time;
    if (!dateChanged && !statusChanged && !timeChanged) return;
    inst.history.push({
      at: nowISO,
      kind: dateChanged ? 'date' : (statusChanged ? 'status' : 'time'),
      fromDate: before.date, toDate: inst.date,
      fromTime: before.time, toTime: inst.time,
      fromStatus: before.status, toStatus: inst.status,
      reason: REASON_LABEL[op.reason] ? op.reason : null,
      note: clean(op.reasonNote, 300) || null,
    });
  }

  /** Apply one edit op to a plan, returning a NEW plan (input is not mutated).
   *  Throws Error with a user-readable message on invalid ops. */
  function applyOp(planIn, op, nowISO) {
    const now = nowISO || new Date().toISOString();
    const plan = JSON.parse(JSON.stringify(planIn || emptyPlan()));
    if (!Array.isArray(plan.deliverables)) plan.deliverables = [];
    const need = (cond, msg) => { if (!cond) throw new Error(msg); };

    switch (op.type) {
      case 'addDeliverable': {
        need(clean(op.title, 200), 'A title is required');
        const d = {
          id: op.id || newId('d'),
          campaignId: clean(op.campaignId, 80) || null,      // optional — can be assigned later
          episodeId: clean(op.episodeId, 80) || null,
          title: clean(op.title, 200),
          format: clean(op.format, 60) || null,
          note: clean(op.note, 1000),
          createdAt: now,
          instances: [],
        };
        need(!findDeliverable(plan, d.id), 'Deliverable id already exists');
        for (const s of (op.instances || [])) d.instances.push(mkInstance(s, now));
        plan.deliverables.push(d);
        return plan;
      }
      case 'updateDeliverable': {
        const d = findDeliverable(plan, op.id);
        need(d, 'Deliverable not found');
        const p = op.patch || {};
        if ('title' in p) { need(clean(p.title, 200), 'Title cannot be empty'); d.title = clean(p.title, 200); }
        if ('format' in p) d.format = clean(p.format, 60) || null;
        if ('note' in p) d.note = clean(p.note, 1000);
        if ('campaignId' in p) {                                 // assign / change / clear the campaign
          const next = clean(p.campaignId, 80) || null;
          if (next !== (d.campaignId || null)) { d.campaignId = next; d.episodeId = null; }   // an episode belongs to its old campaign
        }
        return plan;
      }
      case 'deleteDeliverable': {
        need(findDeliverable(plan, op.id), 'Deliverable not found');
        plan.deliverables = plan.deliverables.filter(d => d.id !== op.id);
        return plan;
      }
      case 'addInstance': {
        const d = findDeliverable(plan, op.deliverableId);
        need(d, 'Deliverable not found');
        d.instances.push(mkInstance(op.instance || {}, now));
        return plan;
      }
      case 'deleteInstance': {
        const f = findInstance(plan, op.id);
        need(f, 'Instance not found');
        f.d.instances = f.d.instances.filter(x => x.id !== op.id);
        return plan;
      }
      case 'updateInstance': {
        const f = findInstance(plan, op.id);
        need(f, 'Instance not found');
        const i = f.i;
        const before = { date: i.date, time: i.time, status: i.status };
        const p = op.patch || {};
        if ('platform' in p) i.platform = clean(p.platform, 40) || null;
        if ('distribution' in p) i.distribution = p.distribution;
        if ('note' in p) i.note = clean(p.note, 500);
        if ('postUrl' in p) i.postUrl = clean(p.postUrl, 500) || null;
        if ('date' in p) { need(p.date === null || isDate(p.date), 'Invalid date'); i.date = p.date; }
        if ('time' in p) { need(p.time === null || isTime(p.time), 'Invalid time'); i.time = p.time; }
        if ('status' in p) { need(STATUSES.includes(p.status), 'Invalid status'); i.status = p.status; }
        if ('actualDate' in p) { need(p.actualDate === null || isDate(p.actualDate), 'Invalid actual date'); i.actualDate = p.actualDate; }
        // A date change with no explicit status: a dated TBD becomes tentative
        // (never confirmed — confirming is always a deliberate choice).
        if ('date' in p && !('status' in p) && i.date && i.status === 'tbd') i.status = 'tentative';
        // Clearing the date on a live slot sends it back to the TBD queue.
        if ('date' in p && !('status' in p) && !i.date && (i.status === 'tentative' || i.status === 'confirmed')) i.status = 'tbd';
        if (i.status === 'published') {
          need(isDate(i.actualDate || i.date), 'Published content needs an actual publication date');
          if (!i.actualDate) i.actualDate = i.date;
        }
        normalizeInstance(i);
        // Moving back to TBD keeps the instance but clears the slot.
        logChange(i, before, op, now);
        return plan;
      }
      default:
        throw new Error(`Unknown op type: ${op.type}`);
    }
  }

  function applyOps(plan, ops, nowISO) {
    let p = plan || emptyPlan();
    for (const op of ops || []) p = applyOp(p, op, nowISO);
    return p;
  }

  // ----------------------------------------------------------- item building
  const PLATFORM_ALIASES = { 'twitter': 'X', 'x': 'X', 'ig': 'Instagram', 'yt': 'YouTube' };
  function basePlatform(name) {
    const n = String(name || '').trim();
    if (/^youtube/i.test(n)) return 'YouTube';
    if (/^instagram/i.test(n)) return 'Instagram';
    return PLATFORM_ALIASES[n.toLowerCase()] || n;
  }
  function placementOf(name) {
    const n = String(name || '');
    if (/shorts/i.test(n)) return 'Shorts';
    if (/in-feed/i.test(n)) return 'In-feed';
    if (/stories/i.test(n)) return 'Story';
    return null;
  }

  /** Stable client list → colour map. Consecutive clients get maximally spread hues
   *  (golden angle) so neighbours never look alike; same name ⇒ same colour always. */
  function clientColors(campaigns) {
    const names = Array.from(new Set((campaigns || []).map(c => c.partner))).sort((a, b) => a.localeCompare(b));
    const out = {};
    names.forEach((n, idx) => {
      const hue = Math.round((idx * 137.508 + 18) % 360);
      const sat = idx % 2 ? 58 : 66;
      const lig = [46, 40, 52][idx % 3];
      out[n] = `hsl(${hue} ${sat}% ${lig}%)`;
    });
    out[UNASSIGNED_CLIENT] = 'hsl(30 6% 46%)';              // neutral grey for content with no campaign yet
    return out;
  }

  /** Flatten campaigns + published posts + the plan into one list of calendar items.
   *  item = one publishing instance with its client/campaign/deliverable context.
   *  Published posts that already exist in Measure/ads data are read-only ('measure'
   *  source); planned instances are editable ('plan' source). A planned instance whose
   *  postUrl matches a measured post replaces it (no double count). */
  function buildItems({ campaigns, postsByCampaign, plan, refs }) {
    const camp = {};
    (campaigns || []).forEach(c => { camp[c.id] = c; });
    const isActive = (cid) => camp[cid] && (camp[cid].lifecycle || 'active') === 'active';
    const refEps = (cid) => ((refs && refs[cid] && refs[cid].episodes) || []);
    const epLabel = (cid, epId) => {
      const e = refEps(cid).find(x => x.id === epId);
      return e ? (e.n ? `${e.n} — ${e.title}` : e.title) : null;
    };
    const items = [];
    const linkedUrls = new Set();
    const seenKeys = {};
    const delivKey = (cid, epId, planId) => (epId ? `${cid}::ep::${epId}` : planId ? `${cid}::plan::${planId}` : `${cid}::unassigned`);

    // 1. planned instances (editable)
    for (const d of (plan && plan.deliverables) || []) {
      // No campaign yet → shown under a placeholder client until one is assigned.
      // A campaign id that's gone from config is still skipped (never crash).
      const c = d.campaignId ? camp[d.campaignId] : { id: UNASSIGNED_ID, partner: UNASSIGNED_CLIENT, series: UNASSIGNED_CAMPAIGN, lifecycle: 'active' };
      if (!c) continue;
      const cid = d.campaignId || UNASSIGNED_ID;
      for (const i of d.instances || []) {
        if (i.postUrl) linkedUrls.add(i.postUrl);
        const published = i.status === 'published';
        items.push({
          key: `plan:${i.id}`, source: 'plan', instanceId: i.id, deliverableId: d.id,
          deliverableKey: delivKey(cid, d.episodeId, d.id),
          campaignId: cid, client: c.partner, campaign: c.series, campaignActive: d.campaignId ? isActive(d.campaignId) : true,
          title: d.title, episodeId: d.episodeId || null, episodeLabel: d.episodeId ? epLabel(d.campaignId, d.episodeId) : null,
          format: d.format || null, deliverableNote: d.note || '', platform: i.platform || null, placement: null,
          status: i.status, distribution: i.distribution || null,
          scheduledDate: i.date || null, time: i.time || null,
          actualDate: i.actualDate || null,
          date: published ? (i.actualDate || i.date || null) : (i.date || null),
          originalDate: i.originalDate || null, history: i.history || [], note: i.note || '', postUrl: i.postUrl || null,
        });
      }
    }

    // 2. already-published posts straight from reporting data (read-only)
    for (const c of campaigns || []) {
      if (!isActive(c.id)) continue;
      for (const p of (postsByCampaign && postsByCampaign[c.id]) || []) {
        if (!p.postedAt || !isDate(String(p.postedAt).slice(0, 10))) continue;     // can't place it on a date
        if (/pre-roll/i.test(p.platform || '')) continue;                          // Google Ads line, not a post
        if (p.url && linkedUrls.has(p.url)) continue;                              // already represented by a plan instance
        const day = String(p.postedAt).slice(0, 10);
        const tm = /T(\d\d:\d\d)/.exec(String(p.postedAt));
        const epId = p.epId || null;
        const baseKey = `ms:${c.id}:${p.url || p.title}:${p.platform}:${p.postedAt}:${p.distKind}`;
        seenKeys[baseKey] = (seenKeys[baseKey] || 0) + 1;                          // keep keys unique even for identical rows
        items.push({
          key: seenKeys[baseKey] > 1 ? `${baseKey}#${seenKeys[baseKey]}` : baseKey, source: 'measure',
          instanceId: null, deliverableId: null, deliverableKey: delivKey(c.id, epId, null),
          campaignId: c.id, client: c.partner, campaign: c.series, campaignActive: true,
          title: p.title || '(untitled post)', episodeId: epId, episodeLabel: epId ? epLabel(c.id, epId) : null,
          format: placementOf(p.platform), platform: basePlatform(p.platform), placement: placementOf(p.platform),
          status: 'published', distribution: p.distKind || null,
          scheduledDate: null, time: tm ? tm[1] : null, actualDate: day, date: day,
          originalDate: null, history: [], note: '', postUrl: p.url || null,
          accountName: p.accountName || null,
        });
      }
    }
    return items;
  }

  // ------------------------------------------------------------ filtering
  const emptyFilters = () => ({ clients: [], campaigns: [], platforms: [], formats: [], distributions: [], statuses: [], q: '' });
  const hasFilters = (f) => !!(f.q || f.clients.length || f.campaigns.length || f.platforms.length || f.formats.length || f.distributions.length || f.statuses.length);

  function matches(item, f) {
    const inList = (list, v) => !list.length || list.includes(v);
    if (!inList(f.clients, item.client)) return false;
    if (!inList(f.campaigns, item.campaignId)) return false;
    if (!inList(f.platforms, item.platform)) return false;
    if (!inList(f.formats, item.format)) return false;
    if (!inList(f.distributions, item.distribution)) return false;
    if (f.statuses.length ? !f.statuses.includes(item.status) : item.status === 'canceled') return false;  // canceled hidden unless asked for
    if (f.q) {
      const hay = [item.title, item.client, item.campaign, item.platform, item.format, item.episodeLabel, item.note, item.accountName]
        .filter(Boolean).join(' ').toLowerCase();
      if (!f.q.toLowerCase().split(/\s+/).filter(Boolean).every(t => hay.includes(t))) return false;
    }
    return true;
  }
  const applyFilters = (items, f) => items.filter(i => matches(i, f));

  // ---------------------------------------------------------------- metrics
  /** Publishing metrics for [start, end] (inclusive ISO dates) over already-filtered items.
   *  Only status === 'published' counts as published (by actual date). Planned counts
   *  never include TBD / canceled; upcoming never includes published. */
  function metrics(items, start, end, today) {
    const inRange = (d) => d && d >= start && d <= end;
    const m = {
      upcoming: 0, confirmed: 0, tentative: 0, onHold: 0, published: 0,
      unscheduled: 0, pastDue: 0, clients: new Set(), campaigns: new Set(),
    };
    for (const it of items) {
      if (it.status === 'canceled') continue;
      if (it.status === 'tbd' || (!it.date && it.status !== 'published')) { m.unscheduled++; continue; }
      if (!inRange(it.date)) continue;
      if (it.campaignId !== UNASSIGNED_ID) { m.clients.add(it.client); m.campaigns.add(it.campaignId); }   // placeholder isn't a real client/campaign
      if (it.status === 'published') { m.published++; continue; }
      if (it.status === 'on_hold') { m.onHold++; continue; }
      if (it.status === 'confirmed') m.confirmed++;
      if (it.status === 'tentative') m.tentative++;
      if (it.date >= today) m.upcoming++; else m.pastDue++;
    }
    return { ...m, clients: m.clients.size, campaigns: m.campaigns.size };
  }

  /** Items that belong in the unscheduled queue: no scheduled date, not live, not canceled. */
  const isQueued = (it) => it.source === 'plan' && !it.date && it.status !== 'published' && it.status !== 'canceled';
  /** Dated, past, and never marked published — flag for a human, never assume it went live. */
  const isPastDue = (it, today) => it.source === 'plan' && !!it.date && it.date < today &&
    (it.status === 'tentative' || it.status === 'confirmed');

  /** Group a day's/queue's items for stable display: by time (untimed last), then client. */
  const sortItems = (a, b) =>
    (a.time || '99:99').localeCompare(b.time || '99:99') ||
    a.client.localeCompare(b.client) || String(a.title).localeCompare(String(b.title));

  /** Collapse cross-posts for DISPLAY: already-published posts from reporting data that share
   *  campaign + day + identical text (e.g. one Copilot post that went out on X, Threads and
   *  LinkedIn) become ONE card listing every platform. Data is untouched — each platform is
   *  still its own instance (metrics, filters, detail panel); only the card is combined.
   *  Planned (editable) items are never merged so each can still be moved on its own.
   *  Returns a list of items; a merged card is its earliest member plus `group` (all members,
   *  time-sorted) and `platforms` (unique, in order). */
  const normTitle = (s) => String(s || '').toLowerCase().replace(/\s+/g, ' ').trim();
  function groupDay(list) {
    const slots = [], byKey = new Map();
    for (const it of list) {
      const t = normTitle(it.title);
      // Planned instances of ONE deliverable on the same day (same status + time) also share a card — otherwise a
      // 4-platform deliverable takes 4 slots on its date. Different status/time stay separate so nothing is hidden.
      const planGroup = it.source === 'plan' && it.date && it.deliverableId && it.status !== 'canceled';
      if (!planGroup && (it.source !== 'measure' || !it.date || !t || /^\(untitled/.test(t))) { slots.push(it); continue; }
      const k = planGroup ? 'plan|' + it.deliverableId + '|' + it.date + '|' + it.status + '|' + (it.time || '')
                          : it.campaignId + '|' + it.date + '|' + t;
      let g = byKey.get(k);
      if (!g) { g = []; byKey.set(k, g); slots.push(g); }
      g.push(it);
    }
    return slots.map(x => {
      if (!Array.isArray(x)) return x;
      if (x.length === 1) return x[0];
      const sorted = x.slice().sort(sortItems);
      const platforms = [];
      sorted.forEach(m => { const n = m.platform || 'Platform TBD'; if (!platforms.includes(n)) platforms.push(n); });
      return Object.assign({}, sorted[0], { group: sorted, platforms });
    });
  }

  /** Queue structure: client → campaign → deliverable → instances. */
  function queueTree(items) {
    const tree = {};
    for (const it of items.filter(isQueued)) {
      const c = (tree[it.client] = tree[it.client] || {});
      const k = (c[it.campaignId] = c[it.campaignId] || { campaign: it.campaign, deliverables: {} });
      const dd = (k.deliverables[it.deliverableKey] = k.deliverables[it.deliverableKey] || { title: it.title, episodeLabel: it.episodeLabel, format: it.format, items: [] });
      dd.items.push(it);
    }
    return tree;
  }

  return {
    UNASSIGNED_ID, UNASSIGNED_CLIENT, UNASSIGNED_CAMPAIGN,
    STATUSES, STATUS_LABEL, STATUS_HELP, PLATFORMS, DISTRIBUTIONS, DIST_LABEL, FORMATS, REASONS, REASON_LABEL, MONTHS,
    isDate, isTime, toISO, addDays, addMonths, startOfWeek, startOfMonth, endOfMonth, weekday, todayISO, cmpDate,
    fmtShort, fmtLong, fmtTime, newId,
    emptyPlan, normalizeInstance, applyOp, applyOps, findDeliverable, findInstance,
    basePlatform, placementOf, clientColors, buildItems,
    emptyFilters, hasFilters, matches, applyFilters, metrics, isQueued, isPastDue, sortItems, queueTree, groupDay,
  };
});
