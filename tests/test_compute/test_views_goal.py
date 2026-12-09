"""Views-denominated headline goal (Microsoft FOS Engineered)."""

from __future__ import annotations

from datetime import date

from app.compute.rollup import CampaignConfig, rollup_campaign
from app.parsers.base import Boosting, NormalizedPost, Platform, PostFormat, Source


def _post(pid: str, impr: int, views: int) -> NormalizedPost:
    return NormalizedPost(
        source=Source.MEASURE_STUDIO,
        platform=Platform.INSTAGRAM,
        post_id_native=pid,
        post_title=f"post {pid}",
        post_format=PostFormat.REELS_SHORTS,
        boosting=Boosting.ORGANIC,
        impressions_total=impr,
        views_total=views,
        engagements_total=10,
        er=1.0,
    )


def _cfg(**kw) -> CampaignConfig:
    base = dict(
        id="x", partner="P", series="S", series_italic="S", type="content",
        flight_start=date(2026, 12, 1), flight_end=date(2026, 12, 31),
        impression_goal=0, budget_goal=1000.0, color="ft-1", lead_format="", blurb="",
    )
    base.update(kw)
    return CampaignConfig(**base)


def test_views_goal_tracks_views_and_excludes_added_value():
    posts = [_post("a", 900_000, 500_000), _post("b", 300_000, 200_000),
             _post("AV1", 1_000_000, 800_000)]
    cfg = _cfg(goal_metric="views", views_goal=1_000_000, added_value_match=["AV1"])
    s = rollup_campaign(cfg, posts, today=date(2026, 12, 16))
    assert s.goal_metric == "views"
    # headline = goal-bearing VIEWS (added value excluded), not impressions
    assert s.impressions.delivered == 700_000
    assert s.impressions.goal == 1_000_000
    # real impressions (incl. added value) are still reported separately
    assert s.total_impressions == 2_200_000
    assert s.views == 1_500_000


def test_impressions_goal_unchanged_by_default():
    posts = [_post("a", 900_000, 500_000)]
    s = rollup_campaign(_cfg(impression_goal=2_000_000), posts, today=date(2026, 12, 16))
    assert s.goal_metric == "impressions"
    assert s.impressions.delivered == 900_000
    assert s.impressions.goal == 2_000_000
    assert s.total_impressions is None


def test_goal_exclude_post_ids_kept_out_of_headline_views():
    posts = [_post("a", 900_000, 500_000), _post("MFS", 1_600_000, 1_000_000)]
    cfg = _cfg(goal_metric="views", views_goal=1_000_000, goal_exclude_post_ids=["MFS"],
               budget_includes_added_value=True)
    s = rollup_campaign(cfg, posts, today=date(2026, 12, 16))
    assert s.impressions.delivered == 500_000      # MFS's 1M views not in the headline
    assert s.total_impressions == 2_500_000        # still counted in real impressions
