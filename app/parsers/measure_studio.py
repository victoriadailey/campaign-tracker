"""Measure Studio CSV parser. Wide table → long normalized rows."""

from __future__ import annotations

import io
from datetime import datetime
from typing import IO, Any

import pandas as pd

from app.parsers.base import (
    Boosting,
    NormalizedPost,
    ParseResult,
    Platform,
    PostFormat,
    Source,
)

METADATA_ROWS = 7

PLATFORM_LABEL_MAP: dict[str, Platform] = {
    "Instagram": Platform.INSTAGRAM,
    "Facebook": Platform.FACEBOOK,
    "YouTube": Platform.YOUTUBE,
    "TikTok": Platform.TIKTOK,
    "X": Platform.X,
    "Twitter": Platform.X,
    "LinkedIn": Platform.LINKEDIN,
    "Snapchat": Platform.SNAPCHAT,
    "Threads": Platform.THREADS,
    "Snapchat Profile": Platform.SNAPCHAT,  # MS export uses this label for the profile feed
    "Threads": Platform.THREADS,
}

PLATFORM_METRIC_MAPS: dict[Platform, dict[str, str]] = {
    Platform.YOUTUBE: {
        "views_total": "YouTube Views - Total",
        "views_organic": "YouTube Views - Organic",
        "views_paid": "YouTube Views - Paid",
        "impressions_paid": "YouTube Impressions - Paid",
        "impressions_organic": "YouTube Thumbnail Impressions - Total",
        "engagements_total": "YouTube Total Engagements - Total",
        "engagements_organic": "YouTube Total Engagements - Organic",
        "engagements_paid": "YouTube Total Engagements - Paid",
        "er": "YouTube Engagement Rate - Total",
        "ad_spend": "YouTube Ad Spend - Paid",
        "cpm": "YouTube CPM - Paid",
        "cpv": "YouTube CPV - Paid",
        "cpc": "YouTube CPC - Paid",
        "ctr": "YouTube CTR - Paid",
        "watch_time_min": "YouTube Watch Time (minutes) - Total",
        "avg_watch_time_sec": "YouTube Average Watch Time - Total",
    },
    Platform.INSTAGRAM: {
        "views_total": "Instagram Views - Total",
        "views_organic": "Instagram Views - Organic",
        "views_paid": "Instagram Video Views - 3s - Paid",
        "reach_total": "Instagram Reach - Total",
        "reach_organic": "Instagram Reach - Organic",
        "reach_paid": "Instagram Reach - Paid",
        "impressions_paid": "Instagram Impressions - Paid",
        "engagements_total": "Instagram Total Engagements - Total",
        "engagements_organic": "Instagram Total Engagements - Organic",
        "er": "Instagram Engagement Rate - Views - Total",
        "ad_spend": "Instagram Ad Spend - Paid",
        "cpm": "Instagram CPM - Paid",
        "cpc": "Instagram CPC - Paid",
        "ctr": "Instagram CTR - Paid",
    },
    Platform.FACEBOOK: {
        "views_total": "Facebook Views - Total",
        "views_organic": "Facebook Views - Organic",
        "views_paid": "Facebook Views - Paid",
        "impressions_paid": "Facebook Impressions - Paid",
        "reach_total": "Facebook Reach - Total",
        "reach_organic": "Facebook Reach - Organic",
        "reach_paid": "Facebook Reach - Paid",
        "engagements_total": "Facebook Total Engagements - Total",
        "er": "Facebook Engagement Rate - Views - Total",
        "ad_spend": "Facebook Ad Spend - Paid",
        "cpm": "Facebook CPM - Paid",
        "cpc": "Facebook CPC - Paid",
        "ctr": "Facebook CTR - Paid",
        "watch_time_min": "Facebook Watch Time (minutes) - Total",
        "avg_watch_time_sec": "Facebook Average Watch Time - Total",
    },
    Platform.X: {
        "views_total": "X Views - Total",
        "views_organic": "X Views - Organic",
        "views_paid": "X Views - Paid",
        "impressions_total": "X Impressions - Total",
        "impressions_organic": "X Impressions - Organic",
        "impressions_paid": "X Impressions - Paid",
        "engagements_total": "X Total Engagements - Total",
        "er": "X Engagement Rate - Total",
    },
    Platform.TIKTOK: {
        "views_total": "TikTok Views - Total",
        "views_organic": "TikTok Views - Organic",
        "views_paid": "TikTok Views - Paid",
        "reach_total": "TikTok Reach - Total",
        "impressions_paid": "TikTok Impressions - Paid",
        "engagements_total": "TikTok Total Engagements - Total",
        "engagements_organic": "TikTok Total Engagements - Organic",
        "engagements_paid": "TikTok Total Engagements - Paid",
        "er": "TikTok Engagement Rate - Total",
        "ad_spend": "TikTok Ad Spend - Paid",
        "cpm": "TikTok CPM - Paid",
        "cpc": "TikTok CPC - Paid",
        "ctr": "TikTok CTR - Paid",
        "watch_time_min": "TikTok Watch Time (minutes) - Total",
        "avg_watch_time_sec": "TikTok Average Watch Time - Total",
    },
    Platform.LINKEDIN: {
        "views_total": "LinkedIn Views - Total",
        "impressions_total": "LinkedIn Impressions - Total",
        "engagements_total": "LinkedIn Total Engagements - Total",
        "er": "LinkedIn Engagement Rate - Total",
    },
    Platform.THREADS: {
        # Threads exposes no impressions column — views ARE the delivered
        # count (like X). The views→impressions fallback below maps it downstream.
        "views_total": "Threads Views - Total",
        "engagements_total": "Threads Total Engagements - Total",
        "er": "Threads Engagement Rate - Total",
    },
    Platform.SNAPCHAT: {
        # MS export uses "Snapchat Profile" prefix (not "Snapchat Publisher").
        # Snapchat has no separate impressions metric — views ARE the
        # impression count on Snapchat. `_pick_impressions()` falls back from
        # impressions_total → views_total, so mapping views here gives us a
        # working impression number downstream.
        "views_total": "Snapchat Profile Views - Total",
        "views_organic": "Snapchat Profile Spotlight Views - Organic",
        "views_paid": "Snapchat Profile Spotlight Views - Paid",
        "reach_total": "Snapchat Profile Unique Viewers - Total",
        "engagements_total": "Snapchat Profile Total Engagements - Total",
        "er": "Snapchat Profile Engagement Rate - Total",
    },
}

