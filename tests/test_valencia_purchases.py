from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from taps import run
from taps.config import CityConfig, Config, Place, Settings
from taps.corrections import Corrections
from taps.fetch import HttpResponse
from taps.purchases import prepare_purchases, purchase_reader
from taps.site_data import build_site_data
from taps.sources.untappd_checkins import fetch_venue_checkins, parse_purchases
from taps.state import PairRec, State, empty_state
from taps.timeutil import iso
from tests.helpers import fixture_text
from tests.test_untappd_checkins import AT_HOME_HTML

NOW = datetime(2026, 12, 31, 9, 30, tzinfo=timezone.utc)
SHOP = Place("sarb", "Sarb", "shop", {"untappd_checkins": {"slug": "sarb", "venue_id": 11095619}})
BAR = Place("bar", "Bar", "bar", {"untappd_checkins": {"slug": "bar", "venue_id": 12}})
CFG = Config({p.id: p for p in (SHOP, BAR)}, (), Settings(), city=CityConfig(
    id="valencia", timezone="Europe/Madrid", telegram_enabled=False))
HOME = AT_HOME_HTML.replace("total-wine-more/115678", "sarb/11095619").replace(
    "Sun, 16 Nov 2025 00:44:33", "Wed, 30 Dec 2026 23:15:00")
EXPECTED = dict(place_id="sarb", beer_id=1518439, name="Pilsner (La Rapsodia)",
                brewery="Dargett Brewery", checkin_date="2026-12-31")


def test_real_brewery_markup_keeps_home_separate():
    results = parse_purchases(fixture_text("untappd/dargett_brewery.html"), {115678})
    assert any(shop == 115678 and c.at_home and c.venue_id == 9917985 and c.beer_id == 1518439
               for shop, c in results)


def test_author_mismatch_must_not_bypass_opt_out():
    state = empty_state(NOW)
    read = purchase_reader(state, CFG, Corrections(hide_users=frozenset({"user1"})), NOW)
    read(HOME.replace("/user/user1", "/user/other", 1))
    assert not state.shop_purchases
    assert parse_purchases(HOME.replace("/user/user1", "/user/USER1", 1), {11095619})


def test_aliased_sort_appears_once_with_its_original_link():
    state = empty_state(NOW)
    rules = Corrections(aliases={"u:1518439": "u:15"})
    state.corrections_snapshot = {"aliases": rules.aliases}
    read = purchase_reader(state, CFG, rules, NOW)
    read(HOME.replace("1518439", "15").replace("30 Dec", "29 Dec"))
    read(HOME)
    assert build_site_data(state, CFG, NOW)["purchases"] == [EXPECTED]
    pair = PairRec(iso(NOW), iso(NOW), info={"kind": "checkin", "checkin_at": iso(NOW),
                                            "url": "https://untappd.com/beer/15"})
    state.pairs["sarb"] = {"u:15": pair}
    data = build_site_data(state, CFG, NOW)
    assert not data["purchases"] and data["rows"][0]["purchase_checkin_date"] == "2026-12-31"


@pytest.mark.parametrize("html", [
    HOME.replace("purchased", "comment"), HOME.replace("11095619", "12"),
    HOME.replace("11095619", "110956190"), HOME.replace("/v/sarb/", "https://other.example/v/sarb/"),
    HOME.replace("</a></p>\n<div class=\"rating", '</a><a href="/v/x/12">x</a></p>\n<div class="rating'),
    HOME.replace("/checkin/1528967315", "/checkin/4"), HOME.replace("23:15:00", "bad"),
    HOME.replace("30 Dec", "31 Dec"), HOME.replace("30 Dec", "23 Dec"),
    HOME.replace("1518439", "0"), HOME.replace("1518439", "4" * 5000),
    HOME.replace('<p class="purchased">', '<div class="item" data-checkin-id="3"><p class="purchased">'),
], ids=[f"invalid-{i}" for i in range(12)])
def test_ignore_unrelated_ambiguous_and_out_of_window_items(html):
    assert html != HOME
    state = empty_state(NOW)
    purchase_reader(state, CFG, Corrections(), NOW)(html)
    assert "shop_purchases" not in state.to_dict()


def test_latest_local_day_only_no_stock_or_activity_and_expiry():
    state = empty_state(NOW)
    before = state.to_dict()
    read = purchase_reader(state, CFG, Corrections(), NOW)
    older = HOME.replace("30 Dec", "29 Dec").replace("1528967315", "1528967316")
    read(older + HOME)
    read(older)
    saved = state.to_dict()
    assert saved.pop("shop_purchases") == {"11095619:1518439": {
        "venue_id": 11095619, **{k: v for k, v in EXPECTED.items() if k != "place_id"}}}
    assert saved == before
    state = State.from_dict(state.to_dict())
    site = build_site_data(state, CFG, NOW)
    assert site["purchases"] == [EXPECTED] and not site["rows"] and not site["venues"] and not site["matches"]
    assert "purchases" not in build_site_data(state, replace(CFG, city=CityConfig()), NOW)
    assert not build_site_data(state, replace(CFG, places={}), NOW)["purchases"]
    cutoff = NOW.replace(hour=23, minute=0) + timedelta(days=6)
    assert build_site_data(state, CFG, cutoff - timedelta(seconds=1))["purchases"]
    assert not build_site_data(state, CFG, cutoff)["purchases"]
    prepare_purchases(state, CFG, Corrections(), cutoff)
    assert state.to_dict() == before


