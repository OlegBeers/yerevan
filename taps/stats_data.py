"""Build site/stats.json from the check-in log (Phase 3): pulse of the scene + the people leaderboard."""
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from taps.checkin_log import CheckinLogEntry, checkin_fingerprint
from taps.config import Config
from taps.model import style_family
from taps.site_data import _group_key
from taps.sources.untappd_checkins import is_target_city
from taps.state import State
from taps.timeutil import iso, local_date, parse_iso, to_local

PERIODS = ("30d", "90d", "all")
PERIOD_DAYS = {"30d": 30, "90d": 90}
TOP_N = 20                        # cap on each "top" ranking (venues, beers, breweries, styles)
LEADERBOARD_MIN_CHECKINS = 3
LEADERBOARD_MAX = 100
YEAR_TOP_N = 3
YEAR_BEER_MIN_RATINGS = 3
YEAR_BEER_MIN_RATINGS_FALLBACK = 2


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _venue_name(venue_id: int, config: Config, state: State) -> str:
    place = next((p for p in config.places.values() if p.venue_id == venue_id), None)
    if place is not None:
        return place.name
    rec = state.venues.get(str(venue_id))
    return rec.name if rec else str(venue_id)


def _beer_lookup(state: State) -> dict[int, dict]:
    """(name, style, country) per Untappd beer id, from state.beers and any pair carrying that key
    (spec: "style from the known beer data in state: pairs info / state.beers by Untappd id")."""
    info: dict[int, dict] = {}
    for key, beer in state.beers.items():
        if key.startswith("u:"):
            info[int(key[2:])] = {"name": beer.name, "style": beer.style, "country": beer.country}
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            if not key.startswith("u:"):
                continue
            beer_id = int(key[2:])
            got = info.setdefault(beer_id, {"name": None, "style": None, "country": None})
            got["name"] = got["name"] or rec.info.get("u_name") or rec.info.get("name")
            got["style"] = got["style"] or rec.info.get("style")
            got["country"] = got["country"] or rec.info.get("country")
    return info


def _period_entries(entries: list[CheckinLogEntry], period: str, now: datetime) -> list[CheckinLogEntry]:
    if period == "all":
        return entries
    cutoff = now - timedelta(days=PERIOD_DAYS[period])
    return [e for e in entries if parse_iso(e.time) >= cutoff]


def _summary(entries: list[CheckinLogEntry]) -> dict:
    return {
        "checkins": len(entries),
        "people": len({e.username for e in entries}),
        "venues": len({e.venue_id for e in entries}),
        "beers": len({e.beer_id for e in entries}),
        "breweries": len({e.brewery for e in entries if e.brewery}),
        "avg_rating": _avg([e.rating for e in entries if e.rating is not None]),
    }


def _bar_only(state: State, config: Config, log: list[CheckinLogEntry], now: datetime) -> list[tuple[int, str, bool]]:
    """Verified anonymous observations, never a source of personal, beer or rating data."""
    if config.city.id != "yerevan":
        return []
    local = _city_ids(state, config)
    seen = {e.id for e in log}
    out = []
    for key, venue in state.venues.items():
        if int(key) not in local:
            continue
        for c in venue.checkins:
            if (c.get("bar_only") and c["id"] not in seen and parse_iso(c["at"]) <= now
                    and checkin_fingerprint(c["id"]) not in state.excluded_checkins):
                seen.add(c["id"])
                out.append((int(key), c["at"], bool(c.get("date_only"))))
    return out


def _venue_totals(entries: list[CheckinLogEntry], extra: list[tuple[int, str, bool]], config: Config, state: State,
                  beer_lookup: dict, *, annual: bool = False) -> tuple[int, list[dict]]:
    # Yearly results merge branches. The period tabs count individual venues.
    def place(vid):
        return _year_place_key_name(vid, config, state) if annual else (vid, _venue_name(vid, config, state))

    groups = {}
    by_key = defaultdict(list)
    counts = Counter()
    for e in entries:
        key, name = place(e.venue_id)
        groups.setdefault(key, (e.venue_id, name))
        by_key[key].append(e)
        counts[key] += 1
    for vid, _, _ in extra:
        key, name = place(vid)
        groups.setdefault(key, (vid, name))
        counts[key] += 1
    out = []
    for key, (vid, name) in groups.items():
        es = by_key[key]
        top = None
        if es:
            beer_id, _ = Counter(e.beer_id for e in es).most_common(1)[0]
            top = {"beer_id": beer_id, "name": beer_lookup.get(beer_id, {}).get("name")}
        out.append({
            "venue_id": vid, "name": name, "checkins": counts[key],
            **({"named_checkins": len(es)} if len(es) != counts[key] else {}),
            "unique_visitors": len({e.username for e in es}),
            "avg_rating": _avg([e.rating for e in es if e.rating is not None]),
            "top_beer": top,
        })
    out.sort(key=lambda v: (-v["checkins"], v["name"]))
    return len(groups), out[:YEAR_TOP_N if annual else TOP_N]


