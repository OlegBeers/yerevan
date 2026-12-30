from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from taps import run
from taps.checkin_log import CheckinLogEntry
from taps.config import CityConfig, Config, CurrencyConfig, Place, Settings
from taps.corrections import Corrections
from taps.fetch import HttpResponse
from taps.rules import merge_results
from taps.site_data import build_site_data
from taps.state import empty_state, save_state
from taps.timeutil import iso

AM = datetime(2026, 12, 30, 9, 16, tzinfo=timezone.utc)
PM = AM.replace(hour=16)  # 17:16 in Madrid
CITY = CityConfig(id="valencia", timezone="Europe/Madrid", telegram_enabled=False)


def venue(i):
    feed = {"slug": f"bar{i}", "venue_id": i}
    sources = {"untappd_checkins": feed}
    if i <= 5:
        sources["untappd_menu"] = feed
    return Place(f"bar{i}", str(i), "shop" if i == 11 else "bar", sources)


PLACES = [venue(i) for i in range(1, 12)]
CFG = Config({p.id: p for p in PLACES}, (), Settings(), frozenset(range(1, 12)), CITY)


def fake_pages(calls):
    def get(url):
        calls.append(url)
        vid = int(url.split("?")[0].rsplit("/", 1)[-1])
        tab = 2 if "?" in url else 1
        tabs = ""
        if vid <= 4:
            tabs = '<select class="menu-selector">' + ''.join(
                f'<option value="{i}" {"selected" if i == tab else ""}>Menu {i}</option>'
                for i in [1, 2]) + '</select>'
        return HttpResponse(200, {}, tabs + f"""
            <span class="updated-time" data-time="2026-11-27T10:00:00Z"></span>
            <div class="menu-section"><li class="menu-item"><h5><a href="/b/ale/{tab}">Ale</a></h5></li></div>
            <div class="venue-activity"><li><a href="/b/ale/1">Ale</a>
            <span class="time"><a href="/checkin/{vid}" data-gregtime="Wed, 30 Dec 2026 13:02:00 +0000"></a></span>
            </li></div>""")
    return run.Deps(untappd_fetcher=lambda: (get, lambda: None), sleep=lambda _: None)


def morning_state():
    state = empty_state(AM)
    state.untappd.last_attempt = iso(AM)
    state.untappd.pages_date, state.untappd.pages_today = "2026-12-30", 25
    return state


def test_morning_reserve_and_no_early_or_duplicate_pass(monkeypatch):
    state, calls, limits = empty_state(AM), [], []
    monkeypatch.setattr(run, "fetch_beer_page_tiers", lambda s, c, client, *a, **kw: limits.append(client.daily_pages))
    args = (state, CFG, Corrections())
    deps = (fake_pages(calls), run.Alerter(state))
    run.collect_untappd(*args, AM, *deps)
    assert limits == [25] and len(calls) == 15
    assert run.collect_untappd_topup(*args, AM + timedelta(minutes=20), *deps) == ([], None)
    assert state.untappd.topup_date is None and len(calls) == 15
    calls.clear()
    state.untappd.pages_today = 25
    results, _ = run.collect_untappd_topup(*args, PM, *deps)
    assert len(calls) == len(set(calls)) == 15 and state.untappd.pages_today == 40
    assert len(results) == 16 and all(r.ok for r in results) and all(r.source == "untappd_menu" for r in results[:5])
    assert run.collect_untappd_topup(*args, PM + timedelta(hours=1), *deps) == ([], None)
    outcome = merge_results(state, results, CFG, Corrections(), PM)
    assert not outcome.failed
    shown = build_site_data(state, CFG, PM)["rows"]
    assert len(shown) == 15
    row = next(r for r in shown if r["place_id"] == "bar1" and r["beer_key"] == "u:1")
    assert row["badge"] == "menu" and row["menu_updated_at"].startswith("2026-11-27")
    assert row["checkin_at"] == "2026-12-30T13:02:00+00:00" and row["checked_at"] == iso(PM)
    assert next(r for r in shown if r["place_id"] == "bar11")["badge"] == "checkin"
    for changes in [dict(at_home=True), dict(seen_at=PM + timedelta(minutes=10)), dict(seen_at=AM)]:
        feed = results[5]
        merge_results(state, [replace(feed, sightings=[replace(feed.sightings[0], **changes)])], CFG, Corrections(), PM)
        assert state.pair("bar1", "u:1").info["menu_checkin_at"] == row["checkin_at"]


def test_remaining_budget_overflow_first_and_delayed_morning():
    state, calls = morning_state(), []
    state.untappd.pages_today = 39
    state.source("untappd_checkins:bar11").checkin_overflow = True
    args = (state, CFG, Corrections(), PM, fake_pages(calls), run.Alerter(state))
    state.untappd.last_attempt = iso(PM)
    assert run.collect_untappd_topup(*args) == ([], None)
    state.untappd.last_attempt = iso(AM)
    results, _ = run.collect_untappd_topup(*args)
    assert calls == ["https://untappd.com/v/bar11/11"]
    assert [r.place_id for r in results] == ["bar11"] and state.untappd.pages_today == 40


