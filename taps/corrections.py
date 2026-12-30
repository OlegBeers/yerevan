"""corrections.yaml: manual sightings, hide, aliases, brewery aliases and not_craft brands."""
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from taps.checkin_log import normalize_username
from taps.model import MAX_SERVINGS, untappd_n_key

LIST_SECTIONS = ("sightings", "hide", "same_as", "not_craft", "hide_users", "tap_boards")
MAP_SECTIONS = ("aliases", "brewery_aliases")
SIGHTING_FIELDS = ("place", "brewery", "beer", "untappd", "by", "date", "container", "style", "abv", "ibu", "price")
CONTAINERS = {"розлив": "draft", "банка": "can", "бутылка": "bottle"}
HIDE_FIELDS = ("place", "beer")
SAME_AS_FIELDS = ("place", "beer", "untappd_id", "name", "brewery")
BEER_KEY_RE = re.compile(r"u:[1-9]\d*|n:\S.*")


@dataclass(frozen=True)
class ManualEntry:
    id: str                 # f"{place}|{date.isoformat()}|{by}"
    place: str
    brewery: str | None
    beer: str | None
    untappd_id: int | None
    by: str
    date: date
    container: str | None = None   # "draft" | "can" | "bottle", as menu sources write it
    style: str | None = None
    abv: float | None = None
    ibu: int | None = None
    price_amd: int | float | None = None


@dataclass(frozen=True)
class TapBoard:
    pours: tuple[ManualEntry, ...]
    service_percent: int


@dataclass(frozen=True)
class Corrections:
    sightings: tuple[ManualEntry, ...] = ()
    hide: frozenset[tuple[str, str]] = frozenset()                   # (place_id, beer_key)
    same_as: Mapping[tuple[str, str], int | None] = field(default_factory=dict)   # (place_id, beer_key) -> untappd_id
    # optional display name/brewery of the Untappd beer, for one no bar has shown (otherwise unknown)
    same_as_names: Mapping[tuple[str, str], tuple[str | None, str | None]] = field(default_factory=dict)
    aliases: Mapping[str, str] = field(default_factory=dict)          # beer_key -> beer_key
    brewery_aliases: Mapping[str, str] = field(default_factory=dict)  # text -> text
    not_craft: tuple[str, ...] = ()
    hide_users: frozenset[str] = frozenset()   # Untappd usernames opted out of the check-in log (stats.html)
    tap_boards: tuple[TapBoard, ...] = ()   # dated photos for the site only, never digest events


@dataclass
class CorrectionsLoad:
    corrections: Corrections | None   # None => run must stop (no snapshot and file unreadable)
    raw: dict | None                  # JSON-safe dict to store as state.corrections_snapshot (None if snapshot used)
    errors: list[str]                 # human-readable, Russian
    used_snapshot: bool


class _Skip(Exception):
    """A bad entry: skipped and reported."""


def _jsonable(value: Any) -> Any:
    # raw goes into state.json: YAML dates become ISO strings, keys become strings
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, date):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _text(value: Any, name: str) -> str | None:
    """Stripped text or None; whole numbers count as text ("379")."""
    if value is None:
        return None
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        raise _Skip(f"{name} {value!r}: ожидался текст")
    return value.strip() or None


def _describe(item: Any) -> str:
    if isinstance(item, tuple):
        item = dict([item])
    if isinstance(item, dict):
        return ", ".join(f"{k}: {v}" for k, v in item.items())
    return str(item)


def _fields(entry: Any, allowed: tuple[str, ...]) -> dict:
    if not isinstance(entry, dict):
        raise _Skip("запись должна быть вида «поле: значение»")
    extra = [str(k) for k in entry if k not in allowed]
    if extra:
        raise _Skip(f"неизвестные поля: {', '.join(extra)}")
    return entry


def _place(entry: dict, place_ids: Collection[str]) -> str:
    place = _text(entry.get("place"), "place")
    if place is None:
        raise _Skip("нет поля place")
    if place not in place_ids:
        raise _Skip(f"место {place!r} не найдено среди включённых мест places.yaml")
    return place


def _beer_key(value: Any) -> str:
    if isinstance(value, str) and BEER_KEY_RE.fullmatch(value):
        return value
    raise _Skip(f"{value!r} — не ключ пива, нужно u:<число из адреса на Untappd> или n:<название>")


