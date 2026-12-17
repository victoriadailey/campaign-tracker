/* global React, CAMPAIGNS, CalendarOps, Ic */
// ============================================================
// CONTENT CALENDAR — Overview section.
//
// Client → Campaign → Deliverable → Publishing instances.
//   • Published posts come straight from POSTS_BY_CAMPAIGN (read-only, never copied).
//   • Planned content (TBD / tentative / confirmed / on hold / manually-published)
//     lives in config/content_calendar.json and is edited through the `calendar`
//     Netlify function (see netlify/functions/calendar.js).
//   • All edit rules live in viewer/calendar-ops.js (shared with that function).
// A date and a scheduling status are separate fields; nothing is ever assumed
// published because its date passed.
// ============================================================

// ------------------------------------------------------------ store (plan + sync)
const CalStore = (() => {
  const FN = '/.netlify/functions/calendar';
  const PENDING_KEY = 'calendar.pending.v1';
  const PW_KEY = 'inputs.upload.password';           // same shared team password the upload form uses
  const CO = window.CalendarOps;
  const snap = (window.CONTENT_CALENDAR && window.CONTENT_CALENDAR.plan) || CO.emptyPlan();

  const loadPending = () => { try { return JSON.parse(localStorage.getItem(PENDING_KEY)) || []; } catch (e) { return []; } };
  const savePending = (p) => { try { localStorage.setItem(PENDING_KEY, JSON.stringify(p)); } catch (e) {} };
  const replay = (server, pending) => {
    let p = server;
    for (const op of pending) { try { p = CO.applyOp(p, op); } catch (e) { /* stale op — dropped on next flush */ } }
    return p;
  };

  let server = snap;
  let state = { plan: server, pending: loadPending(), status: 'loading', error: null, live: false };
  state.plan = replay(server, state.pending);
  const listeners = new Set();
  let flushing = false, loading = false;

  const set = (patch) => { state = Object.assign({}, state, patch); listeners.forEach(l => l()); };
  const recompute = () => set({ plan: replay(server, state.pending) });
  // Browser storage can be blocked (private mode, sandboxed frames) — never let that break saving.
  const ss = {
    get: () => { try { return sessionStorage.getItem(PW_KEY); } catch (e) { return memPw; } },
    set: (v) => { memPw = v; try { sessionStorage.setItem(PW_KEY, v); } catch (e) {} },
    del: () => { memPw = ''; try { sessionStorage.removeItem(PW_KEY); } catch (e) {} },
  };
  let memPw = '';
  const getPw = () => {
    let pw = ss.get();
    if (!pw) {
      pw = window.prompt('Team password (needed to save calendar changes):') || '';
      if (pw) ss.set(pw);
    }
    return pw;
  };

  async function load(silent) {
    if (loading || flushing) return;
    loading = true;
    try {
      const res = await fetch(FN, { cache: 'no-store' });
      const body = await res.json();
      if (!res.ok || !body.plan) throw new Error(body.error || ('HTTP ' + res.status));
      server = body.plan;
      set({ plan: replay(server, state.pending), live: true, error: null, status: state.pending.length ? 'unsaved' : 'synced' });
      if (state.pending.length) flush();
    } catch (e) {
      // No function (local file / not deployed yet) or offline: keep the embedded snapshot.
      set({ live: false, status: state.pending.length ? 'unsaved' : 'offline', error: silent ? state.error : 'Live sync unavailable — showing the last published snapshot.' });
    }
    loading = false;
  }

  async function flush(forcePw) {
    if (flushing || !state.pending.length) return;
    flushing = true;
    set({ status: 'saving', error: null });
    try {
      while (state.pending.length) {
        const sending = state.pending.slice();
        const pw = getPw();
        if (!pw) { set({ status: 'unsaved', error: 'Changes not saved yet — a team password is needed.' }); break; }
        const res = await fetch(FN, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ password: pw, ops: sending }) });
        let body = {}; try { body = await res.json(); } catch (e) {}
        if (res.status === 401) { ss.del(); set({ status: 'unsaved', error: 'Wrong password — changes not saved. Click “Retry save”.' }); break; }
        if (res.status === 422) {                // an op no longer applies (e.g. someone deleted that item) — drop and resync
          const rest = state.pending.slice(sending.length);
          savePending(rest); set({ pending: rest, error: 'A change could not be applied: ' + (body.error || 'conflict') });
          flushing = false; await load(true); flushing = true; continue;
        }
        if (!res.ok) { set({ status: 'unsaved', error: (body.error || ('Save failed (' + res.status + ')')) + ' — kept on this device.' }); break; }
        server = body.plan;
        const rest = state.pending.slice(sending.length);
        savePending(rest);
        set({ pending: rest, plan: replay(server, rest), live: true });
      }
      if (!state.pending.length) set({ status: 'synced', error: state.error && /could not be applied/.test(state.error) ? state.error : null });
    } catch (e) {
      set({ status: 'unsaved', error: 'Network problem — changes are kept on this device. Click “Retry save”.' });
    }
    flushing = false;
  }

  function dispatch(ops) {
    ops = [].concat(ops);
    try { ops.reduce((p, op) => CO.applyOp(p, op), state.plan); }          // validate before queueing
    catch (e) { return { ok: false, error: e.message }; }
    const pending = state.pending.concat(ops);
    savePending(pending);
    set({ pending, plan: replay(server, pending), status: 'saving' });
    flush();
    return { ok: true };
  }

  const subscribe = (l) => { listeners.add(l); return () => listeners.delete(l); };
  const get = () => state;
  setTimeout(() => load(false), 0);
  setInterval(() => { if (!document.hidden && !state.pending.length) load(true); }, 60000);
  window.addEventListener('focus', () => { if (!state.pending.length) load(true); });
  return { subscribe, get, dispatch, load, flush: () => flush(true) };
})();

const useCalStore = () => React.useSyncExternalStore(CalStore.subscribe, CalStore.get);

// ------------------------------------------------------------ small helpers
const CAL_ABBR = { Instagram: 'IG', TikTok: 'TT', X: 'X', LinkedIn: 'LI', Facebook: 'FB', YouTube: 'YT', Threads: 'TH', Snapchat: 'SC' };
const calAbbr = (p) => (p ? (CAL_ABBR[p] || p.slice(0, 2).toUpperCase()) : '—');
const CAL_ICON = { confirmed: '●', tentative: '◔', published: '✓', on_hold: '❚❚', tbd: '○', canceled: '✕' };

// readable text on a client's colour (for solid "published" chips)
function calContrast(hsl) {
  const m = /hsl\((\d+)\s+(\d+)%\s+(\d+)%\)/.exec(hsl || '');
  if (!m) return '#fff';
  const h = +m[1] / 360, s = +m[2] / 100, l = +m[3] / 100;
  const q = l < .5 ? l * (1 + s) : l + s - l * s, p = 2 * l - q;
  const f = (t) => { t = (t + 1) % 1; return t < 1 / 6 ? p + (q - p) * 6 * t : t < .5 ? q : t < 2 / 3 ? p + (q - p) * (2 / 3 - t) * 6 : p; };
  const lin = (v) => (v <= .03928 ? v / 12.92 : Math.pow((v + .055) / 1.055, 2.4));
  const L = .2126 * lin(f(h + 1 / 3)) + .7152 * lin(f(h)) + .0722 * lin(f(h - 1 / 3));
  return L > .4 ? '#1f1a15' : '#fff';
}
const calStyle = (colors, client) => ({ '--c': colors[client] || '#888', '--ct': calContrast(colors[client]) });
const calPlats = (it) => (it.platforms && it.platforms.length > 1 ? it.platforms : [it.platform]);
const calBadge = (it) => calPlats(it).map(calAbbr).join('·');
const calTip = (it) => [it.client + ' · ' + it.campaign, it.title, it.platforms && it.platforms.length > 1 ? 'Posted on ' + it.platforms.join(', ') : [it.platform, it.format].filter(Boolean).join(' · '), CalendarOps.STATUS_LABEL[it.status]].filter(Boolean).join('\n');

