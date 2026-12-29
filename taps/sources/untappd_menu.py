"""Source 4.1: Untappd venue menu (all beer tabs)."""
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from bs4 import BeautifulSoup, Tag

from taps.config import CurrencyConfig, Place
from taps.fetch import FetchError, UntappdClient
from taps.model import Serving, Sighting, SourceResult, u_key, with_servings
from taps.sources.untappd_checkins import parse_rating, parse_venue_meta
from taps.timeutil import parse_iso

SKIP_TAB_RE = re.compile(r"(food|wine|cocktail|spirit|kitchen|кухн|вино|comida|snack|vinos?|refrescos|chupitos|merchandising)", re.I)
BEER_HREF_RE = re.compile(r"^/b/[^/]+/(\d+)/?$")
BREWERY_HREF_RE = re.compile(r"^/w/[^/]+/(\d+)/?$")
ABV_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*ABV", re.I)
IBU_RE = re.compile(r"(\d+(?:\.\d+)?)\s*IBU", re.I)
NUMBERING_RE = re.compile(r"^\d+\.\s+")   # "1. Hell" in numbered sections
SECTION_COUNT_RE = re.compile(r"\s*\(\s*\d+\s*items?\s*\)$", re.I)
AMD_RE = re.compile(r"AMD|֏|դր", re.I)
PRICE_RE = re.compile(r"\d[\d\s,.]*")
VOLUME_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(ml|cl|l)\b")
CONTAINER_RE = re.compile(r"\b(draft|draught|tap|barril|grifo|pinta|pint|teku|tulip|caña|cana|can|lata|latas|bottle|botella|botell[ií]n|keg)\b")
CONTAINER_MAP = {
    "draft": "draft", "draught": "draft", "tap": "draft", "barril": "draft", "grifo": "draft",
    "pinta": "draft", "pint": "draft", "teku": "draft", "tulip": "draft", "caña": "draft", "cana": "draft",
    "keg": "keg",
    "can": "can", "lata": "can", "latas": "can",
    "bottle": "bottle", "botella": "bottle", "botellin": "bottle", "botellín": "bottle",
}
SECTION_DRAFT_RE = re.compile(r"\b(?:barril|grifo|grifos|pizarra|pinchad\w*|on\s*tap)\b", re.I)
SECTION_CAN_RE = re.compile(r"\b(?:can|cans|lata|latas)\b", re.I)
SECTION_BOTTLE_RE = re.compile(r"\b(?:bottle|bottles|botella|botellas|botell[ií]n)\b", re.I)
ML_PER_UNIT = {"ml": 1, "cl": 10, "l": 1000}
DEFAULT_CURRENCY = CurrencyConfig()


@dataclass(frozen=True)
class MenuItem:
    beer_id: int
    name: str
    brewery: str
    brewery_id: int | None
    style: str | None
    abv: float | None
    ibu: int | None
    rating: float | None
    price_amd: int | float | None
    volume_ml: int | None
    container: str | None
    section: str
    url: str = ""                 # canonical /b/<slug>/<id>, from the row's own beer link
    logo: str | None = None       # beer label image (div.beer-label img)
    servings: tuple[Serving, ...] = ()


@dataclass(frozen=True)
class MenuPage:
    tabs: list[tuple[str, str]]   # (menu_id, tab name) in selector order
    active_menu_id: str | None    # tab shown on this page; None if unknown or single-menu venue
    updated_at: datetime | None
    items: list[MenuItem]


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ").split()) if tag else ""


def _updated_at(soup: BeautifulSoup) -> datetime | None:
    span = soup.select_one("span.updated-time[data-time]")
    try:
        return parse_iso(span["data-time"]) if span else None
    except ValueError:
        return None


