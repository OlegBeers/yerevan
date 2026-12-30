"""Source 4.3 (👀): recent check-ins on an Untappd venue page; the parser also serves brewery pages (4.2)."""
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup, Tag

from taps.config import CityConfig, Config, Place
from taps.fetch import FetchError, UntappdClient
from taps.model import Sighting, SourceResult, VenueCheckin, u_key

BEER_HREF_RE = re.compile(r"^/b/[^/]+/(\d+)/?$")
VENUE_HREF_RE = re.compile(r"^/v/[^/]+/(\d+)/?$")
USER_HREF_RE = re.compile(r"^/user/([^/]+)/?$")
PHOTO_USER_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
PHOTO_CHECKIN_RE = re.compile(r"/user/([^/]+)/checkin/([1-9][0-9]*)/?")
AT_HOME = "untappd at home"


@dataclass(frozen=True)
class Checkin:
    checkin_id: int
    beer_id: int
    beer_name: str
    brewery: str
    venue_id: int | None
    venue_name: str | None
    serving: str | None
    at_home: bool
    created_at: datetime
    venue_url: str | None = None
    beer_url: str | None = None   # canonical /b/<slug>/<id> link from the check-in's own beer href
    logo: str | None = None       # beer label image (a.label img, before p.text)
    username: str | None = None   # from the check-in or its matching venue photo permalink
    rating: float | None = None   # this check-in's own rating (div.caps[data-rating]), never the beer's average
    exact_time: bool = True       # False for the browser's date-only fallback; not stored in the public log
    fallback_author: bool = False  # photo, duplicate or time link filled a missing author
    author_conflict: bool = False  # do not guess an author from weaker evidence
    conflict_users: frozenset[str] = frozenset()  # in memory only, for hide_users
    from_beer_page: bool = False  # attribution only, never venue activity


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ").split()) if tag else ""


def parse_rating(tag: Tag) -> float | None:
    """A div.caps[data-rating] rating within `tag` -- shared with untappd_menu.py's own menu items, so a
    malformed data-rating (a future Untappd change, "N/A") never fails the whole page; 0 means no
    ratings yet."""
    caps = tag.select_one("div.caps[data-rating]")
    try:
        rating = float(caps["data-rating"]) if caps else None
    except ValueError:
        return None
    return rating or None


def _created_at(text: str, *, require_time: bool = False) -> datetime | None:
    """Server HTML has 'Thu, 31 Oct 2024 15:50:09 +0000'. In a real browser the page script
    refreshTime(".timezoner", "D MMM YY") rewrites it to '31 Oct 24', a browser-local date:
    that is read as 00:00 UTC of that day."""
    if require_time and ":" not in text:
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            return datetime.strptime(text, "%d %b %y").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    if dt.tzinfo is None:   # RFC 2822 "-0000": UTC, source zone unknown
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_item(item: Tag) -> Checkin | None:
    """One div.item; None when the beer link or a readable time is missing.

    Only links inside p.text count: p.purchased also holds a /v/ link (where it was bought)."""
    text = item.select_one("p.text")
    time_link = item.select_one("a.time")
    # data-gregtime keeps the exact server time even after the page script rewrote the link text
    # (to '31 Oct 24', or to '3 hours ago' for fresh check-ins, which _created_at cannot read)
    stamp = time_link.get("data-gregtime", "") if time_link is not None else ""
    text_time = _text(time_link)
    created_at = _created_at(stamp, require_time=True) or _created_at(text_time, require_time=True)
    exact_time = created_at is not None
    created_at = created_at or _created_at(stamp) or _created_at(text_time)
    if text is None or created_at is None:
        return None
    beer = venue = brewery = username = None
    for index, a in enumerate(text.find_all("a", href=True)):
        if m := USER_HREF_RE.fullmatch(a["href"]):
            # A tagged friend after the beer is neither its drinker nor its brewery.
            if index == 0 and valid_photo_user(m[1]) and not any(_text(s) for s in a.previous_siblings):
                username = m[1]
        elif beer is None:
            if m := BEER_HREF_RE.match(a["href"]):
                beer = (int(m.group(1)), _text(a), a["href"])
        elif m := VENUE_HREF_RE.match(a["href"]):
            venue = (int(m.group(1)), _text(a), a["href"])
        elif brewery is None:
            brewery = _text(a)
    if beer is None:
        return None
    fallback_author = False
    # The timestamp is also a direct author link. Check it before considering a gallery.
    conflict = False
    conflict_users = frozenset()
    if time_link is not None:
        href = time_link.get("href", "")
        link = PHOTO_CHECKIN_RE.fullmatch(href)
        bare = re.fullmatch(r"/checkin/([0-9]+)/?", href)
        if ((link and (link[2] != item["data-checkin-id"]
                       or (username and link[1].casefold() != username.casefold())))
                or (bare and bare[1] != item["data-checkin-id"])):
            conflict = True
            conflict_users = frozenset(n for n in (username, link[1] if link and link[2] == item["data-checkin-id"] else None) if n)
            username = None
        elif link and not username and valid_photo_user(link[1]):
            username = link[1]
            fallback_author = True
    serving = _text(item.select_one("p.serving span")) or None
    logo = item.select_one("a.label img[src]")
    return Checkin(
        checkin_id=int(item["data-checkin-id"]),
        beer_id=beer[0],
        beer_name=beer[1],
        brewery=brewery or "",
        venue_id=venue[0] if venue else None,
        venue_name=venue[1] if venue else None,
        serving=serving,
        at_home=venue is not None and AT_HOME in venue[1].lower(),
        created_at=created_at,
        venue_url=f"https://untappd.com{venue[2]}" if venue else None,
        beer_url=f"https://untappd.com{beer[2]}",
        logo=logo["src"] if logo else None,
        username=username, fallback_author=fallback_author, author_conflict=conflict, conflict_users=conflict_users,
        rating=parse_rating(item),
        exact_time=exact_time,
    )