def _top_beers(entries: list[CheckinLogEntry], beer_lookup: dict) -> list[dict]:
    brewery_by_beer: dict[int, str | None] = {}
    for e in entries:
        brewery_by_beer.setdefault(e.beer_id, e.brewery)
    counts = Counter(e.beer_id for e in entries)
    return [{"beer_id": beer_id, "name": beer_lookup.get(beer_id, {}).get("name"),
            "brewery": brewery_by_beer.get(beer_id), "checkins": n}
           for beer_id, n in counts.most_common(TOP_N)]


def _top_breweries(entries: list[CheckinLogEntry]) -> list[dict]:
    counts = Counter(e.brewery for e in entries if e.brewery)
    return [{"brewery": brewery, "checkins": n} for brewery, n in counts.most_common(TOP_N)]


def _top_styles(entries: list[CheckinLogEntry], beer_lookup: dict) -> list[dict]:
    counts = Counter()
    for e in entries:
        style = beer_lookup.get(e.beer_id, {}).get("style")
        counts[style_family(style) if style else None] += 1
    return [{"style": style, "checkins": n} for style, n in counts.most_common(TOP_N)]


def _brewery_origin(entries: list[CheckinLogEntry], beer_lookup: dict, local_country: str = "Armenia") -> dict:
    """Share of distinct breweries whose known country (spec: "the existing brewery country data",
    i.e. the Untappd beer's own country) matches local_country vs. anything else; an unknown bucket for
    breweries with no beer of known country. A brewery's country is decided by majority vote across
    its own beers, in case two of its beers ever disagree."""
    breweries = {e.brewery for e in entries if e.brewery}
    countries_by_brewery: dict[str, Counter] = defaultdict(Counter)
    for e in entries:
        if not e.brewery:
            continue
        country = beer_lookup.get(e.beer_id, {}).get("country")
        if country:
            countries_by_brewery[e.brewery][country] += 1
    armenian = imported = 0
    for brewery in breweries:
        countries = countries_by_brewery.get(brewery)
        if not countries:
            continue
        if countries.most_common(1)[0][0].strip().lower() == local_country.strip().lower():
            armenian += 1
        else:
            imported += 1
    return {"armenian": armenian, "imported": imported, "unknown": len(breweries) - armenian - imported}


def _first_seen(entries: list[CheckinLogEntry], key) -> dict:
    """key -> the entry that is its earliest sighting across the WHOLE log (never period-filtered:
    "new" means first seen within the period, which needs the full history to decide)."""
    first: dict = {}
    for e in sorted(entries, key=lambda e: e.time):
        k = key(e)
        if k not in first:
            first[k] = e
    return first


def _new_in_period(all_entries: list[CheckinLogEntry], period_entries: list[CheckinLogEntry], period: str,
                   now: datetime, key) -> set:
    first = _first_seen(all_entries, key)
    period_keys = {key(e) for e in period_entries}
    if period == "all":
        return period_keys
    cutoff = now - timedelta(days=PERIOD_DAYS[period])
    return {k for k in period_keys if parse_iso(first[k].time) >= cutoff}


def _new_beers(all_entries: list[CheckinLogEntry], period_entries: list[CheckinLogEntry], period: str,
              now: datetime, beer_lookup: dict) -> list[dict]:
    brewery_by_beer: dict[int, str | None] = {}
    for e in all_entries:
        brewery_by_beer.setdefault(e.beer_id, e.brewery)
    keys = _new_in_period(all_entries, period_entries, period, now, lambda e: e.beer_id)
    out = [{"beer_id": beer_id, "name": beer_lookup.get(beer_id, {}).get("name"),
           "brewery": brewery_by_beer.get(beer_id)} for beer_id in keys]
    out.sort(key=lambda b: (b["name"] or "", b["beer_id"]))
    return out


