from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from taps.checkin_log import CheckinLogEntry, load_checkin_log, save_checkin_log
from taps.config import CityConfig, Config, Settings
from taps.state import VenueRec, empty_state, load_state, save_state
from taps.stats_data import build_stats_data

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
STAMP = "2026-12-27T17:00:47+00:00"
CONFIG = Config(places={}, breweries=(), settings=Settings())
PHOTO = dict(checkin_id=100, created_at="Sun, 27 Dec 2026 17:01:16 +0000",
             venue={"venue_id": 7}, user={"user_name": "Visitor_1", "is_private": 0},
             beer={"bid": 91, "beer_name": "Lager", "rating_score": 3.7},
             brewery={"brewery_name": "Local"}, checkin_comment="omit this", photo={"url": "omit this"})
ENTRY = CheckinLogEntry(100, STAMP, 7, "Visitor_1", 91, "Local")


@pytest.fixture
def state():
    s = empty_state(NOW)
    s.venues["7"] = VenueRec("Pub", "url", city="Yerevan", country="Armenia",
                              checkins=[{"id": 100, "at": STAMP, "bar_only": True}])
    return s


def recover(state, photos, log=(), hidden=(), config=CONFIG):
    from taps.gallery import gallery_entries
    return gallery_entries(state, config, log, photos, hidden, NOW)


def test_gallery_keeps_checkin_time_counts_once_and_does_not_use_beer_rating(state):
    before = build_stats_data(state, CONFIG, [], NOW)
    entries = recover(state, [PHOTO, dict(PHOTO, venue=[PHOTO["venue"]])])
    assert entries == [ENTRY]
    after = build_stats_data(state, CONFIG, entries, NOW)
    assert after["year"]["summary"]["checkins"] == before["year"]["summary"]["checkins"] == 1
    assert after["year"]["summary"]["people"] == 1
    assert recover(state, [PHOTO], log=[replace(ENTRY, username="Original")]) == []


@pytest.mark.parametrize("invalid", [
    dict(user={"user_name": "Visitor_1", "is_private": 1}), dict(user={"user_name": "Visitor_1"}),
    dict(user={"user_name": "anon", "is_private": 0}), dict(user={"user_name": "a/b", "is_private": 0}),
    dict(user={"user_name": "Visitor_1", "is_private": "0"}), dict(venue={"venue_id": 8}),
    dict(venue=[]), dict(venue=[{"venue_id": 7}, {"venue_id": 8}]), dict(venue=None),
    dict(venue={"venue_id": 7, "venue_name": "Untappd at Home"}), dict(beer={"bid": True}),
    dict(brewery={}), dict(checkin_id=999), dict(checkin_id="100"),
    dict(created_at="Sat, 26 Dec 2026 17:01:16 +0000"), dict(created_at="not a date"),
])
def test_gallery_skips_invalid_private_or_unrelated_objects(state, invalid):
    assert recover(state, [dict(PHOTO, **invalid)]) == []


def test_gallery_filters_excluded_hidden_foreign_and_conflicting_records(state):
    from taps.checkin_log import checkin_fingerprint
    assert not recover(state, [PHOTO], hidden=["https://untappd.com/user/visitor_1"])
    assert not recover(state, [PHOTO], config=replace(CONFIG, city=CityConfig(id="valencia")))
    for invalid in (dict(user={"user_name": "Other", "is_private": 0}),
                    dict(user={"user_name": "Visitor_1", "is_private": 1}),
                    dict(beer={"bid": 92}), dict(venue={"venue_id": 8})):
        assert not recover(state, [PHOTO, dict(PHOTO, **invalid), PHOTO])
    state.excluded_checkins[checkin_fingerprint(100)] = "2026-12-27"
    assert not recover(state, [PHOTO])
    state.excluded_checkins.clear()
    state.venues["7"].city = "Gyumri"
    assert not recover(state, [PHOTO])


def test_date_only_requires_separate_verified_checkin_time(state):
    state.venues["7"].checkins[0].update(at="2026-12-27T00:00:00+00:00", date_only=True)
    assert not recover(state, [PHOTO])
    exact = dict(PHOTO, checkin_time=STAMP, checkin_url="https://untappd.com/user/Visitor_1/checkin/100")
    assert recover(state, [exact]) == [ENTRY]
    assert not recover(state, [dict(exact, checkin_url="https://untappd.com/user/Other/checkin/100")])
    assert not recover(state, [dict(exact, checkin_time="2026-12-26T17:00:47+00:00")])