# Measure renamed some export columns after this parser was written. If the
# canonical column is absent/blank on a row, fall back to its current name.
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "Instagram Views - Total": ("Instagram Views - Instagram - Total",),
    "Facebook Reach - Total": ("Facebook Reach - Total (Deprecated)",),
    "Facebook Reach - Organic": ("Facebook Reach - Organic (Deprecated)",),
    "Facebook Reach - Paid": ("Facebook Reach - Paid (Deprecated)",),
}

BOOSTING_MAP: dict[str, Boosting] = {
    "Organic": Boosting.ORGANIC,
    "Boosted": Boosting.BOOSTED,
    "Dark": Boosting.DARK,
    "": Boosting.UNKNOWN,
}


def parse(
    file: IO[bytes] | str | bytes,
    organic_only_for: set[Platform] | None = None,
) -> ParseResult:
    """Parse a Measure Studio CSV.

    Args:
        file: file path / bytes / file-like
        organic_only_for: if provided, paid metrics are zeroed out for these platforms.
            Used by the Portfolio Players pipeline where dedicated X Ads + YT Paid exports
            provide the authoritative paid numbers — we don't want to double-count MS.
    """
    warnings: list[str] = []
    errors: list[str] = []
    organic_only_for = organic_only_for or set()

    df = _read_csv(file)
    if df is None:
        return ParseResult(
            rows=[],
            detected_source=Source.MEASURE_STUDIO,
            errors=["Could not parse file as Measure Studio CSV"],
        )

    # MS exports come in two shapes:
    #   - Wide (default): per-platform metric columns + Post Group(s) + Time Published + Post ID
    #   - Simple summary: platform-agnostic Impressions/Reach/Views/Engagements columns
    # Both have "Post Platform", "Post Title", and "Organic / Boosted / Dark".
    is_wide = "Post Group(s)" in df.columns
    minimum_required = {"Post Platform", "Post Title", "Organic / Boosted / Dark", "Date Published"}
    missing = minimum_required - set(df.columns)
    if missing:
        errors.append(f"Missing required columns: {sorted(missing)}")
        return ParseResult(rows=[], detected_source=Source.MEASURE_STUDIO, errors=errors)

    rows: list[NormalizedPost] = []
    skipped = 0
    for raw in df.to_dict("records"):
        label = (raw.get("Post Platform") or "").strip()
        platform = PLATFORM_LABEL_MAP.get(label, Platform.UNKNOWN)
        if platform is Platform.UNKNOWN:
            skipped += 1
            continue
        post = _row_to_post(raw, platform) if is_wide else _row_to_post_simple(raw, platform)
        if platform in organic_only_for:
            # MS reports `*_total` as organic + paid combined. For platforms whose paid
            # data we get from a dedicated source (X Ads, Google Ads YT), we have to
            # also reduce `*_total` to the organic share — otherwise paid impressions
            # get counted twice (once in MS total, once in the dedicated source).
            if post.impressions_organic is not None:
                post.impressions_total = post.impressions_organic
            elif post.impressions_paid:
                # No explicit organic but paid is set — total - paid = organic share
                post.impressions_total = max(0, (post.impressions_total or 0) - post.impressions_paid)
            if post.views_organic is not None:
                post.views_total = post.views_organic
            elif post.views_paid:
                post.views_total = max(0, (post.views_total or 0) - post.views_paid)
            if post.reach_organic is not None:
                post.reach_total = post.reach_organic
            # YouTube engagement quirk: MS exports `Engagements - Organic` as
            # `Total - Paid`, but the "Paid" column on cross-posted videos
            # contains Google Ads' interaction count (clicks + watch progress)
            # which is much larger than the real L+C+S total. That makes Organic
            # negative on export; _to_int() abs()'s it into a bogus huge positive
            # (e.g. -17805 → 17805 when the real total is 105). Trust the
            # `engagements_total` column directly — it's the genuine L+C+S sum.
            # Only believe `engagements_organic` if it's sane (≤ total).
            if (
                post.engagements_organic is not None
                and post.engagements_total is not None
                and post.engagements_organic <= post.engagements_total
            ):
                post.engagements_total = post.engagements_organic
            # else: keep engagements_total as MS reported it (real L+C+S sum).
            # Now zero out the paid fields — they'll be supplied by the dedicated source.
            post.views_paid = None
            post.impressions_paid = None
            post.reach_paid = None
            post.engagements_paid = None
            post.ad_spend = None
            post.cpm = None
            post.cpv = None
            post.cpc = None
        rows.append(post)

    if skipped:
        warnings.append(f"Skipped {skipped} rows with unknown Post Platform")

    suggested = sorted({g for r in rows for g in r.post_groups})

    return ParseResult(
        rows=rows,
        detected_source=Source.MEASURE_STUDIO,
        warnings=warnings,
        errors=errors,
        suggested_campaign_ids=suggested,
    )


