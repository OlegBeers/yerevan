from datetime import datetime, timezone

import pytest

from taps.config import Config, Place, Settings
from taps.corrections import Corrections
from taps.rules import merge_results
from taps.sources import estucerveza as shop
from taps.state import empty_state
from tests.helpers import fixture_text
from tests.test_fetch import FakeRaw, make_http

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)
PLACE = Place("boutique", "La Boutique de la Cerveza", "shop", {"estucerveza": {}})
ROBOTS = "User-agent: *\nDisallow: /lp/?idsite*\nDisallow: /p/?idsite*"
SPAIN = fixture_text("estucerveza/espana.html")
IPA = fixture_text("estucerveza/ipa.html")


@pytest.fixture(autouse=True)
def small_catalog(monkeypatch):
    monkeypatch.setattr(shop, "MIN_CARDS", 2)


def fetch(spain=SPAIN, ipa=IPA, robots=ROBOTS, last=None):
    more = [ipa.replace('value="114"', f'value="{n}"') for n in (100, 102, 133, 120)]
    if last is not None:
        more[-1] = last
    http, session, _ = make_http(FakeRaw(text=robots) if isinstance(robots, str) else robots,
                                 *(FakeRaw(text=h) for h in [spain, ipa, *more]))
    result = shop.fetch_estucerveza(http, PLACE, NOW, {})
    assert all(not kwargs["allow_redirects"] for _, _, kwargs in session.calls)
    return result, [url for _, url, _ in session.calls]


def test_complete_sections_deduplicate_products_and_skip_mead_and_mixed_pack():
    result, urls = fetch()
    assert result.ok and result.key == "estucerveza:boutique"
    assert urls == [shop.BASE + "/robots.txt", *(f"{shop.BASE}/{s}/" for s in shop.SECTIONS)]
    rows = {s.shop_item_id: s for s in result.sightings}
    assert len(result.sightings) == len(rows) == 5 and set(rows) == {"29", "988", "1042", "4756", "2915"}
    ale = rows["2915"]
    assert (ale.beer_key, ale.brewery, ale.volume_ml, ale.price_amd, ale.in_stock) == ("n:althaia ipa", "Althaia", 330, 2.95, True)
    assert ale.url == ale.shop_url == shop.BASE + "/althaia-ipa-p-2-50-2915-o-0/"
    assert ale.logo.startswith(shop.BASE + "/productos/imagenes/")
    assert rows["1042"].in_stock is False and rows["29"].volume_ml == 330
    assert rows["4756"].volume_ml is None and ale.container is None


def test_last_section_adds_a_beer_and_must_be_complete():
    page = IPA.replace('value="114"', 'value="120"').replace("2915", "9011").replace("Althaia IPA", "Ale (Oud Bruin)")
    result, urls = fetch(last=page)
    assert len(urls) == 7 and urls[-1].endswith("/pale-ale-lp-2-50-familia-120/")
    assert result.ok and result.sightings[-1].name == "Ale (Oud Bruin)"
    failed, urls = fetch(last=page.split("</html>")[0])
    assert len(urls) == 7 and not failed.ok and not failed.sightings


@pytest.mark.parametrize("description, volume, container", [("Lata 44 cl", 440, "can"), ("Botella 0,33 L", 330, "bottle")])
def test_explicit_package(description, volume, container):
    result, _ = fetch(ipa=IPA.replace('data-description="33 cl"', f'data-description="{description}"'))
    ale = next(s for s in result.sightings if s.shop_item_id == "2915")
    assert (ale.volume_ml, ale.container) == (volume, container)


@pytest.mark.parametrize("broken", [
    "", IPA.split("</html>")[0], IPA.replace("de</span> <strong>3", "de</span> <strong>4"),
    IPA.replace("2,95", "2,95 3,45"), IPA.replace("in_stock", "unknown", 1), SPAIN,
    IPA.replace("/althaia-ipa-p-2-50-2915-o-0/", "//other.test/p/"),
], ids=["empty", "cut", "more-pages", "price", "stock", "repeated-section", "foreign-link"])
def test_incomplete_second_section_preserves_previous_state(broken):
    state = empty_state(NOW)
    config = Config({PLACE.id: PLACE}, (), Settings())
    first, _ = fetch()
    merge_results(state, [first], config, Corrections(), NOW)
    before = state.to_dict()["pairs"]
    result, _ = fetch(ipa=broken)
    assert not result.ok and not result.sightings and result.error == "incomplete"
    out = merge_results(state, [result], config, Corrections(), NOW)
    assert out.failed == [(result.key, "incomplete")] and before and state.to_dict()["pairs"] == before


def test_robots_blocks_the_second_section_before_request():
    result, urls = fetch(robots=ROBOTS + "\nDisallow: /ipa-")
    assert not result.ok and result.error == "blocked" and not result.sightings
    assert urls == [shop.BASE + "/robots.txt", f"{shop.BASE}/{shop.SECTIONS[0]}/"]


@pytest.mark.parametrize("rules", [FakeRaw(206, text=ROBOTS), "\ufeffUser-agent: *\nDisallow: /\nUser-agent: Other\nAllow: /"])
def test_partial_or_bom_prefixed_restrictive_rules_stop_before_the_catalog(rules):
    result, urls = fetch(robots=rules)
    assert result.error == "blocked" and not result.sightings and urls == [shop.BASE + "/robots.txt"]


@pytest.mark.parametrize("field", ["price", "stock"])
def test_conflicting_price_or_availability_across_sections(field):
    pos = IPA.index('data-id="4756"')
    before, after = ("2,75", "2,76") if field == "price" else ("in_stock", "out_of_stock")
    result, _ = fetch(ipa=IPA[:pos] + IPA[pos:].replace(before, after, 1))
    assert not result.ok and result.error == "incomplete" and not result.sightings
