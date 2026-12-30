from datetime import datetime, timedelta, timezone

import pytest

from taps.config import Config, Place, Settings
from taps.corrections import parse_corrections
from taps.site_data import build_site_data
from taps.sources.manual import manual_result
from taps.state import PairRec, empty_state
from taps.timeutil import iso

NOW = datetime(2026, 12, 30, 21, tzinfo=timezone.utc)  # 31 December in Yerevan
CONFIG = Config({"ferment": Place("ferment", "Ferment", "bar", {})}, (), Settings())
BOARD = dict(place="ferment", date="2026-12-30", service_percent=10,
             taps=[dict(beer="IPA", untappd=1, prices=[1200, 1600])])


def test_display_only_photo_replaces_older_drafts_and_expires_without_touching_history():
    state = empty_state(NOW)
    at = iso(NOW - timedelta(days=2))
    state.pairs["ferment"] = {
        f"u:{n}": PairRec(at, at, info=dict(kind="checkin", source="untappd_checkins", name="Test",
                                           checkin_at=at, serving=serving))
        for n, serving in enumerate(["Can", "Draft", "Bottle"], 1)}
    saved = state.to_dict()
    rules, errors = parse_corrections({"tap_boards": [
        BOARD, dict(BOARD, date="2026-12-28"), dict(BOARD, date="2027-01-01")]}, CONFIG.places)
    assert not errors and not manual_result(rules, CONFIG, NOW).sightings
    rows = build_site_data(state, CONFIG, NOW, corrections=rules)["rows"]
    assert [r["beer_key"] for r in rows] == ["u:1", "u:3"]
    assert rows[0]["board_date"] == "2026-12-30" and rows[0]["service_percent"] == 10
    assert [s["price_amd"] for s in rows[0]["servings"]] == [1200, 1600]
    assert all(s["volume_ml"] is None and s["container"] == "draft" for s in rows[0]["servings"])
    assert not rows[0]["new"] and not rows[0]["star"]
    after = build_site_data(state, CONFIG, NOW + timedelta(days=16), corrections=rules)["rows"]
    assert len(after) == 3 and all(r["badge"] == "checkin" for r in after)
    assert state.to_dict() == saved


@pytest.mark.parametrize("change", [dict(service_percent=-1), dict(taps=[]), dict(date="yesterday"),
                                     dict(taps=[*BOARD["taps"], dict(beer="X", prices=[0])])])
def test_reject_whole_invalid_board(change):
    rules, errors = parse_corrections({"tap_boards": [BOARD | change]}, CONFIG.places)
    assert errors and not rules.tap_boards


def test_only_board_is_not_a_digest_source_and_hide_still_applies():
    rules, errors = parse_corrections({"tap_boards": [BOARD], "hide": [{"place": "ferment", "beer": "u:1"}]},
                                     CONFIG.places)
    assert not errors and not rules.sightings
    assert not build_site_data(empty_state(NOW), CONFIG, NOW, corrections=rules)["rows"]