def _new_breweries(all_entries: list[CheckinLogEntry], period_entries: list[CheckinLogEntry], period: str,
                   now: datetime) -> list[dict]:
    keys = _new_in_period(all_entries, period_entries, period, now, lambda e: e.brewery)
    return [{"brewery": brewery} for brewery in sorted(k for k in keys if k)]


def _leaderboard(entries: list[CheckinLogEntry]) -> list[dict]:
    by_user: dict[str, list[CheckinLogEntry]] = defaultdict(list)
    for e in entries:
        by_user[e.username].append(e)
    rows = [
        {"username": username, "checkins": len(es), "unique_beers": len({e.beer_id for e in es}),
         "venues": len({e.venue_id for e in es})}
        for username, es in by_user.items() if len(es) >= LEADERBOARD_MIN_CHECKINS
    ]
    rows.sort(key=lambda r: (-r["checkins"], r["username"]))
    return [
        {"rank": i, "username": r["username"], "profile_url": f"https://untappd.com/user/{r['username']}",
         "checkins": r["checkins"], "unique_beers": r["unique_beers"], "venues": r["venues"]}
        for i, r in enumerate(rows[:LEADERBOARD_MAX], 1)
    ]


def _period_data(all_entries: list[CheckinLogEntry], period: str, now: datetime, config: Config, state: State,
                 beer_lookup: dict, bar_only: list[tuple[int, str, bool]]) -> dict:
    extra = bar_only if period == "all" else [
        row for row in bar_only if parse_iso(row[1]) >= now - timedelta(days=PERIOD_DAYS[period])]
    entries = _period_entries(all_entries, period, now)
    places_count, venues = _venue_totals(entries, extra, config, state, beer_lookup)
    journal = _summary(entries)
    return {
        "summary": {**journal, "venues": places_count, "checkins": len(entries) + len(extra)},
        **({"journal_summary": journal} if extra else {}),
        "venues": venues,
        "top_beers": _top_beers(entries, beer_lookup),
        "top_breweries": _top_breweries(entries),
        "top_styles": _top_styles(entries, beer_lookup),
        "brewery_origin": _brewery_origin(entries, beer_lookup, config.city.country),
        "new_beers": _new_beers(all_entries, entries, period, now, beer_lookup),
        "new_breweries": _new_breweries(all_entries, entries, period, now),
        "people": _leaderboard(entries),
    }


def _catalog_beers_in_year(state: State, config: Config, year: int) -> int:
    tz = config.city.tz
    keys: set[str] = set()
    for pid, recs in state.pairs.items():
        if pid not in config.places:
            continue
        for key, rec in recs.items():
            if rec.info.get("hidden"):
                continue
            years = {to_local(parse_iso(ts), tz).year for ts in (rec.first_seen, rec.last_seen) if ts}
            if year in years:
                match = state.shop_matches.get(key)
                canonical = f"u:{match.untappd_beer_id}" if match and match.untappd_beer_id else _group_key(key, rec.info)
                keys.add(canonical)
    return len(keys)


def _year_place_key_name(venue_id: int, config: Config, state: State) -> tuple[tuple, str]:
    place = config.place_by_venue(venue_id)
    if place is not None:
        return ("p", place.id), place.name
    rec = state.venues.get(str(venue_id))
    return ("v", venue_id), rec.name if rec else str(venue_id)


