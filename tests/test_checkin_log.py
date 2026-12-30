from datetime import datetime, timedelta, timezone

from taps.checkin_log import CheckinLogEntry, load_checkin_log, normalize_username, record_checkins, save_checkin_log
from taps.sources.untappd_checkins import Checkin

NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
ARMENIA = {12281551, 11856429}


def checkin(id, venue_id, username="user1", beer_id=100, brewery="Dargett", rating=None, at_home=False,
           created_at=NOW):
    return Checkin(checkin_id=id, beer_id=beer_id, beer_name="Beer", brewery=brewery, venue_id=venue_id,
                   venue_name="Venue", serving="Draft", at_home=at_home, created_at=created_at,
                   username=username, rating=rating)


def test_record_checkins_keeps_only_armenia_venues_with_a_venue_and_not_at_home():
    checkins = [
        checkin(1, 12281551),                       # a known Armenia venue: kept
        checkin(2, 99999999),                        # not an Armenia venue: dropped
        checkin(3, None),                             # no venue: dropped
        checkin(4, 12281551, at_home=True),           # at-home: dropped
    ]
    log = record_checkins([], checkins, ARMENIA, set(), NOW)
    assert [e.id for e in log] == [1]


def test_record_checkins_stores_the_expected_fields():
    [entry] = record_checkins([], [checkin(1, 12281551, username="anna", beer_id=555, brewery="Dargett",
                                           rating=4.25)], ARMENIA, set(), NOW)
    assert entry == CheckinLogEntry(id=1, time=NOW.isoformat(timespec="seconds"), venue_id=12281551,
                                    username="anna", beer_id=555, brewery="Dargett", rating=4.25)


def test_record_checkins_drops_hidden_users_and_purges_existing_entries():
    existing = [CheckinLogEntry(id=9, time=NOW.isoformat(timespec="seconds"), venue_id=12281551,
                                username="hidden_one", beer_id=1, brewery="X", rating=None)]
    checkins = [checkin(1, 12281551, username="hidden_one"), checkin(2, 12281551, username="visible")]
    log = record_checkins(existing, checkins, ARMENIA, {"hidden_one"}, NOW)
    assert [e.id for e in log] == [2]


def test_normalize_username_casefolds_strips_at_and_profile_url():
    assert normalize_username("SomeUser") == "someuser"
    assert normalize_username("@SomeUser") == "someuser"
    assert normalize_username("https://untappd.com/user/SomeUser") == "someuser"
    assert normalize_username("https://untappd.com/user/SomeUser/") == "someuser"


def test_record_checkins_hidden_users_match_regardless_of_case_at_or_url_form():
    checkins = [checkin(1, 12281551, username="SomeUser"), checkin(2, 12281551, username="visible")]
    log = record_checkins([], checkins, ARMENIA, {"@someuser"}, NOW)
    assert [e.id for e in log] == [2]


def test_record_checkins_purges_an_existing_entry_regardless_of_stored_case():
    existing = [CheckinLogEntry(id=9, time=NOW.isoformat(timespec="seconds"), venue_id=12281551,
                                username="SomeUser", beer_id=1, brewery="X", rating=None)]
    log = record_checkins(existing, [], ARMENIA, {"someuser"}, NOW)
    assert log == []


def test_record_checkins_dedupes_by_id_across_sources():
    # the same check-in id seen on both a venue page and a brewery page
    log = record_checkins([], [checkin(1, 12281551), checkin(1, 12281551)], ARMENIA, set(), NOW)
    assert len(log) == 1


def test_record_checkins_prunes_entries_older_than_120_days_and_sorts_by_id():
    fresh = CheckinLogEntry(id=5, time=NOW.isoformat(timespec="seconds"), venue_id=12281551,
                            username="u", beer_id=1, brewery="X", rating=None)
    stale = CheckinLogEntry(id=2, time=(NOW - timedelta(days=121)).isoformat(timespec="seconds"),
                            venue_id=12281551, username="u", beer_id=1, brewery="X", rating=None)
    log = record_checkins([fresh, stale], [checkin(3, 12281551)], ARMENIA, set(), NOW)
    assert [e.id for e in log] == [3, 5]


def test_save_and_load_checkin_log_roundtrip(tmp_path):
    path = tmp_path / "checkins.json"
    entries = [
        CheckinLogEntry(id=2, time=NOW.isoformat(timespec="seconds"), venue_id=1, username="a", beer_id=1,
                       brewery="X", rating=4.0),
        CheckinLogEntry(id=1, time=NOW.isoformat(timespec="seconds"), venue_id=1, username="b", beer_id=2,
                       brewery="Y", rating=None),
    ]
    save_checkin_log(path, entries)
    loaded = load_checkin_log(path)
    assert loaded == sorted(entries, key=lambda e: e.id)
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2   # one compact record per line


def test_load_checkin_log_missing_file_is_empty(tmp_path):
    assert load_checkin_log(tmp_path / "missing.json") == []


def test_record_checkins_with_tz_retains_full_review_year_through_january_then_prunes_to_120_days():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Asia/Yerevan")
    early_2026 = CheckinLogEntry(id=1, time="2026-09-01T10:00:00+00:00", venue_id=12281551,
                                 username="u", beer_id=1, brewery="Dargett", rating=4.0)
    late_2026 = CheckinLogEntry(id=2, time="2026-12-20T10:00:00+00:00", venue_id=12281551,
                                username="u", beer_id=2, brewery="Dargett", rating=4.5)
    jan_end = datetime(2027, 1, 31, 18, 0, tzinfo=timezone.utc)
    kept_in_jan = record_checkins([early_2026, late_2026], [], ARMENIA, set(), jan_end, tz=tz)
    assert [e.id for e in kept_in_jan] == [1, 2]

    feb_start = datetime(2027, 2, 1, 10, 0, tzinfo=timezone.utc)
    kept_in_feb = record_checkins([early_2026, late_2026], [], ARMENIA, set(), feb_start, tz=tz)
    assert [e.id for e in kept_in_feb] == [2]