def parse_checkins(html: str) -> list[Checkin]:
    """Check-ins of a venue or brewery page in page order, each id once.

    Venue pages may also have a compact div.venue-activity list: it repeats the same
    check-ins without venue and serving, so only div.item is read."""
    soup = BeautifulSoup(html, "html.parser")
    by_id: dict[int, Checkin] = {}
    for item in soup.select("div.item[data-checkin-id]"):
        if not item["data-checkin-id"].isdecimal():
            continue
        if checkin := _parse_item(item):
            old = by_id.setdefault(checkin.checkin_id, checkin)
            if old is checkin:
                continue
            if (old.author_conflict or checkin.author_conflict
                    or (old.username and checkin.username and old.username.casefold() != checkin.username.casefold())
                    or (old.venue_id, old.beer_id) != (checkin.venue_id, checkin.beer_id)
                    or (old.exact_time and checkin.exact_time and old.created_at != checkin.created_at)):
                users = old.conflict_users | checkin.conflict_users | frozenset(
                    n for n in (old.username, checkin.username) if n)
                by_id[old.checkin_id] = replace(old, username=None, fallback_author=False,
                                                author_conflict=True, conflict_users=users)
            elif checkin.exact_time != old.exact_time:
                exact, dated = (checkin, old) if checkin.exact_time else (old, checkin)
                # The short copy is evidence for an opt-out, never a source of precise time.
                users = exact.conflict_users | dated.conflict_users
                if dated.username and not exact.username:
                    users = users | {dated.username}
                by_id[old.checkin_id] = replace(exact, conflict_users=users)
            elif not old.username and checkin.username:
                by_id[old.checkin_id] = replace(old, username=checkin.username, fallback_author=True)
    return _with_photo_authors(soup, list(by_id.values()))


def _page_venue_ids(soup: BeautifulSoup) -> set[str]:
    return {p["data-venue-id"] for p in soup.select("div.venue-page[data-venue-id]")}


def beer_page_checkins(html: str, beer_id: int) -> list[Checkin]:
    """Read only public check-in permalinks on this beer's own page, never purchase locations."""
    soup = BeautifulSoup(html, "html.parser")
    links = soup.select('link[rel="canonical"][href]')
    if len(links) != 1 or not re.fullmatch(rf"https://untappd\.com/b/[^/?#]+/{beer_id}/?", links[0]["href"]):
        return []
    by_id = {}
    for item in soup.select("div.item[data-checkin-id]"):
        cid = item["data-checkin-id"]
        if not cid.isdecimal():
            continue
        if cid in by_id:
            by_id[cid] = None  # ambiguous duplicate, even if only one copy is parseable
            continue
        by_id[cid] = None
        c = _parse_item(item)
        if (not c or c.beer_id != beer_id or not c.username or not c.exact_time or not c.brewery
                or c.at_home or c.venue_id is None or len(item.select("p.text a[href^='/v/']")) != 1):
            continue
        times = item.select("a.time")
        if len(times) == 1 and times[0].get("href", "").rstrip("/") == f"/user/{c.username}/checkin/{cid}":
            by_id[cid] = replace(c, fallback_author=True, from_beer_page=True, rating=None)
    return [row for row in by_id.values() if row is not None]


