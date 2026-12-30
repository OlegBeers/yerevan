"""La Boutique de la Cerveza. Track complete, single-page sections only.
The /lp/?idsite=... form is disallowed. A growing section must never silently become page one.
"""
import re
from collections.abc import Mapping
from datetime import datetime

from bs4 import BeautifulSoup

from taps.config import Place
from taps.fetch import FetchError, Http, shop_photo
from taps.model import SourceResult
from taps.sources.robots import guarded_get, read_robots
from taps.sources.spanish_shop import Card, euros, shop_result, text

BASE = "https://www.estucerveza.com"
SECTIONS = ("espana-lp-2-50-familia-16", "ipa-lp-2-50-familia-114",
            "ipa-indian-pale-ale-lp-2-50-familia-100", "stout-lp-2-50-familia-102",
            "sour-lp-2-50-familia-133", "pale-ale-lp-2-50-familia-120")
MIN_CARDS = 20


def parse_listing(html: str, section: str) -> list[Card]:
    if "</html>" not in html.lower():
        raise FetchError("incomplete")
    soup = BeautifulSoup(html, "html.parser")
    products = soup.select("#product_list_familia ul.mini")
    family = soup.select_one('#formulario_filtrar input[name="criterio_id"]')
    counter = text(soup.select_one("#productosListado"))
    if (not products or not family or family.get("value") != section.rsplit("-", 1)[1]
            or counter != f"mostrando 1 al {len(products)} de {len(products)}"):
        raise FetchError("incomplete")
    cards = []
    for product in products:
        item_id = product.get("data-id", "")
        link = product.select_one(".nombreProducto a[href]")
        title = text(link)
        availability = product.select_one(".sticky_estado [data-content]")
        stock = availability.get("data-content") if availability else None
        # data-stock_count can be negative even for an explicitly orderable item.
        if (not title or not item_id.isdecimal() or stock not in ("in_stock", "out_of_stock")
                or not re.fullmatch(rf"/[\w-]+-p-2-50-{item_id}(?:-o-\d+)?/", link["href"])):
            raise FetchError("incomplete")
        image = product.select_one(".fotoProducto img[data-src]")
        cards.append(Card(
            item_id, title, euros(text(product.select_one(".precioPrincipal"))), stock == "in_stock",
            BASE + link["href"], shop_photo(image["data-src"], BASE, ("www.estucerveza.com",)) if image else None,
            product.get("data-categories", ""), product.get("data-description", ""), product.get("data-brand") or None,
        ))
    if len({c.item_id for c in cards}) != len(products):
        raise FetchError("incomplete")
    return cards


def fetch_estucerveza(http: Http, place: Place, now: datetime, brewery_aliases: Mapping[str, str]) -> SourceResult:
    cards = {}
    try:
        robots = read_robots(http, BASE, allow_redirects=False)
        for section in SECTIONS:
            html = guarded_get(http, robots, f"{BASE}/{section}/", allow_redirects=False).text
            for card in parse_listing(html, section):
                previous = cards.setdefault(card.item_id, card)
                # Category-specific links vary. Never choose arbitrarily between two prices or stock flags.
                if (previous.in_stock, previous.price) != (card.in_stock, card.price):
                    raise FetchError("incomplete")
        return shop_result("estucerveza", place, cards.values(), now, brewery_aliases, MIN_CARDS)
    except FetchError as e:
        return SourceResult(key=f"estucerveza:{place.id}", source="estucerveza", ok=False, error=e.kind, place_id=place.id)