def _tabs(soup: BeautifulSoup) -> tuple[list[tuple[str, str]], str | None]:
    options = [o for o in soup.select("select.menu-selector option[value]") if o["value"].strip()]
    tabs = [(o["value"].strip(), _text(o)) for o in options]
    selected = [o["value"].strip() for o in options if o.has_attr("selected")]
    if selected:
        return tabs, selected[0]
    # The default venue page selects no option; p.menu-total holds the shown tab's name.
    shown = _text(soup.select_one("p.menu-total"))
    matches = [menu_id for menu_id, name in tabs if name == shown]
    return tabs, matches[0] if len(matches) == 1 else None


def _section_container(section: str) -> str | None:
    if not section:
        return None
    if SECTION_DRAFT_RE.search(section):
        return "draft"
    has_can = bool(SECTION_CAN_RE.search(section))
    has_bottle = bool(SECTION_BOTTLE_RE.search(section))
    if has_can and not has_bottle:
        return "can"
    if has_bottle and not has_can:
        return "bottle"
    return None


def _parse_price_number(raw: str, decimals: int) -> int | float | None:
    cleaned = re.sub(r"\s+", "", raw).rstrip(".,")
    if decimals == 0:
        cleaned = cleaned.replace(",", "")
    elif "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        price = float(cleaned)
        if 0 < price < float("inf"):
            return round(price, decimals) if decimals else round(price)
    except ValueError:
        pass
    return None


def _serving_from_row(row: Tag, currency_re: re.Pattern[str], decimals: int, section: str) -> Serving:
    price_text = _text(row.select_one("span.price"))
    m = PRICE_RE.search(price_text) if currency_re.search(price_text) else None
    price = _parse_price_number(m.group(), decimals) if m else None
    size = _text(row.select_one("span.size")).lower()
    v = VOLUME_RE.search(size)
    volume = round(float(v.group(1).replace(",", ".")) * ML_PER_UNIT[v.group(2)]) if v else None
    c = CONTAINER_RE.search(size)
    container = CONTAINER_MAP[c.group(1)] if c else _section_container(section)
    return Serving(container=container, price_amd=price, volume_ml=volume)


def _servings(li: Tag, currency: CurrencyConfig, section: str) -> tuple[Serving, ...]:
    """Every price row matching the city currency, else the first price row without a price."""
    rows = li.select("div.beer-prices p")
    if not rows:
        return ()
    currency_re = re.compile(currency.pattern, re.I)
    matched = [p for p in rows if currency_re.search(_text(p.select_one("span.price")))]
    chosen = matched if matched else rows[:1]
    return tuple(_serving_from_row(p, currency_re, currency.decimals, section) for p in chosen)


def _item(li: Tag, section: str, currency: CurrencyConfig = DEFAULT_CURRENCY) -> MenuItem | None:
    link = li.select_one("h5 a[href]")
    m = BEER_HREF_RE.match(link["href"]) if link else None
    if m is None:
        return None   # food and other items without an Untappd beer link
    stats = li.select_one("h6 span")   # "4.8% ABV • 20 IBU • <a>Dahook</a> •"
    stats_text = _text(stats)
    brewery_link = stats.find("a", href=True) if stats else None
    if brewery_link:
        brewery = _text(brewery_link)
    else:   # unlinked brewery: the last "•" part that is not ABV or IBU
        parts = [p.strip() for p in stats_text.split("•")]
        brewery = next((p for p in reversed(parts) if p and "ABV" not in p and "IBU" not in p), "")
    bm = BREWERY_HREF_RE.match(brewery_link["href"]) if brewery_link else None
    abv, ibu = ABV_RE.search(stats_text), IBU_RE.search(stats_text)
    servings = _servings(li, currency, section)
    first = servings[0] if servings else Serving(container=_section_container(section) if currency.code == "EUR" else None)
    logo = li.select_one("div.beer-label img[src]")
    return MenuItem(
        beer_id=int(m.group(1)),
        name=NUMBERING_RE.sub("", _text(link)),
        brewery=brewery,
        brewery_id=int(bm.group(1)) if bm else None,
        style=_text(li.select_one("h5 em")) or None,
        abv=float(abv.group(1)) if abv else None,
        ibu=round(float(ibu.group(1))) if ibu else None,
        rating=parse_rating(li),
        price_amd=first.price_amd,
        volume_ml=first.volume_ml,
        container=first.container,
        section=section,
        url=f"https://untappd.com{link['href'].rstrip('/')}",   # canonical /b/<slug>/<id>: opens in the app
        logo=logo["src"] if logo else None,
        servings=servings,
    )