def _matching_venue(soup: BeautifulSoup, venue_id: int) -> bool:
    return _page_venue_ids(soup) == {str(venue_id)}


def valid_photo_user(name: str) -> bool:
    return bool(PHOTO_USER_RE.fullmatch(name) and name.strip("_-")
                and name.casefold() not in {"anon", "anonymous", "unknown"})


def _with_photo_authors(soup: BeautifulSoup, rows: list[Checkin]) -> list[Checkin]:
    """Only fill missing authors of complete activity rows on this venue page."""
    if not any(c.username is None for c in rows):
        return rows
    venues = _page_venue_ids(soup)
    # Block known IDs too, in case a duplicate activity row lacks the author's link.
    authors: dict[str, str | None] = {str(c.checkin_id): None for c in rows if c.username is not None}
    for link in soup.select(".venue-photos .photo-boxes a[href]"):
        if not (match := PHOTO_CHECKIN_RE.fullmatch(link["href"])):
            continue
        name, cid = match.groups()
        if not valid_photo_user(name):
            continue
        previous = authors.setdefault(cid, name)
        if previous and previous.casefold() != name.casefold():
            authors[cid] = None  # A later repeat must not undo a conflict.
    for i, row in enumerate(rows):
        if (row.username is None and not row.author_conflict and row.exact_time and not row.at_home and row.venue_id is not None
                and venues == {str(row.venue_id)} and (author := authors.get(str(row.checkin_id)))):
            if not any(name.casefold() != author.casefold() for name in row.conflict_users):
                rows[i] = replace(row, username=author, fallback_author=True)
    return rows


def parse_compact_checkins(html: str, venue_id: int, venue_name: str, venue_url: str) -> list[Checkin]:
    """Fallback for a VERIFIED venue's main page, which shows the drink menu instead of the check-in stream:
    only the compact div.venue-activity list (the 5 latest check-ins) is there. Use the page's venue
    and only the author from a matching check-in permalink, never a display name or nearby profile."""
    soup = BeautifulSoup(html, "html.parser")
    if not _matching_venue(soup, venue_id):
        return []
    out = []
    for li in soup.select("div.venue-activity li"):
        time_link = li.select_one("span.time a[href]")
        if time_link is None:
            continue
        beer_link = li.find("a", href=BEER_HREF_RE)
        href = time_link["href"]
        checkin_id = href.rstrip("/").rsplit("/", 1)[-1]
        author = PHOTO_CHECKIN_RE.fullmatch(href)
        if not author and not re.fullmatch(r"/checkin/[0-9]+/?", href):
            continue
        # A short browser date must not overwrite a previously recorded timestamp with midnight.
        created_at = (_created_at(time_link.get("data-gregtime", ""), require_time=True)
                      or _created_at(_text(time_link), require_time=True))
        if beer_link is None or created_at is None or not checkin_id.isdecimal():
            continue
        brewery = _text(li.select_one("h5:not(:has(a))"))
        out.append(Checkin(
            checkin_id=int(checkin_id), beer_id=int(BEER_HREF_RE.match(beer_link["href"]).group(1)),
            beer_name=_text(beer_link), brewery=brewery, venue_id=venue_id, venue_name=venue_name, serving=None,
            at_home=False, created_at=created_at, venue_url=venue_url,
            username=author[1] if author and valid_photo_user(author[1]) else None,
            beer_url=f"https://untappd.com{beer_link['href']}", rating=parse_rating(li),
        ))
    return _with_photo_authors(soup, out)