def test_incomplete_or_conflicting_repeats_do_not_replace_a_known_checkin():
    from dataclasses import replace
    original = checkin(1, 12281551, rating=4.5)
    log = record_checkins([], [original], ARMENIA, set(), NOW, excluded={})
    for change in (dict(rating=None, brewery=""), dict(venue_id=11856429), dict(beer_id=33),
                   dict(username="Other"), dict(created_at=NOW - timedelta(seconds=1))):
        assert record_checkins(log, [replace(original, **change)], ARMENIA, set(), NOW, excluded={}) == log
    assert not record_checkins([], [replace(original, exact_time=False)], ARMENIA, set(), NOW, excluded={})
    assert not record_checkins([], [original, replace(original, username="Other")], ARMENIA, set(), NOW, excluded={})
    poor = replace(original, rating=None, brewery="")
    assert record_checkins([], [poor, original], ARMENIA, set(), NOW, excluded={}) == log


def test_opt_out_blocks_conflicting_fallbacks_and_later_direct_links_for_the_same_id():
    from dataclasses import replace
    from taps.checkin_log import checkin_fingerprint
    hidden = replace(checkin(1, 12281551, username="Hidden"), fallback_author=True)
    other = replace(hidden, username="other")
    excluded = {}
    assert not record_checkins([], [hidden, other], ARMENIA, {"@hidden"}, NOW, excluded=excluded)
    assert excluded == {checkin_fingerprint(1): "2026-09-24"}
    direct = replace(other, fallback_author=False)
    assert not record_checkins([], [direct], ARMENIA, set(), NOW, excluded=excluded)
    log = record_checkins([], [direct], ARMENIA, set(), NOW)
    assert not record_checkins(log, [], ARMENIA, set(), NOW, excluded=excluded)
    assert record_checkins(log, [hidden], ARMENIA, {"hidden"}, NOW, excluded={}) == log

def test_yerevan_new_records_require_past_time_and_prefer_an_exact_compatible_copy():
    from dataclasses import replace
    from zoneinfo import ZoneInfo
    exact = replace(checkin(1, 12281551), fallback_author=True)
    short = replace(exact, created_at=NOW.replace(hour=0), exact_time=False, fallback_author=False)
    for rows in ([short, exact], [exact, short]):
        [e] = record_checkins([], rows, ARMENIA, set(), NOW, excluded={})
        assert e.time == NOW.isoformat()
    future = replace(exact, created_at=NOW + timedelta(days=31))
    assert not record_checkins([], [future], ARMENIA, set(), NOW, excluded={})
    # Ordinary city log without the Yerevan reconciliation rules keeps its date-only policy.
    [e] = record_checkins([], [short], ARMENIA, set(), NOW, tz=ZoneInfo("Europe/Madrid"))
    assert e.time == short.created_at.isoformat()


def test_conflicting_stream_authors_preserve_opt_out_without_publishing_names():
    from taps.checkin_log import checkin_fingerprint
    from taps.sources.untappd_checkins import parse_checkins
    html = """<div class="item" data-checkin-id="1"><p class="text"><a href="/user/Other">O</a>
        <a href="/b/ipa/100">IPA</a><a href="/v/pub/12281551">Pub</a></p>
        <a href="/user/Other/checkin/1" class="time">Thu, 24 Sep 2026 12:00:00 +0000</a></div>"""
    for page in (html + html.replace("Other", "Hidden"), html.replace("Other/checkin", "Hidden/checkin")):
        excluded = {}
        assert not record_checkins([], parse_checkins(page), ARMENIA, {"hidden"}, NOW, excluded=excluded)
        assert excluded == {checkin_fingerprint(1): "2026-09-24"}
        assert not record_checkins([], parse_checkins(html), ARMENIA, set(), NOW, excluded=excluded)


def test_short_hidden_copy_survives_exact_anonymous_duplicate_and_alternate_photo():
    from taps.checkin_log import checkin_fingerprint
    from taps.sources.untappd_checkins import parse_checkins
    page = '<div class="venue-page" data-venue-id="12281551"></div>'
    photo = '<div class="venue-photos"><div class="photo-boxes"><a href="/user/Other/checkin/1"></a></div></div>'
    exact = """<div class="item" data-checkin-id="1"><p class="text"><a href="/b/ipa/100">IPA</a>
        <a href="/v/pub/12281551">Pub</a></p><a href="/checkin/1" class="time">Thu, 24 Sep 2026 12:00:00 +0000</a></div>"""
    short = exact.replace('<p class="text">', '<p class="text"><a href="/user/Hidden">H</a>').replace(
        "Thu, 24 Sep 2026 12:00:00 +0000", "24 Sep 26")
    for items in (short+exact, exact+short):
        for photos in ("", photo):
            excluded = {}
            [row] = parse_checkins(page + items + photos)
            assert row.exact_time
            from dataclasses import replace
            beer = replace(checkin(1, 12281551, username="Other"), from_beer_page=True, fallback_author=True)
            for sources in ([row, beer], [beer, row]):
                assert not record_checkins([], sources, ARMENIA, set(), NOW, excluded={})
            assert not record_checkins([], [row], ARMENIA, {"hidden"}, NOW, excluded=excluded)
            assert checkin_fingerprint(1) in excluded
            assert not record_checkins([], [checkin(1, 12281551)], ARMENIA, set(), NOW, excluded=excluded)