def _sighting(entry: Any, place_ids: Collection[str], brewery_aliases: Mapping[str, str],
              decimals: int) -> ManualEntry:
    entry = _fields(entry, SIGHTING_FIELDS)
    place = _place(entry, place_ids)
    by = _text(entry.get("by"), "by")
    if by is None:
        raise _Skip("нет поля by (кто рассказал)")
    raw_date = entry.get("date")
    if raw_date is None:
        raise _Skip("нет поля date")
    try:
        day = raw_date if type(raw_date) is date else date.fromisoformat(raw_date)
    except (TypeError, ValueError):
        raise _Skip(f"date {raw_date!r}: нужна дата ГГГГ-ММ-ДД, например 2026-09-24") from None
    untappd = entry.get("untappd")
    if untappd is not None and (type(untappd) is not int or untappd <= 0):
        raise _Skip(f"untappd {untappd!r}: нужно число из адреса пива на Untappd")
    brewery, beer = _text(entry.get("brewery"), "brewery"), _text(entry.get("beer"), "beer")
    if untappd is None:
        if beer is None:
            raise _Skip("нужно beer (название) или untappd (число из адреса пива на Untappd)")
        if untappd_n_key(brewery, beer, brewery_aliases) == "n:":
            raise _Skip(f"по названию {beer!r} не получается ключ пива, допишите название")
    container = _text(entry.get("container"), "container")
    if container is not None and container not in CONTAINERS:
        raise _Skip(f"container {container!r}: нужно одно из: {', '.join(CONTAINERS)}")
    abv, ibu, price = entry.get("abv"), entry.get("ibu"), entry.get("price")
    if abv is not None and (type(abv) not in (int, float) or not 0 <= abv < 100):
        raise _Skip(f"abv {abv!r}: нужна крепость числом, например 5.5")
    for name, value in (("ibu", ibu), ("price", price)):
        if name == "price" and decimals and type(value) is float and 0 < value < float("inf") and round(value, decimals) == value:
            continue
        if value is not None and (type(value) is not int or value <= 0):
            raise _Skip(f"{name} {value!r}: нужно целое число")
    return ManualEntry(f"{place}|{day.isoformat()}|{by}", place, brewery, beer, untappd, by, day,
                       container=CONTAINERS.get(container), style=_text(entry.get("style"), "style"),
                       abv=None if abv is None else float(abv), ibu=ibu, price_amd=price)


def _tap_board(entry: Any, places: Collection[str], aliases: Mapping[str, str], decimals: int) -> TapBoard:
    entry = _fields(entry, ("place", "date", "service_percent", "taps"))
    place = _place(entry, places)
    service, taps = entry.get("service_percent", 0), entry.get("taps")
    if type(service) is not int or not 0 <= service <= 100 or not isinstance(taps, list) or not taps:
        raise _Skip("проверьте процент за обслуживание и список кранов")
    pours = []
    for tap in taps:
        tap = _fields(tap, ("brewery", "beer", "untappd", "style", "abv", "ibu", "prices"))
        prices = tap.get("prices")
        if not isinstance(prices, list) or not 1 <= len(prices) <= MAX_SERVINGS or None in prices:
            raise _Skip("для каждого крана нужен список цен")
        fields = {k: v for k, v in tap.items() if k != "prices"}
        for price in prices:
            row = dict(fields, place=place, date=entry.get("date"), by=place, container="розлив", price=price)
            pours.append(_sighting(row, places, aliases, decimals))
    return TapBoard(tuple(pours), service)


def _hide(entry: Any, place_ids: Collection[str]) -> tuple[str, str]:
    entry = _fields(entry, HIDE_FIELDS)
    place = _place(entry, place_ids)
    if entry.get("beer") is None:
        raise _Skip("нет поля beer")
    return place, _beer_key(entry["beer"])


def _same_as(entry: Any, place_ids: Collection[str]) -> tuple[tuple[str, str], int | None, tuple[str | None, str | None]]:
    entry = _fields(entry, SAME_AS_FIELDS)
    place = _place(entry, place_ids)
    if entry.get("beer") is None:
        raise _Skip("нет поля beer")
    key = _beer_key(entry["beer"])
    if key.startswith("u:"):
        raise _Skip(f"beer {key!r}: same_as принимает только n:-ключ (магазинное название), не u:")
    if "untappd_id" in entry and entry["untappd_id"] is None:
        return (place, key), None, (None, None)   # "не то же": blocks local/search matching without claiming an id
    untappd_id = entry.get("untappd_id")
    if type(untappd_id) is not int or untappd_id <= 0:
        raise _Skip(f"untappd_id {untappd_id!r}: нужно число из адреса пива на Untappd")
    names = tuple(str(entry[f]).strip() or None if entry.get(f) is not None else None for f in ("name", "brewery"))
    return (place, key), untappd_id, names


def _alias(item: tuple[str, Any]) -> tuple[str, str]:
    return _beer_key(item[0]), _beer_key(item[1])


def _brewery_alias(item: tuple[str, Any]) -> tuple[str, str]:
    text, correct = _text(item[0], "название"), _text(item[1], "название")
    if text is None or correct is None:
        raise _Skip('нужны оба написания: "как пишут": "как правильно"')
    return text, correct