def supplemental_checkins(html: str, venue_id: int, name: str, url: str) -> list[Checkin]:
    """Statistics only. Compact items inherit their venue from the page, so verify its identity."""
    soup = BeautifulSoup(html, "html.parser")
    if not _matching_venue(soup, venue_id):
        return []
    # If a full stream is present, never reinterpret incomplete entries as a compact feed.
    rows = (parse_checkins(html) if soup.select_one("div.item[data-checkin-id]")
            else parse_compact_checkins(html, venue_id, name, url))
    return [c for c in rows if c.venue_id == venue_id and c.exact_time and not c.at_home]


def checkins_to_venue_checkins(checkins: list[Checkin]) -> list[VenueCheckin]:
    """Every venue seen in check-ins (v1.1 discovery), tracked or not; "Untappd at Home" is skipped."""
    return [
        VenueCheckin(venue_id=c.venue_id, venue_name=c.venue_name, venue_url=c.venue_url,
                    checkin_id=c.checkin_id, at=c.created_at)
        for c in checkins if c.venue_id is not None and not c.at_home
    ]


GENERIC_LOGO_HOST = "ss3.4sqi.net"           # Foursquare's generic category icon, not a real venue logo
GENERIC_LOGO_PATH = "/img/categories_v2/"


def _is_generic_category_icon(url: str) -> bool:
    return GENERIC_LOGO_HOST in url and GENERIC_LOGO_PATH in url


def parse_venue_meta(html: str) -> dict | None:
    """logo and the Untappd "Verified" badge from a venue page's own header; None if the header is missing.
    A generic Foursquare category icon (venues Untappd has no real photo for) is reported as no logo (M-6)."""
    soup = BeautifulSoup(html, "html.parser")
    logo_div = soup.select_one("div.venue-header div.logo")
    if logo_div is None:
        return None
    img = logo_div.select_one("img[src]")
    src = img["src"] if img else None
    verified = logo_div.find("span", string="Verified") is not None
    return {"logo": None if src and _is_generic_category_icon(src) else src, "verified": verified}


ARMENIA_LOCALITY_MARKERS = ("yerevan", "ереван", "երևան")
# M-1: Untappd's JSON-LD has no addressCountry for Armenian venues we've seen -- addressLocality packs
# city and country together with no separator, e.g. "Yerevan Հայաստան" or "Gyumri Հայաստան".
COUNTRY_SUFFIX_MARKERS = ("armenia", "հայաստան")


def _fold(text: str) -> str:
    """Lower-case without combining accents, so 'València' matches 'Valencia'."""
    decomposed = unicodedata.normalize("NFKD", text.strip().lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _split_locality(locality: str, city: CityConfig | None = None) -> tuple[str, str | None]:
    """Split a trailing country spelling off addressLocality (M-1), e.g. "Gyumri Հայաստան" -> ("Gyumri",
    "Armenia"). Left alone (no split) when the trailing word isn't a recognized country spelling."""
    suffixes = {_fold(s) for s in city.country_suffixes} if city else COUNTRY_SUFFIX_MARKERS
    country_name = city.country if city else "Armenia"
    city_part, _, suffix = locality.rpartition(" ")
    if city_part and _fold(suffix) in suffixes:
        return city_part.rstrip(", "), country_name
    return locality, None


def parse_venue_location(html: str, city: CityConfig | None = None, *, expected_id: int | None = None) -> dict | None:
    """City/country from the venue's own JSON-LD "Location" block (v1.1 city check, §4); None if the
    page carries no such block. A JSON-LD script may hold a single object or a list of them (I-1); any
    entry that isn't a dict, or whose "address" isn't a dict, is skipped rather than raising."""
    soup = BeautifulSoup(html, "html.parser")
    page = soup.select_one("div.venue-page[data-venue-id]")
    if expected_id is not None and page is not None and not _matching_venue(soup, expected_id):
        return None
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.get_text())
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict) or item.get("@type") != "Location":
                continue
            address = item.get("address")
            if not isinstance(address, dict):
                continue
            locality, country = address.get("addressLocality"), address.get("addressCountry")
            if isinstance(country, dict):
                country = country.get("name")
            if not isinstance(country, str):
                country = None
            if not isinstance(locality, str):
                locality = None
            if locality and not country:
                locality, country = _split_locality(locality, city)
            if locality or country:
                return {"locality": locality, "country": country}
    return None


