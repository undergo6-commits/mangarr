"""Fork: spotting series matched to the wrong metadata entry."""

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import match_check
from mangarr.api import source_report as report_api
from mangarr.models import Base, Chapter, Series, SeriesSourceLink


def _series(**kw):
    base = dict(id=1, title="Past Life Regressor", provider_title="Past Life Regressor",
                title_english="", title_romaji="", title_native="", alt_titles="",
                search_title="", folder_name="", mangaupdates_id=59619220568,
                anilist_id=None, total_chapters=29, match_confirmed="", cover_url="")
    base.update(kw)
    return SimpleNamespace(**base)


REINCARNATOR_LINKS = [("asura", "Reincarnator"), ("webtoons", "Reincarnator"),
                      ("mangadex", "Past Life Regressor"), ("wikipedia", "Something else")]


def test_wrong_match_is_flagged_for_count_sites_and_folder():
    reasons = match_check.check(_series(folder_name="Reincarnator"), 162.0, REINCARNATOR_LINKS)
    assert len(reasons) == 3
    assert "chapter 162" in reasons[0] and "29" in reasons[0]
    assert "2 of 3 linked sites" in reasons[1]
    assert "Reincarnator" in reasons[2]


def test_right_match_with_aliases_is_quiet():
    series = _series(title="Past Life Returner", provider_title="Past Life Returner",
                     alt_titles="Past Life Regressor\nReincarnator\nJeongsaengja",
                     folder_name="Reincarnator", total_chapters=161,
                     mangaupdates_id=44280046645)
    assert match_check.check(series, 162.0, REINCARNATOR_LINKS) == []


@pytest.mark.parametrize("folder", ["Past Life Regressor (2022)", "past-life regressor", ""])
def test_folder_variants_match(folder):
    series = _series(folder_name=folder, total_chapters=None)
    assert match_check.check(series, 5.0, []) == []


def test_confirmed_match_is_not_a_suspect_until_rematched():
    series = _series(folder_name="Reincarnator", match_confirmed="mangaupdates:59619220568")
    assert match_check.suspect_of(series, 162.0, REINCARNATOR_LINKS) is None
    series.mangaupdates_id = 1
    assert match_check.suspect_of(series, 162.0, REINCARNATOR_LINKS) is not None


def test_one_odd_site_is_not_enough():
    links = [("asura", "Past Life Regressor"), ("weebcentral", "Reincarnator"),
             ("mangadex", "Past Life Regressor")]
    assert match_check.check(_series(total_chapters=None), 10.0, links) == []


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def test_list_and_confirm(session):
    series = Series(title="Parasite", sort_title="parasite", mangaupdates_id=51616751314,
                    total_chapters=7, folder_name="Kiseijuu")  # not one of the entry's names
    for n in (1, 2, 64):
        series.chapters.append(Chapter(number=float(n), downloaded=True, file_path=f"/m/{n}"))
    series.source_links.append(SeriesSourceLink(source_name="atsumaru", external_id="a",
                                                external_title="Parasyte"))
    session.add(series)
    session.add(Series(title="Fine", sort_title="fine", mangaupdates_id=2, total_chapters=10))
    await session.commit()

    out = await report_api.match_check_list(session)
    assert [s["title"] for s in out["suspects"]] == ["Parasite"]
    assert "chapter 64" in out["suspects"][0]["reasons"][0]

    await report_api.confirm_match(series.id, session)
    assert (await report_api.match_check_list(session))["suspects"] == []


# ---------------------------------------------------------- folder's source

def test_origin_source_title_outside_the_entry_is_flagged():
    series = _series(folder_name="Reincarnator", total_chapters=None)
    links = [("suwa-1", "Reincarnator")]
    reasons = match_check.check(series, 5.0, links, "suwa-1", "Asura Scans (EN)")
    assert reasons == [
        "Asura Scans (EN), where your files came from, calls it “Reincarnator”, "
        "a name this entry doesn't list"
    ]


def test_origin_that_dropped_the_series_is_flagged():
    series = _series(title="Reincarnator", provider_title="Reincarnator",
                     folder_name="Reincarnator", total_chapters=None)
    reasons = match_check.check(series, 5.0, [], "suwa-1", "Asura Scans (EN)", origin_missing=True)
    assert reasons == ["Asura Scans (EN), where your files came from, no longer lists “Reincarnator”"]
    # not searched yet: no warning
    assert match_check.check(series, 5.0, [], "suwa-1", "Asura Scans (EN)") == []


