"""Meta Ads `Views` column opt-in (campaigns.yaml: meta_ads_views_from_export)."""
from pathlib import Path

from app.parsers.meta_ads import parse
from app.viewer.refresh import apply_meta_views_column

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "meta_ads_views_column_sample.csv"   # frozen copy; the live campaign file gets replaced by uploads


def test_default_parser_still_uses_impressions_as_views():
    rows = parse(str(FIXTURE)).rows
    mfs = next(p for p in rows if p.post_title.endswith("Made for Social"))
    assert mfs.views_paid == mfs.impressions_paid == 30497


def test_opt_in_uses_the_views_column():
    rows = parse(str(FIXTURE)).rows
    assert apply_meta_views_column(rows) == 3
    by = {p.post_title: p for p in rows}
    assert by["FOS Engineered - F1 - Made for Social"].views_paid == 32257
    assert by["FOS Engineered - F1 - Cutdown 1"].views_paid == 8724
    assert by["FOS Engineered - F1 - Cutdown 2"].views_paid == 2754
    # delivery / spend are untouched
    assert by["FOS Engineered - F1 - Made for Social"].impressions_paid == 30497
    assert by["FOS Engineered - F1 - Made for Social"].ad_spend == 236.62


def test_rows_without_a_views_value_are_left_alone():
    rows = parse(str(FIXTURE)).rows
    for p in rows:
        p.raw = {k: v for k, v in p.raw.items() if k != "Views"}
    before = [p.views_paid for p in rows]
    assert apply_meta_views_column(rows) == 0
    assert [p.views_paid for p in rows] == before


def test_archived_cutdowns_file_is_one_instagram_row_with_known_totals():
    arch = FIXTURE.with_name("microsoft_fos_engineered_26_27_meta_ads_archived_cutdowns.csv")
    rows = parse(str(arch)).rows
    assert len(rows) == 1
    p = rows[0]
    assert p.post_title == "Microsoft: FOS Engineered 1 (Formula 1) - Cutdowns"
    assert p.platform.value == "instagram"
    assert (p.impressions_paid, p.ad_spend) == (2133, 21.74)
    apply_meta_views_column(rows)
    assert p.views_paid == 2389
