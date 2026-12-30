"""Shared listing fields of the two Spanish bottle shops. Neither needs product-page requests."""
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from bs4 import Tag

from taps.config import Place
from taps.fetch import FetchError
from taps.model import Sighting, SourceResult, n_key

# Match titles, short descriptions and catalog categories, never the full marketing copy.
EXCLUDE = re.compile(
    r"\b(?:packs?\d*|multipack|lotes?|cestas?|cajas?|estuches?|surtidos?|sets?|kits?|barril(?:es)?|kegs?|"
    r"copas?|vasos?|jarras?|cristaler[ií]a|camisetas?|gorras?|merch(?:andising)?|tarjetas?|regalo|"
    r"bonos?|vales?|certificados?|gift|tasting|glass(?:es)?|merchandise|catas?|degustaci[oó]n|s[ií]dras?|cider|cidre|vinos?|hidromiel|"
    r"mead|vermut|refrescos?|ginger beer|sin alcoh[oó]l|alcohol free|0[.,]0|"
    r"\d+\s*(?:uds?\.?|unidades|botellas|latas))\b|\d\s*[x×*]\s*\d|\bx\s*\d+\b|\d+\s*[- ]?pack\b|\+",
    re.I,
)
VOLUME = re.compile(r"(?<![\d.,])(\d{1,4}(?:[.,]\d{1,3})?)\s*(ml|cl|l)\b", re.I)
PACKAGING = re.compile(r"\b(lata|can|botella|bottle)\b", re.I)


@dataclass(frozen=True)
class Card:
    item_id: str
    title: str
    price: float
    in_stock: bool
    url: str
    photo: str | None
    category: str
    description: str = ""
    brand: str | None = None


def text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ").split()) if tag else ""


def euros(value: str) -> float:
    m = re.fullmatch(r"(\d{1,4}(?:[.,]\d{1,2})?)\s*€", value)
    if not m or (price := float(m[1].replace(",", "."))) <= 0:
        raise FetchError("incomplete")
    return price


def shop_result(source: str, place: Place, cards: Iterable[Card], now: datetime,
                aliases: Mapping[str, str], minimum: int) -> SourceResult:
    sightings = []
    for card in cards:
        details = f"{card.title} {card.description}"
        if EXCLUDE.search(f"{details} {card.category}"):
            continue
        sizes = {round(float(value.replace(",", ".")) * {"ml": 1, "cl": 10, "l": 1000}[unit.lower()])
                 for value, unit in VOLUME.findall(details)}
        if len(sizes) > 1:
            continue
        volume = next(iter(sizes), None)
        if volume is not None and not 100 <= volume <= 2000:
            continue
        packaging = PACKAGING.search(details)
        if packaging:
            container = "can" if packaging[1].lower() in ("lata", "can") else "bottle"
        else:
            # CervezasOnline labels cans "Lata" and lists ordinary bottles by capacity.
            # La Boutique uses identical size labels for cans and bottles.
            container = "bottle" if source == "cervezasonline" and volume else None
        name = PACKAGING.sub(" ", VOLUME.sub(" ", card.title))
        name = re.sub(r"\(\s*\)", " ", name)
        name = re.sub(r"^cerve[sz]a\s+", "", " ".join(name.split()), flags=re.I).strip(" -.,")
        key = n_key(name, aliases)
        if key == "n:":
            continue
        sightings.append(Sighting(
            place_id=place.id, source=source, beer_key=key, title=card.title, name=name, seen_at=now,
            shop_item_id=card.item_id, brewery=card.brand, category=card.category, price_amd=card.price,
            in_stock=card.in_stock, volume_ml=volume, container=container, logo=card.photo,
            url=card.url, shop_url=card.url,
        ))
    if len(sightings) < minimum or not any(s.in_stock for s in sightings):
        raise FetchError("incomplete" if sightings else "empty")
    return SourceResult(key=f"{source}:{place.id}", source=source, ok=True, sightings=sightings, place_id=place.id)