def is_target_country(loc: dict | None, city: CityConfig) -> bool:
    """True when parse_venue_location() found an address in the configured city's country."""
    if loc is None:
        return False
    country = _fold(loc.get("country") or "")
    if country:
        return country in {_fold(c) for c in city.country_codes}
    locality = _fold(loc.get("locality") or "")
    return is_target_city(locality, city)


def is_target_city(city_name: str | None, city: CityConfig, country: str | None = None) -> bool:
    """True when city_name matches the configured target city (ignoring case and accents)."""
    if not city_name:
        return False
    if country and not is_target_country({"country": country}, city):
        return False
    folded = _fold(city_name)
    if city.id != "yerevan":
        return folded in {_fold(m) for m in city.city_markers}
    return any(_fold(marker) in folded for marker in city.city_markers)


def is_armenia_location(loc: dict | None) -> bool:
    """True when parse_venue_location() found an Armenian address: addressCountry if present (a foreign
    venue is expected to carry one), else a Yerevan spelling in addressLocality."""
    return is_target_country(loc, CityConfig())


def is_yerevan_city(city: str | None) -> bool:
    """True when city (rec.city, already split from addressLocality) is a Yerevan spelling (I-3): other
    Armenian cities (Gyumri, ...) are hidden from "Все места" and the weekly report just like foreign
    venues -- the project's scope is Yerevan, not Armenia."""
    return is_target_city(city, CityConfig())


def checkins_to_sightings(checkins: list[Checkin], config: Config, source: str, now: datetime,
                          brewery_aliases: Mapping[str, str]) -> list[Sighting]:
    """Sightings for check-ins at enabled places; other venues and check-ins without a venue are dropped.

    now and brewery_aliases are unused: seen_at is the check-in time and keys are u:<beer_id>.
    Rating/style/ABV stay empty: a check-in only carries one person's rating."""
    out = []
    for c in checkins:
        place = config.place_by_venue(c.venue_id) if c.venue_id is not None else None
        if place is None:
            continue
        out.append(Sighting(
            place_id=place.id, source=source, beer_key=u_key(c.beer_id),
            title=f"{c.brewery} {c.beer_name}".strip(), name=c.beer_name, seen_at=c.created_at,
            brewery=c.brewery or None, untappd_beer_id=c.beer_id, serving=c.serving,
            url=c.beer_url or f"https://untappd.com/beer/{c.beer_id}", checkin_id=c.checkin_id, at_home=c.at_home,
            logo=c.logo,
        ))
    return out


def fetch_venue_checkins(client: UntappdClient, place: Place, config: Config, now: datetime,
                         brewery_aliases: Mapping[str, str]) -> SourceResult:
    """v1.1: a place may list several Untappd venues (place.sources["untappd_checkins"]["venues"]); each
    is fetched in turn and their check-ins merged into one result. Any single venue's failure fails the
    whole (small, fixed-size) result rather than risk a silently incomplete merge."""
    checkins_source = place.sources["untappd_checkins"]
    venues = checkins_source["venues"] if "venues" in checkins_source else [checkins_source]
    result = SourceResult(key=f"untappd_checkins:{place.id}", source="untappd_checkins", ok=False,
                          place_id=place.id)
    all_checkins: list[Checkin] = []
    for v in venues:
        url = f"https://untappd.com/v/{v['slug']}/{v['venue_id']}"
        try:
            html = client.get(url)
        except FetchError as e:
            result.error = e.kind
            return result
        checkins = parse_checkins(html) or parse_compact_checkins(html, v["venue_id"], place.name, url)
        if not checkins:
            result.error = "empty"
            return result
        if all(c.venue_id != v["venue_id"] for c in checkins):
            result.error = "bad_response"   # e.g. Untappd merged the venue and redirected to a new id
            return result
        all_checkins += checkins
        if result.venue_meta is None:   # the place's own venue: the first (main) one that carries a header
            meta = parse_venue_meta(html)
            if meta is not None:
                result.venue_meta = {"venue_id": v["venue_id"], "name": place.name, "url": url, **meta}
    result.sightings = checkins_to_sightings(all_checkins, config, "untappd_checkins", now, brewery_aliases)
    result.venue_checkins = checkins_to_venue_checkins(all_checkins)
    result.checkins = all_checkins
    result.ok = True
    return result
