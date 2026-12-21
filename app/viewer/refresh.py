"""Refresh viewer/data.js from CSV exports.

Usage: python -m app.viewer.refresh [--config path] [--output path] [--today YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from app.compute.episodes import EpisodeDef, attribute_posts_to_episodes, rollup_episode
from app.compute.episodes import _pick_impressions
from app.compute.rollup import (
    CampaignConfig,
    _is_full_episode_content,
    _pick_views,
    _yt_preroll_views_to_subtract,
    aggregate_portfolio_signals,
    channel_rollups,
    compute_campaign_callouts,
    hero_post_from_top,
    per_campaign_channels,
    portfolio_cpm_by_channel,
    rollup_campaign,
    top_posts_by_er,
    top_posts_by_organic_reach,
)
from app.parsers import Boosting, NormalizedPost, ParseResult, Platform, Source
from app.parsers.google_ads_campaign import parse as parse_gads_campaign
from app.parsers.measure_studio import parse as parse_ms
from app.parsers.youtube_studio import parse as parse_youtube_studio
from app.parsers.linkedin_ads import parse as parse_linkedin_ads
from app.parsers.meta_ads import parse as parse_meta_ads
from app.parsers.tiktok_ads import parse as parse_tiktok_ads
from app.parsers.x_ads import parse as parse_x_ads
from app.parsers.delivery_log import parse as parse_delivery_log
from app.parsers.megaphone_custom_report import (
    parse as parse_custom_report,
    to_delivery_rows as custom_report_delivery_rows,
)
from app.parsers.delivery_log import DeliveryLogResult as _DeliveryLogResult
from app.viewer.data_contract import (
    CampaignSummary,
    DataSource,
    Goal,
    PulsePayload,
    Signal,
)
from app.viewer.render import write_data_js

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config" / "campaigns.yaml"
DEFAULT_OUTPUT = REPO_ROOT / "viewer" / "data.js"


def apply_yt_public_views(rows) -> int:
    """Use the Google Ads "YouTube public views" column as each row's views.

    The parser defaults `views_paid` to TrueView views (only the views Google bills as
    paid). Campaigns that opt in with `yt_ads_use_public_views: true` take "YouTube
    public views" instead — the better measure of total views the campaign drove. Rows
    without that column / value keep their TrueView views. Returns rows updated.
    """
    n = 0
    for p in rows:
        raw = p.raw if isinstance(p.raw, dict) else {}
        v = raw.get("YouTube public views")
        try:
            v = int(float(str(v).replace(",", "")))
        except (TypeError, ValueError):
            continue
        if v < 0:
            continue
        p.views_paid = v
        n += 1
    return n


def apply_meta_views_column(rows) -> int:
    """Use the Meta Ads export's own `Views` column as each row's views.

    The parser defaults `views_paid` to impressions (older Meta exports carry no
    views metric). Newer exports include a real `Views` column (plays, replays
    included), so campaigns that opt in with `meta_ads_views_from_export: true`
    take it instead. Rows without a usable `Views` value are left unchanged.
    Returns how many rows were updated.
    """
    n = 0
    for p in rows:
        raw = p.raw if isinstance(p.raw, dict) else {}
        v = raw.get("Views")
        try:
            v = int(float(str(v).replace(",", "")))
        except (TypeError, ValueError):
            continue
        if v < 0:
            continue
        p.views_paid = v
        n += 1
    return n


def drop_meta_ads(rows, names) -> list:
    """Drop Meta Ads rows whose ad name is in `names` (case-insensitive). Used by
    `meta_ads_exclude_ads` for ads that must never count toward a campaign."""
    drop = {str(x).strip().lower() for x in (names or []) if str(x).strip()}
    if not drop:
        return rows
    return [r for r in rows
            if str(r.post_title or "").strip().lower() not in drop
            and str(r.post_id_native or "").strip().lower() not in drop]


def apply_meta_reactions_engagements(rows) -> int:
    """Engagements = post reactions + comments + shares + saves (Meta Ads export columns).

    Ad-level exports without an `Interactions` column only carry "Post engagements",
    which counts video plays on video ads (a 793K-impression ad reads 82K "engagements",
    ER ~10%). Campaigns that opt in with `meta_ads_engagements_from_reactions: true`
    take the social interactions instead. Rows with none of those columns are unchanged.
    Returns how many rows were updated.
    """
    cols = ("Post reactions", "Post comments", "Post shares", "Post saves")
    n = 0
    for p in rows:
        raw = p.raw if isinstance(p.raw, dict) else {}
        vals = []
        for col in cols:
            try:
                vals.append(int(float(str(raw.get(col)).replace(",", ""))))
            except (TypeError, ValueError):
                pass
        if not vals:
            continue
        eng = sum(vals)
        p.engagements_paid = p.engagements_total = eng
        impr = p.impressions_paid or p.impressions_total
        p.er = (eng / impr) if impr else None
        n += 1
    return n


def apply_meta_interactions_column(rows) -> int:
    """Use the Meta Ads export's `Interactions` column as each row's engagements.

    The parser reads only "Post engagements" / "Clicks (all)", so exports that
    carry Meta's `Interactions` instead show 0 engagements. Campaigns that opt in
    with `meta_ads_engagements_from_interactions: true` take it (ER = it / impressions).
    Rows without a usable value are left unchanged. Returns how many rows were updated.
    """
    n = 0
    for p in rows:
        raw = p.raw if isinstance(p.raw, dict) else {}
        try:
            v = int(float(str(raw.get("Interactions")).replace(",", "")))
        except (TypeError, ValueError):
            continue
        if v < 0:
            continue
        p.engagements_paid = v
        p.engagements_total = v
        impr = p.impressions_paid or p.impressions_total
        p.er = (v / impr) if impr else None
        n += 1
    return n


def _carry_forward_frozen(payload, frozen_ids: set, prev_js: str, today) -> list[dict]:
    """Replace each frozen campaign's rollup with its last-published blocks.

    Reads CAMPAIGNS / EPISODES_BY_CAMPAIGN / POSTS_BY_CAMPAIGN from the previous
    data.js. Portfolio-wide pieces (channel mix, signals, top posts) are built
    from the live campaigns only. Returns the report for Data Health.
    """
    import json as _json
    import re as _re

    prev: dict = {}
    dec = _json.JSONDecoder()
    for name in ("LAST_REFRESHED", "CAMPAIGNS", "EPISODES_BY_CAMPAIGN", "POSTS_BY_CAMPAIGN",
                 "CHANNELS", "PORTFOLIO_CPM_BY_CHANNEL", "PORTFOLIO_CPM_BLEND"):
        m = _re.search(rf"window\.{name}\s*=\s*", prev_js)
        if m:
            try:
                prev[name], _ = dec.raw_decode(prev_js, m.end())
            except ValueError:
                pass
    prev_camps = {c.get("id"): c for c in (prev.get("CAMPAIGNS") or []) if isinstance(c, dict)}
    prev_eps = prev.get("EPISODES_BY_CAMPAIGN") or {}
    prev_posts = prev.get("POSTS_BY_CAMPAIGN") or {}
    stamp = str(prev.get("LAST_REFRESHED") or "")[:10] or today.isoformat()

    report: list[dict] = []
    new_campaigns = []
    for c in payload.campaigns:
        cid = getattr(c, "id", None)
        if cid in frozen_ids and cid in prev_camps:
            d = dict(prev_camps[cid])
            # Keep the ORIGINAL as-of date across consecutive frozen refreshes.
            d.setdefault("measureFrozenAsOf", stamp)
            # The carried block predates any config change, so re-apply the
            # current lifecycle (e.g. a campaign wrapped while frozen).
            lc = getattr(c, "lifecycle", None)
            if lc:
                d["lifecycle"] = lc
            new_campaigns.append(d)
            if cid in prev_eps:
                payload.episodes_by_campaign[cid] = prev_eps[cid]
            if cid in prev_posts:
                payload.posts_by_campaign[cid] = prev_posts[cid]
            entry = {"id": cid, "partner": d.get("partner"), "asOf": d["measureFrozenAsOf"]}
            if d.get("lifecycle") == "wrapped":
                entry["wrapped"] = True   # intentionally frozen — final numbers, no export needed
            report.append(entry)
        else:
            new_campaigns.append(c)
            if cid in frozen_ids:
                report.append({"id": cid, "partner": getattr(c, "partner", None), "asOf": None})
    payload.campaigns = new_campaigns

    # ---- Portfolio aggregates ----
    # CHANNELS = last published portfolio totals, adjusted by how much each LIVE
    # campaign moved since then (new block − last published block). Frozen
    # campaigns contribute zero change, so they stay in the totals as of their
    # as-of date instead of vanishing. ER is recomputed from the adjusted sums;
    # CPM can't be adjusted (no per-campaign spend here) so it stays as published.
    try:
        from app.viewer.render import to_js as _to_js

        def _sums(cd: dict) -> dict[str, list]:
            out: dict[str, list] = {}
            for ch in cd.get("channels") or []:
                nm = str(ch.get("name") or "")
                base = "YouTube" if nm.startswith("YouTube") else nm
                t = out.setdefault(base, [0, 0, 0, 0])
                t[0] += ch.get("impressions") or 0
                t[1] += ch.get("eng") or 0
                t[2] += ch.get("views") or 0
                t[3] += ch.get("organicImpressions") or 0
            return out

        delta: dict[str, list] = {}
        for c in new_campaigns:
            if isinstance(c, dict):          # frozen → no change
                continue
            cd = _to_js(c)
            for base, v in _sums(cd).items():
                d = delta.setdefault(base, [0, 0, 0, 0])
                for i in range(4):
                    d[i] += v[i]
            for base, v in _sums(prev_camps.get(cd.get("id")) or {}).items():
                d = delta.setdefault(base, [0, 0, 0, 0])
                for i in range(4):
                    d[i] -= v[i]
        merged = []
        for t in prev.get("CHANNELS") or []:
            t = dict(t)
            d = delta.get(t["name"], [0, 0, 0, 0])
            t["impressions"] = int((t.get("impressions") or 0) + d[0])
            t["eng"] = int((t.get("eng") or 0) + d[1])
            t["views"] = int((t.get("views") or 0) + d[2])
            t["organicImpressions"] = int((t.get("organicImpressions") or 0) + d[3])
            t["er"] = round(t["eng"] / t["impressions"] * 100, 2) if t["impressions"] else 0.0
            ber = (t.get("bench") or {}).get("er")
            if ber:
                t["delta"] = round((t["er"] / ber - 1) * 100, 1)
            merged.append(t)
        if merged:
            merged.sort(key=lambda t: t["impressions"], reverse=True)
            payload.channels = merged
    except Exception as e:  # noqa: BLE001 — never fail a refresh over an aggregate
        print(f"  ⚠  could not merge frozen campaigns into CHANNELS: {e}")

    # Average-CPM card is built from active campaigns' spend/paid impressions,
    # which a frozen campaign can't contribute to — keep the last published card.
    if prev.get("PORTFOLIO_CPM_BY_CHANNEL"):
        payload.portfolio_cpm_by_channel = prev["PORTFOLIO_CPM_BY_CHANNEL"]
        payload.portfolio_cpm_blend = prev.get("PORTFOLIO_CPM_BLEND", payload.portfolio_cpm_blend)
    return report



CONTENT_CALENDAR_PATH = REPO_ROOT / "config" / "content_calendar.json"


def build_content_calendar(cfg: dict) -> dict:
    """Snapshot of the Content Calendar for data.js.

    `plan` is config/content_calendar.json verbatim (planned deliverables + their
    per-platform publishing instances; edited from the dashboard via the `calendar`
    Netlify function). `refs` lists each campaign's configured episodes so the
    calendar can attach planned content to an EXISTING deliverable instead of
    inventing a duplicate. Published posts are NOT copied here — the calendar reads
    them from POSTS_BY_CAMPAIGN. The page re-fetches the live plan at runtime, so
    this snapshot is only the first-paint / offline fallback.
    """
    import json as _json
    plan = {"version": 1, "deliverables": []}
    if CONTENT_CALENDAR_PATH.exists():
        try:
            loaded = _json.loads(CONTENT_CALENDAR_PATH.read_text())
            if isinstance(loaded, dict) and isinstance(loaded.get("deliverables"), list):
                plan = loaded
        except Exception as e:  # a hand-edit typo must not take the whole dashboard down
            print(f"  WARNING: content_calendar.json unreadable ({e}) — calendar plan skipped")
    refs = {
        c["id"]: {"episodes": [
            {"id": e.get("id"), "n": e.get("n"), "title": e.get("title")}
            for e in (c.get("episodes") or []) if e.get("id")
        ]}
        for c in cfg.get("campaigns", [])
    }
    return {"plan": plan, "refs": refs}

def main() -> int:
    parser = argparse.ArgumentParser(description="Regenerate viewer/data.js from CSV exports.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--today", help="Override 'today' for pacing math (YYYY-MM-DD).")
    parser.add_argument(
        "--exclude",
        help="Comma-separated campaign ids to exclude from this build "
             "(e.g. --exclude usbank to drop US Bank from the main dashboard).",
    )
    parser.add_argument(
        "--only",
        help="Comma-separated campaign ids to KEEP (everything else is excluded). "
             "Use for single-campaign builds, e.g. --only usbank.",
    )
    args = parser.parse_args()

    today = date.fromisoformat(args.today) if args.today else date.today()

    # ---------- Goal-hit freshness state ----------
    # A "goal hit" Pulse Check win should only surface for a few days after the
    # goal is crossed, so the Pulse Check stays focused on today's optimizations
    # rather than weeks-old milestones. A single refresh can't know when the goal
    # was crossed, so we persist each campaign's first-goal-hit date in the
    # emitted data.js (window.PULSE_STATE) and read the previous run's copy here.
    GOAL_WIN_DAYS = 4
    _prior_goal_hit: dict[str, str] = {}
    try:
        import re as _re, json as _json
        _prev_js = Path(args.output).read_text(encoding="utf-8")
        # Match up to a closing brace at the start of a line (the serializer
        # emits indent=2, so only the OUTER object's `}` sits in column 0 —
        # nested braces are indented and won't match `\n}`).
        _m = _re.search(r"window\.PULSE_STATE\s*=\s*(\{.*?\n\})\s*;", _prev_js, _re.S)
        if _m:
            # goalHit is a list of {id, date} (list form keeps campaign ids from
            # being camelCased by the JS serializer).
            for _e in ((_json.loads(_m.group(1)) or {}).get("goalHit") or []):
                if _e.get("id") and _e.get("date"):
                    _prior_goal_hit[_e["id"]] = _e["date"]
    except Exception:  # noqa: BLE001 — first run / unreadable → start fresh
        pass
    goal_hit_state: dict[str, str] = {}   # rebuilt this run, emitted for the next

    cfg = yaml.safe_load(args.config.read_text())

    # Measure Studio source mode. "csv" = the API connection has ended; Measure
    # data comes from per-campaign exports (sources.measure_studio). A campaign
    # that still lists legacy API group ids but has no export file yet is
    # FROZEN: its last-published card / episodes / per-post table are carried
    # forward from the previous data.js and tagged "Measure data as of <date>".
    csv_mode = str(cfg.get("measure_studio_mode", "api")).strip().lower() == "csv"
    frozen_ms: dict[str, bool] = {}
    try:
        prev_js_text = Path(args.output).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        prev_js_text = ""

    # Filter campaigns based on --only / --exclude flags. --only takes precedence.
    if args.only:
        keep = {x.strip() for x in args.only.split(",") if x.strip()}
        cfg["campaigns"] = [c for c in cfg["campaigns"] if c["id"] in keep]
    elif args.exclude:
        drop = {x.strip() for x in args.exclude.split(",") if x.strip()}
        cfg["campaigns"] = [c for c in cfg["campaigns"] if c["id"] not in drop]
    exports_root = REPO_ROOT / cfg.get("exports_root", "tests/fixtures")
    sample = _load_design_sample(REPO_ROOT / "viewer" / "data.sample.js")

    # ---------- Parse ----------
    posts_by_campaign: dict[str, list[NormalizedPost]] = defaultdict(list)
    delivery_by_campaign: dict[str, "object"] = {}   # c_id -> DeliveryLogResult (presenting campaigns)
    parse_warnings: list[str] = []

    _PLATFORM_FROM_KEY = {p.value: p for p in Platform}

    # Try to spin up a Measure Studio API client once, reused across campaigns.
    ms_client = None
    ms_unavailable_cls = None
    try:
        from app.sources.measure_studio_api import (
            MeasureStudioClient,
            MeasureStudioUnavailable,
        )
        ms_unavailable_cls = MeasureStudioUnavailable
        try:
            if csv_mode:
                raise MeasureStudioUnavailable("measure_studio_mode: csv")
            ms_client = MeasureStudioClient.from_env()
        except MeasureStudioUnavailable as e:
            if csv_mode:
                print("  ℹ  Measure Studio: CSV mode — reading Measure exports "
                      "(sources.measure_studio); campaigns without one are frozen.")
            else:
                print(f"  ℹ  Measure Studio API not configured ({e}); CSV mode for any "
                      f"campaign without `measure_studio_group_id`.")
    except ImportError:
        pass  # API module not available; CSV only.

    ms_fetch_errors: list[str] = []
    for c in cfg["campaigns"]:
        c_id = c["id"]
        organic_only = {_PLATFORM_FROM_KEY[k.lower()] for k in c.get("ms_organic_only_for", [])
                        if k.lower() in _PLATFORM_FROM_KEY}
        # Platforms to drop entirely from Measure Studio for this campaign —
        # used when an ad-platform export is the authoritative source for that
        # platform and MS would otherwise double-count the same dark posts
        # (e.g. Sport Clips: TikTok + X come from their exports, not MS).
        ms_exclude = {k.lower() for k in (c.get("ms_exclude_platforms") or [])}

        # ---------- Measure Studio ----------
        # When `measure_studio_group_id(s)` is configured the API IS the
        # source — no silent CSV fallback. The client retries transient
        # 5xx/429 errors up to 5 times internally; if it still fails after
        # that, we surface a loud error and leave the campaign's MS posts
        # out of the refresh entirely. Operator drops a fresh CSV manually
        # and removes the `measure_studio_group_id` line if they want to
        # use the file instead.
        group_ids = c.get("sources", {}).get("measure_studio_group_ids") or []
        single = c.get("sources", {}).get("measure_studio_group_id")
        if single:
            group_ids = [single, *group_ids]
        if csv_mode:
            _ms_files = c.get("sources", {}).get("measure_studio", []) or []
            # Wrapped campaigns are final: always frozen at their last published
            # numbers, even if a Measure file is present. Active campaigns freeze
            # only until their Measure export is uploaded.
            _is_wrapped = str(c.get("lifecycle", "active")).strip().lower() == "wrapped"
            if (group_ids or _ms_files) and (
                _is_wrapped or not any((exports_root / f).exists() for f in _ms_files)
            ):
                frozen_ms[c_id] = True
            group_ids = []   # never call the (ended) API in csv mode

        if group_ids:
            if ms_client is None:
                ms_fetch_errors.append(
                    f"[{c_id}] MS API not configured but `measure_studio_group_id` is set. "
                    f"Add MEASURE_STUDIO_API_TOKEN to .env."
                )
            else:
                try:
                    for gid in group_ids:
                        rows = ms_client.fetch_group(gid)
                        if ms_exclude:
                            rows = [p for p in rows if p.platform.value not in ms_exclude]
                        posts_by_campaign[c_id].extend(rows)
                except Exception as e:  # noqa: BLE001
                    ms_fetch_errors.append(
                        f"[{c_id}] MS API fetch failed after retries: {e}. "
                        f"DATA IS INCOMPLETE for this campaign — re-run, or drop a fresh "
                        f"manual CSV in tests/fixtures/ and comment out `measure_studio_group_id`."
                    )
        else:
            # No API group configured — pure CSV path (still used by campaigns
            # that haven't been migrated to the API yet).
            for ms_file in c.get("sources", {}).get("measure_studio", []) or []:
                path = exports_root / ms_file
                if not path.exists():
                    parse_warnings.append(f"[{c_id}] missing MS file: {path}")
                    continue
                result: ParseResult = parse_ms(str(path), organic_only_for=organic_only)
                if not result.ok:
                    parse_warnings.extend(f"[{c_id}] {path.name}: {e}" for e in result.errors)
                    continue
                # `ms_exclude_dark_for: [facebook]` — drop Measure's dark (paid-only)
                # rows on those platforms when an ad-platform export (e.g. Meta
                # Ads) is the authoritative source for the same ads, so the same
                # dark ad isn't counted twice.
                _dark_ex = {str(k).lower() for k in (c.get("ms_exclude_dark_for") or [])}
                _rows = result.rows
                if _dark_ex:
                    _rows = [p for p in _rows
                             if not (p.boosting is Boosting.DARK
                                     and p.source is Source.MEASURE_STUDIO
                                     and p.platform.value in _dark_ex)]
                # Every row in a per-campaign MS export belongs to that campaign.
                posts_by_campaign[c_id].extend(_rows)

        for gads_file in c.get("sources", {}).get("google_ads_campaign", []) or []:
            path = exports_root / gads_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing Google Ads file: {path}")
                continue
            result = parse_gads_campaign(str(path))
            if result.warnings:
                parse_warnings.extend(f"[{c_id}] {path.name}: {w}" for w in result.warnings)
            posts_by_campaign[c_id].extend(result.rows)

        for yt_file in c.get("sources", {}).get("youtube_paid", []) or []:
            path = exports_root / yt_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing YouTube Paid file: {path}")
                continue
            # Same format as google_ads_campaign export
            result = parse_gads_campaign(str(path))
            if result.warnings:
                parse_warnings.extend(f"[{c_id}] {path.name}: {w}" for w in result.warnings)
            if c.get("yt_ads_use_public_views"):
                apply_yt_public_views(result.rows)
            posts_by_campaign[c_id].extend(result.rows)

        # YouTube Studio content export — organic videos on a channel MS can't
        # connect. One organic YouTube post per video (Thumbnail impressions =
        # organic impressions).
        for yo_file in c.get("sources", {}).get("youtube_organic", []) or []:
            path = exports_root / yo_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing YouTube organic file: {path}")
                continue
            result = parse_youtube_studio(str(path))
            parse_warnings.extend(f"[{c_id}] {path.name}: {m}" for m in (*result.errors, *result.warnings))
            posts_by_campaign[c_id].extend(result.rows)

        # Some Google Ads exports drop the "(shorts)" tag from campaign names,
        # so the parser can't tell a Shorts placement from in-feed. A
        # campaign-level `youtube_paid_shorts` keyword list lets the operator
        # mark which Google Ads campaigns are Shorts; force those posts to
        # REELS_SHORTS here (before the YT-paid → MS merge) so their paid spend
        # attaches to the matching Shorts post instead of floating as in-feed.
        _shorts_kw = [str(k).strip().lower() for k in (c.get("youtube_paid_shorts") or []) if str(k).strip()]
        if _shorts_kw:
            for _p in posts_by_campaign[c_id]:
                if _p.source is not Source.GOOGLE_ADS_CAMPAIGN:
                    continue
                _low = (_p.post_title or _p.post_id_native or "").lower()
                if "short" in _low or not any(k in _low for k in _shorts_kw):
                    continue
                # The export dropped the operator's "(shorts)" tag; re-append it
                # so the YT-paid → MS merge (which derives subtype from the name,
                # not post_format) classifies the campaign as Shorts and merges
                # its spend onto the matching Shorts post.
                if _p.post_title:
                    _p.post_title = f"{_p.post_title} (shorts)"
                if _p.post_id_native:
                    _p.post_id_native = f"{_p.post_id_native} (shorts)"

        for x_file in c.get("sources", {}).get("x_ads", []) or []:
            path = exports_root / x_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing X Ads file: {path}")
                continue
            result = parse_x_ads(str(path))
            if not result.ok:
                parse_warnings.extend(f"[{c_id}] {path.name}: {e}" for e in result.errors)
                continue
            posts_by_campaign[c_id].extend(result.rows)

        for meta_file in c.get("sources", {}).get("meta_ads", []) or []:
            path = exports_root / meta_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing Meta Ads file: {path}")
                continue
            result = parse_meta_ads(str(path))
            if not result.ok:
                parse_warnings.extend(f"[{c_id}] {path.name}: {e}" for e in result.errors)
                continue
            result.rows = drop_meta_ads(result.rows, c.get("meta_ads_exclude_ads") or [])
            if c.get("meta_ads_views_from_export"):
                apply_meta_views_column(result.rows)
            if c.get("meta_ads_engagements_from_interactions"):
                apply_meta_interactions_column(result.rows)
            if c.get("meta_ads_engagements_from_reactions"):
                apply_meta_reactions_engagements(result.rows)
            posts_by_campaign[c_id].extend(result.rows)

        # ---------- Manual rows (operator-entered performance) ----------
        # For components whose actuals live in a wrap report rather than an
        # export (e.g. Sport Clips MLB Minute — per-platform totals from the
        # 4/21 report). Each YAML row becomes a dark/paid NormalizedPost:
        #   - title: "MLB Minute Video 1 — Instagram"
        #     platform: instagram          # Platform enum value
        #     format: reels_shorts         # PostFormat value (default reels_shorts)
        #     impressions: 80633
        #     views: 77023                 # optional
        #     clicks: 35                   # optional
        #     spend: 239.17                # optional
        # Frozen ORGANIC rows (a platform Measure no longer connects, e.g. the
        # Snapchat posts after the account was disconnected) add:
        #     boosting: organic            # no paid side; impressions are organic
        #     engagements: 2060            # optional
        #     url / posted_at / post_id    # optional; post_id lets an episode's
        #                                  # manual_posts pin match the row
        for row in c.get("sources", {}).get("manual_rows", []) or []:
            from app.parsers.base import Boosting as _MB, PostFormat as _MPF
            _impr = int(row.get("impressions") or 0)
            _spend = float(row.get("spend") or 0)
            _views = row.get("views")
            _clicks = row.get("clicks")
            _plat = {p.value: p for p in Platform}.get(
                str(row.get("platform", "")).strip().lower(), Platform.UNKNOWN)
            _fmt = {f.value: f for f in _MPF}.get(
                str(row.get("format", "reels_shorts")).strip().lower(), _MPF.OTHER)
            if str(row.get("boosting", "")).strip().lower() == "organic":
                _eng = row.get("engagements")
                _eng = int(_eng) if _eng is not None else None
                _posted = None
                if row.get("posted_at"):
                    try:
                        _posted = datetime.fromisoformat(str(row["posted_at"]))
                    except ValueError:
                        _posted = None
                posts_by_campaign[c_id].append(NormalizedPost(
                    source=Source.MANUAL,
                    platform=_plat,
                    post_id_native=str(row.get("post_id") or f"manual:{c_id}:{row.get('title', '')}"),
                    post_url=row.get("url"),
                    post_title=str(row.get("title") or ""),
                    post_format=_fmt,
                    boosting=_MB.ORGANIC,
                    posted_at=_posted,
                    impressions_total=_impr or None,
                    impressions_organic=_impr or None,
                    views_total=int(_views) if _views is not None else None,
                    views_organic=int(_views) if _views is not None else None,
                    engagements_total=_eng,
                    engagements_organic=_eng,
                    er=(_eng / _impr) if _impr and _eng is not None else None,
                    raw=dict(row),
                ))
                continue
            posts_by_campaign[c_id].append(NormalizedPost(
                source=Source.MANUAL,
                platform=_plat,
                post_id_native=f"manual:{c_id}:{row.get('title', '')}",
                post_title=str(row.get("title") or ""),
                post_format=_fmt,
                boosting=_MB.DARK,
                impressions_total=_impr or None,
                impressions_paid=_impr or None,
                views_total=int(_views) if _views is not None else None,
                views_paid=int(_views) if _views is not None else None,
                clicks_paid=int(_clicks) if _clicks is not None else None,
                ad_spend=_spend or None,
                cpm=(_spend / _impr * 1000) if _impr and _spend else None,
                ctr=(int(_clicks) / _impr) if _impr and _clicks is not None else None,
                raw=dict(row),
            ))

        # ---------- Frozen rows (a finished campaign's final per-post numbers) ----------
        # For a campaign that no longer reads Measure and never will again: each
        # YAML row is a complete post (organic, boosted or dark) carrying the last
        # published figures — optionally corrected, e.g. a placement whose paid
        # totals came from the platform's own export. Goes through the normal
        # rollup, so card / channels / status recompute consistently.
        #   - platform: facebook            # Platform enum value
        #     format: reels_shorts          # PostFormat value (default reels_shorts)
        #     boosting: boosted             # organic | boosted | dark
        #     title / url / post_id / posted_at / account_name
        #     impressions_paid / impressions_organic
        #     views / reach / engagements / spend / clicks / watch_time_min
        #     video_views_100 / video_views_3s
        #     ctr (percent) / cpc — optional overrides of the derived values
        for row in c.get("sources", {}).get("frozen_rows", []) or []:
            from app.parsers.base import Boosting as _FB, PostFormat as _FPF
            _plat = {p.value: p for p in Platform}.get(
                str(row.get("platform", "")).strip().lower(), Platform.UNKNOWN)
            _fmt = {f.value: f for f in _FPF}.get(
                str(row.get("format", "reels_shorts")).strip().lower(), _FPF.OTHER)
            _boost = {b.value: b for b in _FB}.get(
                str(row.get("boosting", "organic")).strip().lower(), _FB.UNKNOWN)
            _ip = int(row.get("impressions_paid") or 0)
            _io = int(row.get("impressions_organic") or 0)
            _impr = _ip + _io
            _spend = float(row.get("spend") or 0)
            _eng = row.get("engagements")
            _eng = int(_eng) if _eng is not None else None
            _views = row.get("views")
            _views = int(_views) if _views is not None else None
            _clicks = row.get("clicks")
            _clicks = int(_clicks) if _clicks is not None else None
            _posted = None
            if row.get("posted_at"):
                try:
                    _posted = datetime.fromisoformat(str(row["posted_at"]))
                except ValueError:
                    _posted = None
            posts_by_campaign[c_id].append(NormalizedPost(
                source=Source.MANUAL,
                platform=_plat,
                post_id_native=str(row.get("post_id") or f"frozen:{c_id}:{row.get('title', '')}"),
                post_url=row.get("url"),
                account_name=row.get("account_name"),
                post_title=str(row.get("title") or ""),
                post_format=_fmt,
                boosting=_boost,
                posted_at=_posted,
                impressions_total=_impr or None,
                impressions_paid=_ip or None,
                impressions_organic=_io or None,
                views_total=_views,
                views_organic=_views if _boost is _FB.ORGANIC else None,
                views_paid=_views if _boost in (_FB.BOOSTED, _FB.DARK) else None,
                reach_total=int(row["reach"]) if row.get("reach") is not None else None,
                engagements_total=_eng,
                engagements_organic=_eng if _boost is _FB.ORGANIC else None,
                engagements_paid=_eng if _boost in (_FB.BOOSTED, _FB.DARK) else None,
                er=(_eng / _impr * 100) if _impr and _eng is not None else None,
                watch_time_min=float(row["watch_time_min"]) if row.get("watch_time_min") is not None else None,
                ad_spend=_spend or None,
                cpm=(_spend / _ip * 1000) if _ip and _spend else None,
                cpc=(float(row["cpc"]) if row.get("cpc") is not None
                     else (_spend / _clicks) if _clicks and _spend else None),
                ctr=(float(row["ctr"]) / 100 if row.get("ctr") is not None   # row ctr is a percent
                     else (_clicks / _ip) if _ip and _clicks is not None else None),
                clicks_paid=_clicks,
                video_views_p100_paid=int(row["video_views_100"]) if row.get("video_views_100") is not None else None,
                video_views_3s_paid=int(row["video_views_3s"]) if row.get("video_views_3s") is not None else None,
                raw=dict(row),
            ))

        # Delivery-log source (presenting-partner campaigns). Each row is a
        # placement; only copilot_tagged rows count toward delivery. Tagged rows
        # become MANUAL posts so the campaign total/budget roll up normally; the
        # full result is kept for the per-channel pacing + tag-compliance step.
        for dl_file in c.get("sources", {}).get("delivery_log", []) or []:
            path = exports_root / dl_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing delivery log: {path}")
                continue
            dl = parse_delivery_log(str(path))
            parse_warnings.extend(f"[{c_id}] {w}" for w in dl.warnings)
            delivery_by_campaign[c_id] = dl
            from app.parsers.base import Boosting as _DB
            # Channels flagged `in_total: false` still render as tracked cards
            # (fed from the delivery rows), but are kept out of the campaign's
            # delivered total — e.g. Copilot "In-Show Audio Ads", deliberately
            # separate from the impressions/listens goals.
            _excl_total = {b["label"] for b in (c.get("channel_targets") or [])
                           if b.get("in_total") is False}
            for r in dl.tagged_rows:
                if r.channel in _excl_total:
                    continue
                posts_by_campaign[c_id].append(NormalizedPost(
                    source=Source.MANUAL,
                    platform=Platform.UNKNOWN,
                    post_id_native=f"delivery:{c_id}:{r.episode_id}:{r.channel}:{r.post_url or r.impressions}",
                    post_title=f"{r.channel} — {r.episode_id}",
                    boosting=_DB.DARK if r.paid_spend_usd else _DB.ORGANIC,
                    impressions_total=r.delivered or None,
                    impressions_paid=r.delivered if r.paid_spend_usd else None,
                    ad_spend=r.paid_spend_usd or None,
                    post_groups=[r.channel],
                    raw=r.raw,
                ))

        # Megaphone Custom report (per-episode downloads+streams). Feeds the
        # "Megaphone Listens" channel directly from the host export — one
        # DeliveryRow per in-window episode + one "(back catalog)" aggregate for
        # pre-window episodes' in-flight listens (DAI read runs catalog-wide).
        # Supersedes any hand-kept "Megaphone Listens" rows in the delivery log.
        for cr_file in c.get("sources", {}).get("megaphone_custom_report", []) or []:
            path = exports_root / cr_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing Megaphone custom report: {path}")
                continue
            cr = parse_custom_report(str(path))
            parse_warnings.extend(f"[{c_id}] {w}" for w in cr.warnings)
            mg_cfg = c.get("megaphone", {}) or {}
            podcast_title = mg_cfg.get("podcast_title") or "Front Office Sports Today"
            dai_only = bool(mg_cfg.get("dai_only", True))
            cr_rows = custom_report_delivery_rows(
                cr, podcast_title, c.get("flight_start"), dai_only=dai_only,
            )
            if not cr_rows:
                parse_warnings.append(
                    f"[{c_id}] custom report {path.name}: no rows for podcast "
                    f"{podcast_title!r} (dai_only={dai_only})"
                )
                continue
            # Merge into the campaign's delivery result, replacing any existing
            # Megaphone Listens rows so the custom report is the single source.
            dl = delivery_by_campaign.get(c_id)
            if dl is None:
                dl = _DeliveryLogResult(rows=[])
                delivery_by_campaign[c_id] = dl
            # These rows come straight from the uploaded report, so "last updated" = its upload date.
            _cr_date = _source_kind_dates({"sources": {"x": [cr_file]}}, exports_root).get("x", "")
            for r in cr_rows:
                if _cr_date and not r.updated_at:
                    r.updated_at = _cr_date
            dl.rows = [r for r in dl.rows
                       if r.channel not in ("Megaphone Listens", "Back Catalog")] + cr_rows
            from app.parsers.base import Boosting as _CB
            for r in cr_rows:
                posts_by_campaign[c_id].append(NormalizedPost(
                    source=Source.MANUAL,
                    platform=Platform.UNKNOWN,
                    post_id_native=f"custreport:{c_id}:{r.episode_id}:{r.channel}",
                    post_title=f"{r.channel} — {r.episode_id}",
                    boosting=_CB.ORGANIC,
                    impressions_total=r.delivered or None,
                    post_groups=[r.channel],
                    raw=r.raw,
                ))

        # GA4 app screen Views → feeds a configured impressions channel
        # (Copilot: "FOS App", the Now & Listen tabs). Dormant unless the
        # campaign defines a `ga4:` block AND a service-account key is present in
        # GA4_SA_JSON / GA4_SA_JSON_FILE (never in config). When live, it
        # supersedes the hand-kept FOS App delivery-log row.
        ga4_cfg = c.get("ga4") or {}
        if ga4_cfg.get("property_id") and ga4_cfg.get("screens"):
            from app.parsers.ga4 import fetch_screen_views, to_delivery_row
            ga4_res = fetch_screen_views(
                str(ga4_cfg["property_id"]), list(ga4_cfg["screens"]),
                str(c.get("flight_start") or "2020-01-01"), "today",
                dimension=ga4_cfg.get("dimension", "unifiedScreenName"),
            )
            if ga4_res.warnings:
                parse_warnings.extend(f"[{c_id}] GA4: {w}" for w in ga4_res.warnings)
            # Only supersede the manual row once GA4 actually returned data; a
            # creds/auth warning leaves any manually entered FOS App row intact.
            if ga4_res.ok:
                _chan = ga4_cfg.get("channel", "FOS App")
                dl = delivery_by_campaign.get(c_id)
                if dl is None:
                    dl = _DeliveryLogResult(rows=[])
                    delivery_by_campaign[c_id] = dl
                dl.rows = [r for r in dl.rows if r.channel != _chan] + [to_delivery_row(ga4_res, _chan)]
                from app.parsers.base import Boosting as _GB
                posts_by_campaign[c_id].append(NormalizedPost(
                    source=Source.MANUAL, platform=Platform.UNKNOWN,
                    post_id_native=f"ga4:{c_id}:{_chan}",
                    post_title=f"{_chan} — GA4 screen views",
                    boosting=_GB.ORGANIC, impressions_total=ga4_res.total or None,
                    post_groups=[_chan],
                    raw={"source": "ga4", "per_screen": ga4_res.per_screen},
                ))

        for tt_file in c.get("sources", {}).get("tiktok_ads", []) or []:
            path = exports_root / tt_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing TikTok Ads file: {path}")
                continue
            result = parse_tiktok_ads(str(path))
            if not result.ok:
                parse_warnings.extend(f"[{c_id}] {path.name}: {e}" for e in result.errors)
                continue
            if result.warnings:
                parse_warnings.extend(f"[{c_id}] {path.name}: {w}" for w in result.warnings)
            posts_by_campaign[c_id].extend(result.rows)

        for li_file in c.get("sources", {}).get("linkedin_ads", []) or []:
            path = exports_root / li_file
            if not path.exists():
                parse_warnings.append(f"[{c_id}] missing LinkedIn Ads file: {path}")
                continue
            result = parse_linkedin_ads(str(path))
            if not result.ok:
                parse_warnings.extend(f"[{c_id}] {path.name}: {e}" for e in result.errors)
                continue
            posts_by_campaign[c_id].extend(result.rows)

        # ---------- Apply ad_title_overrides ----------
        # Substring-match: each generic export name like
        # "US Bank_NFL Draft_The Come Up_Video 1 (IG)" picks up its mapping
        # via the "US Bank_NFL Draft_The Come Up_Video 1" key, so both (IG)
        # and (FB) variants get the same friendly title.
        title_overrides = c.get("ad_title_overrides") or {}
        if title_overrides:
            for p in posts_by_campaign[c_id]:
                if not p.post_title:
                    continue
                for needle, friendly in title_overrides.items():
                    if needle in p.post_title:
                        p.post_title = friendly
                        break

        # ---------- Merge paid-source spend into MS performance posts ----------
        # Same idea for X and YouTube: Measure Studio is the authoritative source
        # for per-post performance (impressions, engagements, organic/paid split,
        # plus the descriptive post title). The ad-platform exports (X Ads,
        # Google Ads YT Paid) supply spend.
        #
        # For each ad row, find the matching MS post by impressions_paid value
        # (exact match first, then closest within ±5%), copy the spend over,
        # then drop the ad row. Posts show as a single row in the per-episode
        # table using MS's descriptive title. Unmatched ad rows (true dark
        # posts MS can't see) stay as their own row.
        # `ms_zero_organic_for: [youtube]` — every post on these platforms was run as a
        # dark ad, so Measure's "organic" views / impressions / engagements on them are not real
        # organic (they'd be added on top of the ad platform's own public views).
        # Keep the Measure rows for identity (title / url / date) but zero that share.
        _zero_org = {str(k).lower() for k in (c.get("ms_zero_organic_for") or [])}
        if _zero_org:
            for _p in posts_by_campaign[c_id]:
                if _p.source is Source.MEASURE_STUDIO and _p.platform.value in _zero_org:
                    for _f in ("views_total", "views_organic", "impressions_total", "impressions_organic",
                               "engagements_total", "engagements_organic"):
                        if getattr(_p, _f, None):
                            setattr(_p, _f, 0)

        # ---------- Operator-defined post merges ----------
        # `merge_posts` combines several MS posts into one display post — e.g.
        # Sport Clips runs the same dark TikTok creative as 3 ad variants that
        # MS reports as 3 separate posts. Stats are summed, identity comes from
        # the first listed id, and the configured title replaces the post text.
        #   merge_posts:
        #     - ids: [111, 222, 333]
        #       title: "Off the Pitch Video 1 — TikTok"
        for spec in c.get("merge_posts") or []:
            _order = {str(x): i for i, x in enumerate(spec.get("ids") or [])}
            _ids = set(_order)
            if not _ids:
                continue
            # Keep the listed order so the first id supplies the identity
            # (platform, url, account) as documented above.
            bucket = sorted(
                (p for p in posts_by_campaign[c_id] if str(p.post_id_native) in _ids),
                key=lambda p: _order[str(p.post_id_native)],
            )
            if len(bucket) < 2:
                continue
            rest = [p for p in posts_by_campaign[c_id] if str(p.post_id_native) not in _ids]
            base = bucket[0]
            def _sum(attr):
                vals = [getattr(p, attr) or 0 for p in bucket]
                if attr == "views_total":
                    # A dark Facebook ad has only "Views - Paid" (no Total column),
                    # so without this its views vanish when folded into another post.
                    vals = [(p.views_total if p.views_total is not None else (p.views_paid or 0))
                            for p in bucket]
                    return sum(vals) if any(v for v in vals) else None
                if attr in ("impressions_total", "impressions_paid", "impressions_organic"):
                    # Facebook ad copies can come through with views only (no
                    # impressions / spend); Facebook views == impressions, so
                    # use the matching views stat rather than dropping them.
                    _vf = {"impressions_total": ("views_total", "views_paid"),
                           "impressions_paid": ("views_paid",),
                           "impressions_organic": ("views_organic",)}[attr]
                    vals = []
                    for p in bucket:
                        v = getattr(p, attr)
                        if v is None and p.platform == Platform.FACEBOOK:
                            v = next((getattr(p, f) for f in _vf if getattr(p, f)), None)
                        if v is None and attr == "impressions_total":
                            # paid-only row (Google Ads): total = paid + organic
                            v = (p.impressions_paid or 0) + (p.impressions_organic or 0)
                        vals.append(v or 0)
                    return sum(vals) if any(vals) else None
                if attr in ("engagements_total", "reach_total"):
                    # A paid-only row (Google Ads) fills only the *_paid side. When folded in
                    # with a row that has a total, fall back to its paid figure rather than
                    # letting it vanish from the sum.
                    _pf = attr.replace("_total", "_paid")
                    vals = [(getattr(p, attr) if getattr(p, attr) is not None else (getattr(p, _pf) or 0))
                            for p in bucket]
                    return sum(vals) if any(vals) else None
                return sum(vals) if any(getattr(p, attr) is not None for p in bucket) else None
            for attr in ("impressions_total", "impressions_paid", "impressions_organic",
                         "views_total", "views_paid", "views_organic",
                         "reach_total", "reach_paid", "reach_organic",
                         "engagements_total", "engagements_paid", "engagements_organic",
                         "clicks_paid", "link_clicks_paid", "ad_spend",
                         "video_views_p100_paid", "video_views_3s_paid"):
                setattr(base, attr, _sum(attr))
            if spec.get("title"):
                base.post_title = str(spec["title"])
            base.posted_at = min((p.posted_at for p in bucket if p.posted_at), default=base.posted_at)
            base.er = ((base.engagements_total / base.impressions_total)
                       if base.engagements_total and base.impressions_total else None)
            base.cpm = ((base.ad_spend / base.impressions_paid * 1000)
                        if base.ad_spend and base.impressions_paid else None)
            base.post_groups = sorted({g for p in bucket for g in (p.post_groups or [])})
            posts_by_campaign[c_id] = rest + [base]

        # `meta_ads_top_up: <post id>` — the campaign's Meta Ads export is a
        # campaign-level total (no per-placement split) for ONE boosted post.
        # Measure only sees the placements it can attribute to a post (IG + dark
        # FB); Meta also bills "uncategorized" placements (Audience Network,
        # Messenger, …). Rather than show the Meta row as its own post (double
        # count), lift that post's paid spend / impressions / reach up to Meta's
        # totals. Never lowers a number: Meta only adds what Measure is missing.
        # `meta_ads_top_up_map: {<post id>: [ad-name needle, ...]}` does the same for several
        # posts: each post is topped up from only the Meta rows whose ad name contains one of
        # its needles (case-insensitive); the matched rows are folded in, not shown separately.
        # Meta rows matching no needle stay as their own rows.
        _topup_jobs = []
        if c.get("meta_ads_top_up"):
            _topup_jobs.append((c.get("meta_ads_top_up"), None))
        for _tid, _needles in (c.get("meta_ads_top_up_map") or {}).items():
            _topup_jobs.append((_tid, [str(n).lower() for n in (_needles or [])]))
        for _topup_id, _needles in _topup_jobs:
            _meta_rows = [p for p in posts_by_campaign[c_id] if p.source == Source.META_ADS
                          and (_needles is None
                               or any(n in str(p.post_title or "").lower() for n in _needles))]
            _tgt = next((p for p in posts_by_campaign[c_id]
                         if str(p.post_id_native) == str(_topup_id)
                         and p.source != Source.META_ADS), None)
            if _meta_rows and _tgt is not None:
                _fold = {id(r) for r in _meta_rows}
                posts_by_campaign[c_id] = [p for p in posts_by_campaign[c_id]
                                           if id(p) not in _fold]
                def _msum(attr):
                    return sum(getattr(r, attr) or 0 for r in _meta_rows)
                _d_spend = _msum("ad_spend") - (_tgt.ad_spend or 0)
                _d_impr = _msum("impressions_paid") - (_tgt.impressions_paid or 0)
                if _d_spend > 0:
                    _tgt.ad_spend = (_tgt.ad_spend or 0) + _d_spend
                if _d_impr > 0:
                    _tgt.impressions_paid = (_tgt.impressions_paid or 0) + _d_impr
                    _tgt.impressions_total = (_tgt.impressions_total or 0) + _d_impr
                _m_reach = _msum("reach_paid")
                if _m_reach > (_tgt.reach_paid or 0):
                    _tgt.reach_total = (_tgt.reach_total or 0) + (_m_reach - (_tgt.reach_paid or 0))
                    _tgt.reach_paid = _m_reach
                _m_clicks = _msum("link_clicks_paid")
                if _m_clicks > (_tgt.link_clicks_paid or 0):
                    _tgt.link_clicks_paid = _m_clicks
                _tgt.er = ((_tgt.engagements_total / _tgt.impressions_total)
                           if _tgt.engagements_total and _tgt.impressions_total else None)
                _tgt.cpm = ((_tgt.ad_spend / _tgt.impressions_paid * 1000)
                            if _tgt.ad_spend and _tgt.impressions_paid else None)
            elif _meta_rows:
                parse_warnings.append(
                    f"[{c_id}] meta_ads_top_up: post {_topup_id} not found; Meta rows left as-is")

        # Account-name overrides: relabel a post's displayed account (e.g. a
        # paid TikTok that Measure attributes to a shared ad account "fostonight"
        # but actually ran from @fos main). Case-insensitive match on the current
        # account name.
        _acct_overrides = {
            str(k).strip().lower(): str(v)
            for k, v in (c.get("account_overrides") or {}).items()
        }
        if _acct_overrides:
            for _p in posts_by_campaign[c_id]:
                _an = (getattr(_p, "account_name", None) or "").strip().lower()
                if _an in _acct_overrides:
                    _p.account_name = _acct_overrides[_an]

        # Metric fills: a post whose Measure row came back with no metrics (e.g. one
        # published from a secondary account Measure can't read) gets organic numbers
        # from the config: `post_metric_fills: {<post id>: {impressions, views, engagements}}`.
        for _pid, _vals in (c.get("post_metric_fills") or {}).items():
            _hit = [_p for _p in posts_by_campaign[c_id]
                    if str(_p.post_id_native or "") == str(_pid)]
            if not _hit:
                parse_warnings.append(f"[{c_id}] post_metric_fills: post {_pid} not found")
                continue
            _impr = int(_vals.get("impressions") or 0)
            _views = _vals.get("views")
            _eng = _vals.get("engagements")
            for _p in _hit:
                _p.impressions_total = _p.impressions_organic = _impr or None
                _p.impressions_paid = None
                if _views is not None:
                    _p.views_total = _p.views_organic = int(_views)
                if _eng is not None:
                    _p.engagements_total = _p.engagements_organic = int(_eng)
                _p.er = (int(_eng) / _impr) if _impr and _eng is not None else None

        x_pairings = c.get("x_ads_pairings") or {}
        posts_by_campaign[c_id] = _merge_x_ads_spend_into_ms(
            posts_by_campaign[c_id], manual_pairings=x_pairings,
            use_ms_organic_split=bool(c.get("x_use_ms_organic_split")),
        )
        posts_by_campaign[c_id] = _merge_youtube_paid_spend_into_ms(
            posts_by_campaign[c_id],
            pair_by_sort=bool(c.get("yt_paired_by_sort")),
            manual_pairings=c.get("yt_ads_pairings") or {},
            keep_ms_spend_if_unpaired=csv_mode,
            shorts_from_measure=bool(c.get("yt_shorts_from_measure")),
        )
        # LinkedIn Ads CSV may overlap with an MS-API LinkedIn dark post. MS
        # gives the post's organic-side view count + URN; the LI Ads CSV gives
        # the paid spend MS can't see. Merge them so the dashboard shows one row.
        posts_by_campaign[c_id] = _merge_linkedin_ads_into_ms(posts_by_campaign[c_id])
        # Facebook surfaces the organic post and its dark-ad promotion as two
        # SEPARATE post IDs (the dark ad has its own platform_id since FB ads
        # don't appear on the page feed). MS reports them as two rows — one
        # paid-only, one organic-only — sharing the same copy + page. Pair
        # them so the dashboard reads as a single organic+boosted row.
        posts_by_campaign[c_id] = _merge_facebook_organic_paid_pairs(posts_by_campaign[c_id])

    # ---------- Cross-group manual_posts re-merge ----------
    # The cross-group manual_posts fetch above ran AFTER the per-campaign
    # merge passes for X/YT/LinkedIn/FB, so any cross-group MS post that
    # arrived (e.g. Heineken's YT Short pulled from the main FOS YT channel
    # rather than MS group 7587) never had a chance to pair with its GAds
    # row. Re-run the YT merge for any campaign that gained a YT post in
    # the cross-group step.
    #
    # Note: the cross-group fetch itself happens earlier in the per-campaign
    # loop section below this comment in the original ordering — moved up
    # here so it can re-feed the merge step. See `cross_group_added` below.
    # ---------- Cross-group manual_posts (early) ----------
    cross_group_added: dict[str, list[NormalizedPost]] = {}
    pinned_ms_added: dict[str, list[NormalizedPost]] = {}
    if ms_client is not None:
        # Platform hints by native-ID shape — speeds up the per-account scan.
        import re as _re
        def _platform_hint(pid: str) -> Platform | None:
            # LinkedIn URNs are the one id the MS query index doesn't match
            # (they resolve via URL, not platform_id), so they hit the account
            # scan — hint LinkedIn so that scan stays narrow.
            if pid.startswith("urn:li:"):
                return Platform.LINKEDIN
            # YT video IDs are 11 chars of [A-Za-z0-9_-].
            if _re.fullmatch(r"[A-Za-z0-9_-]{11}", pid):
                return Platform.YOUTUBE
            return None  # let the lookup scan all accounts as a fallback

        for c in cfg["campaigns"]:
            c_id = c["id"]
            existing_native_ids = {
                str(p.post_id_native) for p in posts_by_campaign.get(c_id, [])
                if p.post_id_native
            }
            added_here: list[NormalizedPost] = []
            # Campaign-level pins: MS posts that belong to the campaign but aren't
            # in its MS group (e.g. a YouTube channel connected to MS after the
            # group was built). Fetched by native id, then merged with any
            # matching YouTube Studio export row (see below).
            _ms_have = {
                str(p.post_id_native) for p in posts_by_campaign.get(c_id, [])
                if p.post_id_native and p.source is Source.MEASURE_STUDIO
            }
            for pinned in ((c.get("sources") or {}).get("measure_studio_post_ids") or []):
                pinned_str = str(pinned)
                # Only an MS-sourced post counts as "already loaded" — an
                # export row carries the same video id but is not the MS twin.
                if pinned_str in _ms_have:
                    continue
                found = ms_client.find_post_by_native_id(
                    pinned_str, platform_hint=_platform_hint(pinned_str))
                if found is not None:
                    posts_by_campaign[c_id].append(found)
                    existing_native_ids.add(pinned_str)
                    pinned_ms_added.setdefault(c_id, []).append(found)
                else:
                    parse_warnings.append(
                        f"[{c_id}] measure_studio_post_ids: {pinned_str} not found in Measure Studio")
            for ep in c.get("episodes", []) or []:
                for pinned in (ep.get("manual_posts") or []):
                    pinned_str = str(pinned)
                    if pinned_str in existing_native_ids:
                        continue
                    hint = _platform_hint(pinned_str)
                    found = ms_client.find_post_by_native_id(pinned_str, platform_hint=hint)
                    if found is not None:
                        posts_by_campaign[c_id].append(found)
                        existing_native_ids.add(pinned_str)
                        added_here.append(found)
                    # If still not found, the attribute_posts_to_episodes step
                    # will silently skip — that's fine; the unattributed-posts
                    # warning at the end of refresh surfaces any drift.
            if added_here:
                cross_group_added[c_id] = added_here

    # Re-run platform-specific merges for any campaign that gained a cross-
    # group post, so the new MS post can pair with its already-loaded ad-
    # platform counterpart (e.g. Heineken: cross-group YT Short ↔ Heineken
    # GAds row).
    for c_id, added in cross_group_added.items():
        platforms_added = {p.platform for p in added}
        c_cfg = next((c for c in cfg["campaigns"] if c["id"] == c_id), None)
        if c_cfg is None:
            continue
        if Platform.YOUTUBE in platforms_added:
            posts_by_campaign[c_id] = _merge_youtube_paid_spend_into_ms(
                posts_by_campaign[c_id],
                pair_by_sort=bool(c_cfg.get("yt_paired_by_sort")),
                manual_pairings=c_cfg.get("yt_ads_pairings") or {},
                keep_ms_spend_if_unpaired=csv_mode,
                shorts_from_measure=bool(c_cfg.get("yt_shorts_from_measure")),
            )
        if Platform.LINKEDIN in platforms_added:
            posts_by_campaign[c_id] = _merge_linkedin_ads_into_ms(posts_by_campaign[c_id])
        if Platform.FACEBOOK in platforms_added:
            posts_by_campaign[c_id] = _merge_facebook_organic_paid_pairs(posts_by_campaign[c_id])

    # YouTube Studio export ↔ Measure: once a channel is connected to MS, each
    # export row has an MS twin. Fold the export into it (MS wins; the export
    # only fills what MS can't report, mainly thumbnail impressions) so the
    # video isn't counted twice. Export rows with no MS twin stay as-is.
    for c_id in list(posts_by_campaign):
        posts_by_campaign[c_id] = _merge_youtube_organic_export_into_ms(posts_by_campaign[c_id])

    # ---------- Campaign-level exclude ----------
    # Drop posts matching a campaign's `exclude` keyword list from the campaign
    # entirely — totals, per-post table, and episode rollups alike. Used to keep
    # stray campaigns out (e.g. Spectrum's X "Branded article Promo"). Applied
    # after all sources, merges, and cross-group pins are assembled, and matches
    # against post title + native id (case-insensitive substring).
    for c in cfg["campaigns"]:
        _ex = [str(x).strip().lower() for x in (c.get("exclude") or []) if str(x).strip()]
        if not _ex:
            continue
        _cid = c["id"]
        _before = posts_by_campaign.get(_cid, [])
        _kept = [
            p for p in _before
            if not any(
                k in f"{getattr(p, 'post_title', None) or ''} {getattr(p, 'post_id_native', None) or ''}".lower()
                for k in _ex
            )
        ]
        if len(_kept) != len(_before):
            posts_by_campaign[_cid] = _kept
            parse_warnings.append(
                f"[{_cid}] excluded {len(_before) - len(_kept)} post(s) via campaign exclude {c.get('exclude')}"
            )

    # Per-video YouTube organic-impressions overrides (thumbnail impressions from
    # YouTube Studio; MS can't report these reliably). Keyed by video ID, so it
    # applies to whichever campaign owns the post — safe to run everywhere.
    # Applied BEFORE the campaign rollups so the card's delivered impressions
    # match the episode rollups and per-post tables (which all use the corrected
    # numbers); it used to run after, leaving the card short by the override delta.
    yt_organic_overrides = _load_youtube_organic_overrides(
        REPO_ROOT / "config" / "youtube_organic_impressions.csv"
    )
    for _posts in posts_by_campaign.values():
        _apply_youtube_organic_overrides(_posts, yt_organic_overrides)

    # ---------- Campaign rollups (with sample fallback for empty campaigns) ----------
    campaigns: list[CampaignSummary] = []
    for c in cfg["campaigns"]:
      try:
        cc = CampaignConfig(
            id=c["id"], partner=c["partner"], series=c["series"],
            # series_italic / lead_format are cosmetic — default them so a
            # campaign added via the dashboard (which may omit them) never
            # crashes the whole refresh. series_italic falls back to the last
            # word of the series (matches the hand-authored convention).
            series_italic=c.get("series_italic") or (c.get("series", "").split() or [""])[-1],
            type=c.get("type", "social"),
            flight_start=c.get("flight_start"), flight_end=c.get("flight_end"),
            impression_goal=int(c.get("impression_goal") or 0),
            budget_goal=float(c.get("budget_goal") or 0),
            color=c.get("color", "ft-1"), lead_format=c.get("lead_format", ""),
            blurb=c.get("blurb", ""),
            benchmark_category=c.get("benchmark_category", ""),
            lifecycle=c.get("lifecycle", "active"),
            goal_split_full_ep=c.get("goal_split_full_ep"),
            goal_split_cutdowns=c.get("goal_split_cutdowns"),
            brandx_objective=c.get("brandx_objective", ""),
            brandx_secondary_objective=c.get("brandx_secondary_objective", ""),
            paid_only=bool(c.get("paid_only", False)),
            paid_only_post_ids=[str(x) for x in (c.get("paid_only_post_ids") or [])],
            paid_only_keep_yt_views=bool(c.get("paid_only_keep_yt_views", False)),
            flight_tbd=bool(c.get("flight_tbd", False)),
            pace_override=str(c.get("pace_override", "") or ""),
            goal_metric=str(c.get("goal_metric", "impressions") or "impressions"),
            views_goal=int(c.get("views_goal") or 0),
            goal_exclude_post_ids=[str(x) for x in (c.get("goal_exclude_post_ids") or [])],
            # Match keywords of any component flagged `added_value: true` —
            # excluded from the campaign's goal-delivered totals (still shown
            # in the component cards + per-post table).
            # Group-defined added-value components contribute their group IDs
            # (precise); keyword-defined ones contribute their match keywords.
            added_value_match=[
                kw
                for ep in (c.get("episodes") or [])
                if ep.get("added_value") and not ep.get("group_ids")
                for kw in (ep.get("match") or [])
            ],
            added_value_groups=[
                int(g)
                for ep in (c.get("episodes") or [])
                if ep.get("added_value")
                for g in (ep.get("group_ids") or [])
            ],
            budget_includes_added_value=bool(c.get("budget_includes_added_value", False)),
            posts_exclude_preroll=bool(c.get("posts_exclude_preroll", False)),
        )
        ms_ts, exports_ts = _campaign_last_updated(c, exports_root)
        posts = posts_by_campaign.get(cc.id, [])
        if posts:
            summary = rollup_campaign(cc, posts, today=today)
            summary.last_updated_ms = ms_ts
            summary.last_updated_exports = exports_ts
            # Attach per-campaign channels + top posts + auto-generated callouts
            summary.channels = per_campaign_channels(
                posts, keep_small_infeed=str(c.get("goal_metric") or "").lower() == "views")
            partners_one = {cc.id: cc.partner}
            summary.top_posts = top_posts_by_er({cc.id: posts}, partners_one, n=10)
            summary.top_posts_organic = top_posts_by_organic_reach({cc.id: posts}, partners_one, n=10)
            # Record/carry the first date this campaign crossed its goal, then
            # decide whether the goal-hit milestone is still "fresh" enough to
            # surface (within GOAL_WIN_DAYS). Campaigns below goal drop out of
            # state, so the timer resets if delivery later dips and re-crosses.
            _goal_fresh = True
            if summary.impressions.goal and summary.impressions.delivered >= summary.impressions.goal:
                _hit = _prior_goal_hit.get(cc.id) or today.isoformat()
                goal_hit_state[cc.id] = _hit
                try:
                    _goal_fresh = (today - date.fromisoformat(_hit)).days <= GOAL_WIN_DAYS
                except (ValueError, TypeError):
                    _goal_fresh = True
            summary.callouts = compute_campaign_callouts(
                summary,
                summary.channels,
                summary.top_posts,
                today=today,
                organic_by_design_for=set(c.get("organic_by_design_for") or []),
                goal_milestone_fresh=_goal_fresh,
            )
            campaigns.append(summary)
        else:
            _sample_summary = _sample_campaign_or_compute(cc, sample, today)
            _sample_summary.last_updated_ms = ms_ts
            _sample_summary.last_updated_exports = exports_ts
            campaigns.append(_sample_summary)
      except Exception as e:
        # A single malformed campaign (e.g. one just added via the dashboard
        # with a missing/typo'd field) must NEVER blank the whole dashboard.
        # Skip it with a loud warning and keep everyone else's data flowing.
        parse_warnings.append(
            f"[{c.get('id', '??')}] SKIPPED — campaign config error: {type(e).__name__}: {e}"
        )

    # ---------- Cross-campaign ----------
    partners = {c.id: c.partner for c in campaigns}
    top_er = top_posts_by_er(dict(posts_by_campaign), partners, n=8)
    top_org = top_posts_by_organic_reach(dict(posts_by_campaign), partners, n=6)
    hero = hero_post_from_top(top_er)
    channels = channel_rollups(dict(posts_by_campaign))

    # ---------- Static from config + aggregated signals ----------
    sources = [DataSource(name=s["name"], date=s["date"], stale=bool(s.get("stale"))) for s in cfg.get("sources", [])]

    # Pulse Check signals: aggregate the highest-impact WIN/OPPORTUNITY/WATCH from
    # per-campaign callouts. Falls back to YAML-defined signals if no callouts computed.
    aggregated = aggregate_portfolio_signals(campaigns)
    if aggregated:
        signals = aggregated
    else:
        signals = [Signal(kind=s["kind"], title=s["title"], body=s["body"]) for s in cfg.get("signals", [])]

    # ---------- Passthrough from design sample ----------
    ub_components = sample.get("UB_COMPONENTS", [])

    # ---------- Episode rollups ----------
    # Compute per-campaign episodes from real posts using user-defined episode rules.
    # Falls back to design sample for campaigns we can't compute.
    sample_episodes = sample.get("EPISODES_BY_CAMPAIGN", {})
    episodes_by_campaign: dict[str, list] = {}
    for c in cfg["campaigns"]:
        c_id = c["id"]
        ep_defs = [
            EpisodeDef(
                id=e["id"], n=e["n"], title=e["title"], date=e.get("date", ""),
                match=e.get("match", []), exclude=e.get("exclude", []),
                all_match=e.get("all_match", False),
                group_ids=[int(g) for g in (e.get("group_ids") or [])],
                group_names=[str(g) for g in (e.get("group_names") or [])],
                impression_goal=e.get("impression_goal"),
                budget_goal=e.get("budget_goal"),
                manual_posts=[str(p) for p in (e.get("manual_posts") or [])],
                yt_organic_impressions=e.get("yt_organic_impressions"),
            )
            for e in c.get("episodes", []) or []
        ]
        posts = posts_by_campaign.get(c_id, [])
        # Apply per-video YouTube organic overrides before attribution so episode
        # rollups and per-post tables both see the corrected numbers.
        _apply_youtube_organic_overrides(posts, yt_organic_overrides)
        # A pacing component can claim posts directly by native id
        # (`pacing_components[].post_ids`) without being an episode: those posts
        # feed only that component's card and are kept out of episode attribution
        # (so they don't add an episode row or inflate another episode).
        _comp_pids = {str(x) for b in (c.get("pacing_components") or [])
                      for x in (b.get("post_ids") or [])}
        if ep_defs and posts:
            attributed = attribute_posts_to_episodes(
                [p for p in posts if str(p.post_id_native) not in _comp_pids], ep_defs)
            # Apply hardcoded YT organic-impressions overrides to the in-feed
            # long-form video in each episode. These are pulled from YouTube
            # Studio directly because MS / GAds don't surface a reliable
            # organic-impressions count for YT long-form posts.
            for ep in ep_defs:
                _apply_yt_organic_override(ep, attributed.get(ep.id, []))
            computed = [rollup_episode(ep, attributed[ep.id]) for ep in ep_defs]
            real_episodes = [e for e in computed if e]
            episodes_by_campaign[c_id] = real_episodes
            # Reflect live episode count on the campaign card
            for summary in campaigns:
                if summary.id == c_id:
                    summary.episodes = len(real_episodes)
                    break

            # Pacing-by-component buckets: aggregate episode delivery into the
            # configured buckets and track each vs its own impression goal.
            pc_cfg = c.get("pacing_components") or []
            if pc_cfg:
                delivered_by_ep = {
                    ep.id: int((comp or {}).get("total", {}).get("impr", 0))
                    for ep, comp in zip(ep_defs, computed)
                }
                buckets = []
                for b in pc_cfg:
                    _bp = {str(x) for x in (b.get("post_ids") or [])}
                    _direct = [p for p in posts if str(p.post_id_native) in _bp] if _bp else []
                    _metric = str(b.get("metric") or "impressions").lower()
                    _content = str(b.get("content") or "").lower()
                    if _metric == "views" or _content:
                        # Post-level component: its goal is in VIEWS and/or it takes
                        # only the full-episode or only the cutdown posts of its
                        # episode(s) (`content: full_episode | cutdowns`), so it
                        # can't use the episode's whole-total number.
                        _cposts = []
                        for eid in (b.get("episode_ids") or []):
                            for p in attributed.get(eid, []):
                                if _content == "full_episode" and not _is_full_episode_content(p):
                                    continue
                                if _content == "cutdowns" and _is_full_episode_content(p):
                                    continue
                                _cposts.append(p)
                        _cposts += [p for p in _direct if p not in _cposts]
                        if _metric == "views":
                            # Long-form views already include pre-roll ad views.
                            delivered = max(0, sum(_pick_views(p) for p in _cposts)
                                            - _yt_preroll_views_to_subtract(_cposts))
                        else:
                            delivered = sum(int(_pick_impressions(p) or 0) for p in _cposts)
                    else:
                        delivered = sum(delivered_by_ep.get(eid, 0) for eid in (b.get("episode_ids") or []))
                        delivered += sum(int(_pick_impressions(p) or 0) for p in _direct)
                    _goal = b.get("views_goal") if _metric == "views" else b.get("impression_goal")
                    _bucket = {
                        "label": b["label"],
                        "metric": _metric,
                        "impressions": {"delivered": int(delivered), "goal": int(_goal or 0)},
                    }
                    if _direct:
                        _bucket["posts"] = len(_direct)
                        # Per-post rows for the dashboard's component post table
                        # (these posts have no episode row to expand).
                        _synth = EpisodeDef(id="_comp", n="", title=b["label"], date="",
                                            match=[], exclude=[])
                        _ru = rollup_episode(_synth, _direct)
                        if _ru:
                            _bucket["postRows"] = _ru.get("posts") or []
                    buckets.append(_bucket)
                for summary in campaigns:
                    if summary.id == c_id:
                        summary.pacing_components = buckets
                        break
        elif ep_defs:
            # Episodes/components configured but no posts yet (a pre-seeded shell
            # like a just-launched State Street). Still emit the component cards
            # at 0 delivered so they render as placeholders until posts land.
            episodes_by_campaign[c_id] = []
            pc_cfg = c.get("pacing_components") or []
            if pc_cfg:
                buckets = [{
                    "label": b["label"],
                    "metric": str(b.get("metric") or "impressions").lower(),
                    "impressions": {"delivered": 0, "goal": int(
                        (b.get("views_goal") if str(b.get("metric") or "").lower() == "views"
                         else b.get("impression_goal")) or 0)},
                } for b in pc_cfg]
                for summary in campaigns:
                    if summary.id == c_id:
                        summary.pacing_components = buckets
                        break
        elif c.get("channel_targets"):
            # Presenting-partner campaign (e.g. Microsoft Copilot). No episodes —
            # pace each channel target against the delivery log's tagged rows.
            episodes_by_campaign[c_id] = []
            dl = delivery_by_campaign.get(c_id)
            delivered_by_channel: dict[str, int] = {}
            eng_by_channel: dict[str, int] = {}     # engagements per channel (for the report rollup)
            count_by_channel: dict[str, int] = {}   # placements (posts) / episodes per channel
            updated_by_channel: dict[str, str] = {}  # latest refresh date (ISO) per channel
            _kind_dates = _source_kind_dates(c, exports_root)
            tagged = total = 0
            if dl is not None:
                for r in dl.tagged_rows:
                    delivered_by_channel[r.channel] = delivered_by_channel.get(r.channel, 0) + r.delivered
                    eng_by_channel[r.channel] = eng_by_channel.get(r.channel, 0) + int(getattr(r, "engagements", 0) or 0)
                    # Track the most recent refresh date among rows that actually
                    # carry data (a blank scaffold shouldn't count as "updated").
                    if (r.delivered or r.paid_spend_usd) and r.updated_at:
                        prev = updated_by_channel.get(r.channel, "")
                        if r.updated_at > prev:
                            updated_by_channel[r.channel] = r.updated_at
                    # Most rows are one placement/episode; an aggregate row (e.g.
                    # the back-catalog roll-up) carries its real episode_count.
                    _inc = int(r.raw.get("episode_count", 1)) if isinstance(r.raw, dict) else 1
                    # Per-episode rows (ep-YYYY-MM-DD) only count once they've
                    # aired (have delivery) — seeded future-episode placeholders
                    # shouldn't inflate the episode count or the avg listens/ep.
                    if str(r.episode_id).startswith("ep-") and not r.delivered:
                        _inc = 0
                    count_by_channel[r.channel] = count_by_channel.get(r.channel, 0) + _inc
                tagged = len(dl.tagged_rows)
                total = len(dl.rows)

            # Measure Studio promo posts (the social/impressions side) feed the
            # channel cards by platform. Only posts with a known platform are
            # bucketed — the MANUAL delivery-log / custom-report rows are
            # platform UNKNOWN, so they aren't double-counted here. Config
            # discipline: a channel is fed by EITHER an MS group OR delivery-log
            # rows, not both.
            _labels = {b["label"] for b in c["channel_targets"]}
            _plat_to_channel = {
                Platform.X: "X",
                Platform.LINKEDIN: "LinkedIn",
                Platform.INSTAGRAM: "IG Stories",
                Platform.THREADS: "Threads",
                Platform.FACEBOOK: "Other",
                Platform.YOUTUBE: "Other",
                Platform.TIKTOK: "Other",
                Platform.SNAPCHAT: "Other",
                Platform.THREADS: "Threads",
            }
            # Per-campaign override: `channel_platform_map: {facebook: Threads}`
            # routes a platform's posts to a different channel card (e.g. the
            # Facebook placements of the Threads ads).
            for _k, _v in (c.get("channel_platform_map") or {}).items():
                try:
                    _plat_to_channel[Platform(str(_k).lower())] = str(_v)
                except ValueError:
                    parse_warnings.append(f"[{c_id}] channel_platform_map: unknown platform {_k!r}")
            for p in posts_by_campaign.get(c_id, []):
                if p.platform == Platform.UNKNOWN:
                    continue
                ch = _plat_to_channel.get(p.platform, "Other")
                if ch not in _labels:
                    ch = "Other" if "Other" in _labels else ch
                delivered_by_channel[ch] = delivered_by_channel.get(ch, 0) + int(p.impressions_total or 0)
                eng_by_channel[ch] = eng_by_channel.get(ch, 0) + int(p.engagements_total or 0)
                count_by_channel[ch] = count_by_channel.get(ch, 0) + 1
                _pdate = str(getattr(p, "posted_at", "") or "")[:10]
                if _pdate and _pdate > updated_by_channel.get(ch, ""):
                    updated_by_channel[ch] = _pdate
                # The data is as fresh as its newest export, not its newest post: a Measure /
                # ad-platform upload re-pulls every post's numbers even when nothing new posted.
                for _k in ("measure_studio",) + _PLATFORM_SOURCE_KINDS.get(p.platform, ()):
                    _fd = _kind_dates.get(_k, "")
                    if _fd and _fd > updated_by_channel.get(ch, ""):
                        updated_by_channel[ch] = _fd
                tagged += 1
                total += 1
            buckets = [{
                "label": b["label"],
                "group": b.get("group", "impressions"),
                # Optional display rollup: several channel_targets sharing the same
                # `card` value are merged into one card in the viewer (e.g. the
                # Copilot "Megaphone" card = Megaphone Listens + Paid Promo + Back
                # Catalog). The underlying buckets stay separate in the data so the
                # campaign total and back-catalog tracking are unaffected.
                "card": b.get("card"),
                # Routes a bucket to a dedicated hero tile (e.g. "audio" = the
                # In-Show Audio Ads tile) and keeps it out of the channel grid,
                # while still counting toward the blended campaign total.
                "kpi": b.get("kpi"),
                # False → tracked but excluded from the campaign total (shown so
                # the card can label itself "separate from goals" vs "counts toward total").
                "in_total": b.get("in_total", True) is not False,
                "posts": int(count_by_channel.get(b["label"], 0)),
                # Freshness: when this channel's number was last entered, and how
                # many days stale vs the build date (viewer turns the note red at 3+).
                "last_updated": updated_by_channel.get(b["label"]) or None,
                "stale_days": ((today - date.fromisoformat(updated_by_channel[b["label"]])).days
                               if updated_by_channel.get(b["label"]) else None),
                "impressions": {"delivered": int(delivered_by_channel.get(b["label"], 0)),
                                "goal": int(b.get("impression_goal", 0))},
            } for b in c["channel_targets"]]

            # Client-reporting rollup: group channels into the AM's "placement"
            # rows (config `report_placements`). Each row sums impressions +
            # engagements over its channels; ER shows only where show_engagement
            # is set (and engagement data exists), matching the AM's table.
            report_rows = []
            ep_count = int(count_by_channel.get("Megaphone Listens", 0))
            for rp in (c.get("report_placements") or []):
                chans = rp.get("channels") or []
                impr = sum(int(delivered_by_channel.get(ch, 0)) for ch in chans)
                eng = sum(int(eng_by_channel.get(ch, 0)) for ch in chans)
                mode = rp.get("count_mode", "posts")
                if mode == "episodes":
                    cnt = ep_count
                elif mode == "dynamic":
                    cnt = None
                else:
                    cnt = sum(int(count_by_channel.get(ch, 0)) for ch in chans)
                show_eng = bool(rp.get("show_engagement")) and eng > 0
                report_rows.append({
                    "placement": rp.get("placement", ""),
                    "channels_label": rp.get("channels_label", ""),
                    "metric": rp.get("metric", "Impression"),
                    "count": cnt,
                    "count_mode": mode,
                    "impressions": int(impr),
                    "engagements": int(eng) if show_eng else None,
                    "er": round(eng / impr * 100, 2) if (show_eng and impr) else None,
                })

            for summary in campaigns:
                if summary.id == c_id:
                    summary.pacing_components = buckets
                    summary.report_placements = report_rows
                    # Copilot-tag compliance: % of placements tagged (100% target).
                    summary.tag_compliance_pct = round(tagged / total * 100, 1) if total else None
                    summary.placements = tagged
                    break
        else:
            # Fallback: use sample (E*TRADE has Kim Ng/Repole/Osborne placeholders in design)
            episodes_by_campaign[c_id] = sample_episodes.get(c_id, [])
            # If using sample episodes (e.g., US Bank), reflect that count on the card too
            for summary in campaigns:
                if summary.id == c_id and episodes_by_campaign[c_id]:
                    summary.episodes = len(episodes_by_campaign[c_id])
                    break

    # Fallback hero / top posts from sample if we computed nothing real
    if not top_er:
        sample_top = sample.get("TOP_POSTS", [])
        sample_hero = sample.get("HERO_POST")
        sample_org = sample.get("TOP_POSTS_ORGANIC", [])
    else:
        sample_top = None
        sample_hero = None
        sample_org = None

    # Per-post breakdown for SOCIAL campaigns (post-by-post table instead of
    # episode rollups). Content campaigns get this data inside each episode
    # via rollup_episode's `posts` field.
    from app.compute.episodes import _display_platform as _disp_plat
    from app.parsers.google_ads_campaign import youtube_subtype_from_post
    from app.parsers import Platform as _Plat, PostFormat as _PF, Source as _Src, Boosting as _Boost

    def _post_rows_for(posts_list, ep_defs_order=None, preroll_per_episode=False, preroll_pairings=None):
        """Build display rows for one campaign's posts.

        For social campaigns with both MS-organic and Google-Ads-paid coverage of
        the same content (e.g. Spectrum NASCAR DITL — boosted on YT, also showing
        up in MS YT Shorts organic data), we merge the two into a single
        "organic + boosted" row using:
          • MS's title (more descriptive than the GAds campaign name)
          • GAds's paid impressions / spend
          • MS's organic impressions
          • Combined eng (different metrics by source, but that's the totalshown)
        Pairing heuristic: within each YT subtype, pair MS rows (boosting=BOOSTED)
        with GAds rows by sorted-by-impressions index. Works cleanly when the
        number of GAds campaigns matches the number of MS boosted videos on that
        subtype (the common case for social campaigns).
        """
        # Component ordering: when the campaign defines episodes/components,
        # attribute each post and stamp its component index so the table groups
        # MLB Minute first, then Off the Pitch, etc. (YAML order). Posts that
        # match no component sort last.
        ep_rank: dict[int, int] = {}
        ep_id_of: dict[int, str] = {}     # post → matched episode/component id (Content Calendar deliverable link)
        if ep_defs_order:
            _rank_of = {e.id: i for i, e in enumerate(ep_defs_order)}
            for ep_id, ep_posts in attribute_posts_to_episodes(posts_list, ep_defs_order).items():
                for p in ep_posts:
                    ep_rank[id(p)] = _rank_of.get(ep_id, 998)
                    ep_id_of[id(p)] = ep_id

        rows = []
        for p in posts_list:
            if p.platform is _Plat.YOUTUBE:
                if p.source is _Src.GOOGLE_ADS_CAMPAIGN:
                    sub = youtube_subtype_from_post(p)
                    plat_key = ("youtube_preroll" if sub == "in-stream"
                                else "youtube_shorts" if sub == "shorts"
                                else "youtube_infeed")
                else:
                    plat_key = "youtube_shorts" if p.post_format is _PF.REELS_SHORTS else "youtube_infeed"
            elif p.platform is _Plat.INSTAGRAM and p.post_format is _PF.STORY:
                plat_key = "instagram_stories"
            else:
                plat_key = p.platform.value
            if plat_key == "unknown":
                continue
            from app.compute.rollup import _pick_impressions as _pi, _pick_views as _pi_views
            impr = _pi(p) or 0
            paid = p.impressions_paid or p.views_paid or 0
            # No views_organic fallback on YouTube / X / LinkedIn — on those
            # platforms views_organic is video plays, not impressions, and
            # mislabels the Organic Impressions column. Same guard as the
            # equivalent rule in episodes.py + rollup.per_campaign_channels.
            if p.platform in (_Plat.YOUTUBE, _Plat.X, _Plat.LINKEDIN):
                organic = p.impressions_organic or p.reach_organic or 0
            else:
                organic = p.impressions_organic or p.views_organic or p.reach_organic or 0
            if organic == 0 and impr > paid:
                organic = impr - paid
            eng_paid_p = p.engagements_paid or 0
            eng_tot_p = p.engagements_total or eng_paid_p or 0
            er_pct = round((eng_tot_p / impr * 100) if impr else 0.0, 2)
            # Only treat as "paid" when there's actual paid delivery (impressions
            # or spend). A BOOSTED/DARK tag with 0 paid metrics is effectively
            # organic — paused/cancelled boost or scheduled-but-not-running.
            has_paid = paid > 0 or (p.ad_spend or 0) > 0
            # See episodes.py — YT-aware organic signal. MS's broken organic-
            # impressions math collapses to None for paid YT Shorts, but
            # `organic_views` stays positive. Treat any positive organic
            # field (views, engagements, reach) as proof of organic activity.
            has_org = (
                organic > 0
                or (p.views_organic or 0) > 0
                or (p.engagements_organic or 0) > 0
                or (p.reach_organic or 0) > 0
                or p.boosting is _Boost.ORGANIC
                or not has_paid
            )
            dist = ("organic+boosted" if has_paid and has_org
                    else "paid" if has_paid
                    else "organic")
            # BrandX-specific fields. Pulled even on social campaigns so the
            # data is available everywhere — JSX picks which columns to show
            # based on campaign type. None for posts where MS doesn't report them.
            clicks = p.clicks_paid if p.clicks_paid is not None else p.link_clicks_paid
            # CTR / CPC: prefer MS-reported, else compute. MS sometimes gives
            # ctr as a fraction (0.001327) and sometimes as a percent (1.33%);
            # normalize to percent for display.
            ctr_val = p.ctr
            if ctr_val is None and impr and clicks:
                ctr_val = (clicks / impr) * 100
            elif ctr_val is not None and ctr_val < 1:
                # Looks like a fraction — convert to percent
                ctr_val = ctr_val * 100
            cpc_val = p.cpc
            if cpc_val is None and clicks and (p.ad_spend or 0) > 0:
                cpc_val = (p.ad_spend or 0) / clicks
            cpm_val = p.cpm
            if cpm_val is None and paid and (p.ad_spend or 0) > 0:
                cpm_val = (p.ad_spend or 0) / paid * 1000

            rows.append({
                "title":    (p.post_title or p.post_description or "")[:120].replace("\n", " "),
                "platform": _disp_plat(plat_key),
                # Friendly account/page name from MS (e.g. "Front Office
                # Sports" vs "Front Office Sports Today"). Lets the per-post
                # UI label which page posted when multiple FOS pages share
                # the same campaign copy.
                "accountName": p.account_name,
                "distKind": dist,
                "impr":     int(impr),
                "paidImpr": int(paid),
                "orgImpr":  int(organic),
                "views":    int(_pi_views(p)),
                "reach":    int(p.reach_total or p.reach_paid or 0),
                "eng":      int(eng_tot_p),
                "er":       er_pct,
                "spend":    round(p.ad_spend or 0, 2),
                "watchTimeMin": round(p.watch_time_min, 1) if p.watch_time_min is not None else None,
                "clicks":   int(clicks) if clicks is not None else None,
                "ctr":      round(ctr_val, 2) if ctr_val is not None else None,
                "cpc":      round(cpc_val, 2) if cpc_val is not None else None,
                "cpm":      round(cpm_val, 2) if cpm_val is not None else None,
                "videoViews100Pct": int(p.video_views_p100_paid) if p.video_views_p100_paid is not None else None,
                "videoViews3s":   int(p.video_views_3s_paid) if p.video_views_3s_paid is not None else None,
                "url":      p.post_url,
                "postedAt": p.posted_at.isoformat() if p.posted_at else None,
                # Episode / component this post was attributed to (None when it matched none).
                # Lets the Content Calendar group a post under its deliverable.
                "epId":     ep_id_of.get(id(p)),
                # Internal hints used only by the merge pass below; removed before emit.
                "_source":  p.source.value,
                "_plat_key": plat_key,
                "_boost":   p.boosting.value if p.boosting else None,
                "_ep_rank": ep_rank.get(id(p), 999),
            })

        # ---- Merge MS-organic + GAds-paid for the same underlying post ----
        # Pair them up within each YT subtype, sorted by impressions descending,
        # so the biggest MS post merges with the biggest GAds campaign.
        for subtype in ("youtube_shorts", "youtube_infeed", "youtube_preroll"):
            ms_boosted = [r for r in rows
                          if r["_plat_key"] == subtype
                          and r["_source"] == "measure_studio"
                          and r["_boost"] in ("boosted", "dark")]
            gads = [r for r in rows
                    if r["_plat_key"] == subtype
                    and r["_source"] == "google_ads_campaign"]
            # Sort both by impressions desc; merge index-by-index.
            ms_boosted.sort(key=lambda r: r["impr"], reverse=True)
            gads.sort(key=lambda r: r["impr"], reverse=True)
            for ms_row, gads_row in zip(ms_boosted, gads):
                # MS row absorbs GAds paid metrics; GAds row gets removed.
                ms_row["paidImpr"] = int(gads_row["paidImpr"] or gads_row["impr"])
                ms_row["impr"]     = int((ms_row["orgImpr"] or 0) + ms_row["paidImpr"])
                ms_row["eng"]      = int((ms_row["eng"] or 0) + (gads_row["eng"] or 0))
                ms_row["spend"]    = round((ms_row["spend"] or 0) + (gads_row["spend"] or 0), 2)
                ms_row["distKind"] = "organic+boosted"
                ms_row["er"]       = round((ms_row["eng"] / ms_row["impr"] * 100) if ms_row["impr"] else 0.0, 2)
                # mark gads_row for removal
                gads_row["_drop"] = True

        rows = [r for r in rows if not r.get("_drop")]
        # Strip internal-only keys before emit
        for r in rows:
            for k in ("_source", "_plat_key", "_boost"):
                r.pop(k, None)

        # YouTube per-post view subtraction. MS reports the in-feed asset's
        # view count as the total plays of that underlying video, which
        # INCLUDES plays surfaced as pre-rolls. The GAds pre-roll row is its
        # own line, so the in-feed row's view count needs the pre-roll subset
        # subtracted off — otherwise the per-post table double-counts plays.
        # Same logic that runs at the episode and campaign-channel aggregates.
        # With `yt_preroll_views_per_episode` (campaign key) each pre-roll comes off the
        # in-feed row of its OWN episode. The default pools every pre-roll and takes it off
        # the biggest in-feed row, which overstates one episode's row and understates (or
        # zeroes) another's when a campaign has several episodes with their own pre-rolls.
        def _subtract_preroll(preroll_rows, infeed_rows):
            total = sum((r.get("views") or 0) for r in preroll_rows)
            # Only when the in-feed side is at least as big as the pre-roll —
            # otherwise Measure's count can't include those plays (see
            # rollup._yt_preroll_views_to_subtract) and the row would floor to 0.
            if not total or sum((r.get("views") or 0) for r in infeed_rows) < total:
                return
            remaining = total
            for r in sorted(infeed_rows, key=lambda r: -(r.get("views") or 0)):
                sub = min(remaining, r.get("views") or 0)
                r["views"] = (r.get("views") or 0) - sub
                remaining -= sub
                if remaining <= 0:
                    break

        _pre = [r for r in rows if r.get("platform") == "YouTube Pre-roll"]
        _inf = [r for r in rows if r.get("platform") == "YouTube In-feed"]
        # `yt_preroll_pairings: {<needle in the pre-roll campaign name>: <YouTube video id>}`
        # pins a pre-roll to ITS video's in-feed row, so two episodes in the same series
        # each lose only their own pre-roll plays. Pairs that can't be honoured (video
        # not found, or its in-feed count is smaller than the pre-roll) fall through
        # to the pooled / per-episode logic below.
        _pairs = {str(k).lower(): str(v) for k, v in (preroll_pairings or {}).items()}
        if _pairs:
            for _pr in list(_pre):
                _t = (_pr.get("title") or "").lower()
                _vid = next((v for k, v in _pairs.items() if k in _t), None)
                _tgt = next((r for r in _inf if _vid and _vid in (r.get("url") or "")), None)
                if _tgt is not None and (_tgt.get("views") or 0) >= (_pr.get("views") or 0):
                    _tgt["views"] = (_tgt.get("views") or 0) - (_pr.get("views") or 0)
                    _pre.remove(_pr)
        if preroll_per_episode:
            for _ep in {r.get("epId") for r in _pre}:
                _subtract_preroll([r for r in _pre if r.get("epId") == _ep],
                                  _inf if _ep is None else [r for r in _inf if r.get("epId") == _ep])
        else:
            _subtract_preroll(_pre, _inf)

        # YT In-feed + Pre-roll on top, then everything else by post date asc
        # (campaign rollout sequence). Mirrors the episode-level sort.
        _FAR_FUTURE = "9999-12-31T00:00:00"
        def _sort_key(r):
            name = r.get("platform", "")
            date = r.get("postedAt") or _FAR_FUTURE
            if name == "YouTube In-feed":
                return (0, 0, date)
            if name == "YouTube Pre-roll":
                return (0, 1, date)
            return (1, 0, date, -r["impr"])
        # Component index leads the sort (MLB Minute before Off the Pitch, etc.);
        # within a component, the platform/date ordering above applies.
        rows.sort(key=lambda r: (r.get("_ep_rank", 999),) + _sort_key(r))
        for r in rows:
            r.pop("_ep_rank", None)
        return rows

    posts_by_campaign_display: dict[str, list] = {}
    for c in cfg["campaigns"]:
        # Social + BrandX campaigns are post-driven (no episode rollup);
        # surface per-post rows so the campaign page can render its table.
        # Content campaigns get it too — the page shows the flat post table when
        # a content campaign has no episode breakdown (e.g. Microsoft, State Farm).
        if c["type"] in ("social", "brandx", "content", "presenting"):
            _ep_order = [
                EpisodeDef(
                    id=e["id"], n=e["n"], title=e["title"], date=e.get("date", ""),
                    match=e.get("match", []), exclude=e.get("exclude", []),
                    all_match=e.get("all_match", False),
                    group_ids=[int(g) for g in (e.get("group_ids") or [])],
                    group_names=[str(g) for g in (e.get("group_names") or [])],
                    manual_posts=[str(x) for x in (e.get("manual_posts") or [])],
                )
                for e in (c.get("episodes") or [])
            ]
            posts_by_campaign_display[c["id"]] = _post_rows_for(
                posts_by_campaign.get(c["id"], []), ep_defs_order=_ep_order or None,
                preroll_per_episode=bool(c.get("yt_preroll_views_per_episode", False)),
                preroll_pairings=c.get("yt_preroll_pairings") or None)
            # The YT Shorts MS + Google Ads merge forces "organic+boosted";
            # honour paid_only_post_ids so those rows read as paid only.
            _po_ids = [str(x) for x in (c.get("paid_only_post_ids") or [])]
            if _po_ids:
                for _r in posts_by_campaign_display[c["id"]]:
                    if (_r.get("platform") == "YouTube Shorts" and _r.get("paidImpr")
                            and any(i in (_r.get("url") or "") for i in _po_ids)):
                        _r["distKind"] = "paid"
                        _r["orgImpr"] = 0
                        _r["impr"] = _r["paidImpr"]

    # `yt_preroll_views_per_episode`: the table rows now take each episode's pre-roll off its
    # own in-feed row, so make the campaign headline + In-feed channel views match the rows
    # (the campaign rollup pools every episode's pre-roll, which can differ by an episode
    # whose in-feed count is smaller than its pre-roll).
    _per_ep_cfg = {c["id"] for c in cfg["campaigns"] if c.get("yt_preroll_views_per_episode")}
    for _s in campaigns:
        if _s.id not in _per_ep_cfg or _s.id not in posts_by_campaign_display:
            continue
        _rows = posts_by_campaign_display[_s.id]
        _s.views = int(sum((r.get("views") or 0) for r in _rows))
        for _ch in (_s.channels or []):
            if _ch.name == "YouTube In-feed":
                _ch.views = int(sum((r.get("views") or 0) for r in _rows
                                    if r.get("platform") == "YouTube In-feed"))

    # Data archive manifest — one row per source file actually loaded, for the
    # Data Archive page. Audit trail of what's flowing into the dashboard.
    data_archive = _build_data_archive(cfg, exports_root, posts_by_campaign, today)

    # Average CPM by channel (active campaigns only, YT subtype-split)
    cpm_channels, cpm_blend = portfolio_cpm_by_channel(dict(posts_by_campaign), campaigns)

    payload = PulsePayload(
        campaigns=campaigns,
        top_posts=top_er or sample_top or [],
        hero_post=hero or sample_hero,
        top_posts_organic=top_org or sample_org or [],
        channels=channels,
        sources=sources,
        signals=signals,
        episodes_by_campaign=episodes_by_campaign,
        ub_components=ub_components,
        data_archive=data_archive,
        posts_by_campaign=posts_by_campaign_display,
        portfolio_cpm_by_channel=cpm_channels,
        portfolio_cpm_blend=cpm_blend,
    )
    frozen_report = _carry_forward_frozen(payload, set(frozen_ms), prev_js_text, today) if frozen_ms else []

    # ---------- Benchmarks (optional) ----------
    benchmarks_data = None
    bench_csv = REPO_ROOT / "config" / "social_benchmarks.csv"
    if bench_csv.exists():
        try:
            from app.compute.benchmarks import parse_benchmarks_csv
            benchmarks_data = parse_benchmarks_csv(bench_csv)
        except Exception as e:
            parse_warnings.append(f"benchmarks CSV: {e}")

    # Live benchmarks: the normalized, filterable model (video/static,
    # custom/franchise, paid/organic+boosted) imported from the cleaned FOS
    # Social Benchmarks workbook. Nested under `live` so legacy CSV tables and
    # the new dashboard both render from window.BENCHMARKS_DATA.
    live_campaigns_csv = REPO_ROOT / "config" / "benchmarks_campaigns.csv"
    live_platforms_csv = REPO_ROOT / "config" / "benchmarks_platforms.csv"
    if live_campaigns_csv.exists():
        try:
            from app.compute.benchmarks import compute_live_benchmarks
            # `benchmark_names` on a campaign (config/campaigns.yaml) links the
            # matching Benchmarks-tab rows to that campaign's page.
            _bm_links = {
                str(n).strip(): c["id"]
                for c in cfg["campaigns"]
                for n in (c.get("benchmark_names") or [])
            }
            live = compute_live_benchmarks(live_campaigns_csv, live_platforms_csv,
                                           campaign_links=_bm_links)
            if benchmarks_data is None:
                benchmarks_data = {}
            benchmarks_data["live"] = live
        except Exception as e:
            parse_warnings.append(f"live benchmarks: {e}")

    # Paid-social benchmarks (BrandX + Dark Posts + In-Feed/Boosted): CPM/CTR/VCR
    # weighted by impressions. A second family alongside the ER benchmarks.
    paid_brandx_csv = REPO_ROOT / "config" / "benchmarks_paid_brandx.csv"
    paid_dist_csv = REPO_ROOT / "config" / "benchmarks_paid_dist.csv"
    if paid_brandx_csv.exists() or paid_dist_csv.exists():
        try:
            from app.compute.benchmarks import compute_paid_benchmarks
            if benchmarks_data is None:
                benchmarks_data = {}
            benchmarks_data["paid"] = compute_paid_benchmarks(paid_brandx_csv, paid_dist_csv)
        except Exception as e:
            parse_warnings.append(f"paid benchmarks: {e}")

    # ---------- Upload targets ----------
    # Per-campaign list of configured file sources, so the dashboard upload
    # form can target the exact filename refresh.py reads (e.g. E*TRADE's file
    # is portfolio_players_x_ads.csv, not etrade_x_ads.csv; ADP has two yt_paid
    # files). Without this the form guessed a name that silently no-ops.
    _FILE_SOURCE_LABELS = {
        "measure_studio": "Measure Studio",
        "youtube_paid":   "Google Ads",
        "youtube_organic": "YouTube Studio",
        "x_ads":          "X Ads",
        "meta_ads":       "Meta Ads",
        "tiktok_ads":     "TikTok Ads",
        "linkedin_ads":   "LinkedIn Ads",
    }
    upload_targets: dict[str, list[dict]] = {}
    _all_referenced: set[str] = set()
    for c in cfg["campaigns"]:
        files: list[dict] = []
        srcs = c.get("sources", {}) or {}
        for key, label in _FILE_SOURCE_LABELS.items():
            for fn in (srcs.get(key) or []):
                files.append({"file": fn, "label": label})
        # CSV mode: a campaign that used to read the Measure API still needs a
        # Measure upload slot on its card. Uploading <id>_ms.csv wires itself into
        # `sources.measure_studio` (netlify upload-csv.js) and un-freezes it.
        if csv_mode and not srcs.get("measure_studio") and (
            srcs.get("measure_studio_group_ids") or srcs.get("measure_studio_group_id")
        ) and str(c.get("lifecycle", "active")).strip().lower() != "wrapped":
            files.insert(0, {"file": f"{c['id']}_ms.csv", "label": "Measure Studio"})
        # Track every filename any campaign reads (across ALL source keys) so we
        # can flag fixture CSVs that no campaign references (orphans).
        for key in ("measure_studio", *_FILE_SOURCE_LABELS.keys(), "google_ads_campaign"):
            for fn in (srcs.get(key) or []):
                _all_referenced.add(str(fn))
        upload_targets[c["id"]] = files

    # ---------- Data Health ----------
    # Fixture CSVs that no campaign reads — usually a dashboard upload that
    # landed under an off-convention name (e.g. "BetMGM_-_Google_Ads_-_7.14.csv")
    # and never got wired. Surfaced so the team can see + fix instead of
    # wondering why an upload "did nothing".
    # Intentionally-unused fixtures we should NOT flag: manual MS CSV fallbacks
    # (API is the live source), catch-all "_other" uploads, and the legacy
    # gads_campaign fallback name. Everything else that no campaign reads is a
    # genuine orphan — usually an ad export that landed off-convention.
    _IGNORE_ORPHAN_SUFFIXES = ("_ms.csv", "_other.csv", "_gads_campaign.csv")
    orphan_files: list[str] = []
    try:
        for f in sorted(exports_root.glob("*.csv")):
            n = f.name
            if n in _all_referenced:
                continue
            if any(n.lower().endswith(s) for s in _IGNORE_ORPHAN_SUFFIXES):
                continue
            orphan_files.append(n)
    except Exception:  # noqa: BLE001
        pass

    # ---------- Measure Studio group directory ----------
    # Bake the list of MS post-groups (id + name) into data.js so the "Add
    # campaign" form can offer a name→id picker — the team picks a group by
    # name and the config gets the numeric group id it actually needs.
    ms_groups: list[dict] = []
    if ms_client is not None:
        try:
            for g in ms_client.list_groups():
                gid = g.get("id")
                name = g.get("name") or g.get("title")
                if gid is not None and name:
                    ms_groups.append({"id": int(gid), "name": str(name)})
            ms_groups.sort(key=lambda x: x["name"].lower())
        except Exception as e:
            parse_warnings.append(f"could not list MS groups for picker: {e}")

    # ---------- Potential double-count detection ----------
    # Uploading an ad export (Meta/TikTok/X/YT) whose posts ALSO live in the
    # campaign's Measure group double-counts them — exactly what happened when a
    # 3M Meta export landed on top of Measure. Flag any campaign where the SAME
    # platform + content appears from BOTH a Measure-sourced post and an
    # unmerged ad-export post (truly-dark posts have no MS twin, so they don't
    # trip this; correctly-merged posts collapse to one Measure-sourced row).
    _AD_EXPORT_SOURCES = {
        Source.META_ADS, Source.TIKTOK_ADS, Source.X_ADS,
        Source.YOUTUBE_PAID, Source.GOOGLE_ADS_CAMPAIGN, Source.LINKEDIN_ADS,
    }
    potential_duplicates: list[str] = []
    for c in cfg["campaigns"]:
        _cid = c["id"]
        _by_key: dict[tuple, list] = defaultdict(list)
        for p in posts_by_campaign.get(_cid, []):
            _txt = (getattr(p, "post_title", None) or getattr(p, "post_description", None) or "").strip().lower()
            if len(_txt) < 12:
                continue  # too little text to match reliably (blank dark posts)
            _plat = getattr(getattr(p, "platform", None), "value", "") or ""
            _by_key[(_plat, _txt[:40])].append(p)
        for (_plat, _t), grp in _by_key.items():
            if len(grp) < 2:
                continue
            _srcs = {getattr(p, "source", None) for p in grp}
            if Source.MEASURE_STUDIO in _srcs and (_srcs & _AD_EXPORT_SOURCES):
                potential_duplicates.append(
                    f"[{_cid}] possible double-count on {_plat}: “{_t[:34]}…” appears from "
                    f"both Measure and an ad export — the upload may be duplicating Measure."
                )

    data_health = {
        "generated_warnings": list(parse_warnings),
        "ms_errors": list(ms_fetch_errors),
        "orphan_files": orphan_files,
        "potential_duplicates": potential_duplicates,
        "frozen_ms": frozen_report,
    }

    # Frozen campaigns can't cross goals this run — keep their prior goal-hit dates
    # so a stale "goal hit" win doesn't re-fire when their export is uploaded.
    for _fid in frozen_ms:
        if _fid in _prior_goal_hit:
            goal_hit_state.setdefault(_fid, _prior_goal_hit[_fid])

    out_path = write_data_js(
        payload, args.output, benchmarks=benchmarks_data,
        upload_targets=upload_targets, ms_groups=ms_groups,
        data_health=data_health,
        content_calendar=build_content_calendar(cfg),
        pulse_state={"goalHit": [{"id": k, "date": v} for k, v in sorted(goal_hit_state.items())]},
    )

    print("=" * 60)
    print(f"  Pulse data refresh — {out_path}")
    print("=" * 60)
    for c in campaigns:
        post_count = len(posts_by_campaign.get(c.id, []))
        delivered = c.impressions.delivered
        if c.id in frozen_ms:
            print(f"  {c.partner:12} {c.series:25} (frozen — no Measure export; last published card kept)")
            continue
        print(
            f"  {c.partner:12} {c.series:25} "
            f"{post_count:>4} posts  "
            f"{int(delivered):>11,} impr  "
            f"({c.elapsed_pct:>5.1f}% elapsed, {c.status})"
        )
    print()
    if parse_warnings:
        print("  Warnings:")
        for w in parse_warnings:
            print(f"    - {w}")

    if ms_fetch_errors:
        # Loud, visually-distinct block at the top of attention. These are
        # NOT just warnings — campaigns are missing MS data and the operator
        # needs to act (re-run or upload fresh CSV).
        print()
        print("  " + "=" * 60)
        print("  ✗  MEASURE STUDIO FETCH ERRORS — DATA INCOMPLETE")
        print("  " + "=" * 60)
        for err in ms_fetch_errors:
            print(f"    ✗ {err}")
        print()

    # ---------- Report unattributed posts per content campaign ----------
    # MS posts that didn't match any episode (and aren't covered by manual_posts).
    # We surface these prominently because the team's mandate is: every MS post
    # must be accounted for.
    unattrib_report: list[tuple[str, list[NormalizedPost]]] = []
    for c in cfg["campaigns"]:
        c_id = c["id"]
        if not c.get("episodes"):
            continue
        posts = posts_by_campaign.get(c_id, [])
        if not posts:
            continue
        # Only check MS-source posts (Google Ads / X Ads don't go through episode attribution
        # the same way — their attribution comes from campaign-name patterns).
        ms_posts = [p for p in posts if p.source.value == "measure_studio"]
        if not ms_posts:
            continue
        ep_defs_for = [
            EpisodeDef(
                id=e["id"], n=e["n"], title=e["title"], date=e.get("date", ""),
                match=e.get("match", []), exclude=e.get("exclude", []),
                all_match=e.get("all_match", False),
                # Keep group-based attribution in sync with the real episode
                # build — without this, group-attributed posts false-flag as
                # unattributed (e.g. Sport Clips' no-text TikTok dark posts).
                group_ids=[int(g) for g in (e.get("group_ids") or [])],
                group_names=[str(g) for g in (e.get("group_names") or [])],
                manual_posts=[str(x) for x in (e.get("manual_posts") or [])],
            )
            for e in c["episodes"]
        ]
        attributed = attribute_posts_to_episodes(ms_posts, ep_defs_for)
        attributed_ids = {p.post_id_native for posts in attributed.values() for p in posts}
        missed = [p for p in ms_posts if p.post_id_native not in attributed_ids]
        if missed:
            unattrib_report.append((c["partner"], missed))

    if unattrib_report:
        print()
        print("  ⚠  Unattributed MS posts (need manual_posts override or new keyword):")
        for partner, missed in unattrib_report:
            print(f"     [{partner}] {len(missed)} post(s):")
            for p in missed:
                title = (p.post_title or p.post_description or "(no text)")[:65].replace("\n", " ")
                print(f"       · post_id={p.post_id_native}  platform={p.platform.value}  url={p.post_url}")
                print(f"         title/desc: \"{title}\"")
    else:
        print()
        print("  ✓ All MS posts attributed to an episode.")

    # ---------- Post-count sanity check ----------
    # Per the spec: dark-only campaigns (On Location, BrandX) have a fixed
    # creative count. If a platform shows more than the expected ceiling
    # something has fan-out problems — usually an ad-platform export that
    # got broken out by daily performance, creating one row per ad-day
    # instead of one row per ad. Flag it loudly so the operator catches it
    # before the dashboard is shared.
    POST_COUNT_CEILINGS: dict[str, dict[str, int]] = {
        # campaign_id → { "platform key": ceiling }. Use lowercase keys.
        "onlocation": {  # 1 FOS Explains full episode + 3 cutdowns per platform = 4.
                          # YT gets extra slots for in-feed + pre-roll variants
                          # on the full episode plus per-cutdown YT Shorts —
                          # 6 total observed in the GAds export.
            "facebook": 4, "instagram": 4, "linkedin": 4,
            "tiktok": 4, "x": 4, "youtube": 6,
        },
    }
    from collections import Counter as _Counter
    sanity_warnings: list[str] = []
    for c in cfg["campaigns"]:
        ceilings = POST_COUNT_CEILINGS.get(c["id"])
        if not ceilings:
            continue
        plat_counts: _Counter = _Counter()
        for p in posts_by_campaign.get(c["id"], []):
            plat_counts[p.platform.value] += 1
        for plat, count in plat_counts.items():
            ceiling = ceilings.get(plat.lower())
            if ceiling is not None and count > ceiling:
                sanity_warnings.append(
                    f"[{c['partner']}] {plat}: {count} posts (expected ≤ {ceiling}). "
                    f"Likely an ad-platform export broken out by daily performance — "
                    f"re-export aggregated by ad, not by day."
                )
    if sanity_warnings:
        print()
        print("  ⚠  Per-platform post-count anomalies:")
        for w in sanity_warnings:
            print(f"     · {w}")

    print(f"\n  Open viewer/index.html to view.")
    # Non-zero exit when MS fetches failed so the shell wrapper (refresh.sh)
    # can skip the rebundle step — better to keep the last-good standalone
    # than to publish a half-empty dashboard.
    return 2 if ms_fetch_errors else 0


def _merge_x_ads_spend_into_ms(
    posts: list[NormalizedPost],
    manual_pairings: dict[str, str] | None = None,
    use_ms_organic_split: bool = False,
) -> list[NormalizedPost]:
    """Pair X Ads posts with their corresponding MS X post and merge spend
    → MS post. Drops matched X Ads posts.

    Matching strategy (in order):
      0. MANUAL pairings from YAML — `x_ads_pairings: {<x_ads_name_substring>: <ms_tweet_id>}`.
         Runs first so explicit overrides always win. Case-insensitive substring match.
      1. EXACT match on `impressions_paid` — handles the common case where MS
         and X Ads report identical paid impression counts.
      2. CLOSEST match within ±5% — handles minor attribution/reporting drift.
      3. Unmatched X Ads rows (true dark posts MS can't see) are kept as own row.

    Spend is added (not replaced) on the MS post.

    `use_ms_organic_split` (campaign key `x_use_ms_organic_split`): MS reports
    each X post's organic side explicitly (`organic_impression_count`, organic
    likes / replies / retweets / profile clicks). When on, a matched X Ads row's
    paid delivery is added on top of that organic baseline instead of being
    backed out of MS's combined total — which lags the X Ads export (organic
    collapses to 0 when the export is fresher than MS) and undercounts paid
    engagements (MS only sees paid likes / replies / profile clicks, not the
    ad-only interactions X Ads counts). Falls back to the old routing when MS
    has no organic fields for the post.
    """
    ms_x = [p for p in posts
            if p.platform == Platform.X
            and p.source == Source.MEASURE_STUDIO]
    x_ads = [p for p in posts if p.source == Source.X_ADS]

    if not ms_x or not x_ads:
        return posts

    drop_ids: set[int] = set()
    matched_ms_ids: set[int] = set()

    # Pre-aggregate X Ads rows that share the SAME tweet URL. Some exports emit
    # one row per ad flight even when several flights boost the same organic
    # tweet (e.g. PFP Donovan Cutdown1 + Cutdown2 both point at tweet …506).
    # Folding is single-shot per MS post, so without this only the first flight
    # merges and the rest are orphaned (their paid impressions + spend vanish).
    # Sum the duplicates into the first row; mark the others for removal.
    def _tweet_id(p):
        return (p.raw or {}).get("_tweet_id") if isinstance(p.raw, dict) else None

    _by_tweet: dict[str, list] = {}
    for xa in x_ads:
        tid = _tweet_id(xa)
        if tid:
            _by_tweet.setdefault(str(tid), []).append(xa)
    for tid, group in _by_tweet.items():
        if len(group) < 2:
            continue
        base = group[0]
        for dup in group[1:]:
            for attr in ("impressions_paid", "impressions_total",
                         "engagements_paid", "engagements_total", "ad_spend",
                         "views_paid"):
                if getattr(dup, attr) is not None:
                    setattr(base, attr, (getattr(base, attr) or 0) + getattr(dup, attr))
            drop_ids.add(id(dup))   # remove the now-folded duplicate from output

    def _fold_x_ads_into_ms(t, xa) -> None:
        """Merge an X Ads campaign row's delivery numbers into MS post `t`.

        Routing is by the MS boosting label, NOT an impressions ratio. Measure
        does not track X paid impression COUNTS (impressions_paid is always 0
        here), but it does know each post's boost STATUS:

        1. MS already has paid (paid>0) — only add X Ads spend, nothing else
           changes. MS captured the breakdown. (Rare for X.)

        2. MS marked the post Boosted/Dark — MS's total already reflects the
           combined (paid + organic) delivery but couldn't break out the paid
           portion. Trust ms_total; derive organic = max(0, total − xa_paid).

        3. MS marked the post Organic (MS only ever saw the organic side; the
           paid boost was invisible to MS). The X Ads paid is ADDITIVE on top:
           total = ms_organic + xa_paid.

        The previous version routed on `ms_total >= xa_paid * 0.7`, which
        misclassified high-organic Organic posts (e.g. a Cuban launch tweet
        with 263K organic vs 99K paid) into case 2 and SUBTRACTED the paid
        instead of adding it. Keying on the boost label fixes that.
        """
        xa_paid = xa.impressions_paid or 0
        xa_eng = xa.engagements_paid or 0
        ms_paid = t.impressions_paid or 0
        ms_total = t.impressions_total or 0
        ms_saw_combined = t.boosting in (Boosting.BOOSTED, Boosting.DARK)

        _stats = ((t.raw or {}).get("stats") or {}) if isinstance(t.raw, dict) else {}
        _ms_org_imp = _stats.get("organic_impression_count")
        if use_ms_organic_split and _ms_org_imp is not None and xa_paid > 0:
            # Organic baseline from MS + paid delivery from X Ads.
            org_imp = int(_ms_org_imp)
            t.impressions_paid = xa_paid
            t.impressions_organic = org_imp
            t.impressions_total = org_imp + xa_paid
            if xa_eng > 0:
                org_eng = sum(int(_stats.get(k) or 0) for k in (
                    "organic_like_count", "organic_reply_count",
                    "organic_retweet_count", "organic_user_profile_clicks",
                    "organic_url_link_clicks", "quotes",
                ))
                # Never drop below MS's own total (likes + replies + RTs +
                # profile clicks, organic AND paid): it's a floor on real
                # engagement, so an implausibly low X Ads figure can't undercut it.
                ms_eng = t.engagements_total or 0
                t.engagements_total = max(org_eng + xa_eng, ms_eng)
                t.engagements_paid = xa_eng
                t.engagements_organic = max(0, t.engagements_total - xa_eng)
            t.er = ((t.engagements_total or 0) / t.impressions_total
                    if t.impressions_total else None)
        elif xa_paid > 0 and not _stats and t.impressions_organic is not None:
            # Measure EXPORT mode: the X Ads export is authoritative for everything
            # paid (delivery, engagements, spend, video starts); Measure supplies the
            # organic side (Views - Organic and, when the template includes them, the
            # organic likes / replies / retweets / clicks).
            t.impressions_paid = xa_paid
            t.impressions_total = (t.impressions_organic or 0) + xa_paid
            if xa_eng > 0:
                t.engagements_paid = xa_eng
                if t.engagements_organic is not None:
                    t.engagements_total = t.engagements_organic + xa_eng
                else:
                    # No organic breakdown in the template: MS's total is the floor.
                    t.engagements_total = max(t.engagements_total or 0, xa_eng)
                    t.engagements_organic = max(0, t.engagements_total - xa_eng)
            if t.impressions_total:
                t.er = (t.engagements_total or 0) / t.impressions_total
        elif ms_paid > 0:
            # Case 1 — MS captured the breakdown. Just add spend.
            # In Measure-export mode MS's X engagements can be far below the X Ads
            # figure (which includes paid link clicks, etc.): use the larger as the
            # floor-correct total and record the paid share.
            # The ad export can be fresher than the Measure export: if X Ads shows
            # more paid delivery than MS captured, take X Ads' paid number.
            if xa_paid > ms_paid:
                t.impressions_total = (t.impressions_total or 0) + (xa_paid - ms_paid)
                t.impressions_paid = xa_paid
            if xa_eng > 0:
                t.engagements_paid = xa_eng
                t.engagements_total = max(t.engagements_total or 0, xa_eng)
                t.engagements_organic = max(0, t.engagements_total - xa_eng)
            if t.impressions_total and (xa_eng > 0 or xa_paid > ms_paid):
                t.er = (t.engagements_total or 0) / t.impressions_total
        elif ms_saw_combined and ms_total > 0 and xa_paid > 0:
            # Case 2 — MS marked it Boosted/Dark, so ms_total already reflects
            # the combined delivery. Trust ms_total; derive organic as gap.
            t.impressions_paid = xa_paid
            t.impressions_organic = max(0, ms_total - xa_paid)
            # impressions_total stays put — MS already had the right combined number.
            # Engagements: MS captured combined eng total too, so back-fill
            # paid from X Ads and derive organic from the gap.
            if xa_eng > 0:
                t.engagements_paid = xa_eng
                ms_eng_total = t.engagements_total or 0
                if ms_eng_total > 0:
                    t.engagements_organic = max(0, ms_eng_total - xa_eng)
                else:
                    t.engagements_total = xa_eng
            if t.impressions_total and t.impressions_total > 0:
                t.er = (t.engagements_total or 0) / t.impressions_total
        elif xa_paid > 0:
            # Case 3 — MS saw only the organic side (or nothing at all). The
            # X Ads boost numbers are additive on top of whatever MS reported.
            ms_org_carry = ms_total  # MS's number is the organic baseline
            t.impressions_paid = xa_paid
            t.impressions_organic = ms_org_carry if ms_org_carry > 0 else None
            t.impressions_total = (ms_org_carry or 0) + xa_paid
            if xa_eng > 0:
                t.engagements_total = (t.engagements_total or 0) + xa_eng
                t.engagements_paid = xa_eng
            if t.impressions_total and t.impressions_total > 0:
                t.er = (t.engagements_total or 0) / t.impressions_total

        t.ad_spend = (t.ad_spend or 0) + (xa.ad_spend or 0)

        # Paid video views. Measure reports only the organic plays for X
        # (`views` == `organic_views`, `promoted_views` is empty), so the X Ads
        # export's video views are additive on top of MS's count.
        xa_views = xa.views_paid or 0
        if xa_views > 0:
            # X Ads video starts are the paid plays; Measure supplies the organic
            # plays (its own paid count, if any, is replaced by X Ads').
            base = t.views_organic if t.views_organic is not None else (
                0 if t.views_paid else (t.views_total or 0))
            t.views_paid = xa_views
            t.views_total = base + xa_views

    # Build MS-by-tweet-ID lookup once — used by Pass 0 (URL auto-pair) and
    # Pass 0' (manual pairings).
    ms_by_id: dict[str, list] = {}
    for m in ms_x:
        if m.post_id_native:
            ms_by_id.setdefault(str(m.post_id_native), []).append(m)

    # Pass 0 — AUTO pairing via Original Tweet URL from the X Ads export.
    # When the export includes the URL column (modern X Ads exports do), the
    # parser extracts the tweet ID into raw["_tweet_id"]. Pair the X Ads row
    # directly to the MS post with that same post_id_native (tweet ID).
    # No guessing, no manual YAML pairings needed.
    for xa in x_ads:
        if id(xa) in drop_ids:          # skip duplicates already folded above
            continue
        tweet_id = (xa.raw or {}).get("_tweet_id") if isinstance(xa.raw, dict) else None
        if not tweet_id:
            continue
        targets = ms_by_id.get(str(tweet_id), [])
        unmatched = [t for t in targets if id(t) not in matched_ms_ids]
        if unmatched:
            t = unmatched[0]
            _fold_x_ads_into_ms(t, xa)
            matched_ms_ids.add(id(t))
            drop_ids.add(id(xa))

    # Pass 0' — manual pairings (YAML override). Match each X Ads row against
    # the pairings keys by case-insensitive substring, then find the MS post
    # by post_id_native (tweet ID). Runs after Pass 0 so URL pairings always
    # win when both signals are present.
    pairings = manual_pairings or {}
    if pairings:
        for xa in x_ads:
            if id(xa) in drop_ids:
                continue
            xa_name = (xa.post_title or "").lower()
            for needle, tweet_id in pairings.items():
                if needle.lower() in xa_name:
                    targets = ms_by_id.get(str(tweet_id), [])
                    unmatched = [t for t in targets if id(t) not in matched_ms_ids]
                    if unmatched:
                        t = unmatched[0]
                        _fold_x_ads_into_ms(t, xa)
                        matched_ms_ids.add(id(t))
                        drop_ids.add(id(xa))
                    break

    # For passes 1-2, MS pool is posts with paid impressions > 0 (boosted MS posts).
    ms_x_boosted = [p for p in ms_x if (p.impressions_paid or 0) > 0]
    ms_by_paid: dict[int, list] = {}
    for p in ms_x_boosted:
        ms_by_paid.setdefault(p.impressions_paid or 0, []).append(p)

    # Pass 1 — EXACT impressions_paid match
    for xa in x_ads:
        if id(xa) in drop_ids:
            continue
        xa_paid = xa.impressions_paid or 0
        if xa_paid == 0:
            continue
        candidates = [m for m in ms_by_paid.get(xa_paid, []) if id(m) not in matched_ms_ids]
        if candidates:
            target = candidates[0]
            target.ad_spend = (target.ad_spend or 0) + (xa.ad_spend or 0)
            matched_ms_ids.add(id(target))
            drop_ids.add(id(xa))

    # Pass 2 — CLOSEST within ±5%
    for xa in x_ads:
        if id(xa) in drop_ids:
            continue
        xa_paid = xa.impressions_paid or 0
        if xa_paid == 0:
            continue
        best, best_diff = None, float("inf")
        for m in ms_x_boosted:
            if id(m) in matched_ms_ids:
                continue
            m_paid = m.impressions_paid or 0
            if m_paid == 0:
                continue
            diff = abs(xa_paid - m_paid) / max(xa_paid, m_paid)
            if diff <= 0.05 and diff < best_diff:
                best, best_diff = m, diff
        if best is not None:
            best.ad_spend = (best.ad_spend or 0) + (xa.ad_spend or 0)
            matched_ms_ids.add(id(best))
            drop_ids.add(id(xa))

    return [p for p in posts if id(p) not in drop_ids]


def _apply_yt_organic_override(ep, posts: list[NormalizedPost]) -> None:
    """Apply the hardcoded YT organic-impressions override (from
    `yt_organic_impressions` in `campaigns.yaml`) to the in-feed long-form
    YouTube video in this episode. Mutates posts in place.

    MS exports a bogus-negative organic impressions count for YT long-form
    (it computes `Total - Paid` but uses GAds' interaction count for Paid,
    which exceeds the real total). GAds doesn't track YouTube's organic
    discovery impressions at all. So the operator pulls the right number
    from YouTube Studio directly and lists it in the YAML.

    Only applies to ONE post per episode: the YT long-form full-episode
    video (the in-feed post — shorts/cutdowns are excluded). After applying,
    the post is forced to render as `organic + boosted` in the dashboard.
    """
    from app.parsers.base import PostFormat, Boosting as _Boost
    if ep.yt_organic_impressions is None:
        return
    org_impr = int(ep.yt_organic_impressions)
    # Find the YT long-form video in this episode. There's exactly one per
    # episode for PFP / ADP structure (the full-episode in-feed video).
    yt_longs = [p for p in posts
                if p.platform == Platform.YOUTUBE
                and p.post_format == PostFormat.YOUTUBE_LONG]
    if not yt_longs:
        return
    # If multiple match (shouldn't happen), pick the one with the highest
    # paid impressions — that's the boosted full episode.
    target = max(yt_longs, key=lambda p: p.impressions_paid or 0)

    # Hardcoded organic count. Recompute totals so paid + organic add up.
    target.impressions_organic = org_impr
    paid = target.impressions_paid or 0
    target.impressions_total = paid + org_impr
    # Null out the views_organic / reach_organic fallbacks so the dashboard's
    # "organic impr" column doesn't pull a stale MS value when this hardcoded
    # number is the source of truth (e.g. a dark campaign with org=0).
    target.views_organic = org_impr or None
    target.reach_organic = org_impr or None
    # Force the boosting tag so downstream logic + audit tooling reads it
    # as boosted (it has both organic discovery and paid promotion).
    target.boosting = _Boost.BOOSTED


_YT_VIDEO_ID = re.compile(r'(?:watch\?v=|shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})')


def _youtube_video_id(url: str | None) -> str | None:
    """Pull the 11-char YouTube video ID out of any watch / shorts / youtu.be URL."""
    if not url:
        return None
    m = _YT_VIDEO_ID.search(url)
    return m.group(1) if m else None


def _ms_reports_youtube_impressions(p: NormalizedPost) -> bool:
    """True when MS carries a REAL YouTube impressions stat for this post.

    MS's client falls back to views for organic Shorts (the "views-as-
    impressions floor"), which is not thumbnail impressions — so only the raw
    stats count here, not `impressions_total`.
    """
    stats = (p.raw or {}).get("stats") or {}
    for k in ("impressions_total", "impressions", "impressions_organic", "organic_impression_count"):
        try:
            if float(stats.get(k) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _merge_youtube_organic_export_into_ms(posts: list[NormalizedPost]) -> list[NormalizedPost]:
    """Fold YouTube Studio export rows into their Measure Studio twin (by video ID).

    The MS post is the surviving row (identity, title, date, format). Metrics:
      • impressions — MS when it reports a real impressions stat, else the
        export's Thumbnail impressions (MS often can't populate these);
      • views / engagements — MS when present, else the export.
    The export row is dropped so the video isn't double-counted. Export rows
    with no MS twin are left untouched (the export remains the fallback).
    """
    ms_by_vid: dict[str, NormalizedPost] = {}
    for p in posts:
        if p.source is Source.MEASURE_STUDIO and p.platform is Platform.YOUTUBE:
            vid = p.post_id_native if (p.post_id_native and len(str(p.post_id_native)) == 11) \
                else _youtube_video_id(p.post_url)
            if vid:
                ms_by_vid[str(vid)] = p
    if not ms_by_vid:
        return posts

    out: list[NormalizedPost] = []
    for e in posts:
        twin = ms_by_vid.get(str(e.post_id_native)) if e.source is Source.YOUTUBE_ORGANIC else None
        if twin is None:
            out.append(e)
            continue
        if not _ms_reports_youtube_impressions(twin) and e.impressions_total is not None:
            twin.impressions_organic = e.impressions_total
            twin.impressions_total = (twin.impressions_paid or 0) + e.impressions_total
        if twin.views_total is None and e.views_total is not None:
            twin.views_total = e.views_total
            twin.views_organic = e.views_organic
        if twin.engagements_total is None and e.engagements_total is not None:
            twin.engagements_total = e.engagements_total
            twin.engagements_organic = e.engagements_organic
        imp = twin.impressions_total
        twin.er = (twin.engagements_total / imp) if (imp and twin.engagements_total is not None) else twin.er
    return [p for p in out]


def _load_youtube_organic_overrides(path: Path) -> dict[str, int]:
    """Load the per-video YouTube organic-impressions overrides CSV.

    Source of truth for YouTube organic (thumbnail) impressions, which MS can't
    report reliably. Keyed by YouTube video ID so it matches a post regardless
    of whether the post URL is a watch / shorts / youtu.be link. The file keeps
    the columns from the team's export; only `Link` and
    `YouTube Thumbnail impressions` are read.
    """
    import csv as _csv
    out: dict[str, int] = {}
    if not path.exists():
        return out
    with path.open() as fh:
        for row in _csv.DictReader(fh):
            vid = _youtube_video_id(row.get("Link"))
            raw = (row.get("YouTube Thumbnail impressions") or "").replace(",", "").strip()
            if not vid or not raw:
                continue
            try:
                out[vid] = int(float(raw))
            except ValueError:
                continue
    return out


def _apply_youtube_organic_overrides(posts: list[NormalizedPost], overrides: dict[str, int]) -> None:
    """Set YouTube organic impressions per post from the overrides map (by video ID).

    For each YouTube post whose video ID is in the map: organic impressions
    become the override value, total = paid + organic, and the views/reach
    organic fallbacks are pinned so the dashboard reads the override rather than
    a stale MS value. Posts with paid delivery are tagged boosted. Mutates in
    place; posts not in the map (or non-YouTube) are left untouched.
    """
    if not overrides:
        return
    for p in posts:
        if p.platform is not Platform.YOUTUBE:
            continue
        vid = _youtube_video_id(p.post_url)
        if not vid or vid not in overrides:
            continue
        org = overrides[vid]
        paid = p.impressions_paid or 0
        p.impressions_organic = org
        p.impressions_total = paid + org
        p.views_organic = org or None
        p.reach_organic = org or None
        if paid > 0:
            p.boosting = Boosting.BOOSTED


def _merge_facebook_organic_paid_pairs(posts: list[NormalizedPost]) -> list[NormalizedPost]:
    """Pair MS-reported organic + dark-ad posts of the same creative.

    Facebook, Instagram, and LinkedIn all treat organic page posts and paid
    dark ads as distinct posts — each gets its own platform_id, and MS
    surfaces them as two rows:
      • the organic post (likes/comments/shares/etc., *_organic populated,
        *_paid = 0)
      • the dark ad (*_paid populated, no organic engagement)

    The dashboard wants them as a SINGLE organic+boosted row.

    Pairing signal: same MS account (`account_handle`, which holds the
    page/account UID) AND same first ~80 chars of description AND one is
    paid-only while the other is organic-only. Conservative — won't merge
    if both candidates have any paid or any organic activity (those are
    already boosted posts, not separate organic/dark pairs).

    Originally FB-only; extended to IG + LinkedIn after the Heineken refresh
    surfaced an IG FOSN organic post (114K) sitting next to its dark-ad
    twin (also 114K, paid) as two separate rows.
    """
    if not posts:
        return posts

    PAIRING_PLATFORMS = (Platform.FACEBOOK, Platform.INSTAGRAM, Platform.LINKEDIN)
    candidates = [
        p for p in posts
        if p.platform in PAIRING_PLATFORMS
        and p.source is Source.MEASURE_STUDIO
    ]
    if len(candidates) < 2:
        return posts

    def _norm(text: str | None) -> str:
        # Collapse whitespace + lowercase the first 80 chars for grouping.
        # Strip zero-width / word-joiner chars (U+2060, U+200B-D, U+FEFF) — FB
        # dark-ad captions often carry them, so identical copy otherwise
        # fails to match its organic twin.
        s = (text or "")
        for ch in ("\u2060", "\u200b", "\u200c", "\u200d", "\ufeff"):
            s = s.replace(ch, "")
        s = s.replace("\n", " ").strip().lower()
        return " ".join(s.split())[:80]

    # Group by (platform, account_handle, normalized description prefix).
    # Platform is included so an FB and IG post with the same caption don't
    # falsely merge — those are legit cross-platform posts that should each
    # render their own row.
    from collections import defaultdict as _dd
    groups: dict[tuple, list[NormalizedPost]] = _dd(list)
    for p in candidates:
        # CSV exports carry only a title (no description) — fall back to it.
        _text = p.post_description or p.post_title
        if not _text:
            continue  # need text to pair
        key = (p.platform, p.account_handle or "", _norm(_text))
        groups[key].append(p)

    def _has_any_metrics(p: NormalizedPost) -> bool:
        """True when MS has populated ANY delivery metric for this post.

        Used to detect the "empty placeholder twin" case — IG often surfaces
        an organic feed post and a paid Reel for the same caption as two
        separate platform_ids, and one of them may have all-None metrics
        if it hasn't synced yet. We want to drop the empty one so the live
        row stands alone.
        """
        return any([
            (p.impressions_paid or 0) > 0,
            (p.impressions_organic or 0) > 0,
            (p.impressions_total or 0) > 0,
            (p.views_paid or 0) > 0,
            (p.views_organic or 0) > 0,
            (p.views_total or 0) > 0,
            (p.reach_total or 0) > 0,
            (p.ad_spend or 0) > 0,
        ])

    drop_ids: set[int] = set()
    for key, bucket in groups.items():
        if len(bucket) != 2:
            continue  # only pair clean 1:1 cases

        # Case A: empty placeholder + live twin. IG sometimes surfaces the
        # same caption as two posts (e.g. Heineken's Champions League IG
        # post sits at DY78N3oAMwd with all-None metrics next to DY-KOIKKDNE
        # which has the real paid+organic delivery). Drop the empty one so
        # the dashboard renders one row instead of a phantom duplicate.
        with_data = [p for p in bucket if _has_any_metrics(p)]
        without_data = [p for p in bucket if not _has_any_metrics(p)]
        if len(with_data) == 1 and len(without_data) == 1:
            drop_ids.add(id(without_data[0]))
            continue

        # Case B: organic-only + paid-only pair. Identify each side. Treat
        # any organic count below a 50-impression floor as effectively zero
        # — covers the incidental-fold-over case where a dark ad picks up a
        # handful of organic impressions because the page owns it (e.g.
        # Spectrum's two FB Reels with org=2 and org=5). Without this floor
        # those would tag "organic+boosted" but the organic side is noise.
        NOISE_FLOOR = 50
        paid_only = [
            p for p in bucket
            if (p.impressions_paid or 0) > 0
            and (p.impressions_organic or 0) <= NOISE_FLOOR
        ]
        # An organic Reel may report only organic views (no impressions field).
        organic_only = [
            p for p in bucket
            if (p.impressions_paid or 0) == 0
            and ((p.impressions_organic or 0) > 0 or (p.views_organic or 0) > 0)
        ]
        if len(paid_only) != 1 or len(organic_only) != 1:
            continue  # not a clean organic+dark pair

        org_p = organic_only[0]
        paid_p = paid_only[0]

        # Merge: keep the ORGANIC post as the surviving row (it has the
        # likes/comments/shares engagement metadata that gets dropped from
        # dark ads). Copy paid impressions/spend/etc. onto it.
        if org_p.impressions_organic is None and (org_p.views_organic or 0) > 0:
            org_p.impressions_organic = org_p.views_organic
        org_p.impressions_paid = paid_p.impressions_paid
        org_p.impressions_total = (org_p.impressions_organic or 0) + (paid_p.impressions_paid or 0)
        org_p.views_paid = paid_p.views_paid or 0
        if (org_p.views_total or 0) < (org_p.views_paid or 0) + (org_p.views_organic or 0):
            org_p.views_total = (org_p.views_paid or 0) + (org_p.views_organic or 0)
        org_p.reach_paid = paid_p.reach_paid
        if org_p.reach_total is None or (paid_p.reach_total or 0) > (org_p.reach_total or 0):
            # Keep the larger reach (paid usually has larger reach than organic).
            org_p.reach_total = paid_p.reach_total
        # Spend, clicks, CTR: only the paid side has these.
        org_p.ad_spend = (org_p.ad_spend or 0) + (paid_p.ad_spend or 0)
        org_p.clicks_paid = (org_p.clicks_paid or 0) + (paid_p.clicks_paid or 0)
        org_p.link_clicks_paid = (org_p.link_clicks_paid or 0) + (paid_p.link_clicks_paid or 0)
        # Paid engagements add to the organic side's count.
        org_p.engagements_paid = (paid_p.engagements_paid or 0)
        org_p.engagements_total = (org_p.engagements_total or 0) + (paid_p.engagements_paid or 0)

        drop_ids.add(id(paid_p))

    if not drop_ids:
        return posts
    return [p for p in posts if id(p) not in drop_ids]


def _merge_linkedin_ads_into_ms(posts: list[NormalizedPost]) -> list[NormalizedPost]:
    """Pair LinkedIn Ads CSV rows with their MS LinkedIn post counterpart.

    MS API surfaces a LinkedIn dark/sponsored post with its organic-side
    metrics (views, viewers, watch time) and the post's URN as `post_id_native`.
    The LinkedIn Ads CSV holds the paid spend + impressions MS can't see.

    Matching strategy (in order):
      1. Exact title / headline match (LI Ads "Ad Name" or "Ad Headline" ==
         MS post title). Most reliable — LinkedIn ad operators tend to mirror
         the headline of the post they're promoting.
      2. Date token in the ad's own name ("Copilot x FOST - 12.1" → Dec 1)
         matched to the MS LinkedIn post published that day. Used for boosted
         organic posts where the ad set is named after the post's date.
      3. Same-campaign 1:1 fallback — if a campaign has exactly one MS LI
         post and exactly one LI Ads row, pair them.
    """
    ms_li = [p for p in posts
             if p.platform == Platform.LINKEDIN
             and p.source == Source.MEASURE_STUDIO]
    li_ads = [p for p in posts if p.source == Source.LINKEDIN_ADS]
    if not ms_li or not li_ads:
        return posts

    drop: set[int] = set()
    matched_ms: set[int] = set()

    def _norm(s: str | None) -> str:
        return (s or "").strip().lower()

    def _fold(ms_post, ad):
        """LinkedIn Ads is paid-only. Fold its paid impressions + spend +
        engagement count onto the MS post.

        Organic side comes from MS's explicit organic fields ONLY. We do
        NOT fall back to `impressions_total` because for dark LI posts
        MS sets views=N (the paid render count, since dark = no organic)
        and the converter copies that into impressions_total — treating
        it as "organic" would double-count paid impressions onto the
        post when we then fold the ad's paid count on top.
        """
        ad_paid = ad.impressions_paid or 0
        ad_eng = ad.engagements_paid or ad.engagements_total or 0
        # Only use explicit organic fields. For a true dark post these are
        # None / 0 — and that's the correct answer (no organic).
        ms_org_impr = ms_post.impressions_organic or 0
        ms_org_eng = ms_post.engagements_organic or 0
        # A post Measure tags ORGANIC (a normal page post that is later boosted)
        # reports its organic impressions / engagements in the plain totals —
        # LinkedIn's post stats exclude sponsored delivery — so those totals ARE
        # the organic side. Only true dark posts (paid render count copied into
        # the totals) must skip this fallback.
        if ms_post.boosting == Boosting.ORGANIC:
            if not ms_org_impr:
                ms_org_impr = ms_post.impressions_total or 0
            if not ms_org_eng:
                ms_org_eng = ms_post.engagements_total or 0
        if ad_paid > 0:
            ms_post.impressions_paid = ad_paid
            ms_post.impressions_organic = ms_org_impr or None
            ms_post.impressions_total = ms_org_impr + ad_paid
        if ad_eng > 0:
            ms_post.engagements_paid = ad_eng
            ms_post.engagements_total = ms_org_eng + ad_eng
        ms_post.ad_spend = ad.ad_spend or 0
        ms_post.cpm = ad.cpm if ad.cpm is not None else ms_post.cpm
        if ms_post.impressions_total and ms_post.impressions_total > 0:
            ms_post.er = (ms_post.engagements_total or 0) / ms_post.impressions_total

    # Pass 1 — exact title match
    for ad in li_ads:
        ad_titles = {_norm(ad.post_title)}
        # LinkedIn ad parser stores Ad Headline / Ad Name; both end up as post_title
        # variants in raw; keep this defensive.
        raw = ad.raw if isinstance(ad.raw, dict) else {}
        for k in ("Ad Headline", "Ad Name", "Campaign Name"):
            v = raw.get(k)
            if v:
                ad_titles.add(_norm(v))
        ad_titles.discard("")
        for m in ms_li:
            if id(m) in matched_ms:
                continue
            if _norm(m.post_title) in ad_titles:
                _fold(m, ad)
                matched_ms.add(id(m))
                drop.add(id(ad))
                break

    # Pass 2 — date token ("12.1", "12/3") in the ad's own Ad / Ad Set name
    # → the MS LinkedIn post published that month/day. Campaign Name is
    # skipped: an umbrella name like "… - 12.1 & 12.3" is ambiguous.
    import re as _re_li
    for ad in li_ads:
        if id(ad) in drop:
            continue
        raw = ad.raw if isinstance(ad.raw, dict) else {}
        names = [raw.get(k) for k in ("Ad Name", "Ad Headline", "Ad Set Name")]
        names = [n for n in names if n] or [ad.post_title]
        toks = {
            (int(mo), int(dy))
            for n in names
            for mo, dy in _re_li.findall(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?!\d)", str(n))
            if 1 <= int(mo) <= 12 and 1 <= int(dy) <= 31
        }
        if len(toks) != 1:
            continue
        mo, dy = next(iter(toks))
        for m in ms_li:
            pa = getattr(m, "posted_at", None)
            if id(m) in matched_ms or pa is None:
                continue
            if (pa.month, pa.day) == (mo, dy):
                _fold(m, ad)
                matched_ms.add(id(m))
                drop.add(id(ad))
                break

    # Pass 3 — 1:1 fallback: exactly one MS LI post + one unmatched LI Ads
    unmatched_ads = [a for a in li_ads if id(a) not in drop]
    unmatched_ms = [m for m in ms_li if id(m) not in matched_ms]
    if len(unmatched_ads) == 1 and len(unmatched_ms) == 1:
        _fold(unmatched_ms[0], unmatched_ads[0])
        drop.add(id(unmatched_ads[0]))
        matched_ms.add(id(unmatched_ms[0]))

    return [p for p in posts if id(p) not in drop]


def _merge_youtube_paid_spend_into_ms(
    posts: list[NormalizedPost],
    pair_by_sort: bool = False,
    manual_pairings: dict[str, str] | None = None,
    keep_ms_spend_if_unpaired: bool = False,
    shorts_from_measure: bool = False,
) -> list[NormalizedPost]:
    """Pair Google Ads YT campaigns with their corresponding MS YT post and
    copy spend → MS post. Drops matched Google Ads posts.

    Pass 0 — MANUAL pairings from YAML (`yt_ads_pairings: {<gads_name_substring>:
    <youtube_video_id>}`), case-insensitive substring on the Google Ads campaign
    name. Runs first, so explicit overrides win and the remaining posts pair
    among themselves without being shifted by a mis-ranked row.

    Matching strategy — within each subtype (in-feed / shorts), require a
    **guest match** first to avoid cross-season false-pairing (the GAds export
    can carry historical S1/S2 campaigns whose paid_impr coincidentally lines
    up with current MS S3 posts):

      • MS guest comes from User Tags column `PP Episode N - <Guest>`
      • GAds guest comes from the campaign name segment after the last colon
        (e.g. "Portfolio Players S3 Ep1: Mike Repole (in-feed)" → Mike Repole)

    Pass 1 — same guest + exact paid_impr (most confident, common for shorts).
    Pass 2 — same guest + closest paid_impr (handles in-feed reporting drift).
    Pass 3 — same guest only, 1:1 unambiguous (handles cases like the original
             Repole episode where MS and GAds report very different paid counts).

    Pre-roll GAds campaigns don't have an MS counterpart and stay as their own
    rows. MS's native `ad_spend` for YT is zeroed before merging — Google Ads
    is the only trusted spend source for YouTube.
    """
    from app.parsers.google_ads_campaign import youtube_subtype_from_post
    from app.parsers.base import PostFormat
    import re as _re

    # `shorts_from_measure`: a Measure export's per-Short paid delivery/spend
    # already covers every Google Ads campaign promoting that Short, so the
    # Google Ads Shorts rows are dropped (pairing them double counts) and
    # Measure's own Shorts spend is kept. Long-form still pairs below.
    if shorts_from_measure:
        _drop_shorts = {id(p) for p in posts
                        if p.platform == Platform.YOUTUBE
                        and p.source == Source.GOOGLE_ADS_CAMPAIGN
                        and p.post_format is PostFormat.REELS_SHORTS}
        posts = [p for p in posts if id(p) not in _drop_shorts]

    # All MS YouTube posts — including 0-paid ones. Pre-fix this filter
    # required `impressions_paid > 0`, which excluded freshly-published
    # organic YT Shorts (no paid delivery yet) from being paired with a
    # GAds row that promotes them. Pass 6's same-subtype cross-pair branch
    # needs 0-paid MS posts in the pool to fire; earlier passes 1-5 still
    # skip 0-paid posts via their own `paid > 0` checks so this doesn't
    # introduce false matches.
    ms_yt = [p for p in posts
             if p.platform == Platform.YOUTUBE
             and p.source == Source.MEASURE_STUDIO]
    # Drop dead GAds rows (0 paid impressions AND 0 spend) — these are
    # paused/cancelled campaigns that shouldn't be in the table at all
    # (e.g. the original "Allyson Felix (pre-roll)" which was superseded by
    # a "(pre-roll) - REDO" run).
    dead_gads = {id(p) for p in posts
                 if p.platform == Platform.YOUTUBE
                 and p.source == Source.GOOGLE_ADS_CAMPAIGN
                 and (p.impressions_paid or 0) == 0
                 and (p.ad_spend or 0) == 0}
    gads_yt = [p for p in posts
               if p.platform == Platform.YOUTUBE
               and p.source == Source.GOOGLE_ADS_CAMPAIGN
               and id(p) not in dead_gads]

    # Trust GAds as the only YT spend source — zero out MS's partial figure.
    # Export mode (keep_ms_spend_if_unpaired): the export's spend is accurate,
    # so a post with no Google Ads twin yet (a brand-new Short) gets it back
    # instead of showing $0 against real paid delivery.
    _ms_spend_orig = {id(p): p.ad_spend for p in ms_yt}
    for p in ms_yt:
        if shorts_from_measure and p.post_format is PostFormat.REELS_SHORTS:
            continue   # keep Measure's own spend for Shorts
        p.ad_spend = 0

    def _restore_unpaired_spend(paired_ids):
        if not keep_ms_spend_if_unpaired:
            return
        for p in ms_yt:
            if id(p) not in paired_ids and not p.ad_spend and _ms_spend_orig.get(id(p)):
                p.ad_spend = _ms_spend_orig[id(p)]
                if p.impressions_paid:
                    p.cpm = p.ad_spend / p.impressions_paid * 1000

    # Even if no MS↔GAds merge will happen, dead GAds rows should still drop.
    if not ms_yt or not gads_yt:
        _restore_unpaired_spend(set())
        return [p for p in posts if id(p) not in dead_gads]

    def _ms_subtype(p):
        return "shorts" if p.post_format is PostFormat.REELS_SHORTS else "in-feed"

    def _gads_guest(p) -> str:
        """GAds guest: campaign name segment AFTER ':', with format/tag
        suffixes stripped. Handles all of these naming conventions:
            "Portfolio Players S3 Ep1: Mike Repole (in-feed)"          → mike repole
            "Portfolio Players S3 Ep1: Mike Repole (in-feed) - REDO"   → mike repole
            "Portfolio Players S3 Ep2: Patricof Cutdown 2"             → patricof
            "Portfolio Players S3 Ep1 Trailer: Mike Repole (Short)"    → mike repole
            "PFP_S3Ep5_Assia_Cutdown1"                                 → assia
        """
        if not p.post_title:
            return ""
        # Strip parens anywhere (not just trailing) so "(in-feed)" / "(Short)" don't leak.
        t = _re.sub(r"\s*\([^)]*\)\s*", " ", p.post_title)
        # Strip " - TAG" markers (e.g. "- REDO", "- v2") at end.
        t = _re.sub(r"\s+-\s+[\w\s]+$", "", t).strip()
        # Try splitting on ":" first; if that yields nothing usable, fall back
        # to underscore-delimited shorthand like "PFP_S3Ep5_Assia_Cutdown1".
        candidates = []
        if ":" in t:
            candidates.append(t.split(":")[-1].strip())
        if "_" in t:
            # Take the underscore segment that looks like a name (skip prefixes
            # like "PFP" / "S3Ep5" and trailing tokens like "Cutdown1").
            for seg in t.split("_"):
                seg = seg.strip()
                if seg and len(seg) >= 3 and not _re.search(r"\d", seg) \
                   and seg.lower() not in ("pfp", "pp", "trailer", "cutdown", "short", "shorts", "redo"):
                    candidates.append(seg)
                    break

        for seg in candidates:
            # Strip trailing tokens like "Cutdown N", "Trailer", "Short[s]",
            # "v\d+" — anything that comes after the actual name. Repeats until
            # nothing left to strip.
            cleaned = seg
            while True:
                prev = cleaned
                cleaned = _re.sub(
                    r"\s+(Cutdown|Trailer|Short|Shorts|REDO|v)\s*\d*\s*$",
                    "", cleaned, flags=_re.IGNORECASE
                ).strip()
                cleaned = _re.sub(r"\s+\d+\s*$", "", cleaned).strip()  # bare trailing digits
                if cleaned == prev:
                    break
            words = cleaned.split()
            if 1 <= len(words) <= 4 and not any(_re.search(r"\d", w) for w in words):
                return cleaned.lower()
        return ""

    # Collect all GAds guest keys first so we can search MS posts for any of
    # them (more robust than guessing from the MS title alone).
    known_guests: set[str] = set()
    for gp in gads_yt:
        gk = _gads_guest(gp)
        if gk:
            known_guests.add(gk)

    def _ms_guest(p) -> str:
        """MS guest, derived from any signal we have. Search order matters —
        title-first so a cleanly-titled post doesn't lose to a chapter-list
        mention of another guest pasted into the description.

        Sources in priority order:
          1. Explicit `PP Episode N - Guest` in User Tags (CSV exports only)
          2. Title alone
          3. user_tags / hashtags / tags / ai_tags arrays (MS API list-of-strings)
          4. Description (last resort — chapter lists routinely mention other guests)
        """
        raw = p.raw if isinstance(p.raw, dict) else {}

        def _search(text: str) -> str | None:
            text_lc = (text or "").lower()
            for guest in known_guests:
                if guest and guest in text_lc:
                    return guest
            return None

        # 1. CSV-style "PP Episode N - Guest"
        ut_str = raw.get("User Tags") if isinstance(raw.get("User Tags"), str) else ""
        m = _re.search(r"PP Episode\s*\d+\s*-\s*([^,]+)", ut_str or "")
        if not m:
            # Newer exports tag episodes "PFP S3 Episode 19: Jeremy Bloom".
            m = _re.search(r"PFP\s*S\d+\s*Episode\s*\d+\s*:\s*([^,]+)", ut_str or "")
        if m:
            return m.group(1).strip().lower()

        # 2. Title alone — cleanest signal
        if hit := _search(p.post_title or ""):
            return hit

        # 3. Tag arrays from MS API (list-of-strings) or CSV (single string)
        def _flatten_tags(key: str) -> str:
            v = raw.get(key)
            if isinstance(v, list):
                return " ".join(str(x) for x in v)
            return str(v or "")

        tag_blob = " ".join([
            _flatten_tags("user_tags"),   # API
            _flatten_tags("hashtags"),    # API
            _flatten_tags("tags"),        # API
            _flatten_tags("ai_tags"),     # API (numeric ids — ignored but cheap)
            _flatten_tags("Post Tags"),   # CSV
            _flatten_tags("AI - Categories"),  # CSV
        ])
        if hit := _search(tag_blob):
            return hit

        # 4. Description — last resort. Often contains chapter lists that
        # mention guests from other episodes, so we save it for after title/tags.
        if hit := _search(p.post_description or ""):
            return hit

        # 5. Title-segment-before-colon fallback (e.g. "Mike Repole: How I Built…")
        title = p.post_title or ""
        if ":" in title:
            seg = title.split(":")[0].strip()
            words = seg.split()
            if 1 <= len(words) <= 4 and not any(_re.search(r"\d", w) for w in words):
                return seg.lower()
        return ""

    def _guest_match(a: str, b: str) -> bool:
        """True if these two guest keys refer to the same person. Handles:
            "jon patricof"          ↔ "patricof"             (last-name match)
            "leslie osborne"        ↔ "osborne"              (last-name match)
            "mike repole"           ↔ "mike repole"          (exact)
            "assia grazioli-venier" ↔ "assia"                (first-name match)
        """
        if not a or not b:
            return False
        if a == b:
            return True
        # Reject if either is too short to avoid spurious matches.
        if len(a) < 4 or len(b) < 4:
            return False
        a_words = a.split()
        b_words = b.split()
        # Last-name match: same last word, ≥ 4 chars.
        a_last, b_last = a_words[-1], b_words[-1]
        if a_last == b_last and len(a_last) >= 4:
            return True
        # First-name match: same first word, ≥ 4 chars.
        # Catches cases like "Assia Grazioli-Venier" ↔ "Assia" where one side
        # only has the first name (e.g. cutdown campaigns named just "Assia").
        a_first, b_first = a_words[0], b_words[0]
        if a_first == b_first and len(a_first) >= 4:
            return True
        return False

    drop_ids: set[int] = set()
    matched_ms_ids: set[int] = set()

    # Helpers at function scope so Pass 6 (cross-subtype fallback) can call
    # them after the per-subtype for-loop completes.
    def _absorb_gads(ms_post, gp):
        """Replace MS YT paid metrics with the more-accurate GAds values.
        Preserves MS's organic side so the merged row reads as
        organic+boosted in the dashboard instead of paid-only.

        Bug fixed: previously used `ms_post.views_total` as the organic-side
        baseline. On YouTube, MS's `views` field is total video plays
        (organic + paid combined per YT's counting), NOT the organic
        component — adding GAds paid to it double-counts paid views.
        Now use `views_organic` and `impressions_organic` directly (the
        converter populates them from MS's organic_views and `impressions`
        fields). For posts where MS doesn't expose organic-side data
        (e.g. true-dark), organic = 0 — no fallback to total.
        """
        gp_paid = gp.impressions_paid or 0
        gp_eng = gp.engagements_paid or gp.engagements_total or 0
        gp_views = gp.views_paid or 0

        # Organic side: use the explicit organic fields the converter set.
        # For YT long-form posts, MS reports both `organic_views` (the real
        # organic video plays — small but accurate) and `impressions` (the
        # real organic impressions count). The converter pulls both. For
        # truly-dark YT posts, organic_views = 0 and we keep it that way.
        ms_org_views = ms_post.views_organic or 0
        ms_org_impr = ms_post.impressions_organic or 0
        ms_org_eng = ms_post.engagements_organic or 0

        ms_post.ad_spend = gp.ad_spend or 0
        ms_post.cpm = gp.cpm
        ms_post.cpv = gp.cpv

        ms_post.impressions_paid = gp_paid
        ms_post.impressions_organic = ms_org_impr or None
        ms_post.impressions_total = gp_paid + ms_org_impr

        ms_post.engagements_paid = gp_eng
        ms_post.engagements_organic = ms_org_eng or None
        ms_post.engagements_total = gp_eng + ms_org_eng

        # views_total stays as MS reported it — that's the YouTube view count
        # of the underlying video (combined across organic, in-feed, pre-roll).
        # Used downstream for the "MS total YT views − GAds pre-roll views =
        # in-feed + organic" calculation. Only update paid/organic splits.
        ms_post.views_paid = gp_views
        ms_post.views_organic = ms_org_views or None
        # Don't overwrite ms_post.views_total — keep MS's number.
        if not ms_post.views_total:
            ms_post.views_total = gp_views + ms_org_views
        elif ms_post.views_total <= ms_org_views:
            # `ms_organic_only_for` already cut MS's total down to the organic share, so
            # it holds none of the paid views — add Google Ads' paid views back
            # (otherwise a Short with 1,488 paid views reads as 8).
            ms_post.views_total = gp_views + ms_org_views

        if gp.er is not None:
            ms_post.er = gp.er
        elif ms_post.impressions_total:
            ms_post.er = ms_post.engagements_total / ms_post.impressions_total

    def _add_gads(ms_post, gp):
        """Additively fold a SECOND GAds row into an already-merged MS post.
        Used in Pass 4 when one episode ran multiple GAds campaigns for the
        same format (e.g. original + REDO).
        """
        ms_post.ad_spend = (ms_post.ad_spend or 0) + (gp.ad_spend or 0)
        ms_post.impressions_paid = (ms_post.impressions_paid or 0) + (gp.impressions_paid or 0)
        ms_post.impressions_total = ms_post.impressions_paid + (ms_post.impressions_organic or 0)

        add_eng = gp.engagements_paid or gp.engagements_total or 0
        ms_post.engagements_paid = (ms_post.engagements_paid or 0) + add_eng
        ms_post.engagements_total = ms_post.engagements_paid + (ms_post.engagements_organic or 0)

        ms_post.views_paid = (ms_post.views_paid or 0) + (gp.views_paid or 0)
        ms_post.views_total = ms_post.views_paid + (ms_post.views_organic or 0)

        if ms_post.impressions_total and ms_post.impressions_total > 0:
            ms_post.er = (ms_post.engagements_total or 0) / ms_post.impressions_total

    # Pass 0 — manual pairings (YAML override).
    # A video can be promoted by several Google Ads campaigns (e.g. "Blazers
    # (Shorts) - Views" + "Blazers (Shorts)"). The first row absorbs onto the
    # video; any further row for the SAME pairing folds in additively instead
    # of falling through to the heuristic passes (where it landed on the other
    # video and overwrote its numbers).
    _manual_target: dict[str, object] = {}
    for gp in gads_yt:
        gname = (gp.post_title or "").lower()
        for needle, vid in (manual_pairings or {}).items():
            if needle.lower() not in gname:
                continue
            if str(vid) in _manual_target:
                _tgt = _manual_target[str(vid)]
                _keep_views = _tgt.views_total or 0
                _add_gads(_tgt, gp)
                # views_total is the video's public view count from Measure —
                # _add_gads would reset it to paid + organic, so keep the larger.
                _tgt.views_total = max(_keep_views, _tgt.views_total or 0)
                drop_ids.add(id(gp))
                break
            targets = [m for m in ms_yt
                       if str(m.post_id_native) == str(vid)
                       and id(m) not in matched_ms_ids]
            if targets:
                _absorb_gads(targets[0], gp)
                matched_ms_ids.add(id(targets[0]))
                _manual_target[str(vid)] = targets[0]
                drop_ids.add(id(gp))
            break

    for subtype in ("in-feed", "shorts"):
        ms_bucket = [p for p in ms_yt if _ms_subtype(p) == subtype]
        gads_bucket = [p for p in gads_yt if youtube_subtype_from_post(p) == subtype]
        if not ms_bucket or not gads_bucket:
            continue

        ms_guest = {id(p): _ms_guest(p) for p in ms_bucket}
        gads_guest = {id(p): _gads_guest(p) for p in gads_bucket}

        # Pass 1 — same guest + EXACT paid_impr
        for gp in gads_bucket:
            if id(gp) in drop_ids:
                continue
            gg = gads_guest[id(gp)]
            if not gg:
                continue
            gp_paid = gp.impressions_paid or 0
            cands = [m for m in ms_bucket
                     if id(m) not in matched_ms_ids
                     and _guest_match(ms_guest[id(m)], gg)
                     and (m.impressions_paid or 0) == gp_paid
                     and gp_paid > 0]
            if cands:
                _absorb_gads(cands[0], gp)
                matched_ms_ids.add(id(cands[0]))
                drop_ids.add(id(gp))

        # Pass 2 — same guest + CLOSEST paid_impr ±5%, matched GLOBALLY.
        #
        # Build every (gads, ms) candidate pair within the 5% threshold, then
        # pick them in ascending-diff order so the tightest match wins. Greedy
        # per-GAds was wrong: for RBC, GAds Panel Content (970,066) and GAds
        # ChrisPaul (974,672) were BOTH within 5% of MS Evelyn (970,131). The
        # greedy loop grabbed Evelyn for whichever GAds row was iterated first
        # (ChrisPaul, ~0.47% diff) — leaving Panel Content (~0.007% diff) to
        # fall through to Pass 5 sort and mis-pair with Legacy. Global-best
        # picks the 0.007% pair first, then ChrisPaul falls through correctly
        # to Pass 5 to pair with Legacy.
        candidate_pairs = []
        for gp in gads_bucket:
            if id(gp) in drop_ids:
                continue
            gg = gads_guest[id(gp)]
            if not gg:
                continue
            gp_paid = gp.impressions_paid or 0
            if gp_paid == 0:
                continue
            for m in ms_bucket:
                if not _guest_match(ms_guest[id(m)], gg):
                    continue
                m_paid = m.impressions_paid or 0
                if m_paid == 0:
                    continue
                diff = abs(gp_paid - m_paid) / max(gp_paid, m_paid)
                if diff <= 0.05:
                    candidate_pairs.append((diff, gp, m))
        # Sort by diff ascending; greedily consume best pairs that haven't
        # used either side yet.
        candidate_pairs.sort(key=lambda t: t[0])
        for diff, gp, m in candidate_pairs:
            if id(gp) in drop_ids or id(m) in matched_ms_ids:
                continue
            _absorb_gads(m, gp)
            matched_ms_ids.add(id(m))
            drop_ids.add(id(gp))

        # Pass 3 — same guest only (1:1 unambiguous, ignore paid_impr).
        # Handles the Repole-like case where MS and GAds disagree wildly on paid.
        for gp in gads_bucket:
            if id(gp) in drop_ids:
                continue
            gg = gads_guest[id(gp)]
            if not gg:
                continue
            cands = [m for m in ms_bucket
                     if id(m) not in matched_ms_ids
                     and _guest_match(ms_guest[id(m)], gg)]
            if len(cands) == 1:
                _absorb_gads(cands[0], gp)
                matched_ms_ids.add(id(cands[0]))
                drop_ids.add(id(gp))

        # Pass 4 — sweep remaining GAds rows. If there's an already-matched MS
        # post for the same guest, ADD (not replace) the GAds delivery onto
        # it. Handles cases like an original + REDO campaign or two parallel
        # runs against the same creative — both delivered real impressions.
        #
        # SKIPPED when `pair_by_sort` is enabled. Pass 4 assumes "same guest"
        # is a strong identity signal — true for PFP-style campaigns where
        # each episode has a unique guest name, but FALSE for partner
        # campaigns whose GAds rows all resolve to the same generic guest
        # (e.g. "rbc" for every RBC_TST_* row). Without this guard, Pass 4
        # dumped ChrisPaul + Cabana onto Evelyn just because Pass 2 happened
        # to match Evelyn first — inflating one row's impressions to 2.28M
        # and zeroing the spend on the other two. With `pair_by_sort` set,
        # the operator is signaling "guest matching is unreliable here, use
        # sort instead" — so we skip Pass 4 and let Pass 5 do the work.
        if not pair_by_sort:
            for gp in gads_bucket:
                if id(gp) in drop_ids:
                    continue
                gg = gads_guest[id(gp)]
                if not gg:
                    continue
                matched_with_guest = [m for m in ms_bucket
                                      if id(m) in matched_ms_ids
                                      and _guest_match(ms_guest[id(m)], gg)]
                if len(matched_with_guest) == 1:
                    _add_gads(matched_with_guest[0], gp)
                    drop_ids.add(id(gp))

        # Pass 5 — SORTED-POSITION FALLBACK (opt-in via `yt_paired_by_sort` YAML).
        # For campaigns whose GAds names are episode-numbered rather than
        # guest-named (e.g. ADP "Full Episode 1"), guest extraction yields the
        # series name on both sides and pass 3/4 can't disambiguate. When the
        # opt-in flag is set, pair remaining MS and GAds within this subtype
        # by sorted impressions descending.
        if pair_by_sort:
            ms_left = sorted(
                [m for m in ms_bucket if id(m) not in matched_ms_ids],
                key=lambda p: p.impressions_paid or 0, reverse=True,
            )
            gads_left = sorted(
                [g for g in gads_bucket if id(g) not in drop_ids],
                key=lambda p: p.impressions_paid or 0, reverse=True,
            )
            for m, g in zip(ms_left, gads_left):
                _absorb_gads(m, g)
                matched_ms_ids.add(id(m))
                drop_ids.add(id(g))

    # Pass 6 — Cross-subtype 1:1 fallback (no opt-in). When all subtype-bucketed
    # passes leave exactly one unmatched MS YT post AND one unmatched GAds YT
    # campaign across the whole campaign, they're almost certainly the same
    # video. Handles cases like M&M where MS classifies the post as Shorts
    # (the actual content) but the GAds campaign is named generically
    # ("M&M: Video 1") so it falls into the in-feed subtype bucket.
    unmatched_ms = [m for m in ms_yt if id(m) not in matched_ms_ids]
    unmatched_gads = [g for g in gads_yt if id(g) not in drop_ids]
    # A pre-roll (in-stream) buy is a paid ad format Measure never carries as a
    # post, so it must NEVER fold onto a Short/in-feed via this cross-subtype
    # fallback — it stays a standalone paid YT post. Without this guard the lone
    # pre-roll pairs with a lone MS Short when their impressions happen to be
    # within 50% (Prudential's "Hero (pre-roll)" was hiding inside a cutdown).
    if (len(unmatched_ms) == 1 and len(unmatched_gads) == 1
            and youtube_subtype_from_post(unmatched_gads[0]) == "in-stream"):
        unmatched_gads = []  # skip the fallback; leave pre-roll standalone
    if len(unmatched_ms) == 1 and len(unmatched_gads) == 1:
        # Belt-and-suspenders: impressions should be in the same ballpark
        # (within ±50%) to avoid pairing genuinely unrelated content.
        m_paid = unmatched_ms[0].impressions_paid or 0
        g_paid = unmatched_gads[0].impressions_paid or 0
        if m_paid and g_paid:
            diff = abs(m_paid - g_paid) / max(m_paid, g_paid)
            if diff <= 0.5:
                _absorb_gads(unmatched_ms[0], unmatched_gads[0])
                matched_ms_ids.add(id(unmatched_ms[0]))
                drop_ids.add(id(unmatched_gads[0]))
        elif m_paid == 0 and g_paid > 0:
            # Freshly-published organic MS post being promoted by a GAds
            # campaign — common when a Short drops just before the ad goes
            # live and MS hasn't accumulated paid delivery yet. With only
            # one remaining MS post AND one remaining GAds row in the whole
            # campaign, a same-subtype match is enough signal to pair them.
            # (Heineken's "Y1A4YYmNyc0" Short + "Heineken: UEFA (FOSN) -
            # Video 1 (shorts)" GAds row hit this case.)
            ms_subtype = "shorts" if unmatched_ms[0].post_format is PostFormat.REELS_SHORTS else "in-feed"
            gads_subtype_str = youtube_subtype_from_post(unmatched_gads[0])
            if ms_subtype == gads_subtype_str or (
                ms_subtype == "shorts" and gads_subtype_str == "shorts"
            ):
                _absorb_gads(unmatched_ms[0], unmatched_gads[0])
                matched_ms_ids.add(id(unmatched_ms[0]))
                drop_ids.add(id(unmatched_gads[0]))

    # Drop matched GAds rows AND any dead GAds rows (0 impressions + 0 spend).
    skip = drop_ids | dead_gads
    _restore_unpaired_spend(matched_ms_ids)
    return [p for p in posts if id(p) not in skip]


def _git_commit_time(path: Path) -> "datetime | None":
    """Last git commit time touching `path`, as a UTC datetime — or None.

    Used instead of file mtime because CI checkouts reset mtimes to checkout
    time (so mtime always reads as "now"). The commit time is when a CSV was
    actually uploaded/committed, which is what we want for "Additional data".
    Requires full git history (the workflow checks out with fetch-depth: 0).
    """
    import subprocess
    from datetime import datetime as _dt, timezone as _tz
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", str(path)],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=15,
        )
        s = (out.stdout or "").strip()
        if not s:
            return None
        return _dt.fromisoformat(s).astimezone(_tz.utc)
    except Exception:
        return None


def _source_kind_dates(c: dict, exports_root: Path) -> dict[str, str]:
    """Latest upload date (UTC, YYYY-MM-DD) per source kind for a campaign — the git
    COMMIT time of its newest file of that kind (file mtime when there's no git history).
    Used so a channel's "Updated" note reflects when its export was last refreshed,
    not just the date of its newest post."""
    from datetime import datetime as _dt, timezone as _tz
    out: dict[str, str] = {}
    for kind, files in (c.get("sources", {}) or {}).items():
        if not isinstance(files, list):
            continue
        best = ""
        for fname in files:
            path = exports_root / str(fname)
            if not path.exists():
                continue
            ts = _git_commit_time(path) or _dt.fromtimestamp(path.stat().st_mtime, tz=_tz.utc)
            d = ts.strftime("%Y-%m-%d")
            if d > best:
                best = d
        if best:
            out[kind] = best
    return out


# Which uploaded source kinds can carry a post on a given platform (besides Measure).
_PLATFORM_SOURCE_KINDS = {
    Platform.X: ("x_ads",),
    Platform.LINKEDIN: ("linkedin_ads",),
    Platform.FACEBOOK: ("meta_ads",),
    Platform.THREADS: ("meta_ads",),
    Platform.INSTAGRAM: ("meta_ads",),
    Platform.TIKTOK: ("tiktok_ads",),
    Platform.YOUTUBE: ("youtube_paid", "google_ads_campaign", "youtube_organic"),
}


def _campaign_last_updated(c: dict, exports_root: Path) -> tuple[str, str]:
    """Two freshness timestamps for a campaign, as ISO 8601 UTC strings:

      (measure_studio_ts, additional_data_ts)

    - measure_studio_ts: the current run time IF the campaign pulls from a
      Measure Studio group — MS is re-fetched fresh on every refresh, so its
      data is as current as this run. "" when there's no MS group.
    - additional_data_ts: the most recent git COMMIT time among the campaign's
      uploaded ad-platform exports (X / Google Ads / Meta / TikTok / LinkedIn /
      manual MS CSVs). Only moves when a file is actually re-uploaded for THIS
      campaign — not on every refresh. Falls back to file mtime when git
      history isn't available (e.g. an uncommitted local file). "" when none.
    """
    from datetime import datetime as _dt, timezone as _tz

    sources_cfg = c.get("sources", {}) or {}
    has_ms_live = bool(
        sources_cfg.get("measure_studio_group_id")
        or sources_cfg.get("measure_studio_group_ids")
    )
    ms_ts = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if has_ms_live else ""

    file_kinds = (
        "measure_studio", "google_ads_campaign", "youtube_paid", "youtube_organic",
        "x_ads", "meta_ads", "tiktok_ads", "linkedin_ads",
        "delivery_log", "megaphone_custom_report",
    )
    times: list[_dt] = []
    for kind in file_kinds:
        for fname in sources_cfg.get(kind, []) or []:
            path = exports_root / fname
            if not path.exists():
                continue
            ts = _git_commit_time(path) or _dt.fromtimestamp(path.stat().st_mtime, tz=_tz.utc)
            times.append(ts)
    exports_ts = max(times).strftime("%Y-%m-%dT%H:%M:%SZ") if times else ""

    return ms_ts, exports_ts


def _build_data_archive(cfg: dict, exports_root: Path, posts_by_campaign: dict,
                        today: date) -> list[dict]:
    """One entry per source file referenced in campaigns.yaml.

    For each file we record:
      - campaign_id + partner
      - source kind (measure_studio / google_ads_campaign / youtube_paid / x_ads / meta_ads / tiktok_ads)
      - filename (relative to exports_root)
      - file_size_kb (or None if missing)
      - mtime (last modified, ISO date — or "missing")
      - posts_contributed: int (how many parsed posts came from this file)

    This drives the Data Archive page so the operator can audit what's loaded.
    """
    SOURCE_KINDS = (
        "measure_studio", "google_ads_campaign", "youtube_paid", "youtube_organic",
        "x_ads", "meta_ads", "tiktok_ads", "linkedin_ads",
    )
    SOURCE_LABEL = {
        "measure_studio":      "Measure Studio",
        "google_ads_campaign": "Google Ads (YT Paid)",
        "youtube_paid":        "Google Ads (YT Paid)",
        "youtube_organic":     "YouTube Studio (organic)",
        "x_ads":               "X Ads",
        "meta_ads":            "Meta Ads",
        "tiktok_ads":          "TikTok Ads",
        "linkedin_ads":        "LinkedIn Ads",
    }
    # Map source kind → expected NormalizedPost.source.value
    SOURCE_TO_POST = {
        "measure_studio":      "measure_studio",
        "google_ads_campaign": "google_ads_campaign",
        "youtube_paid":        "google_ads_campaign",  # same parser
        "youtube_organic":     "youtube_organic",
        "x_ads":               "x_ads",
        "meta_ads":            "meta_ads",
        "tiktok_ads":          "tiktok_ads",
        "linkedin_ads":        "linkedin_ads",
    }

    archive: list[dict] = []
    for c in cfg["campaigns"]:
        c_id = c["id"]
        sources_cfg = c.get("sources", {}) or {}
        for kind in SOURCE_KINDS:
            for fname in sources_cfg.get(kind, []) or []:
                path = exports_root / fname
                exists = path.exists()
                size_kb = round(path.stat().st_size / 1024, 1) if exists else None
                mtime = ""
                if exists:
                    from datetime import datetime as _dt, timezone as _tz
                    # Git commit time = when it was actually uploaded. File mtime is the
                    # checkout time on CI, so every file would read as "today".
                    _ts = _git_commit_time(path) or _dt.fromtimestamp(path.stat().st_mtime, tz=_tz.utc)
                    mtime = _ts.strftime("%Y-%m-%d")
                # Count posts that came from this kind of source for this campaign
                # (we don't track per-file origin on the post, so this is a
                # per-source-kind count — close enough for audit purposes).
                expected_source = SOURCE_TO_POST[kind]
                posts_contributed = sum(
                    1 for p in posts_by_campaign.get(c_id, [])
                    if p.source.value == expected_source
                )
                archive.append({
                    "campaign_id":     c_id,
                    "partner":         c["partner"],
                    "source_kind":     kind,
                    "source_label":    SOURCE_LABEL[kind],
                    "filename":        fname,
                    "file_size_kb":    size_kb,
                    "last_modified":   mtime or "missing",
                    "exists":          exists,
                    "posts_contributed": posts_contributed,
                })

    return archive


def _js_object_literal_to_json(js: str) -> str:
    """Convert a JS object/array literal to JSON-parseable string.

    Handles: numeric underscores (1_000_000), unquoted keys (id: → "id":),
    single-quoted strings, trailing commas, JS comments.
    Not a general JS parser — assumes data-shaped literals (no functions, regex, etc.).
    """
    # Strip // line comments
    js = re.sub(r'(?<!:)//[^\n]*', '', js)
    # Strip /* ... */ block comments
    js = re.sub(r'/\*[\s\S]*?\*/', '', js)
    # Numeric underscores: 5_910_000 → 5910000 (repeat until stable)
    while re.search(r'(\d)_(\d)', js):
        js = re.sub(r'(\d)_(\d)', r'\1\2', js)
    # Single-quoted strings → double-quoted (only outside of double-quotes; assume no
    # escaped double quotes inside single-quoted strings in our data).
    js = re.sub(r"'((?:[^'\\]|\\.)*)'", lambda m: json.dumps(m.group(1)), js)
    # Unquoted object keys: `id:` → `"id":` (after `{` or `,` or whitespace)
    js = re.sub(r'([\{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', js)
    # Trailing commas: `,]` `,}` → `]` `}`
    js = re.sub(r',(\s*[\]\}])', r'\1', js)
    return js


def _load_design_sample(path: Path) -> dict[str, Any]:
    """Extract JSON-shaped globals from data.sample.js for use as fallback."""
    if not path.exists():
        return {}
    text = path.read_text()
    out: dict[str, Any] = {}
    for name in ("CAMPAIGNS", "TOP_POSTS", "HERO_POST", "TOP_POSTS_ORGANIC",
                 "CHANNELS", "SOURCES", "SIGNALS", "UB_COMPONENTS",
                 "UB_PLATFORM_CPMS", "EPISODES_BY_CAMPAIGN"):
        m = re.search(rf'window\.{name}\s*=\s*(\[[\s\S]*?\n\]|\{{[\s\S]*?\n\}});\s*$', text, re.MULTILINE)
        if not m:
            continue
        try:
            cleaned = _js_object_literal_to_json(m.group(1))
            out[name] = json.loads(cleaned)
        except json.JSONDecodeError as e:
            print(f"  Warn: could not parse window.{name} from data.sample.js: {e}", file=sys.stderr)
    return out


def _sample_campaign_or_compute(cc: CampaignConfig, sample: dict, today: date) -> CampaignSummary:
    sample_campaigns = sample.get("CAMPAIGNS", [])
    row = next((c for c in sample_campaigns if c.get("id") == cc.id), None)
    if not row:
        return rollup_campaign(cc, [], today=today)
    return CampaignSummary(
        id=row["id"],
        partner=row["partner"],
        series=row["series"],
        series_italic=row.get("seriesItalic", ""),
        type=cc.type,  # type: ignore[arg-type]
        flight=row["flight"],
        elapsed_pct=row["elapsedPct"],
        days_left=row.get("daysLeft", 0),
        status=row["status"],
        status_kind=row["statusKind"],
        impressions=Goal(**row["impressions"]),
        budget=Goal(**row["budget"]),
        color=row["color"],
        lead_format=row.get("leadFormat", ""),
        top_channel=row.get("topChannel", ""),
        er=row.get("er", 0.0),
        cpm=row.get("cpm", 0.0),
        episodes=row.get("episodes", 0),
        posts=row.get("posts", 0),
        blurb=row.get("blurb", ""),
        benchmark_category=cc.benchmark_category,
        lifecycle=cc.lifecycle,  # type: ignore[arg-type]
    )


if __name__ == "__main__":
    sys.exit(main())