def test_offline_gallery_preview_keeps_original_files_and_does_not_expose_photos(state, tmp_path):
    from taps.gallery import preview
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "places.yaml").write_text("places: []\nbreweries: []\n")
    (repo / "corrections.yaml").write_text("hide_users: []\n")
    save_state(repo / "state.json", state)
    prior = replace(ENTRY, id=200, username="Other")
    save_checkin_log(repo / "data/checkins.json", [prior])
    before = deepcopy(state)
    with pytest.raises(ValueError, match="вне"):
        preview(repo, [PHOTO], repo / "archive", NOW)
    assert not (repo / "archive").exists()
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    with pytest.raises(ValueError, match="вне"):
        preview(repo, [PHOTO], alias / "archive", NOW)
    dest = tmp_path / "preview"
    assert preview(repo, [PHOTO], dest, NOW) == 1
    assert load_checkin_log(dest / "data/checkins.json") == [ENTRY, prior]
    assert "omit this" not in (dest / "data/checkins.json").read_text()
    observed = load_state(dest / "state.json", NOW).venues["7"].checkins
    assert observed == [{"id": 100, "at": STAMP}]
    assert load_state(repo / "state.json", NOW) == before
    assert load_checkin_log(repo / "data/checkins.json") == [prior]
    with pytest.raises(FileExistsError):
        preview(repo, [PHOTO], dest, NOW)


def test_photo_author_cannot_displace_a_known_nickname_or_bypass_exclusions(state):
    from taps.checkin_log import checkin_fingerprint, resolve_fallback_authors
    from taps.sources.untappd_checkins import Checkin
    row = Checkin(100, 91, "Lager", "Local", 7, "Pub", None, False, NOW,
                  username="New", fallback_author=True)
    direct = replace(row, username="Direct", fallback_author=False)
    assert resolve_fallback_authors([row], set(), {}) == [row]
    assert resolve_fallback_authors([row], {100}, {})[0].username is None
    assert resolve_fallback_authors([row], set(), {checkin_fingerprint(100): "2026-12-30"})[0].username is None
    assert resolve_fallback_authors([direct, row], set(), {})[1].username is None
    assert resolve_fallback_authors([row, direct], set(), {})[1] == direct
    conflict = replace(row, username="Other")
    assert all(c.username is None for c in resolve_fallback_authors([row, conflict, row], set(), {}))


def test_photo_cannot_fill_foreign_time_url_or_redacted_placeholder():
    from taps.sources.untappd_checkins import parse_compact_checkins
    html = """<div class="venue-page" data-venue-id="7"></div><div class="venue-activity"><li>
      <span class="time"><a href="https://example.com/checkin/100">Sun, 27 Dec 2026 17:01:16 +0000</a></span>
      <a href="/b/ipa/8">IPA</a></li></div>
      <div class="venue-photos"><div class="photo-boxes"><a href="/user/Other/checkin/100"></a></div></div>"""
    assert not any(c.username for c in parse_compact_checkins(html, 7, "Pub", "url"))


@pytest.mark.parametrize("direct", ["permalink", "duplicate"])
def test_gallery_cannot_reassign_an_author_identified_by_activity(direct):
    from taps.sources.untappd_checkins import parse_checkins
    html = """<div class="venue-page" data-venue-id="7"></div>
    <div class="venue-photos"><div class="photo-boxes"><a href="/user/Other/checkin/100"></a></div></div>"""
    item = """<div class="item" data-checkin-id="100"><p class="text"><a href="/b/ipa/8">IPA</a>
    <a href="/v/pub/7">Pub</a></p><a href="/checkin/100" class="time">Sun, 27 Dec 2026 17:00:47 +0000</a></div>"""
    if direct == "permalink":
        html += item.replace("/checkin/100", "/user/Actual/checkin/100")
    else:
        html += item + item.replace('<p class="text">', '<p class="text"><a href="/user/Actual">A</a>')
    [row] = parse_checkins(html)
    assert row.username == "Actual"
    from taps.checkin_log import checkin_fingerprint, resolve_fallback_authors
    assert resolve_fallback_authors([row], {100}, {})[0].username is None
    assert resolve_fallback_authors([row], set(), {checkin_fingerprint(100): "2026-12-27"})[0].username is None


def test_gallery_rejects_a_different_checkin_link_even_with_known_time(state):
    assert not recover(state, [dict(PHOTO, checkin_url="https://untappd.com/user/Other/checkin/100")])


def test_gallery_preview_respects_opt_out_for_existing_and_recovered_authors(state, tmp_path):
    from taps.checkin_log import checkin_fingerprint
    from taps.gallery import preview
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "places.yaml").write_text("places: []\nbreweries: []\n")
    (repo / "corrections.yaml").write_text("hide_users: [visitor_1]\n")
    state.venues["7"].checkins.append({"id": 101, "at": STAMP, "bar_only": True, "stats_only": True})
    save_state(repo / "state.json", state)
    save_checkin_log(repo / "data/checkins.json", [replace(ENTRY, id=200)])
    dest = tmp_path / "preview"
    assert preview(repo, [PHOTO, dict(PHOTO, checkin_id=101)], dest, NOW) == 0
    assert load_checkin_log(dest / "data/checkins.json") == []
    out = load_state(dest / "state.json", NOW)
    assert set(out.excluded_checkins) == {checkin_fingerprint(i) for i in (100, 101, 200)}
    assert [c["id"] for c in out.venues["7"].checkins] == [100]
    assert not any(c.get("bar_only") for c in out.venues["7"].checkins)


def test_gallery_rejects_a_beer_that_disagrees_with_the_original_observation(state):
    state.venues["7"].checkins[0]["beer_id"] = 92
    assert not recover(state, [PHOTO])
