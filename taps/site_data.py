"""Build site/data.json from state (spec §8)."""
import json
import re
from dataclasses import asdict, replace
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from taps.checkin_log import CheckinLogEntry
from taps.config import CityConfig, Config, Place
from taps.corrections import Corrections
from taps.model import SOURCE_KINDS, style_family, u_key, untappd_n_key
from taps.sources.manual import MANUAL_KEEP_DAYS, manual_result
from taps.sources.untappd_checkins import is_target_city
from taps.state import MARKERS, PairRec, ShopMatchRec, State, resolve_alias
from taps.style_guess import guess_style
from taps.timeutil import YEREVAN, age_days, iso, local_date, parse_iso, to_local

CHECKIN_KEEP_DAYS = 21   # same window as rules.CHECKIN_KEEP_DAYS
NEW_DAYS = 7             # 🆕/⭐ badges live this long after the event was sent
INFO_FIELDS = ("brewery", "style", "abv", "ibu", "rating", "price_amd", "volume_ml", "container", "url", "serving",
               "shop_url", "country")


MATCH_VIA_ORDER = {"search": 0, "local": 1, "manual": 2}   # review page: least trustworthy first
YANDEX_MAPS = "https://yandex.com/maps/"
GOOGLE_MAPS_SEARCH = "https://www.google.com/maps/search/"

UNTAPPD_BEER_RE = re.compile(r"untappd\.com/(?:b/[^/?#]+|beer)/(\d+)")
GLASS_BOTTLE_RE = re.compile(r" g b$")   # Yerevan City appends "G/B" to titles; the key normalizer leaves "g b"


def _group_key(key: str, info: dict) -> str:
    """Display-only identity: the same beer at a bar and a shop groups into one card.
    The pair key stays untouched (it carries notification state)."""
    m = UNTAPPD_BEER_RE.search(info.get("url") or "")
    return f"u:{m.group(1)}" if m else GLASS_BOTTLE_RE.sub("", key)


def _section(place: Place) -> str:
    return "shops" if place.kind == "shop" else "bars"


def _confirmed(at: str | None, now: datetime, days: int | None = None) -> bool:
    if not at:
        return False
    try:
        age = age_days(parse_iso(at), now)
    except (TypeError, ValueError):
        return False
    return age >= 0 and (days is None or age <= days)


def _latest(values) -> str | None:
    values = [v for v in values if v]
    return max(values, key=parse_iso) if values else None


def _location(name: str, addresses: list[str], map_url: str | None = None,
              city: CityConfig | None = None) -> dict:
    """Where a place is, for the site: its address text and a maps search for it."""
    where = addresses[0] if len(addresses) == 1 else name
    if map_url:
        return {"address": ", ".join(addresses) or None, "map_url": map_url}
    prefix = city.maps_query_prefix if city else "Ереван"
    if city is not None and city.maps_provider == "google":
        query = urlencode({"api": 1, "query": f"{where}, {prefix}"}, quote_via=quote)
        return {"address": ", ".join(addresses) or None, "map_url": f"{GOOGLE_MAPS_SEARCH}?{query}"}
    query = urlencode({"text": f"{prefix}, {where}", "z": 16}, quote_via=quote)
    return {"address": ", ".join(addresses) or None, "map_url": f"{YANDEX_MAPS}?{query}"}


def _menu_changes(place: Place, state: State, now: datetime, tz: ZoneInfo, hidden: set) -> list[dict]:
    if place.kind == "shop" or not place.menu_is_authoritative:
        return []
    changes = [change for key, pair in state.pairs.get(place.id, {}).items()
               if not pair.info.get("hidden") and (place.id, key) not in hidden
               for change in pair.info.get("menu_changes", ()) if 0 <= _days_ago(change["date"], now, tz) < 7]
    return sorted(changes, key=lambda c: (c["date"], c["kind"] == "added"), reverse=True)


