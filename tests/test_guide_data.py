from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from taps.checkin_log import CheckinLogEntry
from taps.config import CityConfig, Config, Place, Settings
from taps.corrections import Corrections
from taps.model import Sighting, SourceResult
from taps.rules import merge_results
from taps.site_data import build_site_data
from taps.state import State, empty_state
from taps.timeutil import iso

NOW = datetime(2026, 12, 30, 21, tzinfo=timezone.utc)  # 31st in Yerevan, 30th in Madrid
DAY = timedelta(days=1)
BAR = Place("bar", "Bar", "bar", {"untappd_menu": {"venue_id": 1}})
SHOP = Place("shop", "Shop", "shop", {"beercity": {}})
CFG = Config({"bar": BAR, "shop": SHOP}, (), Settings())


def menu(*ids, **kw):
    rows = [Sighting("bar", "untappd_menu", f"u:{i}", f"Ale {i}", f"Ale {i}", NOW,
                     menu_id="tap", untappd_beer_id=i) for i in ids]
    return SourceResult("untappd_menu:bar", "untappd_menu", True, rows, place_id="bar",
                        menu_tab_updates={"tap": None}, **kw)


def collect(state, *results, now=NOW, cfg=CFG, rules=Corrections()):
    return merge_results(state, results, cfg, rules, now)


def changes(state, now=NOW, cfg=CFG):
    bar, shop = build_site_data(state, cfg, now)["places"]
    assert shop["menu_changes"] == []
    return bar["menu_changes"]


@pytest.mark.parametrize("city, day", [(CityConfig(), "2026-12-31"),
                                        (CityConfig(id="valencia", timezone="Europe/Madrid"), "2026-12-30")])
def test_full_menu_changes_survive_reload_and_use_seven_local_dates(city, day):
    cfg = replace(CFG, city=city)
    state = empty_state(NOW - DAY)
    collect(state, menu(1, 2), now=NOW - DAY, cfg=cfg)
    assert changes(state, cfg=cfg) == []
    collect(state, menu(2, 3), cfg=cfg)
    state = State.from_dict(json.loads(json.dumps(state.to_dict())))
    collect(state, menu(2, 3), now=NOW + DAY, cfg=cfg)
    expected = [{"name": "Ale 3", "date": day, "kind": "added"},
                {"name": "Ale 1", "date": day, "kind": "removed"}]
    assert changes(state, NOW + 6 * DAY, cfg) == expected
    assert changes(state, NOW + 7 * DAY, cfg) == []


@pytest.mark.parametrize("bad", [replace(menu(3), ok=False, error="network"), menu(3, full=False),
                                 replace(menu(3), menu_tab_updates={},
                                         sightings=[replace(menu(3).sightings[0], menu_id=None)])])
def test_incomplete_menu_never_replaces_previous_or_creates_changes(bad):
    state = empty_state(NOW - DAY)
    collect(state, menu(1, 2), now=NOW - DAY)
    collect(state, bad)
    rows = build_site_data(state, CFG, NOW)["rows"]
    assert [r["name"] for r in rows] == ["Ale 1", "Ale 2"]
    assert all(r["check_failed"] and r["checked_at"] == iso(NOW - DAY) for r in rows)
    assert changes(state) == []
    collect(state, menu(1, 2), now=NOW + DAY)
    assert changes(state, NOW + DAY) == []


def test_hide_and_unhide_do_not_publish_changes_or_reveal_a_hidden_beer():
    state = empty_state(NOW - DAY)
    collect(state, menu(1), now=NOW - DAY)
    collect(state, menu(1, 2))
    assert len(changes(state)) == 1
    hidden = Corrections(hide=frozenset({("bar", "u:2")}))
    collect(state, rules=hidden)
    assert changes(state) == []
    collect(state, menu(1), now=NOW + DAY, rules=hidden)
    collect(state, menu(1, 2), now=NOW + 2 * DAY)
    assert changes(state, NOW + 2 * DAY) == []


def test_checkin_and_relisting_are_independent_of_menu_removal():
    state = empty_state(NOW - DAY)
    collect(state, menu(1, 2), now=NOW - DAY)
    seen = Sighting("bar", "untappd_checkins", "u:1", "Ale 1", "Ale 1", NOW)
    feed = SourceResult("untappd_checkins:bar", seen.source, True, [seen], place_id="bar")
    collect(state, feed, replace(feed, sightings=[replace(seen, at_home=True, seen_at=NOW + DAY)]),
            now=NOW + DAY)
    row = build_site_data(state, CFG, NOW + DAY)["rows"][0]
    assert row["checkin_at"] == iso(NOW) and row["checked_at"] == iso(NOW - DAY)
    assert not row["check_failed"] and not row.get("menu_updated_at")
    assert changes(state, NOW + DAY) == []
    collect(state, menu(2), now=NOW + DAY)
    collect(state, replace(feed, sightings=[replace(seen, seen_at=NOW + 2 * DAY)]), now=NOW + 2 * DAY)
    row = build_site_data(state, CFG, NOW + 2 * DAY)["rows"][0]
    assert row["badge"] == "checkin" and row["checkin_at"] == iso(NOW + 2 * DAY)
    assert [e["kind"] for e in changes(state, NOW + 2 * DAY)] == ["removed"]
    collect(state, menu(1, 2), now=NOW + 3 * DAY)
    assert [e["kind"] for e in changes(state, NOW + 3 * DAY)] == ["added", "removed"]


