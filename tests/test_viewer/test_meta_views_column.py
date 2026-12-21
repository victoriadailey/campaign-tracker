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


def test_views_column_is_summed_when_an_ad_spans_several_rows(tmp_path):
    f = tmp_path / "ads.csv"
    f.write_text(
        "Reporting starts,Reporting ends,Ad name,Impressions,Reach,Amount spent (USD),Views\n"
        "2026-11-01,2026-12-13,Ad A,100,90,10,120\n"
        "2026-11-01,2026-12-13,Ad A,50,40,5,\"1,030\"\n"
        "2026-11-01,2026-12-13,Ad B,10,9,1,15\n"
    )
    rows = parse(str(f)).rows
    apply_meta_views_column(rows)
    by = {p.post_title: p for p in rows}
    assert by["Ad A"].views_paid == 1150
    assert by["Ad A"].impressions_paid == 150
    assert by["Ad B"].views_paid == 15


def test_yt_public_views_opt_in():
    from app.parsers.google_ads_campaign import parse as parse_gads
    from app.viewer.refresh import apply_yt_public_views

    sample = Path(__file__).resolve().parents[1] / "fixtures" / "gads_public_views_sample.csv"
    rows = parse_gads(str(sample)).rows
    by = {p.post_title: p for p in rows}
    pre = by["Microsoft: FOS Engineered 1 - Formula 1 (pre-roll)"]
    assert pre.views_paid == 191615            # default: TrueView views
    assert apply_yt_public_views(rows) == 5
    assert pre.views_paid == 328483            # opt-in: YouTube public views
    assert by["Microsoft: FOS Engineered 1 - Formula 1 (pre-roll) - Broad"].views_paid == 21225
    assert pre.impressions_paid == 399448      # delivery untouched


INTERACTIONS = Path(__file__).resolve().parents[1] / "fixtures" / "meta_ads_interactions_sample.csv"   # frozen 12/14 ad-level export


def test_interactions_opt_in_sets_engagements_and_er_and_sums_multi_row_ads():
    from app.viewer.refresh import apply_meta_interactions_column
    rows = parse(str(INTERACTIONS)).rows
    by = {p.post_title: p for p in rows}
    assert "Microsoft: Branded Article - F1 Engineered (1)" not in by      # not in this export
    assert apply_meta_interactions_column(rows) == 3                       # the zero-delivery AV row is skipped by the parser
    assert by["FOS Engineered - F1 - Made for Social"].engagements_paid == 628
    assert by["FOS Engineered - F1 - Cutdown 1"].engagements_paid == 77     # 29 + 34 + 14 across 3 ad rows
    assert by["FOS Engineered - F1 - Cutdown 2"].engagements_paid == 6      # blank counts as 0
    assert round(by["FOS Engineered - F1 - Made for Social"].er, 4) == round(628 / 122499, 4)


def test_without_the_opt_in_interactions_are_ignored():
    rows = parse(str(INTERACTIONS)).rows
    assert all(not p.engagements_paid for p in rows)


def test_meta_ads_exclude_ads_drops_named_ads_case_insensitively():
    from app.viewer.refresh import drop_meta_ads
    rows = parse(str(INTERACTIONS)).rows
    assert len(rows) == 3
    kept = drop_meta_ads(rows, ["fos engineered - f1 - cutdown 1"])
    assert sorted(p.post_title for p in kept) == ["FOS Engineered - F1 - Cutdown 2", "FOS Engineered - F1 - Made for Social"]
    assert drop_meta_ads(rows, []) is rows            # nothing configured -> untouched
    assert drop_meta_ads(rows, ["no such ad"]) == rows


REACTIONS = Path(__file__).resolve().parents[1] / "fixtures" / "meta_ads_reactions_sample.csv"   # frozen 12/21 ad-level export (no Interactions column)


def test_reactions_opt_in_replaces_video_play_inflated_post_engagements():
    from app.viewer.refresh import apply_meta_reactions_engagements
    rows = parse(str(REACTIONS)).rows
    by = {p.post_title: p for p in rows}
    # default: "Post engagements" (counts video plays) -> 82,131 on 793,581 impressions
    assert by["Spectrum: Fueling Dreams S2 Video 2 (Blazers)"].engagements_paid == 82131
    assert apply_meta_reactions_engagements(rows) == 5
    v2 = by["Spectrum: Fueling Dreams S2 Video 2 (Blazers)"]
    assert v2.engagements_paid == v2.engagements_total == 375 + 8 + 48 + 17     # reactions + comments + shares + saves
    assert round(v2.er, 5) == round(448 / 793581, 5)
    assert v2.impressions_paid == 793581 and v2.ad_spend == 3115.56             # delivery / spend untouched