def _brand(item: Any) -> str:
    brand = _text(item, "бренд")
    if brand is None:
        raise _Skip("пустое название бренда")
    return brand


def _username(item: Any) -> str:
    username = _text(item, "имя пользователя")
    if username is None:
        raise _Skip("пустое имя пользователя")
    normalized = normalize_username(username)
    if not normalized:
        raise _Skip("пустое имя пользователя")
    return normalized


def _parse_all(section: str, items: Iterable[Any], parse: Callable[[Any], Any], errors: list[str]) -> list:
    out = []
    for item in items:
        try:
            out.append(parse(item))
        except _Skip as e:
            errors.append(f"corrections.yaml, {section} ({_describe(item)}): {e}")
    return out


def parse_corrections(raw: dict, place_ids: Collection[str], decimals: int = 0) -> tuple[Corrections, list[str]]:
    """Skips bad entries and reports them. Raises ValueError when the file structure itself is broken."""
    if not isinstance(raw, dict):
        raise ValueError(f"ожидался словарь разделов {', '.join(LIST_SECTIONS + MAP_SECTIONS)}")
    unknown = [str(k) for k in raw if k not in LIST_SECTIONS + MAP_SECTIONS]
    if unknown:
        raise ValueError(f"неизвестные разделы: {', '.join(unknown)}")
    s = {}
    for name in LIST_SECTIONS + MAP_SECTIONS:
        typ = list if name in LIST_SECTIONS else dict
        s[name] = typ() if raw.get(name) is None else raw[name]
        if not isinstance(s[name], typ):
            raise ValueError(f"раздел {name} должен быть {'списком' if typ is list else 'словарём'}")
    errors: list[str] = []
    brewery_aliases = dict(_parse_all("brewery_aliases", s["brewery_aliases"].items(), _brewery_alias, errors))
    same_as_entries = _parse_all("same_as", s["same_as"], lambda e: _same_as(e, place_ids), errors)
    same_as = {key: untappd_id for key, untappd_id, _ in same_as_entries}
    same_as_names = {key: names for key, _, names in same_as_entries if names != (None, None)}
    corrections = Corrections(
        tap_boards=tuple(_parse_all("tap_boards", s["tap_boards"],
                                    lambda b: _tap_board(b, place_ids, brewery_aliases, decimals), errors)),
        sightings=tuple(_parse_all("sightings", s["sightings"], lambda e: _sighting(e, place_ids, brewery_aliases, decimals), errors)),
        hide=frozenset(_parse_all("hide", s["hide"], lambda e: _hide(e, place_ids), errors)),
        same_as=same_as, same_as_names=same_as_names,
        aliases=dict(_parse_all("aliases", s["aliases"].items(), _alias, errors)),
        brewery_aliases=brewery_aliases,
        not_craft=tuple(_parse_all("not_craft", s["not_craft"], _brand, errors)),
        hide_users=frozenset(_parse_all("hide_users", s["hide_users"], _username, errors)),
    )
    return corrections, errors


def _problem(e: Exception) -> str:
    mark = getattr(e, "problem_mark", None)
    if mark is not None:
        return f"ошибка YAML в строке {mark.line + 1}: {e.problem}"
    return str(e)


def load_corrections(path: Path, snapshot: dict | None, place_ids: Collection[str],
                     decimals: int = 0) -> CorrectionsLoad:
    """A missing or empty file is empty corrections. An unreadable file falls back to the snapshot."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        raw = {} if raw is None else _jsonable(raw)
        corrections, errors = parse_corrections(raw, place_ids, decimals)
        return CorrectionsLoad(corrections=corrections, raw=raw, errors=errors, used_snapshot=False)
    except FileNotFoundError:
        return CorrectionsLoad(corrections=Corrections(), raw={}, errors=[], used_snapshot=False)
    except (OSError, yaml.YAMLError, ValueError) as e:  # ValueError includes UnicodeDecodeError
        problem = _problem(e)
    if snapshot is None:
        error = f"corrections.yaml не читается ({problem}), а удачной версии в state.json нет: прогон остановлен до исправления файла"
        return CorrectionsLoad(corrections=None, raw=None, errors=[error], used_snapshot=False)
    try:
        corrections, errors = parse_corrections(snapshot, place_ids, decimals)
    except ValueError as e:
        error = (f"corrections.yaml не читается ({problem}), снимок в state.json тоже не читается ({e}): "
                 "прогон остановлен до исправления файла")
        return CorrectionsLoad(corrections=None, raw=None, errors=[error], used_snapshot=False)
    error = f"corrections.yaml не читается ({problem}): работаю по последней удачной версии, пока файл не исправят"
    return CorrectionsLoad(corrections=corrections, raw=None, errors=[error, *errors], used_snapshot=True)