def _place(place: Place, state: State, now: datetime, city: CityConfig | None = None) -> dict:
    recs = [state.sources[k] for k in place.source_keys() if k in state.sources]  # never create records
    last_ok = _latest(r.last_ok for r in recs if _confirmed(r.last_ok, now))
    failed = [r for r in recs if r.fail_streak > 0]
    # A fresh check-in does not reset the time since a failed menu was last read.
    since = [r.last_ok if _confirmed(r.last_ok, now) else state.started_at for r in failed]
    failing_days = max([0] + [int(age_days(parse_iso(at), now)) for at in since])
    venue = state.venues.get(str(place.venue_id)) if place.venue_id is not None else None
    return {
        "id": place.id, "name": place.name, "kind": place.kind, "section": _section(place),
        "last_ok": last_ok, "menu_updated_at": _latest(r.menu_updated_at for r in recs if _confirmed(r.menu_updated_at, now)),
        "failing": bool(failed), "failing_days": failing_days,
        "logo": venue.logo if venue else None,
        "verified": venue.verified if venue else False,
        "untappd_url": venue.url if venue else None,
        **_location(place.name, place.addresses, place.map_url, city),
    }


def _venues(state: State, config: Config, now: datetime) -> list[dict]:
    """v1.1 "Все места" tab: every venue seen in check-ins with at least one in the last 30 days.
    A venue already in places.yaml (enabled or disabled) never appears as untracked. A place not in
    places.yaml is shown only once its city matches config.city."""
    tracked = {p.venue_id: p.id for p in config.places.values() if p.venue_id is not None}
    out = []
    for vid_str, rec in state.venues.items():
        vid = int(vid_str)
        if vid not in tracked:
            if vid in config.known_venue_ids or not is_target_city(rec.city, config.city, rec.country):
                continue
        recent = rec.recent_activity(now)
        if not recent:
            continue
        place = config.places.get(tracked.get(vid))   # None for a venue we do not track
        name, addresses = (place.name, place.addresses) if place else (rec.name, [])
        out.append({
            "venue_id": vid, "name": rec.name, "url": rec.url, "logo": rec.logo, "verified": rec.verified,
            "checkins_30d": len(recent), "last_checkin": max(c["at"] for c in recent),
            "tracked": vid in tracked, "place_id": tracked.get(vid),
            **_location(name, addresses, city=config.city),
        })
    out.sort(key=lambda v: (-v["checkins_30d"], v["name"]))
    return out


def _days_ago(day: str, now: datetime, tz: ZoneInfo = YEREVAN) -> int:
    return (to_local(now, tz).date() - date.fromisoformat(day)).days


def _kind(rec: PairRec) -> str | None:
    return rec.info.get("kind") or SOURCE_KINDS.get(rec.info.get("source"))


def _visible(place: Place, rec: PairRec, kind: str, state: State, now: datetime, tz: ZoneInfo = YEREVAN) -> bool:
    info = rec.info
    if info.get("hidden"):
        return False
    if kind == "menu":
        return rec.last_in_result
    if kind == "shop":
        in_result = rec.last_in_result
        if info.get("source") == "beercity":
            # Beer City partial runs add items without refreshing last_in_result
            last_full = state.sources.get(f"beercity:{place.id}")
            last_full = last_full.last_full if last_full else None
            if _confirmed(last_full, now) and parse_iso(rec.first_seen) > parse_iso(last_full):
                in_result = True
        return in_result and rec.in_stock is not False
    if kind == "checkin":
        at = info.get("checkin_at")
        return _confirmed(at, now, CHECKIN_KEEP_DAYS)
    if kind == "manual":
        day = info.get("manual_date")
        return rec.last_in_result and bool(day) and 0 <= _days_ago(day, now, tz) <= MANUAL_KEEP_DAYS
    return False


def _is_new(rec: PairRec, now: datetime, telegram_enabled: bool) -> bool:
    n = rec.notified_at if telegram_enabled else rec.event_at
    if rec.notified_at in MARKERS:
        return False
    return n is not None and age_days(parse_iso(n), now) <= NEW_DAYS