function CalPill({ status }) {
  return <span className={'cal-pill ' + status}>{CAL_ICON[status]} {CalendarOps.STATUS_LABEL[status]}</span>;
}

// ------------------------------------------------------------ multi-select filter
function CalMulti({ label, options, value, onChange }) {
  const [open, setOpen] = React.useState(false);
  const ref = React.useRef(null);
  React.useEffect(() => {
    if (!open) return;
    const h = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener('mousedown', h);
    return () => document.removeEventListener('mousedown', h);
  }, [open]);
  const toggle = (v) => onChange(value.includes(v) ? value.filter(x => x !== v) : value.concat(v));
  let lastGroup = null;
  return (
    <div className="cal-ms" ref={ref}>
      <button className={value.length ? 'on' : ''} onClick={() => setOpen(o => !o)} aria-expanded={open}>
        {label}{value.length > 0 && <b>{value.length}</b>} <span style={{ fontSize: 9, opacity: .6 }}>▾</span>
      </button>
      {open && (
        <div className="cal-pop">
          {options.map(o => {
            const g = o.group && o.group !== lastGroup ? (lastGroup = o.group) : null;
            return (
              <React.Fragment key={o.value}>
                {g && <div className="grp">{g}</div>}
                <label><input type="checkbox" checked={value.includes(o.value)} onChange={() => toggle(o.value)}/>{o.color && <i style={{ width: 9, height: 9, borderRadius: 3, background: o.color, display: 'inline-block' }}/>}{o.label}</label>
              </React.Fragment>
            );
          })}
          {options.length === 0 && <div className="cal-empty">Nothing to filter yet</div>}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------ chips
function CalChip({ it, colors, today, showTime, dragging, onOpen, onDragStart, onDragEnd, week }) {
  const canDrag = it.source === 'plan' && it.status !== 'published' && it.status !== 'canceled' && !(it.group && it.group.length > 1);   // a merged card spans several instances: open it to reschedule each
  const past = CalendarOps.isPastDue(it, today);
  return (
    <button
      className={'cal-chip st-' + it.status + (past ? ' pastdue' : '') + (dragging ? ' dragging' : '')}
      style={calStyle(colors, it.client)} title={calTip(it) + (past ? '\nPast its date and not marked published — confirm whether it went live' : '')}
      draggable={canDrag}
      onDragStart={canDrag ? (e) => onDragStart(e, it) : undefined} onDragEnd={canDrag ? onDragEnd : undefined}
      onClick={(e) => { e.stopPropagation(); onOpen(it); }}>
      <span className="p">{calBadge(it)}</span>
      <span className="t">{(showTime && it.time ? CalendarOps.fmtTime(it.time).replace(':00', '') + ' ' : '') + it.title}</span>
      <span className="i">{past ? '!' : CAL_ICON[it.status]}</span>
      {week && <span className="m"><span>{it.client}</span>{it.format && <span>· {it.format}</span>}</span>}
    </button>
  );
}

// ------------------------------------------------------------ queue (unscheduled)
function CalQueue({ items, colors, dragging, over, setOver, onOpen, onDragStart, onDragEnd, onDropQueue, onSchedule, onAdd }) {
  const tree = React.useMemo(() => CalendarOps.queueTree(items), [items]);
  const clients = Object.keys(tree).sort((a, b) => a.localeCompare(b));
  const total = items.filter(CalendarOps.isQueued).length;
  return (
    <div className={'cal-queue' + (over ? ' over' : '')}
      onDragOver={(e) => { if (dragging) { e.preventDefault(); setOver(true); } }}
      onDragLeave={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) setOver(false); }}
      onDrop={(e) => { e.preventDefault(); setOver(false); onDropQueue(); }}>
      <div className="cal-q-h">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
          <div className="ttl">Unscheduled <em>queue</em></div>
          <button className="cal-btn-sm" onClick={onAdd}>+ Add</button>
        </div>
        <div className="sub">{total} item{total === 1 ? '' : 's'} without a publishing date. Drag onto a day to schedule — drop a calendar item here to send it back to TBD.</div>
      </div>
      <div className="cal-q-body">
        {clients.length === 0 && <div className="cal-empty">Nothing waiting for a date.<br/>Use “+ Add” to plan content before it has a date.</div>}
        {clients.map(client => (
          <div key={client}>
            <div className="cal-q-client" style={calStyle(colors, client)}><i/>{client}</div>
            {Object.keys(tree[client]).map(cid => {
              const camp = tree[client][cid];
              return (
                <div key={cid}>
                  <div className="cal-q-camp">{camp.campaign}</div>
                  {Object.keys(camp.deliverables).map(dk => {
                    const d = camp.deliverables[dk];
                    return (
                      <div className="cal-q-del" key={dk} style={calStyle(colors, client)}>
                        <div className="tt">{d.title}<small>{[d.episodeLabel && d.episodeLabel !== d.title ? d.episodeLabel : null, d.format].filter(Boolean).join(' · ')}</small></div>
                        {d.items.map(it => (
                          <div key={it.key} className={'cal-q-inst' + (dragging === it.key ? ' dragging' : '')} draggable
                            onDragStart={(e) => onDragStart(e, it)} onDragEnd={onDragEnd}>
                            <span className="cal-chip st-tbd" style={Object.assign({ width: 'auto', padding: '1px 5px' }, calStyle(colors, client))}><span className="p">{calAbbr(it.platform)}</span></span>
                            <span className="nm" onClick={() => onOpen(it)}>{it.platform || 'Platform TBD'}{it.distribution ? ' · ' + CalendarOps.DIST_LABEL[it.distribution] : ''}</span>
                            <CalPill status={it.status}/>
                            <input type="date" title="Pick a date" aria-label={'Schedule ' + d.title} value=""
                              onChange={(e) => e.target.value && onSchedule(it, e.target.value)}/>
                          </div>
                        ))}
                      </div>
                    );
                  })}
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </div>
  );
}

// ------------------------------------------------------------ detail drawer
function CalDetail({ item, group, allItems, campaigns, colors, today, onClose, onOpenCampaign, onSelect }) {
  const CO = CalendarOps;
  const isPlan = item.source === 'plan';
  const unassigned = item.campaignId === CO.UNASSIGNED_ID;
  const initial = () => ({
    campaignId: unassigned ? '' : item.campaignId,
    title: item.title, format: item.format || '', dNote: item.deliverableNote || '',
    platform: item.platform || '', distribution: item.distribution || '', status: item.status,
    date: item.scheduledDate || '', time: item.time || '', actualDate: item.actualDate || '',
    postUrl: item.postUrl || '', note: item.note || '', reason: '', reasonNote: '',
  });
  const [d, setD] = React.useState(initial);
  const [err, setErr] = React.useState('');
  const [newPlat, setNewPlat] = React.useState('');
  const sig = item.key + '|' + item.campaignId + '|' + item.status + '|' + item.scheduledDate + '|' + item.time + '|' + item.actualDate + '|' + item.title + '|' + item.platform + '|' + (item.history || []).length;
  React.useEffect(() => { setD(initial()); setErr(''); }, [sig]);

  const upd = (patch) => setD(prev => {
    const n = Object.assign({}, prev, patch);
    if ('date' in patch) {                                         // date edits keep status coherent
      if (n.date && n.status === 'tbd') n.status = 'tentative';
      if (!n.date && (n.status === 'tentative' || n.status === 'confirmed')) n.status = 'tbd';
    }
    if ('status' in patch) {
      if (n.status === 'tbd') n.date = '';
      if (n.status === 'published' && !n.actualDate) n.actualDate = today;   // default to the day it's marked live — never assume it went out on the scheduled date
    }
    return n;
  });

  const siblings = allItems.filter(x => x.deliverableKey === item.deliverableKey)
    .sort((a, b) => (a.date || '9999').localeCompare(b.date || '9999'));
  const linkCandidates = allItems.filter(x => x.source === 'measure' && x.campaignId === item.campaignId && x.platform === item.platform && x.postUrl)
    .sort((a, b) => Math.abs(new Date(a.date) - new Date(d.actualDate || d.date || today)) - Math.abs(new Date(b.date) - new Date(d.actualDate || d.date || today))).slice(0, 8);

  const dateChanged = (d.date || '') !== (item.scheduledDate || '');
  const hadDate = !!item.scheduledDate;
  const needDate = (d.status === 'tentative' || d.status === 'confirmed') && !d.date;
  const dirty = isPlan && (['campaignId', 'title', 'format', 'dNote', 'platform', 'distribution', 'status', 'date', 'time', 'actualDate', 'postUrl', 'note'].some(k => {
    const base = { campaignId: unassigned ? '' : item.campaignId, title: item.title, format: item.format || '', dNote: item.deliverableNote || '', platform: item.platform || '', distribution: item.distribution || '', status: item.status, date: item.scheduledDate || '', time: item.time || '', actualDate: item.actualDate || '', postUrl: item.postUrl || '', note: item.note || '' };
    return d[k] !== base[k];
  }));

  const save = () => {
    if (needDate) { setErr('Pick a publishing date, or set the status to TBD.'); return; }
    if (d.status === 'published' && !d.actualDate) { setErr('Published content needs an actual publication date.'); return; }
    const ops = [];
    const dp = {};
    if (d.campaignId !== (unassigned ? '' : item.campaignId)) dp.campaignId = d.campaignId || null;
    if (d.title !== item.title) dp.title = d.title;
    if (d.format !== (item.format || '')) dp.format = d.format;
    if (d.dNote !== (item.deliverableNote || '')) dp.note = d.dNote;
    if (Object.keys(dp).length) ops.push({ type: 'updateDeliverable', id: item.deliverableId, patch: dp });
    const ip = {};
    if (d.platform !== (item.platform || '')) ip.platform = d.platform;
    if (d.distribution !== (item.distribution || '')) ip.distribution = d.distribution || null;
    if (d.note !== (item.note || '')) ip.note = d.note;
    if (d.postUrl !== (item.postUrl || '')) ip.postUrl = d.postUrl;
    if (d.status !== item.status) ip.status = d.status;
    if (dateChanged) ip.date = d.date || null;
    if (d.time !== (item.time || '')) ip.time = d.time || null;
    if (d.status === 'published' && d.actualDate !== (item.actualDate || '')) ip.actualDate = d.actualDate;
    if (Object.keys(ip).length) ops.push({ type: 'updateInstance', id: item.instanceId, patch: ip, reason: d.reason || undefined, reasonNote: d.reasonNote || undefined });
    if (!ops.length) return;
    const r = CalStore.dispatch(ops);
    if (!r.ok) setErr(r.error); else setErr('');
  };

  const addPlatform = () => {
    if (!newPlat) return;
    CalStore.dispatch({ type: 'addInstance', deliverableId: item.deliverableId, instance: { id: CO.newId('i'), platform: newPlat, status: 'tbd' } });
    setNewPlat('');
  };
  const remove = () => {
    if (!window.confirm('Delete this ' + (item.platform || '') + ' publishing instance? Its scheduling history is deleted with it. (To keep the record, set it to Canceled instead.)')) return;
    const same = allItems.filter(x => x.deliverableId === item.deliverableId);
    CalStore.dispatch(same.length <= 1
      ? [{ type: 'deleteDeliverable', id: item.deliverableId }]
      : [{ type: 'deleteInstance', id: item.instanceId }]);
    onClose();
  };

  const hist = (item.history || []).slice().reverse();
  const crumbStyle = calStyle(colors, item.client);
  const campByClient = {};
  (campaigns || []).forEach(c => { (campByClient[c.partner] = campByClient[c.partner] || []).push(c); });

  return (
    <>
      <div className="cal-scrim" onClick={onClose}/>
      <aside className="cal-drawer" role="dialog" aria-label="Content details">
        <div className="cal-d-h">
          <button className="cal-nav cal-d-x" onClick={onClose} aria-label="Close">✕</button>
          <div className="cal-d-crumb" style={crumbStyle}><i/>{item.client}<span>›</span>{item.campaign}{item.episodeLabel && <><span>›</span>{item.episodeLabel}</>}</div>
          <div className="cal-d-title">{item.title}</div>
          <div style={{ marginTop: 8, display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <CalPill status={item.status}/>
            {item.platform && <span className="cal-pill">{group && group.length > 1 ? calPlats(Object.assign({}, item, { platforms: Array.from(new Set(group.map(g => g.platform))) })).join(' · ') : item.platform + (item.placement ? ' · ' + item.placement : '')}</span>}
            {CO.isPastDue(item, today) && <span className="cal-pill" style={{ borderColor: 'var(--warning)', color: 'var(--warning)' }}>! Past date — not marked published</span>}
          </div>
        </div>

        <div className="cal-d-b">
          {!isPlan && (
            <>
              <div className="cal-f"><div className="lb">Published</div>
                <div style={{ fontSize: 14 }}>{CO.fmtLong(item.actualDate)}{item.time ? ' · ' + CO.fmtTime(item.time) : ''}{item.accountName ? ' · ' + item.accountName : ''}</div></div>
              {group && group.length > 1 ? (
                <div className="cal-f"><div className="lb">Posted on {group.length} platforms — shown as one card on the calendar</div>
                  <div className="cal-inst-list">
                    {group.map(g => (
                      <div key={g.key} className="cal-inst-row" style={{ cursor: 'default' }}>
                        <span className="cal-chip st-tbd" style={Object.assign({ width: 'auto', padding: '1px 5px' }, calStyle(colors, g.client))}><span className="p">{calAbbr(g.platform)}</span></span>
                        {g.platform}{g.placement ? ' · ' + g.placement : ''}
                        <span className="d">{g.time ? CO.fmtTime(g.time) + ' · ' : ''}{g.distribution ? CO.DIST_LABEL[g.distribution] || g.distribution : ''}</span>
                        {g.postUrl && <a href={g.postUrl} target="_blank" rel="noreferrer" style={{ color: 'var(--ink)' }} aria-label="Open post"><Ic.ext/></a>}
                      </div>
                    ))}
                  </div>
                </div>
              ) : (<>
                <div className="cal-f"><div className="lb">Distribution</div><div style={{ fontSize: 14 }}>{item.distribution ? CO.DIST_LABEL[item.distribution] || item.distribution : '—'}</div></div>
                {item.postUrl && <div className="cal-f"><div className="lb">Live post</div><a href={item.postUrl} target="_blank" rel="noreferrer" style={{ fontSize: 13, color: 'var(--ink)', wordBreak: 'break-all' }}>{item.postUrl} <Ic.ext/></a></div>}
              </>)}
              <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.5 }}>This post is already live and comes from the campaign’s reporting data, so it can’t be edited here. Performance lives on the campaign page.</div>
              <div className="cal-d-actions"><button className="cal-btn-sm pri" onClick={() => { onClose(); onOpenCampaign && onOpenCampaign(item.campaignId); }}>Open campaign →</button></div>
            </>
          )}

          {isPlan && (
            <>
              <div className="cal-f"><label>Client · campaign</label>
                <select value={d.campaignId} onChange={e => upd({ campaignId: e.target.value })}>
                  <option value="">No campaign yet — assign later</option>
                  {Object.keys(campByClient).sort().map(cl => <optgroup key={cl} label={cl}>{campByClient[cl].map(c => <option key={c.id} value={c.id}>{c.series}</option>)}</optgroup>)}
                  {d.campaignId && !(campaigns || []).some(c => c.id === d.campaignId) && <option value={d.campaignId}>{item.campaign}</option>}
                </select>
                {item.episodeId && d.campaignId !== item.campaignId && <div style={{ fontSize: 11.5, color: 'var(--warning)' }}>Changing the campaign unlinks this from its episode / component.</div>}
                {unassigned && !d.campaignId && <div style={{ fontSize: 11.5, color: 'var(--ink-3)' }}>Not tied to a client yet — it still appears on the calendar under “Unassigned”.</div>}
              </div>
              <div className="cal-f"><label>Deliverable</label>
                <input value={d.title} onChange={e => upd({ title: e.target.value })}/>
                <div className="cal-row2" style={{ marginTop: 4 }}>
                  <select value={d.format} onChange={e => upd({ format: e.target.value })}><option value="">Format — not set</option>{CO.FORMATS.map(f => <option key={f}>{f}</option>)}{d.format && !CO.FORMATS.includes(d.format) && <option>{d.format}</option>}</select>
                  <input placeholder="Deliverable note" value={d.dNote} onChange={e => upd({ dNote: e.target.value })}/>
                </div>
              </div>

              <div className="cal-f"><div className="lb">Publishing instances ({siblings.length}) — same deliverable, one per platform</div>
                <div className="cal-inst-list">
                  {siblings.map(s => (
                    <button key={s.key} className={'cal-inst-row' + (s.key === item.key ? ' sel' : '')} onClick={() => onSelect(s)}>
                      <span className="cal-chip st-tbd" style={Object.assign({ width: 'auto', padding: '1px 5px' }, calStyle(colors, s.client))}><span className="p">{calAbbr(s.platform)}</span></span>
                      {s.platform || 'Platform TBD'}{s.source === 'measure' && <span style={{ fontSize: 10, color: 'var(--ink-3)' }}>reporting</span>}
                      <span className="d">{s.date ? CO.fmtShort(s.date) : 'No date'}</span><CalPill status={s.status}/>
                    </button>
                  ))}
                </div>
                <div style={{ display: 'flex', gap: 6, marginTop: 6 }}>
                  <select value={newPlat} onChange={e => setNewPlat(e.target.value)} style={{ flex: 1 }}><option value="">Add another platform…</option>{CO.PLATFORMS.map(p => <option key={p}>{p}</option>)}</select>
                  <button className="cal-btn-sm" disabled={!newPlat} onClick={addPlatform}>Add</button>
                </div>
              </div>

              <div className="cal-f"><div className="lb">This instance</div>
                <div className="cal-row2">
                  <select value={d.platform} onChange={e => upd({ platform: e.target.value })}><option value="">Platform — TBD</option>{CO.PLATFORMS.map(p => <option key={p}>{p}</option>)}{d.platform && !CO.PLATFORMS.includes(d.platform) && <option>{d.platform}</option>}</select>
                  <select value={d.distribution} onChange={e => upd({ distribution: e.target.value })}><option value="">Distribution — not set</option>{CO.DISTRIBUTIONS.map(x => <option key={x} value={x}>{CO.DIST_LABEL[x]}</option>)}</select>
                </div>
              </div>

              <div className="cal-f"><div className="lb">Scheduling status</div>
                <div className="cal-stbtns">
                  {['tbd', 'tentative', 'confirmed', 'on_hold', 'published', 'canceled'].map(s => (
                    <button key={s} className={d.status === s ? 'on' : ''} title={CO.STATUS_HELP[s]} onClick={() => upd({ status: s })}>{CAL_ICON[s]} {CO.STATUS_LABEL[s]}</button>
                  ))}
                </div>
                <div style={{ fontSize: 11.5, color: 'var(--ink-3)' }}>{CO.STATUS_HELP[d.status]}. A date never makes content Confirmed or Published on its own.</div>
              </div>

              <div className="cal-row2">
                <div className="cal-f"><label>Scheduled date</label><input type="date" value={d.date} onChange={e => upd({ date: e.target.value })}/></div>
                <div className="cal-f"><label>Time (optional)</label><input type="time" value={d.time} disabled={!d.date} onChange={e => upd({ time: e.target.value })}/></div>
              </div>

              {d.status === 'published' && (
                <div className="cal-f"><label>Actual publication date</label><input type="date" value={d.actualDate} onChange={e => upd({ actualDate: e.target.value })}/>
                  <div style={{ fontSize: 11.5, color: 'var(--ink-3)' }}>Kept separate from the scheduled date{item.scheduledDate ? ' (' + CO.fmtShort(item.scheduledDate) + ')' : ''}.</div></div>
              )}

              {(d.status === 'published' || d.postUrl) && (
                <div className="cal-f"><label>Live post link (prevents double-counting once reporting picks it up)</label>
                  <input placeholder="https://…" value={d.postUrl} onChange={e => upd({ postUrl: e.target.value })}/>
                  {linkCandidates.length > 0 && <select value="" onChange={e => e.target.value && upd({ postUrl: e.target.value })}><option value="">Link a post already in reporting…</option>{linkCandidates.map(c => <option key={c.key} value={c.postUrl}>{CO.fmtShort(c.date)} · {c.title.slice(0, 60)}</option>)}</select>}
                </div>
              )}

              {dateChanged && hadDate && (
                <div className="cal-f"><label>Why is the date changing? (optional)</label>
                  <select value={d.reason} onChange={e => upd({ reason: e.target.value })}><option value="">No reason given</option>{CO.REASONS.map(r => <option key={r.id} value={r.id}>{r.label}</option>)}</select>
                  <input placeholder="Add a note (optional)" value={d.reasonNote} onChange={e => upd({ reasonNote: e.target.value })}/></div>
              )}

              <div className="cal-f"><label>Notes</label><textarea value={d.note} onChange={e => upd({ note: e.target.value })}/></div>

              {err && <div style={{ color: 'var(--danger)', fontSize: 12.5 }}>{err}</div>}
              {needDate && !err && <div style={{ color: 'var(--warning)', fontSize: 12.5 }}>Tentative / Confirmed needs a date — pick one, or choose TBD.</div>}
              <div className="cal-d-actions">
                <button className="cal-btn-sm pri" disabled={!dirty} onClick={save}>Save changes</button>
                {item.scheduledDate && d.status !== 'tbd' && <button className="cal-btn-sm" onClick={() => upd({ status: 'tbd' })}>Move to TBD</button>}
                {d.status !== 'on_hold' && d.status !== 'published' && <button className="cal-btn-sm" onClick={() => upd({ status: 'on_hold' })}>Put on hold</button>}
                {dirty && <button className="cal-btn-sm" onClick={() => { setD(initial()); setErr(''); }}>Discard</button>}
                <span className="cal-spacer"/>
                <button className="cal-btn-sm danger" onClick={remove}>Delete</button>
              </div>

              <div className="cal-f"><div className="lb">Scheduling history</div>
                <div style={{ fontSize: 12.5, marginBottom: 6 }}>Original planned date: <b>{item.originalDate ? CO.fmtLong(item.originalDate) : 'none yet'}</b>{item.scheduledDate && item.originalDate && item.originalDate !== item.scheduledDate ? <> · now <b>{CO.fmtLong(item.scheduledDate)}</b></> : null}</div>
                {hist.length === 0 && <div style={{ fontSize: 12.5, color: 'var(--ink-3)' }}>No changes recorded yet.</div>}
                <div className="cal-hist">
                  {hist.map((h, i) => (
                    <div key={i}>
                      {h.fromDate !== h.toDate
                        ? <>{h.fromDate ? CO.fmtShort(h.fromDate) : 'No date'} → <b>{h.toDate ? CO.fmtShort(h.toDate) : 'No date (TBD queue)'}</b></>
                        : h.fromStatus !== h.toStatus ? <>{CO.STATUS_LABEL[h.fromStatus]} → <b>{CO.STATUS_LABEL[h.toStatus]}</b></> : <>Time {h.fromTime || '—'} → <b>{h.toTime || '—'}</b></>}
                      {h.fromDate !== h.toDate && h.fromStatus !== h.toStatus && <> · {CO.STATUS_LABEL[h.fromStatus]} → {CO.STATUS_LABEL[h.toStatus]}</>}
                      <small>{new Date(h.at).toLocaleString('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' })}{h.reason ? ' · ' + CO.REASON_LABEL[h.reason] : ''}{h.note ? ' — ' + h.note : ''}</small>
                    </div>
                  ))}
                </div>
              </div>
            </>
          )}
        </div>
      </aside>
    </>
  );
}

// ------------------------------------------------------------ add content
function CalAdd({ campaigns, plan, refs, defaultDate, onClose, onDone }) {
  const CO = CalendarOps;
  const [campaignId, setCampaignId] = React.useState('');
  const [target, setTarget] = React.useState('new');          // 'new' | 'ep:<id>' | 'd:<planDeliverableId>'
  const [title, setTitle] = React.useState('');
  const [format, setFormat] = React.useState('');
  const [plats, setPlats] = React.useState([]);
  const [dist, setDist] = React.useState('');
  const [date, setDate] = React.useState(defaultDate || '');
  const [status, setStatus] = React.useState(defaultDate ? 'tentative' : 'tbd');
  const [note, setNote] = React.useState('');
  const [err, setErr] = React.useState('');

  const byClient = {};
  campaigns.forEach(c => { (byClient[c.partner] = byClient[c.partner] || []).push(c); });
  const eps = ((refs && refs[campaignId] && refs[campaignId].episodes) || []);
  const planned = (plan.deliverables || []).filter(d => d.campaignId === campaignId);
  const epHasPlan = (id) => planned.find(d => d.episodeId === id);
  const togglePlat = (p) => setPlats(plats.includes(p) ? plats.filter(x => x !== p) : plats.concat(p));
  const setDateAndStatus = (v) => { setDate(v); setStatus(v ? (status === 'tbd' ? 'tentative' : status) : (status === 'tentative' || status === 'confirmed' ? 'tbd' : status)); };

  const create = () => {
    let deliverableTitle = title.trim();
    let episodeId = null, existingId = null;
    if (target.startsWith('ep:')) {
      episodeId = target.slice(3);
      const ep = eps.find(e => e.id === episodeId);
      const have = epHasPlan(episodeId);
      if (have) existingId = have.id;
      if (!deliverableTitle) deliverableTitle = ep ? (ep.n ? ep.n + ' — ' + ep.title : ep.title) : episodeId;
    } else if (target.startsWith('d:')) {
      existingId = target.slice(2);
    }
    if (!existingId && !deliverableTitle) { setErr('Give the content a title.'); return; }
    if ((status === 'tentative' || status === 'confirmed') && !date) { setErr('Tentative / Confirmed needs a date.'); return; }
    const list = plats.length ? plats : [''];
    const instances = list.map(p => ({ id: CO.newId('i'), platform: p || null, distribution: dist || null, date: date || null, status, note: note || '' }));
    const ops = existingId
      ? instances.map(i => ({ type: 'addInstance', deliverableId: existingId, instance: i }))
      : [{ type: 'addDeliverable', id: CO.newId('d'), campaignId: campaignId || null, episodeId, title: deliverableTitle, format: format || null, instances }];
    const r = CalStore.dispatch(ops);
    if (!r.ok) { setErr(r.error); return; }
    onDone(instances.length + ' publishing instance' + (instances.length === 1 ? '' : 's') + ' added' + (date ? '' : ' to the unscheduled queue'));
  };

  return (
    <>
      <div className="cal-scrim" onClick={onClose}/>
      <div className="cal-modal" role="dialog" aria-label="Add content">
        <h3>Add <em>content</em></h3>
        <div className="cal-f"><label>Client · campaign (optional)</label>
          <select value={campaignId} onChange={e => { setCampaignId(e.target.value); setTarget('new'); }}>
            <option value="">No campaign yet — assign later</option>
            {Object.keys(byClient).sort().map(cl => <optgroup key={cl} label={cl}>{byClient[cl].map(c => <option key={c.id} value={c.id}>{c.series}</option>)}</optgroup>)}
          </select>
          {!campaignId && <div style={{ fontSize: 11.5, color: 'var(--ink-3)' }}>Shows under “Unassigned” until you pick a client — open the card any time to assign one.</div>}</div>
        {campaignId && (
          <div className="cal-f"><label>Deliverable</label>
            <select value={target} onChange={e => setTarget(e.target.value)}>
              <option value="new">New deliverable…</option>
              {planned.filter(d => !d.episodeId).length > 0 && <optgroup label="Already planned">{planned.filter(d => !d.episodeId).map(d => <option key={d.id} value={'d:' + d.id}>{d.title}</option>)}</optgroup>}
              {eps.length > 0 && <optgroup label="Campaign episodes / components">{eps.map(e => <option key={e.id} value={'ep:' + e.id}>{e.n ? e.n + ' — ' : ''}{e.title}</option>)}</optgroup>}
            </select>
            <div style={{ fontSize: 11.5, color: 'var(--ink-3)' }}>Pick an existing deliverable to add more platforms to it — it won’t create a duplicate.</div>
          </div>
        )}
        {!target.startsWith('d:') && (
          <div className="cal-row2">
            <div className="cal-f"><label>Title / description</label><input value={title} placeholder={target.startsWith('ep:') ? 'Optional — defaults to the episode name' : 'e.g. Olivia Miles cutdown #2'} onChange={e => setTitle(e.target.value)}/></div>
            <div className="cal-f"><label>Format (optional)</label><select value={format} onChange={e => setFormat(e.target.value)}><option value="">Not set</option>{CO.FORMATS.map(f => <option key={f}>{f}</option>)}</select></div>
          </div>
        )}
        <div className="cal-f"><div className="lb">Platform(s) — one publishing instance each (none = platform TBD)</div>
          <div className="cal-chk">{CO.PLATFORMS.slice(0, 6).map(p => <label key={p} className={plats.includes(p) ? 'on' : ''}><input type="checkbox" checked={plats.includes(p)} onChange={() => togglePlat(p)}/>{p}</label>)}</div></div>
        <div className="cal-row2">
          <div className="cal-f"><label>Distribution (optional)</label><select value={dist} onChange={e => setDist(e.target.value)}><option value="">Not set</option>{CO.DISTRIBUTIONS.map(x => <option key={x} value={x}>{CO.DIST_LABEL[x]}</option>)}</select></div>
          <div className="cal-f"><label>Publishing date (optional)</label><input type="date" value={date} onChange={e => setDateAndStatus(e.target.value)}/></div>
        </div>
        <div className="cal-f"><div className="lb">Status</div>
          <div className="cal-stbtns">{['tbd', 'tentative', 'confirmed', 'on_hold'].map(s => <button key={s} className={status === s ? 'on' : ''} onClick={() => { setStatus(s); if (s === 'tbd') setDate(''); }}>{CO.STATUS_LABEL[s]}</button>)}</div></div>
        <div className="cal-f"><label>Notes (optional)</label><textarea value={note} onChange={e => setNote(e.target.value)}/></div>
        {err && <div style={{ color: 'var(--danger)', fontSize: 12.5 }}>{err}</div>}
        <div className="cal-d-actions" style={{ justifyContent: 'flex-end' }}>
          <button className="cal-btn-sm" onClick={onClose}>Cancel</button>
          <button className="cal-btn-sm pri" onClick={create}>Add content</button>
        </div>
      </div>
    </>
  );
}

// reschedule / send-to-TBD confirmation with optional reason
function CalMoveDialog({ move, onCancel, onConfirm }) {
  const CO = CalendarOps;
  const [reason, setReason] = React.useState('');
  const [note, setNote] = React.useState('');
  const { item, toDate } = move;
  return (
    <>
      <div className="cal-scrim" onClick={onCancel}/>
      <div className="cal-modal" style={{ width: 'min(440px, calc(100vw - 24px))' }} role="dialog" aria-label="Reschedule">
        <h3>{toDate ? 'Reschedule' : 'Move to TBD'}</h3>
        <div style={{ fontSize: 13.5, lineHeight: 1.5 }}><b>{item.title}</b> ({item.platform || 'platform TBD'})<br/>
          {CO.fmtLong(item.scheduledDate)} → <b>{toDate ? CO.fmtLong(toDate) : 'unscheduled queue (TBD)'}</b></div>
        <div className="cal-f"><label>Reason (optional)</label>
          <select value={reason} onChange={e => setReason(e.target.value)} autoFocus><option value="">No reason given</option>{CO.REASONS.map(r => <option key={r.id} value={r.id}>{r.label}</option>)}</select>
          <input placeholder="Note (optional)" value={note} onChange={e => setNote(e.target.value)} onKeyDown={e => e.key === 'Enter' && onConfirm(reason, note)}/></div>
        <div style={{ fontSize: 11.5, color: 'var(--ink-3)' }}>The previous date stays in this item’s scheduling history. Status stays {CO.STATUS_LABEL[item.status]}{toDate ? '' : ' → TBD'}.</div>
        <div className="cal-d-actions" style={{ justifyContent: 'flex-end' }}>
          <button className="cal-btn-sm" onClick={onCancel}>Cancel</button>
          <button className="cal-btn-sm pri" onClick={() => onConfirm(reason, note)}>{toDate ? 'Move' : 'Move to TBD'}</button>
        </div>
      </div>
    </>
  );
}

// ------------------------------------------------------------ the section
function ContentCalendar({ onOpenCampaign }) {
  const CO = CalendarOps;
  const store = useCalStore();
  const today = CO.todayISO();
  const [open, setOpen] = React.useState(() => { try { return localStorage.getItem('calendar.open') !== '0'; } catch (e) { return true; } });
  const [view, setView] = React.useState('month');
  const [cursor, setCursor] = React.useState(today);
  const [filters, setFilters] = React.useState(CO.emptyFilters());
  const [selKey, setSelKey] = React.useState(null);
  const [dayPop, setDayPop] = React.useState(null);
  const [adding, setAdding] = React.useState(null);
  const [move, setMove] = React.useState(null);
  const [toast, setToast] = React.useState(null);
  const [dragging, setDragging] = React.useState(null);
  const [overDay, setOverDay] = React.useState(null);
  const [overQueue, setOverQueue] = React.useState(false);
  const toastTimer = React.useRef(null);

  const say = (msg, kind) => { setToast({ msg, kind }); clearTimeout(toastTimer.current); toastTimer.current = setTimeout(() => setToast(null), 4500); };
  const toggleOpen = () => { const n = !open; setOpen(n); try { localStorage.setItem('calendar.open', n ? '1' : '0'); } catch (e) {} };

  const refs = (window.CONTENT_CALENDAR && window.CONTENT_CALENDAR.refs) || {};
  const campaigns = CAMPAIGNS;
  const activeCampaigns = React.useMemo(() => campaigns.filter(c => (c.lifecycle || 'active') === 'active'), [campaigns]);
  const colors = React.useMemo(() => CO.clientColors(campaigns), [campaigns]);
  const allItems = React.useMemo(() => CO.buildItems({ campaigns, postsByCampaign: window.POSTS_BY_CAMPAIGN || {}, plan: store.plan, refs }), [store.plan, campaigns]);
  const items = React.useMemo(() => CO.applyFilters(allItems, filters), [allItems, filters]);
  const byKey = React.useMemo(() => { const m = {}; allItems.forEach(i => { m[i.key] = i; }); return m; }, [allItems]);
  const sel = selKey ? byKey[selKey] : null;

  // ---- range
  const rangeStart = view === 'week' ? CO.startOfWeek(cursor) : CO.startOfMonth(cursor);
  const rangeEnd = view === 'week' ? CO.addDays(rangeStart, 6) : CO.endOfMonth(cursor);
  const metrics = React.useMemo(() => CO.metrics(items, rangeStart, rangeEnd, today), [items, rangeStart, rangeEnd, today]);
  // Cross-posts of the same published post collapse into one card (display only).
  const { byDate, groupByKey } = React.useMemo(() => {
    const m = {}, gm = {};
    CO.groupDay(items.filter(i => i.date)).forEach(c => { (m[c.date] = m[c.date] || []).push(c); if (c.group) gm[c.key] = c.group; });
    Object.keys(m).forEach(k => m[k].sort(CO.sortItems));
    return { byDate: m, groupByKey: gm };
  }, [items]);

  // ---- filter options
  const clientsAll = Array.from(new Set(activeCampaigns.map(c => c.partner))).sort((a, b) => a.localeCompare(b));
  // Content added before a campaign is known sits under a placeholder "Unassigned" client — offered in the filters only when some exists.
  const hasUnassigned = allItems.some(i => i.campaignId === CO.UNASSIGNED_ID);
  const clientsShown = hasUnassigned ? clientsAll.concat(CO.UNASSIGNED_CLIENT) : clientsAll;
  const optClients = clientsShown.map(c => ({ value: c, label: c, color: colors[c] }));
  const optCampaigns = activeCampaigns.slice().sort((a, b) => a.partner.localeCompare(b.partner) || a.series.localeCompare(b.series)).map(c => ({ value: c.id, label: c.series, group: c.partner }))
    .concat(hasUnassigned ? [{ value: CO.UNASSIGNED_ID, label: CO.UNASSIGNED_CAMPAIGN, group: CO.UNASSIGNED_CLIENT }] : []);
  const seenPlats = Array.from(new Set(allItems.map(i => i.platform).filter(Boolean)));
  const optPlats = Array.from(new Set(CO.PLATFORMS.slice(0, 6).concat(seenPlats))).map(p => ({ value: p, label: p }));
  const seenFormats = Array.from(new Set(allItems.map(i => i.format).filter(Boolean)));
  const optFormats = Array.from(new Set(CO.FORMATS.concat(seenFormats))).map(f => ({ value: f, label: f }));
  const optDist = CO.DISTRIBUTIONS.map(d => ({ value: d, label: CO.DIST_LABEL[d] }));
  const optStatus = CO.STATUSES.map(s => ({ value: s, label: CO.STATUS_LABEL[s] }));
  const setF = (k) => (v) => setFilters(f => Object.assign({}, f, { [k]: v }));
  const filtered = CO.hasFilters(filters);

  // ---- legend counts (dated, in range, after all filters)
  const legend = clientsShown.map(c => ({
    client: c,
    n: items.filter(i => i.client === c && i.date && i.date >= rangeStart && i.date <= rangeEnd && i.status !== 'canceled').length,
  })).sort((a, b) => b.n - a.n || a.client.localeCompare(b.client));

  // ---- editing actions
  const commitMove = (item, toDate, reason, reasonNote) => {
    const patch = toDate ? { date: toDate } : { status: 'tbd', date: null };
    const r = CalStore.dispatch({ type: 'updateInstance', id: item.instanceId, patch, reason: reason || undefined, reasonNote: reasonNote || undefined });
    if (!r.ok) { say(r.error, 'err'); return; }
    say(toDate ? '“' + item.title + '” → ' + CO.fmtShort(toDate) + (item.status === 'tbd' ? ' (tentative)' : '') : '“' + item.title + '” moved back to TBD');
  };
  const requestMove = (item, toDate) => {
    if (!item || item.source !== 'plan' || item.status === 'published' || item.status === 'canceled') return;
    if ((item.scheduledDate || null) === (toDate || null)) return;
    if (item.scheduledDate) setMove({ item, toDate });            // changing an existing date → ask for an optional reason
    else commitMove(item, toDate);                                // first time it gets a date → no friction
  };
  const dragStart = (e, it) => { setDragging(it.key); try { e.dataTransfer.setData('text/plain', it.key); e.dataTransfer.effectAllowed = 'move'; } catch (x) {} };
  const dragEnd = () => { setDragging(null); setOverDay(null); setOverQueue(false); };
  const dropDay = (iso) => (e) => { e.preventDefault(); const it = byKey[dragging || (e.dataTransfer && e.dataTransfer.getData('text/plain'))]; setOverDay(null); setDragging(null); requestMove(it, iso); };
  const dropQueue = () => { const it = byKey[dragging]; setDragging(null); setOverQueue(false); requestMove(it, null); };
  const dayProps = (iso) => ({
    onDragOver: (e) => { if (dragging) { e.preventDefault(); if (overDay !== iso) setOverDay(iso); } },
    onDragLeave: (e) => { if (!e.currentTarget.contains(e.relatedTarget) && overDay === iso) setOverDay(null); },
    onDrop: dropDay(iso),
  });
  React.useEffect(() => {
    const h = (e) => { if (e.key === 'Escape') { if (move) setMove(null); else if (adding) setAdding(null); else if (dayPop) setDayPop(null); else if (selKey) setSelKey(null); } };
    window.addEventListener('keydown', h); return () => window.removeEventListener('keydown', h);
  }, [move, adding, dayPop, selKey]);
  React.useEffect(() => { if (selKey && !byKey[selKey]) setSelKey(null); }, [byKey, selKey]);

  // ---- navigation
  const step = (dir) => setCursor(c => view === 'week' ? CO.addDays(c, 7 * dir) : CO.addMonths(c, dir));
  const monthName = CO.MONTHS[+cursor.slice(5, 7) - 1];
  const title = view === 'week'
    ? <>{CO.fmtShort(rangeStart)} – {rangeStart.slice(5, 7) === rangeEnd.slice(5, 7) ? +rangeEnd.slice(8) : CO.fmtShort(rangeEnd)}, <em>{rangeEnd.slice(0, 4)}</em></>
    : <>{monthName} <em>{cursor.slice(0, 4)}</em></>;

  // ---- month grid cells
  const gridStart = CO.startOfWeek(CO.startOfMonth(cursor));
  const weeks = Math.ceil(((new Date(CO.endOfMonth(cursor)) - new Date(gridStart)) / 864e5 + 1) / 7);
  const cells = Array.from({ length: weeks * 7 }, (_, i) => CO.addDays(gridStart, i));
  const MAXCHIPS = 3;

  const chip = (it, extra) => <CalChip key={it.key} it={it} colors={colors} today={today} dragging={dragging === it.key} onOpen={(x) => setSelKey(x.key)} onDragStart={dragStart} onDragEnd={dragEnd} {...(extra || {})}/>;

  const sync = store.status;
  const syncLabel = { loading: 'Loading…', synced: 'Live · synced with team calendar', saving: 'Saving…', unsaved: 'Not saved yet', offline: 'Read-only snapshot' }[sync] || sync;
  const syncCls = { synced: '', saving: 'busy', loading: 'busy', unsaved: 'bad', offline: 'warn' }[sync] || '';
  const queueCount = items.filter(CO.isQueued).length;

  // agenda
  const agendaDays = Object.keys(byDate).filter(d => d >= rangeStart && d <= rangeEnd).sort();

  return (
    <div className="sec" id="content-calendar">
      <div className="cal-sec-head">
        <div>
          <div className="sec-title">Content <em>calendar</em></div>
          <div className="sec-sub" style={{ marginTop: 6, maxWidth: 640 }}>Planned and published content across every active client. Dates and status are separate — drag to reschedule, send items back to TBD, and every change keeps its history.</div>
        </div>
        <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <span className={'cal-sync ' + syncCls}><i/>{syncLabel}</span>
          {open && <button className="btn btn-acc" onClick={() => setAdding({})}><Ic.plus/> Add content</button>}
          <button className="btn" onClick={toggleOpen} aria-expanded={open}>{open ? 'Collapse' : 'Expand'}</button>
        </div>
      </div>

      {open && (
        <>
          {(store.error || store.pending.length > 0) && (
            <div className="cal-banner" style={{ borderLeftColor: sync === 'unsaved' ? 'var(--danger)' : 'var(--warning)' }}>
              <span>{store.error || ''}{store.pending.length > 0 && <> <b>{store.pending.length} change{store.pending.length === 1 ? '' : 's'}</b> kept on this device until saved.</>}</span>
              <span style={{ display: 'flex', gap: 8 }}>
                {store.pending.length > 0 && <button className="cal-btn-sm pri" onClick={() => CalStore.flush()}>Retry save</button>}
                {!store.live && <button className="cal-btn-sm" onClick={() => CalStore.load(false)}>Retry sync</button>}
              </span>
            </div>
          )}

          {/* ---- publishing summary for the visible range ---- */}
          <div className="cal-metrics">
            <div className="cal-mgroup" style={{ flex: '5 1 480px' }}>
              <div className="cal-mgroup-l">Planned · {view === 'week' ? CO.fmtShort(rangeStart) + ' – ' + CO.fmtShort(rangeEnd) : monthName + ' ' + cursor.slice(0, 4)}{filtered ? ' · filtered' : ''}</div>
              <div className="cal-mrow">
                <div className="cal-m"><div className="v">{metrics.upcoming}</div><div className="l">Upcoming</div></div>
                <div className="cal-m"><div className="v">{metrics.confirmed}</div><div className="l">Confirmed</div></div>
                <div className="cal-m"><div className="v">{metrics.tentative}</div><div className="l">Tentative</div></div>
                <div className="cal-m"><div className="v">{metrics.onHold}</div><div className="l">On hold</div></div>
                <div className="cal-m"><div className="v">{metrics.unscheduled}</div><div className="l">Unscheduled / TBD</div></div>
                {metrics.pastDue > 0 && <div className="cal-m alert" title="Dated in the past but never marked published — confirm whether they went live"><div className="v">{metrics.pastDue}</div><div className="l">Past date, unconfirmed</div></div>}
              </div>
            </div>
            <div className="cal-mgroup" style={{ flex: '2 1 260px' }}>
              <div className="cal-mgroup-l">Actually live</div>
              <div className="cal-mrow">
                <div className="cal-m actual" title="Counts each platform\u2019s post separately, even when cross-posts are shown as one card"><div className="v">{metrics.published}</div><div className="l">Published</div></div>
                <div className="cal-m"><div className="v">{metrics.clients}</div><div className="l">of {clientsAll.length} clients active</div></div>
                <div className="cal-m"><div className="v">{metrics.campaigns}</div><div className="l">of {activeCampaigns.length} campaigns</div></div>
              </div>
            </div>
          </div>

          {/* ---- toolbar ---- */}
          <div className="cal-toolbar">
            <button className="cal-nav" onClick={() => step(-1)} aria-label="Previous">‹</button>
            <button className="cal-nav" onClick={() => step(1)} aria-label="Next">›</button>
            <div className="cal-title">{title}</div>
            <button className="btn" style={{ padding: '6px 14px' }} onClick={() => setCursor(today)}>Today</button>
            <span className="cal-spacer"/>
            <div className="cal-seg" role="tablist">{['month', 'week', 'agenda'].map(v => <button key={v} role="tab" aria-selected={view === v} className={view === v ? 'on' : ''} onClick={() => setView(v)}>{v[0].toUpperCase() + v.slice(1)}</button>)}</div>
          </div>

          {/* ---- filters ---- */}
          <div className="cal-filters">
            <div className="cal-search"><Ic.search/><input placeholder="Search content, client, campaign…" value={filters.q} onChange={e => setF('q')(e.target.value)}/></div>
            <CalMulti label="Client" options={optClients} value={filters.clients} onChange={setF('clients')}/>
            <CalMulti label="Campaign" options={optCampaigns} value={filters.campaigns} onChange={setF('campaigns')}/>
            <CalMulti label="Platform" options={optPlats} value={filters.platforms} onChange={setF('platforms')}/>
            <CalMulti label="Format" options={optFormats} value={filters.formats} onChange={setF('formats')}/>
            <CalMulti label="Paid / organic" options={optDist} value={filters.distributions} onChange={setF('distributions')}/>
            <CalMulti label="Status" options={optStatus} value={filters.statuses} onChange={setF('statuses')}/>
            {filtered && <button className="cal-clear" onClick={() => setFilters(CO.emptyFilters())}>Clear all</button>}
          </div>

          {/* ---- legend ---- */}
          <div className="cal-legend">
            {legend.map(l => (
              <button key={l.client} className={'cal-lg' + (filters.clients.includes(l.client) ? ' on' : '') + (filters.clients.length && !filters.clients.includes(l.client) ? ' dim' : '')}
                style={{ '--c': colors[l.client] }} title="Click to filter to this client"
                onClick={() => setF('clients')(filters.clients.includes(l.client) ? filters.clients.filter(x => x !== l.client) : filters.clients.concat(l.client))}>
                <i/>{l.client} <small>{l.n}</small>
              </button>
            ))}
            <div className="cal-stlegend">
              {['published', 'confirmed', 'tentative', 'on_hold'].map(s => (
                <span key={s}><span className={'cal-chip cal-swatch st-' + s} style={{ width: 22, padding: 0, height: 12, display: 'inline-block' }}/>{CO.STATUS_LABEL[s]}</span>
              ))}
              <span><span className="cal-chip cal-swatch st-tbd" style={{ width: 22, padding: 0, height: 12, display: 'inline-block' }}/>TBD (queue)</span>
            </div>
          </div>

          <div className="cal-layout">
            <div className="cal-main">
              {view === 'month' && (
                <>
                  <div className="cal-dow">{['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].map(d => <div key={d}>{d}</div>)}</div>
                  <div className="cal-grid">
                    {cells.map(iso => {
                      const list = byDate[iso] || [];
                      const inMonth = iso.slice(0, 7) === cursor.slice(0, 7);
                      const wd = CO.weekday(iso);
                      return (
                        <div key={iso} className={'cal-day' + (inMonth ? '' : ' out') + (wd === 0 || wd === 6 ? ' wknd' : '') + (iso === today ? ' today' : '') + (overDay === iso ? ' over' : '')}
                          {...dayProps(iso)} onDoubleClick={() => setAdding({ date: iso })} onClick={() => list.length > MAXCHIPS || window.innerWidth <= 900 ? (list.length && setDayPop(iso)) : null}>
                          <div className="cal-dh">
                            <div className="cal-dn"><span>{+iso.slice(8)}</span></div>
                            {list.length > 0 && <span className="cal-count" title={list.length + ' item' + (list.length === 1 ? '' : 's') + ' on this day'}>{list.length}</span>}
                          </div>
                          {list.slice(0, MAXCHIPS).map(it => chip(it, { showTime: true }))}
                          {list.length > MAXCHIPS && <button className="cal-more" onClick={(e) => { e.stopPropagation(); setDayPop(iso); }}>+{list.length - MAXCHIPS} more</button>}
                          {list.length > 0 && <div className="cal-dots">{list.slice(0, 8).map(it => <i key={it.key} style={{ '--c': colors[it.client] }}/>)}</div>}
                        </div>
                      );
                    })}
                  </div>
                </>
              )}

              {view === 'week' && (
                <div className="cal-week">
                  {Array.from({ length: 7 }, (_, i) => CO.addDays(rangeStart, i)).map(iso => {
                    const list = byDate[iso] || [];
                    return (
                      <div key={iso} className={'cal-wcol' + (iso === today ? ' today' : '') + (overDay === iso ? ' over' : '')} {...dayProps(iso)}>
                        <div className="cal-wh"><small>{['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][CO.weekday(iso)]}</small><b>{+iso.slice(8)}</b></div>
                        {list.length === 0 && <div className="cal-empty">—</div>}
                        {list.map(it => chip(it, { showTime: true, week: true }))}
                      </div>
                    );
                  })}
                </div>
              )}

              {view === 'agenda' && (
                <div className="cal-agenda">
                  {agendaDays.length === 0 && <div className="cal-empty" style={{ padding: 40 }}>Nothing scheduled or published in {monthName} {cursor.slice(0, 4)}{filtered ? ' with these filters' : ''}.</div>}
                  {agendaDays.map(iso => (
                    <div key={iso} className={'cal-ag-day' + (iso === today ? ' today' : '')}>
                      <div className="cal-ag-date"><small>{['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][CO.weekday(iso)]}</small><b>{CO.fmtShort(iso)}</b></div>
                      <div className="cal-ag-rows">
                        {byDate[iso].map(it => (
                          <button key={it.key} className={'cal-ag-row st-' + it.status} style={calStyle(colors, it.client)} onClick={() => setSelKey(it.key)}>
                            <span className="tm">{it.time ? CO.fmtTime(it.time) : 'All day'}</span>
                            <span className="ti"><b>{it.title}</b><small>{it.client} · {it.campaign} · {calPlats(it).map(p => p || 'Platform TBD').join(', ')}{it.format ? ' · ' + it.format : ''}{it.distribution ? ' · ' + CO.DIST_LABEL[it.distribution] : ''}{CO.isPastDue(it, today) ? ' · ⚠ past date, not marked published' : ''}</small></span>
                            <CalPill status={it.status}/>
                          </button>
                        ))}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            <CalQueue items={items} colors={colors} dragging={dragging} over={overQueue} setOver={setOverQueue}
              onOpen={(it) => setSelKey(it.key)} onDragStart={dragStart} onDragEnd={dragEnd} onDropQueue={dropQueue}
              onSchedule={(it, iso) => requestMove(it, iso)} onAdd={() => setAdding({})}/>
          </div>
        </>
      )}

      {dayPop && (
        <>
          <div className="cal-scrim" onClick={() => setDayPop(null)}/>
          <div className="cal-modal" role="dialog" aria-label="Day">
            <h3>{CO.fmtLong(dayPop)} <small style={{ fontSize: 13, color: 'var(--ink-3)', fontFamily: 'var(--sans)' }}>· {(byDate[dayPop] || []).length} item{(byDate[dayPop] || []).length === 1 ? '' : 's'}</small></h3>
            <div className="cal-ag-rows">
              {(byDate[dayPop] || []).map(it => (
                <button key={it.key} className={'cal-ag-row st-' + it.status} style={calStyle(colors, it.client)} onClick={() => { setDayPop(null); setSelKey(it.key); }}>
                  <span className="tm">{it.time ? CO.fmtTime(it.time) : 'All day'}</span>
                  <span className="ti"><b>{it.title}</b><small>{it.client} · {calPlats(it).map(p => p || 'Platform TBD').join(', ')}</small></span>
                  <CalPill status={it.status}/>
                </button>
              ))}
            </div>
            <div className="cal-d-actions" style={{ justifyContent: 'space-between' }}>
              <button className="cal-btn-sm" onClick={() => { const d = dayPop; setDayPop(null); setAdding({ date: d }); }}>+ Add content on this day</button>
              <button className="cal-btn-sm" onClick={() => setDayPop(null)}>Close</button>
            </div>
          </div>
        </>
      )}

      {sel && <CalDetail item={sel} group={groupByKey[sel.key]} allItems={allItems} campaigns={activeCampaigns} colors={colors} today={today} onClose={() => setSelKey(null)} onOpenCampaign={onOpenCampaign} onSelect={(s) => setSelKey(s.key)}/>}
      {adding && <CalAdd campaigns={activeCampaigns} plan={store.plan} refs={refs} defaultDate={adding.date} onClose={() => setAdding(null)} onDone={(m) => { setAdding(null); say(m); }}/>}
      {move && <CalMoveDialog move={move} onCancel={() => setMove(null)} onConfirm={(r, n) => { const m = move; setMove(null); commitMove(m.item, m.toDate, r, n); }}/>}
      {toast && <div className={'cal-toast' + (toast.kind === 'err' ? ' err' : '')} role="status">{toast.msg}<button onClick={() => setToast(null)}>OK</button></div>}
    </div>
  );
}

// A calendar fault must never take the rest of the dashboard down.
class ContentCalendarSection extends React.Component {
  constructor(p) { super(p); this.state = { err: null }; }
  static getDerivedStateFromError(err) { return { err }; }
  componentDidCatch(err) { console.error('Content Calendar failed to render', err); }
  render() {
    if (this.state.err) {
      return (
        <div className="sec"><div className="cal-banner"><span><b>Content calendar</b> hit an error and was hidden — the rest of the dashboard is unaffected. ({String(this.state.err.message || this.state.err)})</span>
          <button className="cal-btn-sm" onClick={() => this.setState({ err: null })}>Try again</button></div></div>
      );
    }
    return <ContentCalendar onOpenCampaign={this.props.onOpenCampaign}/>;
  }
}

Object.assign(window, { ContentCalendarSection, CalStore });