@pytest.mark.parametrize("corrections", [
    Corrections(hide_users=frozenset({"user1"})),
    Corrections(hide=frozenset({("sarb", "u:1518439")}), aliases={"u:1518439": "u:15"}),
])
def test_exclusions_apply_to_new_and_saved_mentions(corrections):
    state = empty_state(NOW)
    purchase_reader(state, CFG, Corrections(), NOW)(HOME)
    assert state.shop_purchases
    prepare_purchases(state, CFG, corrections, NOW)
    assert not state.shop_purchases
    purchase_reader(state, CFG, corrections, NOW)(HOME.replace("user1", "USER1"))
    assert not state.shop_purchases


def test_no_duplicate_for_same_beer_in_shop_but_bar_does_not_hide_purchase():
    state = empty_state(NOW)
    purchase_reader(state, CFG, Corrections(), NOW)(HOME)
    pair = PairRec(iso(NOW), iso(NOW), info={"kind": "checkin", "checkin_at": iso(NOW)})
    state.pairs["bar"] = {"u:1518439": pair}
    assert build_site_data(state, CFG, NOW)["purchases"] == [EXPECTED]
    state.pairs["sarb"] = {"u:1518439": pair}
    assert not build_site_data(state, CFG, NOW)["purchases"]


@pytest.mark.parametrize("evening", [False, True])
@pytest.mark.parametrize("only_purchases", [False, True])
def test_run_reads_purchases_from_existing_pages_only(tmp_path, evening, only_purchases):
    (tmp_path / "places.yaml").write_text("""city:
  id: valencia
  timezone: Europe/Madrid
  telegram_enabled: false
places:
- id: sarb
  name: Sarb
  kind: shop
  sources: {untappd_checkins: {slug: sarb, venue_id: 11095619}}
""")
    state = empty_state(NOW)
    when = NOW
    if evening:
        state.untappd.last_attempt = iso(NOW)
        state.untappd.pages_date, state.untappd.pages_today = "2026-12-31", 39
        when = NOW.replace(hour=17)
    run.save_state(tmp_path / "state.json", state)
    calls = []
    old_visit = HOME.replace("1528967315", "1528967316").replace("30 Dec", "01 May").replace(
        "/v/at-home/9917985", "/v/sarb/11095619").replace("Untappd at Home", "Sarb").replace("purchased", "comment")

    def get(url):
        calls.append(url)
        if only_purchases:
            items = "".join(HOME.replace("1528967315", str(100 + i)) for i in range(5))
            return HttpResponse(200, {}, f'<div class="venue-page" data-venue-id="11095619">{items}</div>')
        return HttpResponse(200, {}, old_visit + HOME)
    deps = run.Deps(untappd_fetcher=lambda: (get, lambda: None), sleep=lambda _: None,
                    pull=lambda _: None, push=lambda *args: True, send=lambda *args: pytest.fail("Telegram"))
    assert run.run(tmp_path, when, {}, deps) == 0
    assert calls == ["https://untappd.com/v/sarb/11095619"]
    data = json.loads((tmp_path / run.SITE_DATA).read_text())
    assert data["purchases"] == [EXPECTED] and not data["rows"]
    assert [e.id for e in run.load_checkin_log(tmp_path / run.CHECKINS_FILE)] == ([] if only_purchases else [1528967316])
    saved = run.load_state(tmp_path / "state.json", when)
    assert saved.untappd.pages_today == (40 if evening else 1)
    assert saved.shop_purchases and saved.sources["untappd_checkins:sarb"].last_ok == iso(when)
    assert "9917985" not in saved.venues
    if only_purchases:
        assert not saved.venues and not saved.pairs and saved.sources["untappd_checkins:sarb"].last_checkin_id is None


@pytest.mark.parametrize("page_id,body", [("12", HOME), ("", HOME), ("11095619", HOME.replace("11095619", "12"))],
                         ids=["redirect", "unknown-page", "other-shop"])
def test_purchases_do_not_validate_wrong_shop_page(page_id, body):
    class Client:
        def get(self, url):
            return f'<div class="venue-page" data-venue-id="{page_id}">{body}</div>'

    assert fetch_venue_checkins(Client(), SHOP, CFG, NOW, {}).error == "bad_response"


@pytest.mark.parametrize("case", ["sibling", "compact-redirect", "ambiguous"])
def test_own_shop_container_is_required_when_present(case):
    empty = '<div class="venue-page" data-venue-id="11095619"></div>'
    html = {"sibling": empty + HOME, "compact-redirect": fixture_text("untappd/gargoyle_verified_main.html"),
            "ambiguous": empty + empty + HOME}[case]

    class Client:
        def get(self, url):
            return html

    result = fetch_venue_checkins(Client(), SHOP, CFG, NOW, {})
    assert not result.ok and result.error == ("empty" if case == "sibling" else "bad_response")
    assert not result.checkins and not result.sightings and not result.venue_checkins


def test_beer_page_uses_existing_budget_and_does_not_depend_on_optional_parser(monkeypatch, caplog):
    state = empty_state(NOW)
    calls = []

    def get(url):
        calls.append(url)
        return HttpResponse(200, {}, HOME)

    def bad_markup(*args):
        raise ValueError("private text")

    client = run.UntappdClient(state.untappd, 2, NOW, get, sleep=lambda _: None, tz=CFG.city.tz)
    client.on_page = purchase_reader(state, CFG, Corrections(), NOW)
    url = "https://untappd.com/beer/1518439"
    run._fetch_beer_pages(state, client, NOW, [("u:1518439", url)], False)
    assert state.shop_purchases and calls == [url] and state.untappd.pages_today == 1
    monkeypatch.setattr("taps.purchases.parse_purchases", bad_markup)
    assert client.get(url) == HOME
    assert "ValueError" in caplog.text and "private text" not in caplog.text