def test_origin_suggestion_and_override():
    from mangarr import origin

    values = {"suwayomi_enabled": "true",
              "suwayomi_sources": '[{"id": "77", "name": "Asura Scans (EN)", "lang": "en"}]'}
    root = SimpleNamespace(path="/media/suwayomi/Asura Scans (EN)", origin_source="")
    assert origin.effective(root, values) == "suwa-77"
    root.origin_source = "-"
    assert origin.effective(root, values) == ""
    root.origin_source = "mangadex"
    assert origin.effective(root, values) == "mangadex"
    assert origin.effective(SimpleNamespace(path="/media/smanga", origin_source=""), values) == ""
    assert origin.folder_title(SimpleNamespace(folder_name="Fate Apocrypha (2016)")) == "Fate Apocrypha"


# --- identity rules v3: current chapter count, folder leaf, confirmed hidden

def _with_catalog(series, total, mu=None, state="", key=""):
    import json
    series.identity_detail = json.dumps({"catalog": {
        "mangaupdates_id": mu if mu is not None else series.mangaupdates_id,
        "total_chapters": total}})
    series.identity_state = state
    series.identity_key = key
    return series


def test_current_catalog_count_replaces_stale_saved_count():
    series = _with_catalog(_series(total_chapters=130), "175")
    assert match_check.entry_chapters(series) == 175
    assert match_check.check(series, 175.0, []) == []


def test_stale_count_still_flags_a_real_overshoot():
    series = _with_catalog(_series(total_chapters=40), "40")
    reasons = match_check.check(series, 71.0, [])
    assert len(reasons) == 1 and "chapter 71" in reasons[0] and "40 chapters" in reasons[0] and "this entry" in reasons[0]


def test_catalog_count_for_another_entry_is_ignored():
    series = _with_catalog(_series(total_chapters=29), "400", mu=123)
    assert match_check.entry_chapters(series) == 29


def test_full_path_folder_compares_only_its_name():
    series = _series(folder_name="/media/suwayomi/Weeb Central (EN)/Past Life Regressor",
                     total_chapters=None)
    assert match_check.check(series, 5.0, []) == []
    assert match_check.folder_leaf("C:\\\\Manga\\\\Some Series\\\\") == "Some Series"


def test_identity_confirmed_series_is_not_a_suspect():
    key = "mangaupdates:59619220568"
    series = _with_catalog(_series(folder_name="Reincarnator"), "29", state="confirmed", key=key)
    assert match_check.check(series, 162.0, REINCARNATOR_LINKS)  # problems still computed
    assert match_check.suspect_of(series, 162.0, REINCARNATOR_LINKS) is None
    series.identity_key = "mangaupdates:1"  # confirmed for another entry: listed again
    assert match_check.suspect_of(series, 162.0, REINCARNATOR_LINKS) is not None


# --- a hand-picked AniList entry stays confirmed when the refresh adds a MangaUpdates ID

def test_picked_anilist_entry_stays_confirmed_after_mangaupdates_is_linked():
    series = _series(folder_name="Reincarnator", anilist_id=77, mangaupdates_id=None,
                     match_confirmed="anilist:77", total_chapters=None)
    assert match_check.suspect_of(series, 162.0, REINCARNATOR_LINKS) is None
    series.mangaupdates_id = 59619220568  # found by title on the refresh: key changes
    assert match_check.match_key(series) == "mangaupdates:59619220568"
    assert match_check.user_confirmed(series)
    assert match_check.suspect_of(series, 162.0, REINCARNATOR_LINKS) is None


def test_confirmation_does_not_carry_to_another_anilist_entry():
    series = _series(folder_name="Reincarnator", anilist_id=78, match_confirmed="anilist:77")
    assert not match_check.user_confirmed(series)
    assert match_check.suspect_of(series, 162.0, REINCARNATOR_LINKS) is not None


# --- chapter overshoot is only a note when the names agree

def test_overshoot_with_matching_folder_is_a_note_not_a_problem():
    series = _with_catalog(_series(title="I Obtained a Mythic Item", folder_name="Mythic Item Obtained",
                                   alt_titles="Mythic Item Obtained", total_chapters=191, mangaupdates_id=5), "191")
    reasons, notes = match_check.check_with_notes(series, 397.0, [])
    assert reasons == []
    assert len(notes) == 1 and notes[0].startswith("Names match; you have chapter 397")


def test_overshoot_without_name_evidence_is_still_a_problem():
    series = _with_catalog(_series(folder_name="", total_chapters=40), "40")
    reasons, notes = match_check.check_with_notes(series, 71.0, [])
    assert len(reasons) == 1 and notes == []


def test_overshoot_with_a_disagreeing_name_stays_flagged():
    reasons, notes = match_check.check_with_notes(
        _series(folder_name="Reincarnator"), 162.0, REINCARNATOR_LINKS)
    assert len(reasons) == 3 and "chapter 162" in reasons[0] and notes == []


def test_overshoot_on_a_tiny_entry_stays_flagged_even_with_matching_name():
    series = _with_catalog(_series(folder_name="Past Life Regressor", total_chapters=1), "1")
    reasons, notes = match_check.check_with_notes(series, 72.0, [])
    assert len(reasons) == 1 and notes == []