def _active_match(state: State, key: str, kind: str) -> ShopMatchRec | None:
    """The Untappd match apply_shop_matches overlays onto this pair (a "не то же" block is no match)."""
    match = state.shop_matches.get(key)
    return match if kind in ("shop", "menu", "manual") and match and match.untappd_beer_id is not None else None


def _is_blocked(state: State, key: str) -> bool:
    """corrections.yaml same_as with untappd_id: null ("не то же"): a permanent manual decision that
    a beer is not on Untappd, unlike a never-tried or a failed search retry (both also untappd_beer_id
    None, but not via="manual"). Exposed so a to-do list of unmatched shop beers (site/matches.html)
    does not keep asking about one already resolved this way."""
    match = state.shop_matches.get(key)
    return bool(match and match.untappd_beer_id is None and match.via == "manual")


def _suggestion(state: State, key: str, kind: str) -> dict | None:
    """v1.4 owner suggestion: the best REJECTED search candidate stored on a failed shop match (see
    run.py match_shop_beers), for a one-tap "Возможно: ..." on the to-do list (site/matches.html)."""
    if kind not in ("shop", "menu", "manual"):
        return None
    match = state.shop_matches.get(key)
    if not match or match.suggest_id is None:
        return None
    return {"id": match.suggest_id, "name": match.suggest_name, "brewery": match.suggest_brewery,
            "url": f"https://untappd.com/beer/{match.suggest_id}"}


def _shop_name(info: dict, key: str) -> str:
    return info.get("name") or info.get("title") or key


def _row(place: Place, key: str, rec: PairRec, kind: str, now: datetime, match: ShopMatchRec | None,
         blocked: bool, state: State, city: CityConfig) -> dict:
    tz = city.tz
    info = rec.info
    new = _is_new(rec, now, city.telegram_enabled)
    # v1.2 beer identity: a shop/menu/manual pair matched to Untappd carries the canonical name/
    # brewery separately (info["u_name"]/["u_brewery"], set by run.py's apply_shop_matches) -- only
    # the site display prefers them; the digest and rules.py keep using the shop's own text.
    row = {"place_id": place.id, "section": _section(place), "beer_key": key,
           "group_key": _group_key(key, info),
           "name": info.get("u_name") or _shop_name(info, key)}
    row.update({f: info.get(f) for f in INFO_FIELDS})
    if kind == "manual" and info.get("manual_date"):
        row["manual_date"] = info["manual_date"]
    if info.get("source") == "untappd_menu":
        updated = info.get("menu_oldest_at") or info.get("menu_updated_at")
        if _confirmed(updated, now):
            row["menu_updated_at"] = updated
    if kind in ("shop", "menu"):
        src = state.sources.get(f"{info.get('source')}:{place.id}")
        full = src.last_full if src else None
        # A partial Beer City pass updates last_seen even for items whose prices it never refreshed.
        checked = (not info.get("partial_only") and not info.get("unverified_price")
                   and _confirmed(full, now) and _confirmed(rec.last_seen, now)
                   and parse_iso(rec.first_seen) <= parse_iso(full) <= parse_iso(rec.last_seen)
                   and not any(item.get("unverified_price") and item.get("in_stock") is not False
                               for item in info.get("items", {}).values()))
        row["checked_at"] = full if checked else None
        row["check_failed"] = bool(src and src.fail_streak)
    if kind in ("menu", "checkin"):
        at = info.get("menu_checkin_at") if kind == "menu" else info.get("checkin_at")
        if _confirmed(at, now, CHECKIN_KEEP_DAYS):
            row["checkin_at"] = at
    # No Untappd behind a shop/menu beer: its own name may state the style. Shown as inferred and kept out of the
    # pair (the digest reads info["style"]); an Untappd style, matched or not, always wins.
    if row["style"] is None and match is None and kind in ("shop", "menu") and not key.startswith("u:") \
            and not UNTAPPD_BEER_RE.search(row["url"] or ""):
        row["style"] = guess_style(_shop_name(info, key))
        if row["style"]:
            row["style_inferred"] = True
    row["style_group"] = style_family(row["style"]) if row["style"] else None
    if kind == "checkin":
        # Only the reported serving belongs to a check-in. Manual prices and pours stay in their own source.
        row.update(container=None, price_amd=None, volume_ml=None)
    elif info.get("servings"):
        row["servings"] = info["servings"]
    row["brewery"] = info.get("u_brewery") or info.get("brewery")
    row["beer_logo"] = info.get("logo")
    row["match_weak"] = bool(info.get("match_weak"))   # a local match that rests on an unnamed parenthetical
    # the shop's own text next to the canonical one, so a wrong merge can be spotted on the site
    row["shop_name"] = _shop_name(info, key) if match else None
    row["shop_brewery"] = info.get("brewery") if match else None
    row["match_via"] = (match.via or "search") if match else None   # records from before "via" existed came from search
    if blocked:
        row["untappd_blocked"] = True
    suggestion = _suggestion(state, key, kind) if not match else None
    if suggestion:
        row["suggest"] = suggestion
    row.update({
        "badge": kind,
        "source": info.get("source"),
        "since": local_date(parse_iso(rec.first_seen), tz),
        "since_at": iso(parse_iso(rec.first_seen)),   # full UTC timestamp: the site shows the local clock time and sorts by it
        "seen_days_ago": _days_ago(local_date(parse_iso(info["checkin_at"]), tz), now, tz) if kind == "checkin" else None,
        "new": new,
        "star": new and rec.star,
        "by": info.get("manual_by") if kind == "manual" else None,
    })
    return row