def test_saved_checkin_requires_exact_venue_and_beer_and_no_future_or_bad_time():
    state = empty_state(NOW)
    collect(state, menu(1))
    entry = CheckinLogEntry(1, iso(NOW - DAY), 1, "private", 1, "B")
    log = [entry, replace(entry, id=2, venue_id=2, time=iso(NOW)),
           replace(entry, id=3, beer_id=2, time=iso(NOW)), replace(entry, id=4, time="unknown"),
           replace(entry, id=5, time=iso(NOW + DAY))]
    data = build_site_data(state, CFG, NOW, checkin_log=log)
    assert data["rows"][0]["checkin_at"] == entry.time
    assert "private" not in json.dumps(data)


def test_partial_shop_does_not_refresh_old_prices_or_date_new_items_as_full():
    state = empty_state(NOW - 2 * DAY)
    item = Sighting("shop", "beercity", "n:ale", "Ale", "Ale", NOW, price_amd=1000,
                    shop_item_id="1", volume_ml=500, in_stock=True)
    shop = SourceResult("beercity:shop", "beercity", True, [item], place_id="shop")
    collect(state, shop, now=NOW - 2 * DAY)
    new = replace(item, beer_key="n:pale", shop_item_id="2")
    collect(state, replace(shop, full=False, sightings=[item, new]))
    old, partial = build_site_data(state, CFG, NOW)["rows"]
    assert old["checked_at"] == iso(NOW - 2 * DAY)
    assert partial["checked_at"] is None
    collect(state, replace(shop, ok=False, error="network"))
    assert all(r["check_failed"] for r in build_site_data(state, CFG, NOW)["rows"])
    collect(state, replace(shop, sightings=[replace(item, price_amd=None)]), now=NOW + DAY)
    row, = build_site_data(state, CFG, NOW + DAY)["rows"]
    assert row["price_amd"] == 1000 and row["checked_at"] is None


def test_no_menu_changes_for_price_only_new_tab_incomplete_history_or_stale_baseline():
    state = empty_state(NOW - DAY)
    collect(state, menu(1), now=NOW - DAY)
    updated = replace(menu(1).sightings[0], price_amd=1100, container="can")
    collect(state, replace(menu(1), sightings=[updated]))
    assert changes(state) == []
    expanded = menu(1, 2)
    expanded.menu_tab_updates["other"] = NOW
    expanded.sightings[1] = replace(expanded.sightings[1], menu_id="other")
    collect(state, expanded, now=NOW + DAY)
    assert changes(state, NOW + DAY) == []
    state.sources["untappd_menu:bar"].last_count = 4
    updated = replace(expanded, sightings=[replace(updated, beer_key="u:3"), expanded.sightings[1]])
    collect(state, updated, now=NOW + 2 * DAY)
    collect(state, expanded, now=NOW + 7 * DAY)
    assert changes(state, NOW + 7 * DAY) == []


def test_shop_return_in_partial_does_not_inherit_full_date_when_it_was_absent():
    state = empty_state(NOW - 3 * DAY)
    old = Sighting("shop", "beercity", "n:ale", "Ale", "Ale", NOW, shop_item_id="1", price_amd=1000,
                   in_stock=True)
    other = replace(old, shop_item_id="2", beer_key="n:pale")
    both = SourceResult("beercity:shop", "beercity", True, [old, other], place_id="shop")
    collect(state, both, now=NOW - 3 * DAY)
    collect(state, replace(both, sightings=[other]), now=NOW - timedelta(hours=1))
    collect(state, replace(both, full=False))
    row, known = build_site_data(state, CFG, NOW)["rows"]
    assert row["checked_at"] is None and known["checked_at"] == iso(NOW - timedelta(hours=1))
    collect(state, both, now=NOW + DAY)
    assert all(r["checked_at"] == iso(NOW + DAY) for r in build_site_data(state, CFG, NOW + DAY)["rows"])


def test_changed_shop_item_does_not_reconfirm_a_previous_price():
    state = empty_state(NOW - 2 * DAY)
    first = Sighting("shop", "beercity", "n:ale", "Ale", "Ale", NOW, shop_item_id="1", in_stock=True,
                     price_amd=1000, volume_ml=500)
    shop = SourceResult("beercity:shop", "beercity", True, [first], place_id="shop")
    collect(state, shop, now=NOW - 2 * DAY)
    changed = replace(first, shop_item_id="2", price_amd=None)
    collect(state, replace(shop, sightings=[changed]))
    row, = build_site_data(state, CFG, NOW)["rows"]
    assert row["checked_at"] is None and row["price_amd"] == 1000


def test_spanish_package_does_not_inherit_a_different_volume_or_container():
    state = empty_state(NOW - DAY)
    cfg = Config({"shop": Place("shop", "Shop", "shop", {"cervezasonline": {}})}, (), Settings())
    first = Sighting("shop", "cervezasonline", "n:orval", "Orval", "Orval", NOW, shop_item_id="1246",
                     in_stock=True, price_amd=3.0, volume_ml=330, container="bottle", shop_url="https://shop.test/orval")
    source = SourceResult("cervezasonline:shop", "cervezasonline", True, [first], place_id="shop")
    collect(state, source, now=NOW - DAY, cfg=cfg)
    collect(state, replace(source, sightings=[replace(first, volume_ml=None, container=None)]), cfg=cfg)
    row, = build_site_data(state, cfg, NOW)["rows"]
    assert row["volume_ml"] is None and row["container"] is None