def parse_menu_page(html: str, currency: CurrencyConfig = DEFAULT_CURRENCY) -> MenuPage:
    soup = BeautifulSoup(html, "html.parser")
    tabs, active = _tabs(soup)
    items = []
    for sec in soup.select("div.menu-section"):
        section = SECTION_COUNT_RE.sub("", _text(sec.select_one(".menu-section-header h4")))
        items += [item for li in sec.select("li.menu-item") if (item := _item(li, section, currency))]
    return MenuPage(tabs=tabs, active_menu_id=active, updated_at=_updated_at(soup), items=items)


def fetch_menu(client: UntappdClient, place: Place, now: datetime,
               brewery_aliases: Mapping[str, str], currency: CurrencyConfig = DEFAULT_CURRENCY) -> SourceResult:
    """Venue page plus every other beer tab via ?menu_id=. One failed page fails the whole menu.

    brewery_aliases is unused: menu keys are u:<beer_id>.
    """
    key = f"untappd_menu:{place.id}"
    params = place.sources["untappd_menu"]
    url = f"https://untappd.com/v/{params['slug']}/{params['venue_id']}"
    try:
        first_html = client.get(url)
        first = parse_menu_page(first_html, currency)
        # A single-menu venue page is the menu. Otherwise read every beer tab in selector order;
        # the venue page stands for the tab it shows and is not used when that tab is unknown.
        pages = [] if first.tabs else [(first.active_menu_id, first)]
        for menu_id, name in first.tabs:
            if SKIP_TAB_RE.search(name):
                continue
            if menu_id == first.active_menu_id:
                pages.append((menu_id, first))
            else:
                pages.append((menu_id, parse_menu_page(client.get(f"{url}?menu_id={menu_id}"), currency)))
    except FetchError as e:
        return SourceResult(key=key, source="untappd_menu", ok=False, error=e.kind, place_id=place.id)

    meta = parse_venue_meta(first_html)
    venue_meta = {"venue_id": params["venue_id"], "name": place.name, "url": url, **meta} if meta else None
    rows: dict[int, list[tuple[str | None, MenuItem]]] = {}
    for menu_id, page in pages:
        for it in page.items:
            rows.setdefault(it.beer_id, []).append((menu_id, it))
    sightings = []
    for beer_rows in rows.values():
        # listed twice (on tap and in bottles, or in two sections): the first row gives the beer, every row a serving
        menu_id, it = beer_rows[0]
        all_servings = [
            s for _, row in beer_rows
            for s in (row.servings if row.servings else (Serving(row.container, row.price_amd, row.volume_ml),))
        ]
        sightings.append(with_servings(Sighting(
            place_id=place.id, source="untappd_menu", beer_key=u_key(it.beer_id),
            title=f"{it.brewery} {it.name}".strip(), name=it.name, seen_at=now,
            brewery=it.brewery or None, brewery_id=it.brewery_id, untappd_beer_id=it.beer_id,
            style=it.style, abv=it.abv, ibu=it.ibu, rating=it.rating, menu_id=menu_id,
            url=it.url, logo=it.logo,
        ), all_servings))
    return SourceResult(
        key=key, source="untappd_menu", ok=bool(sightings), sightings=sightings,
        error=None if sightings else "empty", place_id=place.id,
        menu_updated_at=max((p.updated_at for _, p in pages if p.updated_at), default=None),
        venue_meta=venue_meta,
    )