@pytest.mark.parametrize("when", [AM, PM])
def test_reserve_before_network_and_no_reuse_after_interruption(tmp_path, when):
    (tmp_path / "places.yaml").write_text("""city:
  id: valencia
  timezone: Europe/Madrid
  telegram_enabled: false
places:
- id: bar1
  name: Bar
  kind: bar
  sources: {untappd_checkins: {slug: bar1, venue_id: 1}}
""")
    save_state(tmp_path / "state.json", morning_state() if when == PM else empty_state(AM))
    calls = []
    deps = fake_pages(calls)
    deps.pull = lambda repo: None
    deps.push = lambda *args: False
    assert run.run(tmp_path, when, {}, deps) == 1
    assert not calls and json.loads((tmp_path / "state.json").read_text())["untappd"]["pages_today"] == 40
    deps.push = lambda *args: True
    assert run.run(tmp_path, when, {}, deps) == 0 and not calls


@pytest.mark.parametrize("remaining", [(), ("2",)])
def test_disappearing_tabs_cannot_replace_a_known_menu(remaining):
    state = morning_state()
    results, _ = run.collect_untappd_topup(state, CFG, Corrections(), PM, fake_pages([]), run.Alerter(state))
    both = results[0]
    merge_results(state, [both], CFG, Corrections(), PM)
    assert state.sources[both.key].seen_menu_ids == ["1", "2"]
    bad = replace(both, sightings=both.sightings[1:], menu_tab_updates={i: PM for i in remaining})
    before = state.to_dict()["pairs"]
    outcome = merge_results(state, [bad], CFG, Corrections(), PM + timedelta(hours=1))
    assert outcome.failed == [(both.key, "incomplete")]
    assert state.to_dict()["pairs"] == before and state.sources[both.key].last_ok == iso(PM)
    assert all(r.get("check_failed") for r in build_site_data(state, CFG, PM)["rows"])


@pytest.mark.parametrize("other_date", ["2026-12-28T12:00:00Z", None])
def test_multi_tab_date_is_for_display_only(other_date):
    state = morning_state()
    class Tabs:
        def get(self, url):
            tab = 2 if "?" in url else 1
            at = "2026-12-29T12:00:00Z" if tab == 1 else other_date
            stamp = f'<span class="updated-time" data-time="{at}"></span>' if at else ""
            return (f'<select class="menu-selector"><option value="{tab}" selected>Beer</option>'
                    f'<option value="{3-tab}">More</option></select>{stamp}'
                    '<div class="menu-section"><li class="menu-item"><h5><a href="/b/ale/1">Ale</a></h5></li></div>')
    eur = CurrencyConfig(code="EUR", symbol="€", decimals=2, pattern="EUR|€")
    menu = run.fetch_menu(Tabs(), PLACES[0], PM, {}, eur)
    assert menu.ok and menu.sightings[0].menu_updated_at is None
    merge_results(state, [menu], CFG, Corrections(), PM)
    row, = build_site_data(state, CFG, PM)["rows"]
    assert row.get("menu_updated_at") == ("2026-12-28T12:00:00+00:00" if other_date else None)
    assert "menu_updated_at" not in state.pair("bar1", "u:1").info
    single = replace(menu.sightings[0], menu_oldest_at=None, menu_updated_at=AM)
    merge_results(state, [replace(menu, sightings=[single])], CFG, Corrections(), PM)
    assert build_site_data(state, CFG, PM)["rows"][0]["menu_updated_at"] == iso(AM)


def test_saved_menu_checkins_use_latest_exact_venue_and_beer_without_changing_history():
    state = morning_state()
    results, _ = run.collect_untappd_topup(state, CFG, Corrections(), PM, fake_pages([]), run.Alerter(state))
    merge_results(state, results[:2], CFG, Corrections(), PM)
    before = state.to_dict()
    entry = CheckinLogEntry(1, iso(AM), 1, "not-for-site", 1, "Test")
    log = [entry, replace(entry, id=2, time=iso(AM - timedelta(hours=1))),
           replace(entry, id=3, venue_id=9), replace(entry, id=4, beer_id=8),
           replace(entry, id=5, time=iso(PM + timedelta(minutes=1))),
           replace(entry, id=6, venue_id=2, time=iso(AM - timedelta(days=22)))]
    data = build_site_data(state, CFG, PM, checkin_log=log)
    assert [(r["place_id"], r["beer_key"], r["checkin_at"]) for r in data["rows"]
            if "checkin_at" in r] == [("bar1", "u:1", iso(AM))]
    assert entry.username not in json.dumps(data) and state.to_dict() == before