def _read_csv(file: IO[bytes] | str | bytes) -> pd.DataFrame | None:
    if isinstance(file, bytes):
        file = io.BytesIO(file)
    try:
        return pd.read_csv(
            file, skiprows=METADATA_ROWS, dtype=str, keep_default_na=False, low_memory=False
        )
    except (pd.errors.ParserError, ValueError, FileNotFoundError):
        return None


def _row_to_post(raw: dict[str, Any], platform: Platform) -> NormalizedPost:
    posted_at = _parse_timestamp(raw.get("Date Published"), raw.get("Time Published"))
    duration = _to_float(raw.get("Video Duration (seconds)"))
    post_groups = _parse_post_groups(raw.get("Post Group(s)"))
    boosting_label = (raw.get("Organic / Boosted / Dark") or "").strip()

    post = NormalizedPost(
        source=Source.MEASURE_STUDIO,
        platform=platform,
        post_id_native=_str(raw.get("Post ID")),
        internal_reference_id=_str(raw.get("Internal Reference ID")),
        post_url=_str(raw.get("Post URL")),
        account_name=_str(raw.get("Account Name")),
        account_handle=_str(raw.get("Account Handle")),
        post_title=_str(raw.get("Post Title")),
        post_description=_str(raw.get("Post Description")),
        posted_at=posted_at,
        duration_sec=duration,
        post_format=_classify_format(raw.get("Post Type"), duration, platform),
        boosting=BOOSTING_MAP.get(boosting_label, Boosting.UNKNOWN),
        post_groups=post_groups,
        raw=raw,
    )

    for field_name, col_name in PLATFORM_METRIC_MAPS.get(platform, {}).items():
        value = raw.get(col_name)
        if value is None or value == "":
            for alias in COLUMN_ALIASES.get(col_name, ()):
                value = raw.get(alias)
                if value not in (None, ""):
                    break
        if value is None or value == "":
            continue
        if field_name in {"er", "ad_spend", "cpm", "cpv", "cpc", "ctr",
                          "watch_time_min", "avg_watch_time_sec"}:
            setattr(post, field_name, _to_float(value))
        else:
            setattr(post, field_name, _to_int(value))

    # Instagram / Facebook / TikTok exports carry Impressions - Paid but no total-impressions
    # column. Measure's API reported impressions = paid impressions + organic views
    # (verified against the API on PwC: FB 183,589 + 409 = 183,998; IG 90,608 +
    # 43,481 = 134,089; TikTok on Huntington: 219,039 + 57,360 = 276,399), so
    # rebuild that when the total isn't given.
    if platform in (Platform.FACEBOOK, Platform.INSTAGRAM, Platform.TIKTOK) and post.impressions_total is None \
            and post.impressions_paid:
        post.impressions_total = post.impressions_paid + (post.views_organic or 0)

    # IG Stories, X, Threads and LinkedIn don't reliably expose an impressions
    # column in the export (IG Stories report Views/Reach; X "impressions" ==
    # Views; Threads reports Views only; LinkedIn impressions are often blank).
    # Use Views as the delivered-impressions proxy when nothing else set a
    # total, so these posts don't read 0. (User-confirmed mapping for Copilot.)
    if post.impressions_total is None and platform in (
        Platform.INSTAGRAM, Platform.X, Platform.THREADS, Platform.LINKEDIN
    ):
        post.impressions_total = post.views_total

    # Facebook dark ads: Measure leaves "Total Engagements - Total" blank and
    # reports the paid interactions piecemeal (reactions, Reels comments, shares).
    # Engagements = their sum (NYLI "NIL Toolkit": 9 likes + 1 comment + 1 share =
    # 11, the figure the API reported). Link clicks fill the click count.
    if platform is Platform.FACEBOOK:
        if post.engagements_total is None:
            parts = [
                _to_int(raw.get(c)) for c in (
                    "Facebook Likes - Paid", "Facebook Love Reactions - Paid",
                    "Facebook Wow Reactions - Paid", "Facebook Haha Reactions - Paid",
                    "Facebook Anger Reactions - Paid", "Facebook Sad Reactions - Paid",
                    "Facebook Reels Comments - Paid", "Facebook Shares - Paid",
                )
            ]
            if any(v is not None for v in parts):
                eng = sum(v or 0 for v in parts)
                post.engagements_paid = post.engagements_paid if post.engagements_paid is not None else eng
                post.engagements_total = eng
                if post.impressions_total:
                    post.er = eng / post.impressions_total * 100
        _lc = _to_int(raw.get("Facebook Link Clicks - Paid"))
        if _lc is not None:
            post.link_clicks_paid = _lc
            post.clicks_paid = _lc

    # Instagram dark ads: same pattern as Facebook. "Total Engagements - Total" is
    # blank and the paid interactions come as separate Likes / Comments / Saves /
    # Shares - Paid columns. Engagements = their sum.
    if platform is Platform.INSTAGRAM and post.engagements_total is None:
        parts = [
            _to_int(raw.get(c)) for c in (
                "Instagram Likes - Paid", "Instagram Comments - Paid",
                "Instagram Saves - Paid", "Instagram Shares - Paid",
            )
        ]
        if any(v is not None for v in parts):
            eng = sum(v or 0 for v in parts)
            post.engagements_paid = post.engagements_paid if post.engagements_paid is not None else eng
            post.engagements_total = eng
            if post.impressions_total:
                post.er = eng / post.impressions_total * 100

    # YouTube: "Thumbnail Impressions - Total" is the organic impression count
    # (same convention as the YouTube Studio export). Delivered impressions =
    # paid impressions + organic thumbnail impressions.
    if platform is Platform.YOUTUBE and post.impressions_organic is not None:
        post.impressions_total = (post.impressions_paid or 0) + post.impressions_organic

    # YouTube engagements: in exports, "Total Engagements - Total" equals the
    # ORGANIC count (likes/comments/shares) while the paid interaction count
    # (Google Ads clicks + watch progress) sits in its own "- Paid" column.
    # Delivered engagements = organic + paid, matching how the Google Ads merge
    # reports paid YouTube engagements.
    if (platform is Platform.YOUTUBE and post.engagements_paid
            and post.engagements_organic is not None
            and post.engagements_total == post.engagements_organic):
        post.engagements_total = post.engagements_organic + post.engagements_paid
        if post.impressions_total:
            post.er = post.engagements_total / post.impressions_total * 100

    # X exports carry "X Views" (Measure's delivery count: Total / Organic / Paid)
    # and, if selected, "X Video Views" (actual video plays). The rollups and the
    # X Ads merge read impressions_* for delivery and views_* for video plays, so:
    #   - delivery (impressions_*) <- "X Views - *" (MS's own paid split included,
    #     which tells the X Ads merge that MS already captured the paid side);
    #   - video plays (views_*)    <- "X Video Views - *" when present, else left
    #     empty so delivery counts aren't mislabelled as plays.
    if platform is Platform.X:
        def _xi(col: str) -> int | None:
            v = raw.get(col)
            return None if v in (None, "") else _to_int(v)
        if post.impressions_total is None:
            post.impressions_total = _xi("X Views - Total")
        if post.impressions_organic is None:
            post.impressions_organic = _xi("X Views - Organic")
        if post.impressions_paid is None:
            post.impressions_paid = _xi("X Views - Paid")
        # Organic engagements = the organic share of likes / replies / retweets /
        # profile clicks / link clicks (None when the template omits them all).
        _org_cols = ("X Likes - Organic", "X Replies - Organic", "X Retweets - Organic",
                     "X Profile Clicks - Organic", "X Link Clicks - Organic")
        _org_vals = [_xi(c) for c in _org_cols]
        if any(v is not None for v in _org_vals):
            post.engagements_organic = sum(v or 0 for v in _org_vals)
        post.views_total = _xi("X Video Views - Total")
        post.views_organic = _xi("X Video Views - Organic")
        post.views_paid = _xi("X Video Views - Paid")

    return post


