from datetime import datetime, timezone

import pytest

from taps.config import Place
from taps.sources import cervezasonline as shop
from tests.helpers import fixture_text
from tests.test_fetch import FakeRaw, make_http

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)
PLACE = Place("mercado", "CervezasOnline", "shop", {"cervezasonline": {}})
ROBOTS = "User-agent: *\nDisallow: /*?q=\nDisallow: /*&q=\nDisallow: /*?order="
FIRST = fixture_text("cervezasonline/page1.html")
LAST = fixture_text("cervezasonline/page2.html")


@pytest.fixture(autouse=True)
def small_catalog(monkeypatch):
    monkeypatch.setattr(shop, "MIN_CARDS", 2)


def fetch(first=FIRST, last=LAST, robots=ROBOTS):
    http, session, _ = make_http(*[FakeRaw(text=v) if isinstance(v, str) else v for v in (robots, first, last)])
    result = shop.fetch_cervezasonline(http, PLACE, NOW, {})
    assert all(not kwargs["allow_redirects"] for _, _, kwargs in session.calls)
    return result, [url for _, url, _ in session.calls]


def test_only_catalog_pages_current_prices_stock_and_packaging():
    result, urls = fetch()
    assert result.ok and result.key == "cervezasonline:mercado"
    assert urls == [shop.BASE + "/robots.txt", shop.CATEGORY, shop.CATEGORY + "?page=2"]
    sold, bottle, can, small, large, lambic = result.sightings
    assert sold.in_stock is False and sold.beer_key == bottle.beer_key == "n:3 monts"
    assert (bottle.price_amd, bottle.volume_ml, bottle.container, bottle.in_stock) == (5.33, 750, "bottle", True)
    assert can.shop_url == can.url == shop.BASE + "/ale/9809-althaia-costa-este-lata-44cl-8436597820981.html"
    assert can.logo.startswith(shop.BASE + "/9792-home_default/")
    assert (can.name, can.volume_ml, can.container, can.price_amd) == ("Althaia Costa Este", 440, "can", 5.26)
    assert small.beer_key == large.beer_key == "n:averbode"
    assert (lambic.name, lambic.volume_ml) == ("Bacchus", 375)


@pytest.mark.parametrize("title", [
    "Pack 6 IPA", "Pack 12", "6x33cl", "Lote", "Cesta", "Caja 12 latas", "Estuche", "Copa", "Vaso",
    "Camiseta", "Tarjeta regalo", "Cata", "Degustación", "Sídra", "Vino", "Hidromiel", "Barril", "Sin alcohol",
])
def test_non_beers_and_multi_packs_are_not_offers(title):
    result, _ = fetch(first=FIRST.replace("Althaia Costa Este Lata", title))
    assert result.ok and "9809" not in {s.shop_item_id for s in result.sightings}


@pytest.mark.parametrize("broken", [
    "", FIRST, LAST.replace("</html>", ""), LAST.replace("4-6", "5-7"), LAST.replace("de 6", "de 7"),
    LAST.replace("tv-items", "unknown", 1), LAST.replace("3,25", "3,25-4,00"),
    LAST.replace("7360", "4704"), LAST.replace("https://www.cervezasonline.com/ale/", "https://other.test/"),
], ids=["empty", "repeat", "cut", "offset", "total", "stock", "price", "duplicate", "foreign-link"])
def test_partial_catalog_is_discarded(broken):
    result, _ = fetch(last=broken)
    assert not result.ok and not result.sightings and result.error == "incomplete"


def test_disallowed_filter_in_next_link_and_unchecked_redirect_are_never_followed():
    for first in [FIRST.replace("?page=2", "?page=2&q=IPA"),
                  FakeRaw(302, headers={"Location": shop.CATEGORY + "?q=IPA"})]:
        result, urls = fetch(first=first)
        assert not result.ok and urls == [shop.BASE + "/robots.txt", shop.CATEGORY]


@pytest.mark.parametrize("robots", ["", "<html>Captcha</html>", ROBOTS + "\nDisallow: /391-", FakeRaw(302)])
def test_unreadable_or_restrictive_robots(robots):
    result, urls = fetch(robots=robots)
    assert not result.ok and result.error == "blocked" and urls == [shop.BASE + "/robots.txt"]


def test_blocked_page_and_failed_page_never_publish_the_first_page():
    result, urls = fetch(robots=ROBOTS + "\nDisallow: /*?page=")
    assert result.error == "blocked" and not result.sightings and len(urls) == 2
    for status, error in [(403, "cloudflare"), (503, "http")]:
        result, _ = fetch(last=FakeRaw(status))
        assert not result.ok and result.error == error and not result.sightings


def test_page_limit_and_minimum_catalog_size(monkeypatch):
    monkeypatch.setattr(shop, "MIN_CARDS", 7)
    assert fetch()[0].error == "incomplete"
    monkeypatch.setattr(shop, "MAX_PAGES", 1)
    result, urls = fetch()
    assert result.error == "incomplete" and not result.sightings and len(urls) == 2


@pytest.mark.parametrize("rules", [FakeRaw(206, text=ROBOTS), "\ufeffUser-agent: *\nDisallow: /\nUser-agent: Other\nAllow: /"])
def test_partial_or_bom_prefixed_restrictive_rules_stop_before_the_catalog(rules):
    result, urls = fetch(robots=rules)
    assert result.error == "blocked" and not result.sightings and urls == [shop.BASE + "/robots.txt"]


def test_mixed_stock_for_excluded_kegs_counts_toward_pagination_only():
    variant = FIRST.replace("38artículos", "Artículos mixtos").replace("0981.html", "0981.html#")
    assert fetch(first=variant)[0].error == "incomplete"  # never assume a beer is available
    result, urls = fetch(first=variant.replace("Althaia Costa Este Lata 44cl", "Barril Franziskaner 6L Perfect Draft"))
    assert result.ok and len(urls) == 3 and len(result.sightings) == 5
    assert "9809" not in {s.shop_item_id for s in result.sightings}