def _match_entry(place: Place, key: str, rec: PairRec, match: ShopMatchRec) -> dict:
    """One line of the review page (site/matches.html): the shop's beer and the Untappd beer it was merged with."""
    info = rec.info
    logo, overlaid = info.get("logo"), (info.get("u_overlay") or {}).get("logo")
    # a shop puts its own product photo in info["logo"]; a matched Untappd label replaces it
    photo = logo if logo != overlaid else None
    return {
        "place_id": place.id, "place": place.name, "key": key,
        "shop_name": _shop_name(info, key), "shop_brewery": info.get("brewery"),
        "shop_url": info.get("shop_url"), "shop_photo": photo,
        "untappd_name": match.name, "untappd_brewery": match.brewery, "untappd_url": match.url,
        "untappd_logo": match.logo, "rating": match.rating, "via": match.via, "weak": match.weak,
    }


def _matches_order(m: dict) -> tuple:
    return (not m["weak"], MATCH_VIA_ORDER.get(m["via"], len(MATCH_VIA_ORDER)), m["place_id"], m["shop_name"])


def _tap_rows(state: State, config: Config, now: datetime, corrections: Corrections | None, hidden: set) -> dict:
    """A dated photo is a display layer. Never replace stored check-ins or queue a digest."""
    boards = {}
    for board in corrections.tap_boards if corrections else ():
        first = board.pours[0]
        if not 0 <= (to_local(now, config.city.tz).date() - first.date).days <= MANUAL_KEEP_DAYS:
            continue
        if first.place not in boards or first.date > boards[first.place].pours[0].date:
            boards[first.place] = board
    result = {}
    for pid, board in boards.items():
        place = config.places[pid]
        if place.has_menu or place.kind == "shop":
            continue
        rows = {}
        for s in manual_result(replace(corrections, sightings=board.pours), config, now).sightings:
            key = s.beer_key
            if (pid, key) in hidden:
                continue
            info = dict(name=s.name, brewery=s.brewery, style=s.style, abv=s.abv, ibu=s.ibu,
                        url=s.url, source="manual", container=s.container, price_amd=s.price_amd,
                        servings=[asdict(v) for v in s.servings])
            beer = state.beers.get(key)
            if beer and key.startswith("u:"):
                info.update(logo=beer.logo, rating=beer.rating, country=beer.country)
            rec = PairRec(first_seen=iso(now), last_seen=iso(now), info=info)
            row = _row(place, key, rec, "manual", now, None, False, state, config.city)
            row.update(since=s.manual_date, since_at=s.manual_date, board_date=s.manual_date,
                       service_percent=board.service_percent)
            rows[key] = row
        result[pid] = rows
    return result