def _row_to_post_simple(raw: dict[str, Any], platform: Platform) -> NormalizedPost:
    """Parse a row from the SIMPLE MS export shape (no Post Group, no per-platform blocks).

    Columns: Account Name, Account Handle, Post URL, Post Title, Post Platform, Post Type,
             Organic / Boosted / Dark, Date Published, Impressions, Reach, Views, Engagements
    """
    posted_at = _parse_timestamp(raw.get("Date Published"), raw.get("Time Published"))
    duration = _to_float(raw.get("Video Duration (seconds)"))
    boosting_label = (raw.get("Organic / Boosted / Dark") or "").strip()
    title = _str(raw.get("Post Title")) or ""
    # Synthetic Post ID when missing (most simple exports drop it)
    synthetic_id = _str(raw.get("Post ID")) or f"{platform.value}:{_str(raw.get('Post URL')) or title[:60]}"

    impressions = _to_int(raw.get("Impressions"))
    reach = _to_int(raw.get("Reach"))
    views = _to_int(raw.get("Views"))
    engagements = _to_int(raw.get("Engagements"))

    boosting = BOOSTING_MAP.get(boosting_label, Boosting.UNKNOWN)

    # Split into organic vs paid based on boosting state. The simple export doesn't
    # break this out — we infer: organic posts contribute fully to organic columns,
    # boosted/dark contribute fully to paid columns. Not perfectly accurate for
    # boosted (which has BOTH), but the most reasonable default.
    is_organic = boosting is Boosting.ORGANIC
    is_paid = boosting in (Boosting.BOOSTED, Boosting.DARK)

    post = NormalizedPost(
        source=Source.MEASURE_STUDIO,
        platform=platform,
        post_id_native=synthetic_id,
        post_url=_str(raw.get("Post URL")),
        account_name=_str(raw.get("Account Name")),
        account_handle=_str(raw.get("Account Handle")),
        post_title=title,
        posted_at=posted_at,
        duration_sec=duration,
        post_format=_classify_format(raw.get("Post Type"), duration, platform),
        boosting=boosting,
        post_groups=[],  # not in this export — caller filters by file, not by group
        impressions_total=impressions,
        impressions_organic=impressions if is_organic else None,
        impressions_paid=impressions if is_paid else None,
        reach_total=reach,
        views_total=views,
        views_organic=views if is_organic else None,
        views_paid=views if is_paid else None,
        engagements_total=engagements,
        engagements_organic=engagements if is_organic else None,
        engagements_paid=engagements if is_paid else None,
        er=(engagements / impressions * 100) if engagements is not None and impressions else None,
        raw=raw,
    )
    return post


