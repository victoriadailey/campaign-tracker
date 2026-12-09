"""LinkedIn Ads parser + boosted-post pairing (Ad Set Performance Report)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app.parsers import Platform, Source
from app.parsers.base import Boosting, NormalizedPost
from app.parsers.linkedin_ads import parse
from app.viewer.refresh import _merge_linkedin_ads_into_ms

SAMPLE = Path(__file__).parent / "samples" / "linkedin_ad_set_report_sample.csv"   # frozen 12/8 export (the live upload file changes)


def test_ad_set_report_rows_are_distinct():
    r = parse(str(SAMPLE))
    assert r.ok, r.errors
    assert len(r.rows) == 2
    # Ad Set ID / Ad Set Name identify each row (not the shared campaign id/name).
    assert len({p.post_id_native for p in r.rows}) == 2
    assert {p.post_title for p in r.rows} == {
        "Copilot x FOST - 12.1", "Copilot x FOST - 12.3",
    }
    assert sum(p.impressions_paid for p in r.rows) == 18_318  # 8,214 + 10,104
    assert round(sum(p.ad_spend for p in r.rows), 2) == 227.00


def _ms_li(pid: str, day: int, imps: int) -> NormalizedPost:
    return NormalizedPost(
        source=Source.MEASURE_STUDIO, platform=Platform.LINKEDIN,
        post_id_native=pid, post_title=f"organic {pid}",
        posted_at=datetime(2026, 12, day), boosting=Boosting.ORGANIC,
        impressions_total=imps,   # Measure leaves impressions_organic unset
    )


def test_ad_sets_fold_into_posts_by_date_token():
    ads = parse(str(SAMPLE)).rows
    # Posts listed out of order on purpose: pairing is by date, not position.
    posts = [_ms_li("b", 3, 1_639), _ms_li("a", 1, 3_461)] + ads
    out = _merge_linkedin_ads_into_ms(posts)
    assert len(out) == 2 and all(p.source is Source.MEASURE_STUDIO for p in out)
    by = {p.post_id_native: p for p in out}
    assert by["a"].impressions_total == 3_461 + 8_214      # 12.1 ad set
    assert by["b"].impressions_total == 1_639 + 10_104     # 12.3 ad set
    assert round(by["a"].ad_spend, 2) == 88.60
    assert round(by["b"].ad_spend, 2) == 138.40