def build_site_data(state: State, config: Config, now: datetime, *, review_year: int | None = None,
                    corrections: Corrections | None = None, published_at: datetime | None = None,
                    checkin_log: list[CheckinLogEntry] | None = None) -> dict:
    city = config.city
    tz = city.tz
    rows, matches = [], []
    board_time = published_at or now
    hidden = set()
    if corrections and corrections.hide:
        hidden = {(pid, resolve_alias(key, corrections.aliases)) for pid, key in corrections.hide}
        # A saved snapshot may still contain keys from before the latest corrections.
        hidden.update((pid, key) for pid in config.places for key in corrections.aliases
                      if (pid, resolve_alias(key, corrections.aliases)) in hidden)
    boards = _tap_rows(state, config, board_time, corrections, hidden)
    places = []
    for place in config.places.values():
        places.append({**_place(place, state, now, city),
                       "menu_changes": _menu_changes(place, state, board_time, tz, hidden)})
        board = boards.get(place.id, {})
        rows.extend(board.values())
        for key, rec in state.pairs.get(place.id, {}).items():
            if (place.id, key) in hidden:
                continue
            kind = _kind(rec)
            if board and kind in ("manual", "checkin"):
                day = next(iter(board.values()))["board_date"]
                at = rec.info.get("checkin_at")
                if key in board:
                    continue
                if rec.info.get("serving") in ("Draft", "Nitro", "Cask"):
                    if at and local_date(parse_iso(at), tz) < day:
                        continue
                    # A board without an ID can corroborate a draft, but never guess a variant.
                    named = board.get(untappd_n_key(rec.info.get("brewery"), rec.info.get("name") or "",
                                                    corrections.brewery_aliases))
                    if named and all(rec.info.get(k) is None or named[k] is None or rec.info[k] == named[k]
                                     for k in ("abv", "ibu")):
                        continue
            if kind and _visible(place, rec, kind, state, now, tz):
                match = _active_match(state, key, kind)
                row = _row(place, key, rec, kind, now, match, _is_blocked(state, key), state, city)
                rows.append(row)
                if match:
                    matches.append(_match_entry(place, key, rec, match))
    if checkin_log:
        # Old menu pairs may have no stored check-in. Use only the matching venue and beer, never the author.
        listed = {(config.places[r["place_id"]].venue_id, r["beer_key"]): r for r in rows if r["badge"] == "menu"}
        for entry in checkin_log:
            row = listed.get((entry.venue_id, u_key(entry.beer_id)))
            if row and _confirmed(entry.time, now, CHECKIN_KEEP_DAYS):
                row["checkin_at"] = _latest([row.get("checkin_at"), entry.time])
    data = {
        "generated_at": iso(now),
        "started_at": state.started_at,
        "hot_rating": config.settings.hot_rating,
        "places": places,
        "rows": rows,
        "venues": _venues(state, config, now),
        "matches": sorted(matches, key=_matches_order),
    }
    if review_year is not None:
        data["review_year"] = review_year
    if city.id != "yerevan":
        data["city"] = {
            "id": city.id,
            "timezone": city.timezone,
            "currency": {
                "code": city.currency.code,
                "symbol": city.currency.symbol,
                "decimals": city.currency.decimals,
            },
            "maps_provider": city.maps_provider,
            "languages": list(city.languages),
            "i18n": {lang: dict(entries) for lang, entries in city.i18n.items()},
        }
    return data


def write_site_data(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=None, separators=(",", ":")), encoding="utf-8")
