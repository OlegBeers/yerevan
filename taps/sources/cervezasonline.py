"""Bierwinkel's CervezasOnline. Read the beer category only, without filters or product requests."""
import re
from collections.abc import Mapping
from datetime import datetime

from bs4 import BeautifulSoup

from taps.config import Place
from taps.fetch import FetchError, Http, shop_photo
from taps.model import SourceResult
from taps.sources.robots import guarded_get, read_robots
from taps.sources.spanish_shop import EXCLUDE, Card, euros, shop_result, text

BASE = "https://www.cervezasonline.com"
CATEGORY = BASE + "/391-cervezas"
MAX_PAGES = 50
MIN_CARDS = 100


def page_url(page: int) -> str:
    return CATEGORY if page == 1 else f"{CATEGORY}?page={page}"


def parse_listing(html: str, page: int, previous_count: int) -> tuple[list[Card], int]:
    if "</html>" not in html.lower():
        raise FetchError("incomplete")
    soup = BeautifulSoup(html, "html.parser")
    products = soup.select("#js-product-list article.product-miniature")
    count = re.fullmatch(r"Mostrando (\d+)-(\d+) de (\d+) artículo\(s\)", text(soup.select_one(".tv-pagination-content")))
    active = soup.select_one(".pagination .current a[href]")
    if not products or not count or not active or active["href"] != page_url(page):
        raise FetchError("incomplete")
    first, last, total = map(int, count.groups())
    forward = soup.select_one(".pagination a.next[href]")
    if (first != previous_count + 1 or last > total or last - first + 1 != len(products)
            or (forward["href"] if forward else None) != (page_url(page + 1) if last < total else None)):
        raise FetchError("incomplete")
    cards = []
    for product in products:
        item_id = product.get("data-id-product", "")
        link = product.select_one(".product-title a[href]")
        title = text(link)
        stock_text = text(product.select_one(".tv-items"))
        stock = re.fullmatch(r"(-?\d+)\s*artículos?", stock_text)
        # Kegs with variants count toward pagination, but never become offers.
        excluded_variant = stock_text == "Artículos mixtos" and EXCLUDE.search(title)
        href = link["href"].removesuffix("#") if link else ""
        if (not item_id.isdecimal() or not title or not (stock or excluded_variant)
                or not re.fullmatch(rf"{re.escape(BASE)}/[\w-]+/{item_id}-[^/?#]+\.html", href)):
            raise FetchError("incomplete")
        image = product.select_one("img[itemprop=image][src]")
        cards.append(Card(
            item_id, title, euros(text(product.select_one(".product-price-and-shipping .price"))),
            bool(stock and int(stock[1]) > 0 and not product.select_one(".tvproduct-out-of-stock")), href,
            shop_photo(image["src"], BASE, ("www.cervezasonline.com",)) if image else None,
            text(product.select_one(".tvproduct-cat-name")),
        ))
    return cards, total


def fetch_cervezasonline(http: Http, place: Place, now: datetime, brewery_aliases: Mapping[str, str]) -> SourceResult:
    cards = {}
    total = None
    try:
        robots = read_robots(http, BASE, allow_redirects=False)
        for page in range(1, MAX_PAGES + 1):
            html = guarded_get(http, robots, page_url(page), allow_redirects=False).text
            found, expected = parse_listing(html, page, len(cards))
            if total is not None and expected != total:
                raise FetchError("incomplete")
            total = expected
            for card in found:
                if card.item_id in cards:
                    raise FetchError("incomplete")
                cards[card.item_id] = card
            if len(cards) == total:
                return shop_result("cervezasonline", place, cards.values(), now, brewery_aliases, MIN_CARDS)
        raise FetchError("incomplete")
    except FetchError as e:
        return SourceResult(key=f"cervezasonline:{place.id}", source="cervezasonline", ok=False,
                            error=e.kind, place_id=place.id)