def _year_best_beers(entries: list[CheckinLogEntry], beer_lookup: dict) -> tuple[list[dict], int]:
    ratings: dict[int, list[float]] = defaultdict(list)
    brewery_by_beer: dict[int, str | None] = {}
    for e in entries:
        if e.rating is not None and beer_lookup.get(e.beer_id, {}).get("name"):
            ratings[e.beer_id].append(e.rating)
            brewery_by_beer.setdefault(e.beer_id, e.brewery)

    def rank(minimum: int) -> list[tuple[int, list[float]]]:
        return sorted(
            ((bid, rs) for bid, rs in ratings.items() if len(rs) >= minimum),
            key=lambda br: (-sum(br[1]) / len(br[1]), -len(br[1]), beer_lookup[br[0]]["name"] or "", br[0]),
        )

    minimum = YEAR_BEER_MIN_RATINGS
    ranked = rank(minimum)
    if len(ranked) < YEAR_TOP_N:
        minimum = YEAR_BEER_MIN_RATINGS_FALLBACK
        ranked = rank(minimum)
    out = [
        {
            "beer_id": bid,
            "name": beer_lookup[bid]["name"],
            "brewery": brewery_by_beer.get(bid),
            "avg_rating": round(sum(rs) / len(rs), 2),
            "ratings": len(rs),
        }
        for bid, rs in ranked[:YEAR_TOP_N]
    ]
    return out, minimum


def _year_brewery_split(entries: list[CheckinLogEntry], beer_lookup: dict,
                        config: Config) -> tuple[dict | None, dict | None]:
    local_country = config.city.country.strip().casefold()
    configured_local = (
        {b.name.strip().casefold() for b in config.breweries if b.name}
        | {p.brewery_name.strip().casefold() for p in config.places.values() if p.brewery_name}
    )
    counts = Counter(e.brewery for e in entries if e.brewery)
    countries_by_brewery: dict[str, Counter] = defaultdict(Counter)
    for e in entries:
        if not e.brewery:
            continue
        country = beer_lookup.get(e.beer_id, {}).get("country")
        if country:
            countries_by_brewery[e.brewery][country] += 1

    local_candidates: list[tuple[str, int]] = []
    imported_candidates: list[tuple[str, int]] = []
    for brewery, n in counts.items():
        countries = countries_by_brewery.get(brewery)
        if countries:
            top_country = countries.most_common(1)[0][0].strip().casefold()
            if top_country == local_country:
                local_candidates.append((brewery, n))
            else:
                imported_candidates.append((brewery, n))
        elif brewery.strip().casefold() in configured_local:
            local_candidates.append((brewery, n))

    local_candidates.sort(key=lambda item: (-item[1], item[0]))
    imported_candidates.sort(key=lambda item: (-item[1], item[0]))
    top_local = {"brewery": local_candidates[0][0], "checkins": local_candidates[0][1]} if local_candidates else None
    top_imp = {"brewery": imported_candidates[0][0], "checkins": imported_candidates[0][1]} if imported_candidates else None
    return top_local, top_imp


def _year_people(entries: list[CheckinLogEntry], beer_lookup: dict, config: Config, state: State) -> list[dict]:
    """Privacy-safe personal cards: only aggregate counts, taste (style/brewery) and avg rating,
    never per-user venue names or IDs (spec privacy rule in checkin_log.py)."""
    by_user: dict[str, list[CheckinLogEntry]] = defaultdict(list)
    for e in entries:
        by_user[e.username].append(e)
    rows = []
    for username, es in by_user.items():
        if len(es) < LEADERBOARD_MIN_CHECKINS:
            continue
        styles = Counter(
            style_family(beer_lookup.get(e.beer_id, {}).get("style"))
            for e in es if beer_lookup.get(e.beer_id, {}).get("style")
        )
        styles.pop(None, None)
        brews = Counter(e.brewery for e in es if e.brewery)
        top_style = min(styles, key=lambda s: (-styles[s], s)) if styles else None
        top_brewery = min(brews, key=lambda b: (-brews[b], b)) if brews else None
        place_keys = {_year_place_key_name(e.venue_id, config, state)[0] for e in es}
        rows.append({
            "username": username,
            "first_checkin_date": local_date(min(parse_iso(e.time) for e in es), config.city.tz),
            "checkins": len(es),
            "unique_beers": len({e.beer_id for e in es}),
            "venues": len(place_keys),
            "avg_rating": _avg([e.rating for e in es if e.rating is not None]),
            "top_style": top_style,
            "top_brewery": top_brewery,
        })
    rows.sort(key=lambda r: (-r["checkins"], r["username"]))
    return [
        {
            "rank": i,
            "username": r["username"],
            "profile_url": f"https://untappd.com/user/{r['username']}",
            "first_checkin_date": r["first_checkin_date"],
            "checkins": r["checkins"],
            "unique_beers": r["unique_beers"],
            "venues": r["venues"],
            "avg_rating": r["avg_rating"],
            "top_style": r["top_style"],
            "top_brewery": r["top_brewery"],
        }
        for i, r in enumerate(rows, 1)
    ]