def _classify_format(post_type: str | None, duration_sec: float | None, platform: Platform) -> PostFormat:
    pt = (post_type or "").lower()
    if "reel" in pt or "short" in pt or "spotlight" in pt:
        return PostFormat.REELS_SHORTS
    # Check carousel/photo BEFORE story. MS uses 'Carousels & Saved Stories' for
    # carousel posts that allow Story-style attachments — those are feed carousels,
    # not Stories. The substring 'stories' would otherwise mis-bucket them.
    if "carousel" in pt or "photo" in pt or "image" in pt:
        return PostFormat.STATIC
    if "story" in pt or "stories" in pt:
        return PostFormat.STORY
    if "text" in pt:
        return PostFormat.TEXT
    if "video" in pt:
        if platform is Platform.YOUTUBE:
            if duration_sec is not None and duration_sec >= 90:
                return PostFormat.YOUTUBE_LONG
            return PostFormat.REELS_SHORTS
        return PostFormat.FEED_VIDEO
    return PostFormat.OTHER


def _parse_post_groups(value: Any) -> list[str]:
    if not value:
        return []
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _parse_timestamp(date_str: Any, time_str: Any) -> datetime | None:
    if not date_str:
        return None
    try:
        date_part = str(date_str).strip()
        time_part = (str(time_str).strip() if time_str else "00:00")
        if len(time_part) == 5:
            time_part += ":00"
        return datetime.fromisoformat(f"{date_part}T{time_part}")
    except (ValueError, TypeError):
        return None


def _str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def _to_int(value: Any) -> int | None:
    """Parse to int; take abs() to normalize MS export bug.

    Measure Studio exports negative numbers in some YouTube columns (e.g.,
    'YouTube Total Engagements - Organic = -6325'). These are data export bugs,
    not real negative metrics. We flip all negatives to positives at parse time.
    Metric values are inherently non-negative — views, impressions, engagements,
    spend, etc. cannot meaningfully be negative.
    """
    if value is None or value == "":
        return None
    try:
        return abs(int(float(str(value).replace(",", ""))))
    except (ValueError, TypeError):
        return None


def _to_float(value: Any) -> float | None:
    """Parse to float; take abs() — see _to_int doc for rationale."""
    if value is None or value == "":
        return None
    try:
        return abs(float(str(value).replace(",", "").replace("%", "")))
    except (ValueError, TypeError):
        return None