def _city_ids(state: State, config: Config) -> set[int]:
    local = {vid for p in config.places.values() for vid in p.venue_ids}
    local.update(int(vid) for vid, rec in state.venues.items()
                 if int(vid) not in config.known_venue_ids and is_target_city(rec.city, config.city, rec.country))
    return local


def _city_year_entries(log: list[CheckinLogEntry], state: State, config: Config, year: int) -> list[CheckinLogEntry]:
    # Older logs include other cities and disabled venues with incorrect Untappd addresses.
    local = _city_ids(state, config)
    return [e for e in log if e.venue_id in local and to_local(parse_iso(e.time), config.city.tz).year == year]


def _year_data(all_entries: list[CheckinLogEntry], now: datetime, config: Config, state: State,
               beer_lookup: dict, bar_only: list[tuple[int, str, bool]]) -> dict | None:
    tz = config.city.tz
    local_now = to_local(now, tz)
    target_year = local_now.year - 1 if local_now.month == 1 else local_now.year
    entries = _city_year_entries(all_entries, state, config, target_year)
    extra = [row for row in bar_only if to_local(parse_iso(row[1]), tz).year == target_year]
    if not entries and not extra:
        return None
    times = [e.time for e in entries] + [at for _, at, _ in extra]
    places_count, top_venues = _venue_totals(entries, extra, config, state, beer_lookup, annual=True)
    best_beers, best_min = _year_best_beers(entries, beer_lookup)
    top_local, top_imported = _year_brewery_split(entries, beer_lookup, config)
    known_styles = [s for s in _top_styles(entries, beer_lookup) if s["style"] is not None]
    known_styles.sort(key=lambda s: (-s["checkins"], s["style"]))
    top_style = known_styles[0] if known_styles else None
    weekday_counts = [0] * 7
    for at in times:
        weekday_counts[to_local(parse_iso(at), tz).weekday()] += 1
    busiest = max(range(7), key=lambda d: (weekday_counts[d], -d))
    date_only = sum(approx for _, _, approx in extra)
    summary = {**_summary(entries), "venues": places_count, "checkins": len(times),
               "catalog_beers": _catalog_beers_in_year(state, config, target_year)}
    return {
        "year": target_year,
        "first_record_at": min(times, key=parse_iso),
        "summary": summary,
        "top_venues": top_venues,
        "best_beers": best_beers,
        "best_beers_min": best_min,
        "top_local_brewery": top_local,
        "top_imported_brewery": top_imported,
        "top_style": top_style,
        "weekdays": {"busiest": busiest, "checkins": weekday_counts[busiest], "counts": weekday_counts,
                     **({"date_only": date_only} if date_only else {})},
        "people": _year_people(entries, beer_lookup, config, state),
    }


def build_stats_data(state: State, config: Config, checkin_log: list[CheckinLogEntry], now: datetime) -> dict:
    beer_lookup = _beer_lookup(state)
    bar_only = _bar_only(state, config, checkin_log, now)
    if config.city.id == "yerevan":
        # Scope first appearances and the start date too, before slicing into periods.
        local = _city_ids(state, config)
        checkin_log = [e for e in checkin_log if e.venue_id in local
                       and checkin_fingerprint(e.id) not in state.excluded_checkins]
    times = [e.time for e in checkin_log] + [at for _, at, _ in bar_only]
    first_record_at = min(times, key=parse_iso, default=None)
    data = {
        "generated_at": iso(now),
        "first_record_at": first_record_at,
        "periods": {p: _period_data(checkin_log, p, now, config, state, beer_lookup, bar_only) for p in PERIODS},
        "year": _year_data(checkin_log, now, config, state, beer_lookup, bar_only),
    }
    city = config.city
    if city.id != "yerevan":
        data["city"] = {
            "id": city.id,
            "timezone": city.timezone,
            "languages": list(city.languages),
            "i18n": {lang: dict(entries) for lang, entries in city.stats_i18n.items()},
        }
    return data


def write_stats_data(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=None, separators=(",", ":")), encoding="utf-8")
