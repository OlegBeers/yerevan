"""One run of the bot (spec §3): pull, collect, merge, site data, digest protocol (§7), push, send."""
from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as clock, timedelta
from pathlib import Path
from typing import Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

import yaml

from taps.breaker import STALE_DAYS
from taps.checkin_log import (
    LOG_KEEP_DAYS, checkin_fingerprint, load_checkin_log, record_checkins,
    resolve_fallback_authors, save_checkin_log,
)
from taps.config import Config, ConfigError, load_config
from taps.corrections import Corrections, load_corrections
from taps.digest import Digest, SentMark, build_digest, drop_stale_events, is_due, mark_sent, rollback
from taps.fetch import (
    FetchError, Http, PageFetcher, UntappdClient, dump_debug_html, playwright_fetcher, untappd_due,
)
from taps.gitsync import CheckoutError, GitError, commit_and_push, pull_ff
from taps.model import SourceResult
from taps.monthly import (
    BUTTON_TEXT as MONTHLY_BUTTON, build_monthly, build_yearly, month_pending, monthly_due, previous_month,
)
from taps.rules import CHECKIN_KEEP_DAYS, MergeOutcome, merge_results
from taps.site_data import UNTAPPD_BEER_RE, build_site_data, write_site_data
from taps.stats_data import _beer_lookup, _city_ids, build_stats_data, write_stats_data
from taps.sources.beercity import fetch_beercity
from taps.sources.carrefour import fetch_carrefour
from taps.sources.cervezasonline import fetch_cervezasonline
from taps.sources.estucerveza import fetch_estucerveza
from taps.sources.buyam import fetch_buyam
from taps.sources.local_match import (
    KnownBeer, clean_query, clean_query_fallback, has_russian_name, local_match_with_confidence,
)
from taps.sources.manual import manual_result
from taps.sources.parma import fetch_parma
from taps.sources.sas import fetch_sas
from taps.sources.untappd_beer import parse_beer_page
from taps.sources.untappd_brewery import fetch_brewery_checkins, fetch_brewery_list
from taps.sources.untappd_checkins import (
    Checkin, beer_page_checkins, checkins_to_venue_checkins, fetch_venue_checkins, is_target_city, is_target_country,
    parse_venue_location, parse_venue_meta,
    supplemental_checkins,
)
from taps.sources.untappd_menu import fetch_menu
from taps.sources.untappd_search import (
    SearchResult, best_candidate, is_brand_only, matches, matches_russian_name, parse_search_results, search_url,
)
from taps.sources.yerevan_city import fetch_yerevan_city
from taps.state import (
    BeerRec, ShopMatchRec, State, apply_aliases, load_state, merge_places, prune, record_venues,
    save_state,
)
from taps.telegram import MAX_TEXT, Alerter, SendOutcome, delete_message, edit_message, get_updates, send_message
from taps.timeutil import YEREVAN, age_days, iso, local_date, parse_iso, to_local, utcnow

STATE_FILE = "state.json"
FATAL_FILE = ".taps-fatal"   # dedup marker for fatal alerts when no state.json can be trusted; not committed
SITE_DATA = Path("site") / "data.json"
STATS_DATA = Path("site") / "stats.json"   # Phase 3: aggregates from the check-in log, next to data.json
CHECKINS_FILE = Path("data") / "checkins.json"   # Phase 1: the check-in log, committed alongside state.json
BUTTON_TEXT = "Открыть список"
LISTS_PER_RUN = 2          # brewery beer lists per Untappd collection (spec §10: 1-2)
ADMIN_ENV_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_CHAT_ID")          # alerts only
ENV_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ADMIN_CHAT_ID", "SITE_URL")   # a digest may go out
TRIP_RU = {
    "shrink": "позиций стало меньше половины",
    "mass_new": "больше половины позиций новые",
    "list_mass_new": "больше 5 новых сортов за раз",
}
CLOUDFLARE_ALERT = "Untappd показал проверку Cloudflare: сбор Untappd в этом прогоне остановлен, магазины работают"
DISCOVERY_MIN_CHECKINS = 3   # v1.1: untracked venues below this are not worth mentioning
DISCOVERY_HOUR = 9           # weekly report: first successful run on or after Monday 09:00 Yerevan
                              # (or, during the owner's temporary discovery_daily_until window, 09:00 daily)
DISCOVERY_MAX_VENUES = 20    # cap on lines in the weekly report, besides the MAX_TEXT length cap below
LOCATION_CANDIDATES_PER_RUN = 3   # v1.1 city check (§4): at most this many untracked venue pages per run
LOCATION_MIN_CHECKINS = 2         # below this, not worth spending a page on
LOCATION_RECHECK_DAYS = 90        # a failed/unknown check is retried after this many days
BEER_RATING_MAX_AGE_DAYS = 30        # a cached rating older than this is refreshed
BEER_RATING_RETRY_DAYS = 3           # a read that still lacks a detail is retried sooner than a full record
BAR_BEER_PAGES_PER_RUN = 30          # v1.3 owner priority: bar/brewpub beers missing label/rating/style
SHOP_BEER_PAGES_PER_RUN = 10         # v1.3: shop-matched beers with no name, shop check-ins missing details
COUNTRY_PAGES_PER_RUN = 8            # v1.3: one beer per brewery of unknown country, read last
SHOP_SEARCH_CANDIDATES_PER_RUN = 8   # v1.1 §3: shop beers searched on Untappd per run
SHOP_MATCH_RETRY_DAYS = 30           # a failed search ("no_match") is retried after this many days
SEARCH_LOGIC_VERSION = 1             # v1.3: bump when query-building/acceptance changes meaningfully --
                                     # a "no_match" below this version is retried once, ignoring the wait above
SHOP_MATCH_REFRESH_PER_RUN = 3       # matched shop beers whose cached rating is refreshed per run
SHOP_MATCH_MAX_AGE_DAYS = 30         # a matched beer's cached rating is refreshed after this many days
QUIET_DAYS = 7                # Phase 2b: a check-in source with an unchanged newest check-in for this
                              # long is "quiet"
QUIET_READ_EVERY = 2          # Phase 2b: a quiet source is then read only every this many days; must
                              # stay under breaker.STALE_DAYS, or a longer gap would fold the source's
                              # next successful read into a silent baseline instead of merging it
assert QUIET_READ_EVERY < STALE_DAYS
UNTAPPD_HOURS = (clock(9, 0), clock(22, 0))   # Yerevan: Untappd is read only in the daytime
TOPUP_MAX_PAGES = 6           # evening check-in reserve, overflow first
YEREVAN_TOPUP_START = clock(18, 0)
REPLY_POLL_MAX_PAGES = 5      # small cap on getUpdates pages per run; one empty page normally ends it
DELETE_WINDOW_HOURS = 47      # Telegram lets a bot delete its own messages only within 48h; 1h safety margin


@dataclass
class Deps:
    http: Http = field(default_factory=Http)
    untappd_fetcher: Callable[[], tuple[PageFetcher, Callable[[], None]]] = playwright_fetcher
    send: Callable[..., SendOutcome] = send_message
    get_updates: Callable[..., list[dict] | None] = get_updates
    delete_message: Callable[..., SendOutcome] = delete_message
    pull: Callable[[Path], None] = pull_ff
    push: Callable[[Path, Sequence[str], str], bool] = commit_and_push
    sleep: Callable[[float], None] = time.sleep     # Untappd pauses; tests pass a no-op


# --- collect -----------------------------------------------------------------

def _guard(key: str, place_id: str | None, fetch: Callable[[], SourceResult]) -> SourceResult:
    """A crash in one source (e.g. changed markup) fails that source only (spec §10)."""
    try:
        return fetch()
    except Exception as e:
        return SourceResult(key=key, source=key.partition(":")[0], ok=False, place_id=place_id,
                            error=f"exception: {type(e).__name__}: {e}"[:300])


DEBUG_ERRORS = ("empty", "bad_response")   # TAPS_DEBUG_DIR: dump the page behind these Untappd failures


def _maybe_dump_debug(result: SourceResult, client: UntappdClient) -> None:
    if result.error in DEBUG_ERRORS or (result.error or "").startswith("exception:"):
        dump_debug_html(result.key, client)


def _yerevan_date_gap(then_iso: str, now: datetime, tz: ZoneInfo = YEREVAN) -> int:
    """Whole local calendar days between an iso timestamp and now. Deliberately not age_days'
    fractional/continuous comparison: a run's exact time of day jitters (GitHub Actions cron does not
    fire at the exact second), so two runs 47h50m apart can straddle two calendar-day boundaries while
    still reading under a fractional "2.0 days" threshold -- silently stretching a "read every Nth day"
    cadence past its intended gap."""
    return (date.fromisoformat(local_date(now, tz)) - date.fromisoformat(local_date(parse_iso(then_iso), tz))).days


def _checkin_source_due(state: State, key: str, now: datetime, tz: ZoneInfo = YEREVAN) -> bool:
    """Phase 2b: a check-in source (untappd_checkins/untappd_brewery) is read every run while active;
    once quiet (its newest check-in unchanged for QUIET_DAYS -- rules.py's _update_checkin_schedule),
    it is read only every QUIET_READ_EVERY days, to save budget for busier places."""
    rec = state.sources.get(key)
    if rec is None or rec.quiet_since is None:
        return True
    if _yerevan_date_gap(rec.quiet_since, now, tz) < QUIET_DAYS:
        return True
    return rec.last_ok is None or _yerevan_date_gap(rec.last_ok, now, tz) >= QUIET_READ_EVERY


def collect_untappd(state: State, config: Config, corrections: Corrections, now: datetime, deps: Deps,
                    alerter: Alerter, *, stats_only: list[Checkin] | None = None
                    ) -> tuple[list[SourceResult], UntappdClient | None]:
    """Menus -> brewery check-ins -> venue check-ins -> 1-2 brewery lists -> city check for a few
    discovered venues (v1.1, §4) -> bar beer pages -> shop beer pages -> shop search -> shop
    refresh -> country beer pages (v1.3 owner priority: bars, then shops, then countries, within the
    limited daily page budget); at most once per local day."""
    tz = config.city.tz
    if not untappd_due(state.untappd, now, tz):
        return [], None
    ba = corrections.brewery_aliases
    places = list(config.places.values())
    lists = [b for b in config.breweries if b.list_enabled]
    cursor = state.untappd.brewery_list_cursor
    picked = [lists[(cursor + i) % len(lists)] for i in range(min(LISTS_PER_RUN, len(lists)))]
    jobs: list[tuple[str, str | None, Callable[[UntappdClient], SourceResult]]] = [
        *[(f"untappd_menu:{p.id}", p.id, lambda c, p=p: fetch_menu(c, p, now, ba, currency=config.city.currency))
          for p in places if "untappd_menu" in p.sources],
        *[(f"untappd_brewery:{b.brewery_id}", None, lambda c, b=b: fetch_brewery_checkins(c, b, config, now, ba))
          for b in config.breweries if _checkin_source_due(state, f"untappd_brewery:{b.brewery_id}", now, tz)],
        *[(f"untappd_checkins:{p.id}", p.id, lambda c, p=p: fetch_venue_checkins(c, p, config, now, ba))
          for p in places if "untappd_checkins" in p.sources
          and ((config.city.id == "yerevan" and p.menu_is_authoritative)
               or _checkin_source_due(state, f"untappd_checkins:{p.id}", now, tz))],
        *[(f"untappd_brewery_list:{b.brewery_id}", None, lambda c, b=b: fetch_brewery_list(c, b, now))
          for b in picked],
    ]
    try:
        fetch_page, close = deps.untappd_fetcher()
    except Exception as e:
        alerter.alert("untappd:browser", f"не запустился браузер для Untappd: {type(e).__name__}: {e}",
                      dedupe_by_key=True)
        return [], None
    alerter.resolve("untappd:browser")
    try:
        today = local_date(now, tz)
        daily_pages = config.settings.effective_daily_pages(today)   # owner's temporary boost, if active
        client = UntappdClient(state.untappd, daily_pages, now, fetch_page, sleep=deps.sleep, tz=tz)
        # Menu and compact check-ins share a venue page. Reuse only within this collection.
        client.venue_cache = {}
        # once blocked, the sources themselves return error "blocked" without spending pages
        results = []
        for key, place_id, job in jobs:
            result = _guard(key, place_id, lambda: job(client))
            _maybe_dump_debug(result, client)   # client.last_html/url still belong to this job
            results.append(result)
        # Phase 2a: reserve TOPUP_MAX_PAGES of today's budget for the evening top-up -- menus and
        # check-ins (above) already got the full budget; only the lower-priority tiers below yield.
        client.daily_pages = max(daily_pages - TOPUP_MAX_PAGES, 0)
        discovered = discover_venue_locations(state, config, client, now)
        if stats_only is not None:
            stats_only.extend(discovered)
        search_limit = config.settings.effective_search_per_run(today, SHOP_SEARCH_CANDIDATES_PER_RUN)
        fetch_beer_page_tiers(state, config, client, now, search_limit, stats_only)
    finally:
        close()
    if client.responded:
        state.untappd.last_attempt = iso(now)
    if lists:
        done = sum(1 for r in results if r.source == "untappd_brewery_list" and r.error != "budget")
        state.untappd.brewery_list_cursor = (cursor + done) % len(lists)
    # out of budget: skipped without a failure status (spec §10)
    return [r for r in results if r.error != "budget"], client


def fetch_beer_page_tiers(state: State, config: Config, client: UntappdClient, now: datetime,
                          search_limit: int, stats_only: list[Checkin] | None = None) -> None:
    """v1.3 owner priority, within whatever budget the client has left: bars, then shops, then search,
    then countries. search_limit 0 skips the search tier (the evening top-up reads beer pages only)."""
    beer_rows = [] if stats_only is not None and config.city.id == "yerevan" else None
    sampled = fetch_bar_beer_pages(state, config, client, now, beer_rows=beer_rows)
    sampled = fetch_shop_beer_pages(state, config, client, now, sampled, beer_rows=beer_rows)
    match_shop_beers(state, client, now, search_limit)
    refresh_shop_matches(state, client, now, beer_rows=beer_rows)
    fetch_country_beer_pages(state, client, now, sampled, beer_rows=beer_rows)
    if beer_rows and stats_only is not None:
        stats_only.extend(beer_rows)


def _verified_observations(state: State, config: Config, rows: list[Checkin], now: datetime) -> list[Checkin]:
    """Do not move an anonymous visit to another venue, time or beer when adding its author."""
    targets = {}
    for vid, venue in state.venues.items():
        for row in venue.checkins:
            if row.get("bar_only"):
                cid = row["id"]
                targets[cid] = (int(vid), row) if cid not in targets else None
    local = _city_ids(state, config)
    names = _beer_lookup(state) if any(c.from_beer_page for c in rows) else {}
    accepted = []
    seen = {}
    conflicts = set()
    for c in rows:
        cid = c.checkin_id
        if c.from_beer_page and (cid not in targets or c.venue_id not in local
                                 or not names.get(c.beer_id, {}).get("name")):
            continue  # Global beer activity can only fill an existing local visit.
        if cid in targets:
            target = targets[cid]
            if not target or target[0] != c.venue_id or c.at_home or c.created_at > now:
                continue
            row = target[1]
            if row.get("beer_id", c.beer_id) != c.beer_id:
                continue
            if not c.exact_time:
                # A short copy can still identify an opted-out user. The log never credits it.
                accepted.append(c)
                continue
            stamp = parse_iso(row["at"])
            if row.get("date_only"):
                if c.from_beer_page or c.created_at.date() != stamp.date():
                    continue
            elif c.created_at != stamp:
                continue
        if c.exact_time and c.venue_id is not None:
            key = (c.venue_id, c.beer_id, c.created_at)
            if seen.setdefault(cid, key) != key:
                conflicts.add(cid)
        accepted.append(c)
    # Retain conflicting evidence until the log has registered hidden IDs. Never count it.
    return [replace(c, author_conflict=True) if c.checkin_id in conflicts else c for c in accepted]


def _beer_pages_pending(state: State, config: Config, now: datetime) -> bool:
    """Whether any beer-page tier has a candidate, so the evening top-up knows a browser is worth starting."""
    return bool(_bar_beer_candidates(state, config, now) or _shop_beer_page_candidates(state, config, now)
                or _shop_match_refresh_candidates(state, now) or _country_beer_page_candidates(state, now))


def _topup_due(untappd: UntappdRec, now: datetime, tz: ZoneInfo = YEREVAN) -> bool:
    """Phase 2a: due only on a run after today's regular collection already happened (collect_untappd
    above already covers "not yet attempted today"), and only once per day itself."""
    today = local_date(now, tz)
    if untappd.last_attempt is None or local_date(parse_iso(untappd.last_attempt), tz) != today:
        return False
    return untappd.topup_date != today


def _overflowed(state: State, key: str) -> bool:
    rec = state.sources.get(key)
    return bool(rec and rec.checkin_overflow)


def _overflowed_checkin_jobs(state: State, config: Config, corrections: Corrections, now: datetime
                             ) -> list[tuple[str, str | None, Callable[[UntappdClient], SourceResult]]]:
    """Check-in sources (untappd_checkins/untappd_brewery) flagged overflow at the last read (rules.py's
    _update_checkin_schedule), capped at TOPUP_MAX_PAGES -- same shape as collect_untappd's own jobs.
    shortcut: caps by source count, not literal HTTP pages, so a multi-venue place (Place.venue_ids with
    several entries) can cost more than one page; fine while such places are rare (v1.1's own jobs list
    already accepts one page-vs-source job per untappd_checkins place the same way)."""
    ba = corrections.brewery_aliases
    jobs: list[tuple[str, str | None, Callable[[UntappdClient], SourceResult]]] = [
        *[(f"untappd_checkins:{p.id}", p.id, lambda c, p=p: fetch_venue_checkins(c, p, config, now, ba))
          for p in config.places.values()
          if "untappd_checkins" in p.sources and _overflowed(state, f"untappd_checkins:{p.id}")],
        *[(f"untappd_brewery:{b.brewery_id}", None, lambda c, b=b: fetch_brewery_checkins(c, b, config, now, ba))
          for b in config.breweries if _overflowed(state, f"untappd_brewery:{b.brewery_id}")],
    ]
    return jobs[:TOPUP_MAX_PAGES]


def _active_venue_pages(state: State, config: Config, now: datetime) -> list[tuple[int, str, str]]:
    """One page per active venue, prioritising short menu feeds, then the busiest of the past week."""
    pages = []
    for p in config.places.values():
        source = p.sources.get("untappd_checkins")
        if not source or p.kind not in ("bar", "brewpub") or _overflowed(state, f"untappd_checkins:{p.id}"):
            continue
        for venue in source.get("venues", [source]):
            vid = venue["venue_id"]
            rec = state.venues.get(str(vid))
            if not rec:
                continue
            count = sum(0 <= age_days(parse_iso(c["at"]), now) < 7 for c in rec.checkins)
            if count:
                url = f"https://untappd.com/v/{venue['slug']}/{vid}"
                pages.append((not p.menu_is_authoritative, -count, vid, p.name, url))
    return [(vid, name, url) for _, _, vid, name, url in sorted(pages)]


def collect_untappd_topup(state: State, config: Config, corrections: Corrections, now: datetime, deps: Deps,
                          alerter: Alerter, *, stats_only: list[Checkin] | None = None
                          ) -> tuple[list[SourceResult], UntappdClient | None]:
    """Phase 2a: evening top-up, within the same daily Untappd budget (the hard cap, never exceeded).
    First re-reads overflowing sources, then active Yerevan venues for statistics only, then spends
    whatever budget is left on the beer-page tiers (same selection and per-tier caps as the morning, so
    a boosted day can read another batch) to clear the backlog of beers without Untappd details. The
    rest of the daily pass (menus, check-ins, brewery lists, city checks, shop search) stays morning-only."""
    tz = config.city.tz
    if not _topup_due(state.untappd, now, tz):
        return [], None
    yerevan = config.city.id == "yerevan"
    if yerevan and to_local(now, tz).time() < YEREVAN_TOPUP_START:
        return [], None  # a duplicate morning dispatch must not consume the evening slot
    today = local_date(now, tz)
    state.untappd.topup_date = today
    jobs = _overflowed_checkin_jobs(state, config, corrections, now)
    # If the first collection was itself delayed until the evening, the feeds are already fresh.
    active = []
    if yerevan and to_local(parse_iso(state.untappd.last_attempt), tz).time() < YEREVAN_TOPUP_START:
        active = _active_venue_pages(state, config, now)
    if not jobs and not active and not _beer_pages_pending(state, config, now):
        return [], None
    daily_pages = config.settings.effective_daily_pages(today)
    if state.untappd.pages_today >= daily_pages:   # the morning run already spent today's whole budget
        return [], None
    try:
        fetch_page, close = deps.untappd_fetcher()
    except Exception as e:
        alerter.alert("untappd:browser", f"не запустился браузер для Untappd: {type(e).__name__}: {e}",
                      dedupe_by_key=True)
        return [], None
    alerter.resolve("untappd:browser")
    try:
        client = UntappdClient(state.untappd, daily_pages, now, fetch_page, sleep=deps.sleep, tz=tz)
        results = []
        checkin_limit = min(daily_pages, state.untappd.pages_today + TOPUP_MAX_PAGES)
        for key, place_id, job in jobs:
            result = _guard(key, place_id, lambda: job(client))
            _maybe_dump_debug(result, client)
            results.append(result)
        # The extra reads only fill gaps in statistics. They must not generate catalog or digest events.
        client.daily_pages = checkin_limit
        for vid, name, url in active:
            if client.blocked or state.untappd.pages_today >= checkin_limit:
                break
            try:
                rows = supplemental_checkins(client.get(url), vid, name, url)
            except Exception:
                continue  # unavailable or malformed optional feed must not break the regular collection
            if stats_only is not None:
                stats_only.extend(rows)
        client.daily_pages = daily_pages
        fetch_beer_page_tiers(state, config, client, now, search_limit=0, stats_only=stats_only)
    finally:
        close()
    return [r for r in results if r.error != "budget"], client


def _beercity_full(state: State, place_id: str, now: datetime, tz: ZoneInfo = YEREVAN) -> bool:
    rec = state.sources.get(f"beercity:{place_id}")
    return rec is None or rec.last_full is None or local_date(parse_iso(rec.last_full), tz) != local_date(now, tz)


def _items_to_reread(state: State, place_id: str) -> set[str]:
    """Shop items of a beer sold as several items whose own volume and container were never stored (state from
    before the per-item table): Beer City reads them only from a product page, so the page is read once more."""
    items, pairs = state.shop_items.get(place_id, {}), state.pairs.get(place_id, {})
    several = {key for key, n in Counter(items.values()).items() if n > 1}
    return {item_id for item_id, key in items.items()
            if key in several and key in pairs and item_id not in pairs[key].info.get("items", {})}


def collect_shops(state: State, config: Config, corrections: Corrections, now: datetime,
                  http: Http) -> list[SourceResult]:
    """Every run: the configured shops, then buy.am."""
    ba = corrections.brewery_aliases

    def known(p) -> set[str]:
        return set(state.shop_items.get(p.id, {}))

    def country_todo(p) -> set[str]:
        """Known shop items whose pair shows no country and whose product page was never read for it."""
        pairs = state.pairs.get(p.id, {})
        return {item_id for item_id, key in state.shop_items.get(p.id, {}).items()
                if key in pairs and not pairs[key].info.get("hidden")
                and not pairs[key].info.get("country") and not pairs[key].info.get("country_checked")}

    def known_brands(p) -> dict[str, str | None]:
        """Known shop items with the brand their pair shows: a shop whose titles omit it needs it for the name."""
        pairs = state.pairs.get(p.id, {})
        return {item_id: pairs[key].info.get("brewery") if key in pairs else None
                for item_id, key in state.shop_items.get(p.id, {}).items()}

    fetchers = {
        "beercity": lambda p: fetch_beercity(http, p, known(p) - _items_to_reread(state, p.id), country_todo(p),
                                             _beercity_full(state, p.id, now), now, ba),
        "yerevan_city": lambda p: fetch_yerevan_city(http, p, now, ba),
        "parma": lambda p: fetch_parma(http, p, known(p), country_todo(p), now, ba),
        "sas": lambda p: fetch_sas(http, p, known(p), now, ba),
        "carrefour": lambda p: fetch_carrefour(http, p, known_brands(p), now, ba),
        "estucerveza": lambda p: fetch_estucerveza(http, p, now, ba),
        "cervezasonline": lambda p: fetch_cervezasonline(http, p, now, ba),
        "buyam": lambda p: fetch_buyam(http, p, now, ba),
    }
    return [_guard(f"{name}:{p.id}", p.id, lambda: fetch(p))
            for name, fetch in fetchers.items() for p in config.places.values() if name in p.sources]


# --- v1.1: city check for discovered venues (§4) ------------------------------

def _location_candidates(state: State, config: Config, now: datetime) -> list:
    """Untracked venues with >= LOCATION_MIN_CHECKINS check-ins in the venue window and no known
    location yet -- never checked, or checked long enough ago to deserve a retry (a location once
    known, Armenian or not, is never rechecked). Most check-ins first, capped per run.

    M-4: a location is "known" once either city or country is set -- a foreign venue whose address
    carried only addressCountry (no addressLocality) must not look unchecked. A venue pruned from
    state.venues (VENUE_KEEP_DAYS) and later reappearing starts as a fresh record with both fields
    None, so it is rechecked once more even if it was previously known to be foreign."""
    due = []
    for vid_str, rec in state.venues.items():
        if int(vid_str) in config.known_venue_ids or rec.city is not None or rec.country is not None:
            continue
        checked = rec.location_checked_at
        if checked is not None and age_days(parse_iso(checked), now) <= LOCATION_RECHECK_DAYS:
            continue
        recent = len(rec.recent_activity(now))
        if recent >= LOCATION_MIN_CHECKINS:
            due.append((recent, int(vid_str), rec))
    due.sort(key=lambda t: -t[0])
    return [(vid, rec) for _, vid, rec in due[:LOCATION_CANDIDATES_PER_RUN]]


def discover_venue_locations(state: State, config: Config, client: UntappdClient, now: datetime) -> list[Checkin]:
    """Fetch up to LOCATION_CANDIDATES_PER_RUN untracked venue pages to learn their city/country, so a
    foreign venue -- seen worldwide on an Armenian brewery's check-in page -- can be excluded from the
    weekly report and the site's "Все места" tab. Any fetch failure (network, Cloudflare, out of
    budget) stops the whole step for this run without marking the venue checked, so it is retried next
    run; a page that loads but carries no parseable location is marked checked and only retried after
    LOCATION_RECHECK_DAYS.

    I-1: an unexpected page (odd markup, a parser bug) must fail this one venue only, never the run --
    it is marked checked (so LOCATION_RECHECK_DAYS applies) and the loop moves on to the next candidate."""
    discovered = []
    for vid, rec in _location_candidates(state, config, now):
        try:
            html = client.get(rec.url)
        except FetchError:
            break
        try:
            loc = parse_venue_location(html, config.city, expected_id=vid if config.city.id == "yerevan" else None)
            rec.city = loc["locality"] if loc else None
            rec.country = config.city.country if is_target_country(loc, config.city) else (loc["country"] if loc else None)
            meta = parse_venue_meta(html)
            if meta is not None:
                rec.logo, rec.verified = meta["logo"], meta["verified"]
            if config.city.id == "yerevan" and is_target_city(rec.city, config.city, rec.country):
                discovered.extend(supplemental_checkins(html, vid, rec.name, rec.url))
        except Exception:
            pass
        rec.location_checked_at = iso(now)
    return discovered


# --- v1.3 owner priority: bars before shops before countries ----------------

def _needs_beer_detail(info: dict, beer: BeerRec | None) -> bool:
    """True while the pair's own info, together with the cached BeerRec (if any), still lacks a
    label, a rating or a style -- any one missing is enough to justify a beer page read."""
    def has(field: str) -> bool:
        return bool(info.get(field) or (beer and getattr(beer, field)))
    return not (has("logo") and has("rating") and has("style"))


def _bar_beer_candidates(state: State, config: Config, now: datetime) -> list[tuple[str, str]]:
    """(key, url) of "u:"-keyed pairs at non-shop places (bar/brewpub) shown on the site --
    hand-entered, or from a check-in within CHECKIN_KEEP_DAYS -- whose beer still lacks a label, a
    rating or a style, and whose beer page was not read within BEER_RATING_MAX_AGE_DAYS; most
    recently seen first, deduped by key, capped at BAR_BEER_PAGES_PER_RUN (v1.3: with the owner's
    limited daily page budget, bars come first)."""
    best: dict[str, tuple[str, str]] = {}   # key -> (last_seen, url)
    for place_id, pairs in state.pairs.items():
        place = config.places.get(place_id)
        if place is not None and place.kind == "shop":
            continue
        for key, rec in pairs.items():
            info = rec.info
            kind = info.get("kind")
            if not key.startswith("u:") or kind not in ("manual", "checkin"):
                continue
            if kind == "manual":
                if not rec.last_in_result:   # site_data._visible checks it for manual pairs too
                    continue
            else:   # site_data._visible shows a check-in by checkin_at age alone, never last_in_result:
                checkin_at = info.get("checkin_at")   # a stale last_in_result must not hide it here either
                if not checkin_at or age_days(parse_iso(checkin_at), now) > CHECKIN_KEEP_DAYS:
                    continue
            if _fetched_recently(state, key, now, info) or not _needs_beer_detail(info, state.beers.get(key)):
                continue
            if key not in best or rec.last_seen > best[key][0]:
                best[key] = (rec.last_seen, _beer_url(key, info))
    ordered = sorted(best.items(), key=lambda kv: kv[1][0], reverse=True)
    return [(key, url) for key, (_, url) in ordered[:BAR_BEER_PAGES_PER_RUN]]


def _fetched_recently(state: State, key: str, now: datetime, info: dict | None = None) -> bool:
    """Within BEER_RATING_MAX_AGE_DAYS of the last read -- or, when info is given and that read still
    left a detail missing (_needs_beer_detail), only within the shorter BEER_RATING_RETRY_DAYS: an
    incomplete page (e.g. no rating yet) deserves a quicker retry than a page that came back full."""
    beer = state.beers.get(key)
    if not (beer and beer.rating_at):
        return False
    max_age = BEER_RATING_RETRY_DAYS if info is not None and _needs_beer_detail(info, beer) else BEER_RATING_MAX_AGE_DAYS
    return age_days(parse_iso(beer.rating_at), now) <= max_age


def _beer_url(key: str, info: dict) -> str:
    return info.get("url") or f"https://untappd.com/beer/{key[2:]}"


def _matched_detail_candidates(state: State, now: datetime) -> list[tuple[str, str]]:
    """Untappd beers a shop beer is matched to (local/search/manual) whose canonical name, label or
    rating is still unknown -- on the match and on the cached beer alike, so a bar that already
    showed the beer or an earlier page read counts -- and whose page was not read within
    BEER_RATING_MAX_AGE_DAYS. A same_as link carrying its own name still needs its label and rating."""
    out: dict[str, str] = {}
    for match in state.shop_matches.values():
        if match.untappd_beer_id is None:
            continue
        key = f"u:{match.untappd_beer_id}"
        beer = state.beers.get(key)
        known = all(getattr(match, f) or (beer and getattr(beer, f)) for f in ("name", "logo", "rating"))
        if not known and not _fetched_recently(state, key, now):
            out.setdefault(key, f"https://untappd.com/beer/{match.untappd_beer_id}")
    return list(out.items())


def _shop_checkin_candidates(state: State, config: Config, now: datetime) -> list[tuple[str, str]]:
    """(key, url) of "u:"-keyed check-in pairs at shop places (a shop that is also an Untappd
    check-in venue, e.g. Houl) within CHECKIN_KEEP_DAYS, shown on the site, whose beer still lacks a
    label, a rating or a style, and whose beer page was not read within BEER_RATING_MAX_AGE_DAYS;
    most recently seen first, deduped by key."""
    best: dict[str, tuple[str, str]] = {}   # key -> (last_seen, url)
    for place_id, pairs in state.pairs.items():
        place = config.places.get(place_id)
        if place is None or place.kind != "shop":
            continue
        for key, rec in pairs.items():
            info = rec.info
            if not key.startswith("u:") or info.get("kind") != "checkin":
                continue
            # site_data._visible shows a check-in by checkin_at age alone, never last_in_result: a
            # venue's own check-in page lists only its most recent check-ins, so last_in_result can
            # go stale for an older but still-shown beer -- it must not hide it here either.
            checkin_at = info.get("checkin_at")
            if not checkin_at or age_days(parse_iso(checkin_at), now) > CHECKIN_KEEP_DAYS:
                continue
            if _fetched_recently(state, key, now, info) or not _needs_beer_detail(info, state.beers.get(key)):
                continue
            if key not in best or rec.last_seen > best[key][0]:
                best[key] = (rec.last_seen, _beer_url(key, info))
    ordered = sorted(best.items(), key=lambda kv: kv[1][0], reverse=True)
    return [(key, url) for key, (_, url) in ordered]


def _shop_beer_page_candidates(state: State, config: Config, now: datetime) -> list[tuple[str, str]]:
    """Tier B: matched shop beers still lacking a name, label or rating plus
    shop-place check-in beers lacking details; deduplicated and capped at SHOP_BEER_PAGES_PER_RUN."""
    out: dict[str, str] = {}
    for key, url in _matched_detail_candidates(state, now) + _shop_checkin_candidates(state, config, now):
        out.setdefault(key, url)
    return list(out.items())[:SHOP_BEER_PAGES_PER_RUN]


def _country_candidates(state: State, now: datetime) -> list[tuple[str, str]]:
    """One shown Untappd beer per brewery whose country is still unknown (any beer page of the brewery
    tells it), the breweries with the most beers first."""
    known = {rec.info.get("brewery") for pairs in state.pairs.values() for key, rec in pairs.items()
             if key.startswith("u:") and state.beers.get(key) and state.beers[key].country}
    count: dict[str, int] = {}
    first: dict[str, tuple[str, str]] = {}
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            brewery = rec.info.get("brewery")
            if not key.startswith("u:") or not brewery or brewery in known:
                continue
            if rec.info.get("kind") == "menu" and not rec.last_in_result:
                continue
            count[brewery] = count.get(brewery, 0) + 1
            if brewery not in first and not _fetched_recently(state, key, now):
                first[brewery] = (key, _beer_url(key, rec.info))
    return [first[b] for b in sorted(first, key=lambda b: -count[b])]


def _country_beer_page_candidates(state: State, now: datetime) -> list[tuple[str, str]]:
    """Tier D (last): the existing _country_candidates, capped at COUNTRY_PAGES_PER_RUN."""
    return _country_candidates(state, now)[:COUNTRY_PAGES_PER_RUN]


def _beer_details(html: str, beer_id: int, beer_rows: list[Checkin] | None) -> dict | None:
    try:
        data = parse_beer_page(html)
    except Exception:
        return None
    if data and beer_rows is not None and "data-checkin-id" in html:
        try:
            beer_rows.extend(beer_page_checkins(html, beer_id))
        except Exception:
            pass  # Optional activity must never erase the beer details or trigger a retry.
    return data


def _fetch_beer_pages(state: State, client: UntappdClient, now: datetime, candidates: list[tuple[str, str]],
                      sampled: bool, beer_rows: list[Checkin] | None = None) -> bool:
    """Fetch each (key, url) beer page, filling state.beers rating/style/abv/ibu/logo/country/name/
    brewery; a budget or Cloudflare error stops this tier only, same client/pauses as the other
    Untappd sources. A page that doesn't come back parseable as a beer page is dumped for debugging
    (TAPS_DEBUG_DIR) -- the cache is still stamped as checked, so it isn't refetched every run. One
    parsed page per run, across all tiers, is dumped too as a sample of real production markup --
    `sampled` threads that "already have one" flag between tiers, returned for the next tier's call."""
    for key, url in candidates:
        try:
            html = client.get(url)
        except FetchError:
            break
        data = _beer_details(html, int(key[2:]), beer_rows)
        if not data or all(v is None for v in data.values()):
            dump_debug_html(f"untappd_beer_{key.removeprefix('u:')}", client)
        elif not sampled:
            dump_debug_html(f"untappd_beer_sample_{key.removeprefix('u:')}", client)
            sampled = True
        beer = state.beers.setdefault(key, BeerRec(first_seen_city=iso(now)))
        if data:
            for field in ("rating", "style", "abv", "ibu", "logo", "country", "name", "brewery"):
                if data[field] is not None:
                    setattr(beer, field, data[field])
        beer.rating_at = iso(now)
    return sampled


def fetch_bar_beer_pages(state: State, config: Config, client: UntappdClient, now: datetime,
                         sampled: bool = False, *, beer_rows: list[Checkin] | None = None) -> bool:
    """Tier A (v1.3 owner priority, first): up to BAR_BEER_PAGES_PER_RUN beer pages for bar/brewpub
    beers still missing a label, rating or style."""
    return _fetch_beer_pages(state, client, now, _bar_beer_candidates(state, config, now), sampled, beer_rows)


def fetch_shop_beer_pages(state: State, config: Config, client: UntappdClient, now: datetime,
                          sampled: bool = False, *, beer_rows: list[Checkin] | None = None) -> bool:
    """Tier B (v1.3, second): up to SHOP_BEER_PAGES_PER_RUN beer pages for shop-matched beers with no
    canonical name and shop-place check-in beers still missing a label, rating or style."""
    return _fetch_beer_pages(state, client, now, _shop_beer_page_candidates(state, config, now), sampled, beer_rows)


def fetch_country_beer_pages(state: State, client: UntappdClient, now: datetime, sampled: bool = False, *,
                             beer_rows: list[Checkin] | None = None) -> bool:
    """Tier D (v1.3, last): up to COUNTRY_PAGES_PER_RUN beer pages, one per brewery whose country is
    still unknown."""
    return _fetch_beer_pages(state, client, now, _country_beer_page_candidates(state, now), sampled, beer_rows)


# --- v1.2 beer identity: match shop/menu/manual beers to Untappd, zero pages or search --------

def apply_same_as(state: State, corrections: Corrections, now: datetime) -> None:
    """corrections.yaml same_as: a manual identity override, wins over local/search matches -- run
    before both so their own candidate selection skips whatever this already resolved. A key the
    owner removed from corrections.yaml drops its stale manual match, so local/search matching
    resumes for it. untappd_id: null ("не то же") records a manual block with no Untappd id/url,
    re-applied every run so it never ages into local/search's own retry window."""
    active_keys = {key for _, key in corrections.same_as}
    for key, match in list(state.shop_matches.items()):
        if match.via == "manual" and key not in active_keys:
            del state.shop_matches[key]
    if not corrections.same_as:
        return
    catalog = {b.untappd_id: b for b in known_untappd_beers(state)}
    for (place_id, key), untappd_id in corrections.same_as.items():
        if key not in state.pairs.get(place_id, {}):
            continue
        known = catalog.get(untappd_id) if untappd_id is not None else None
        own_name, own_brewery = corrections.same_as_names.get((place_id, key), (None, None))
        old = state.shop_matches.get(key)
        if untappd_id is not None and old is not None and old.via == "manual" and old.untappd_beer_id == untappd_id:
            # the same override as last run: keep what was fetched for it (rating/style/abv/logo,
            # checked_at), so the beer page isn't refetched every run and nothing is lost meanwhile
            old.name = own_name or (known.name if known else None) or old.name
            old.brewery = own_brewery or (known.brewery if known else None) or old.brewery
            continue
        state.shop_matches[key] = ShopMatchRec(
            untappd_beer_id=untappd_id,
            url=f"https://untappd.com/beer/{untappd_id}" if untappd_id is not None else None,
            name=own_name or (known.name if known else None),
            brewery=own_brewery or (known.brewery if known else None),
            matched_at=iso(now), via="manual")


def known_untappd_beers(state: State) -> list[KnownBeer]:
    """Every Untappd beer already known from a bar's own menu/check-ins/brewery page ("u:"-keyed
    pairs, wherever seen), deduped by id. A pair missing name or brewery is incomplete and skipped."""
    out: dict[int, KnownBeer] = {}
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            if not key.startswith("u:"):
                continue
            beer_id = int(key[2:])
            name, brewery = rec.info.get("name"), rec.info.get("brewery")
            if beer_id not in out and name and brewery:
                out[beer_id] = KnownBeer(untappd_id=beer_id, name=name, brewery=brewery,
                                         rating=rec.info.get("rating"), style=rec.info.get("style"),
                                         abv=rec.info.get("abv"), logo=rec.info.get("logo"))
    return list(out.values())


def match_shop_beers_locally(state: State, now: datetime) -> None:
    """Before Untappd search: match every shop/menu/manual candidate against beers already known
    from a bar's own menu (zero extra pages). A miss is not cached (unlike search's "no_match") --
    it costs nothing to retry every run, and a bar might reveal the match later. A hit is recorded
    exactly like a search match (state.shop_matches), marked via="local", so search skips it too.
    The matched beer's rating/style/abv/logo are already known too, copied straight in with
    checked_at stamped now, so refresh_shop_matches doesn't spend a page re-fetching them. A match
    that relied on an unnamed parenthesised aside with no ABV corroboration is still recorded, but
    flagged weak=True (code review round 3, finding C2) so a review page can list it first."""
    candidates = known_untappd_beers(state)
    for key, brand, name, abv in _shop_match_candidates(state, now, limit=None):
        found, weak = local_match_with_confidence(brand, name, candidates, shop_abv=abv)
        if found is not None:
            state.shop_matches[key] = ShopMatchRec(
                untappd_beer_id=found.untappd_id, url=f"https://untappd.com/beer/{found.untappd_id}",
                rating=found.rating, style=found.style, abv=found.abv, logo=found.logo,
                name=found.name, brewery=found.brewery, matched_at=iso(now), checked_at=iso(now), via="local",
                weak=weak)


# --- v1.1 §3: match shop beers to Untappd via search --------------------------

def _shop_match_candidates(state: State, now: datetime,
                           limit: int | None = SHOP_SEARCH_CANDIDATES_PER_RUN) -> list[tuple[str, str, str, float | None]]:
    """(key, brand, name, abv) of shop/menu/manual beers with no successful match yet -- never
    searched, or a failed search ("no_match") old enough to retry. Priority (v1.3, по приоритетам):
    never-searched items before retries of an old "no_match", most recently seen first within each
    group; capped at SHOP_SEARCH_CANDIDATES_PER_RUN. A key already resolved to an Untappd id via a
    corrections.yaml alias starts with "u:", not "n:", so it needs no search (apply_aliases runs
    before collect_untappd). "menu"/"manual" (v1.2 beer identity: Dargett Brewpub via buyam, a
    friend's manual sighting) are candidates too -- an Untappd-native "u:"-keyed menu pair is
    already excluded by the key check. limit=None (only match_shop_beers_locally) also ignores a
    search "no_match" record's retry-days wait: local matching is free, so it need not wait on
    search's own throttle -- but a corrections.yaml same_as untappd_id: null override (via="manual")
    still blocks it, same as search. abv is the shop's own (possibly unknown) scraped value, used by
    local_match's parenthetical/ABV guard (code review round 2, finding C) and, for search, as extra
    evidence when several results otherwise pass (v1.3 search fix). A search "no_match" from an
    older SEARCH_LOGIC_VERSION is retried right away too (v1.3), same as an old-enough one -- but
    never a manual block, which must not be retried by search at all."""
    best: dict[str, tuple[str, str, str, float | None, bool]] = {}   # key -> (last_seen, brand, name, abv, never_searched)
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            if not key.startswith("n:") or rec.info.get("kind") not in ("shop", "menu", "manual"):
                continue
            if rec.info.get("hidden") or rec.in_stock is False or not rec.last_in_result:
                continue   # not shown on the site (mass brand, hidden, out of stock): don't spend pages on it
            match = state.shop_matches.get(key)
            if match is not None and match.untappd_beer_id is not None:
                continue
            if match is not None:
                if limit is None:
                    if match.via == "manual":
                        continue
                else:
                    outdated = match.via != "manual" and (match.search_v or 0) < SEARCH_LOGIC_VERSION
                    if not outdated and age_days(parse_iso(match.matched_at), now) <= SHOP_MATCH_RETRY_DAYS:
                        continue
            brand, name = rec.info.get("brewery"), rec.info.get("name")
            if not brand or not name:
                continue
            if key not in best or rec.last_seen > best[key][0]:
                best[key] = (rec.last_seen, brand, name, rec.info.get("abv"), match is None)
    ordered = sorted(best.items(), key=lambda kv: kv[1][0], reverse=True)         # most recently seen first
    ordered.sort(key=lambda kv: kv[1][4], reverse=True)                          # never-searched first (stable)
    return [(key, brand, name, abv) for key, (_, brand, name, abv, _never) in ordered[:limit]]


def _search_page(client: UntappdClient, key: str, query: str) -> list[SearchResult]:
    """One Untappd search page: fetch, parse (a page that doesn't parse fails just this attempt, not
    the whole run -- I-1), and dump it for debugging when it yields nothing. Raises FetchError
    straight through (budget/blocked/network) -- the caller decides what that means for the beer."""
    html = client.get(search_url(query))
    try:
        results = parse_search_results(html)
    except Exception:
        results = []
    if not results:
        dump_debug_html(f"untappd_search_{key}", client)
    return results


_SEARCH_ABV_TOLERANCE = 0.3   # matches local_match's own tolerance (code review round 2, finding C)


def _best_match(results: list[SearchResult], brand: str, name: str, russian: bool,
                shop_abv: float | None) -> SearchResult | None:
    """The first result whose brewery/name pass matches()/matches_russian_name() -- existing rules,
    unchanged, so no loosening -- but when several pass and the shop's own ABV is known (v1.3 search
    fix), prefer one whose ABV agrees, as extra evidence to disambiguate."""
    passing = [r for r in results
               if (matches_russian_name(name, r, shop_abv) if russian else matches(brand, name, r, shop_abv))]
    if not passing:
        return None
    if shop_abv is not None:
        agreeing = [r for r in passing if r.abv is not None and abs(r.abv - shop_abv) <= _SEARCH_ABV_TOLERANCE]
        if agreeing:
            return agreeing[0]
    return passing[0]


def match_shop_beers(state: State, client: UntappdClient, now: datetime,
                     limit: int = SHOP_SEARCH_CANDIDATES_PER_RUN) -> None:
    """Search Untappd for up to `limit` PAGES per run (SHOP_SEARCH_CANDIDATES_PER_RUN by default, or
    the owner's temporary boost_search_per_run, v1.1 §3), same client/budget/pauses as the other
    Untappd sources; a budget or Cloudflare error stops this step only. An empty or unparseable
    results page is dumped for debugging (TAPS_DEBUG_DIR) and still counts as "no_match", so it is
    retried after SHOP_MATCH_RETRY_DAYS (or sooner, once, if the search logic itself has since
    improved -- see SEARCH_LOGIC_VERSION) rather than every run.

    v1.3 search fix: when the first (already brand-deduped/noise-cleaned) query finds no acceptable
    result, a second, simpler query (clean_query_fallback -- the brand alone) is tried, but only
    within the page budget above and only when it would actually differ from the first -- at most 2
    pages per beer. Real production searches (18 captured failures) all sent an unnecessarily long,
    brand-duplicated query that Untappd's own search found nothing for."""
    pages_used = 0
    for key, brand, name, shop_abv in _shop_match_candidates(state, now, limit):
        if pages_used >= limit:
            break
        russian = has_russian_name(brand, name)
        query = clean_query(brand, name)
        try:
            results = _search_page(client, key, query)
        except FetchError:
            break
        pages_used += 1
        found = _best_match(results, brand, name, russian, shop_abv)
        all_results = list(results)
        stop_after = False
        if found is None and pages_used < limit:
            fallback = clean_query_fallback(brand, name)
            if fallback and fallback != query:
                try:
                    results = _search_page(client, key, fallback)
                    pages_used += 1
                    found = _best_match(results, brand, name, russian, shop_abv)
                    all_results += results
                except FetchError:
                    stop_after = True
        if found is None:
            # v1.4 owner suggestion: the best REJECTED candidate (if any), for a one-tap "Возможно:
            # ..." on the to-do list -- same scoring signals as acceptance (brewery/name overlap, ABV
            # closeness), never accepted itself, since it already failed matches()/matches_russian_name().
            suggestion = best_candidate(all_results, brand, name, shop_abv)
            state.shop_matches[key] = ShopMatchRec(
                matched_at=iso(now), search_v=SEARCH_LOGIC_VERSION,
                suggest_id=suggestion.beer_id if suggestion else None,
                suggest_name=suggestion.name if suggestion else None,
                suggest_brewery=suggestion.brewery if suggestion else None)
        else:
            state.shop_matches[key] = ShopMatchRec(
                untappd_beer_id=found.beer_id, url=found.url, rating=found.rating, style=found.style,
                abv=found.abv, logo=found.logo, name=found.name, brewery=found.brewery,
                matched_at=iso(now), checked_at=iso(now), via="search", search_v=SEARCH_LOGIC_VERSION,
                weak=not russian and is_brand_only(brand, name))   # a bare brand can only guess the flagship
        if stop_after:
            break


def _shop_match_refresh_candidates(state: State, now: datetime) -> list[tuple[str, str]]:
    """(key, url) of matched shop beers whose cached rating is missing or older than
    SHOP_MATCH_MAX_AGE_DAYS, oldest checked first, capped at SHOP_MATCH_REFRESH_PER_RUN."""
    due = [(key, m) for key, m in state.shop_matches.items()
           if m.untappd_beer_id is not None and m.url
           and (m.checked_at is None or age_days(parse_iso(m.checked_at), now) > SHOP_MATCH_MAX_AGE_DAYS)
           and not _fetched_recently(state, f"u:{m.untappd_beer_id}", now)]   # tier B just read this page
    due.sort(key=lambda kv: kv[1].checked_at or "")
    return [(key, m.url) for key, m in due[:SHOP_MATCH_REFRESH_PER_RUN]]


def refresh_shop_matches(state: State, client: UntappdClient, now: datetime, *,
                         beer_rows: list[Checkin] | None = None) -> None:
    """Refresh up to SHOP_MATCH_REFRESH_PER_RUN matched shop beers' ratings via the beer's own page
    (v1.1 §3, the existing untappd_beer parser), same client/budget. A page that doesn't parse leaves
    the cached fields as they were, but still stamps checked_at so it isn't retried every run."""
    for key, url in _shop_match_refresh_candidates(state, now):
        try:
            html = client.get(url)
        except FetchError:
            break
        match = state.shop_matches[key]
        data = _beer_details(html, match.untappd_beer_id, beer_rows)
        if data:
            for field in ("rating", "style", "abv", "logo"):
                if data[field] is not None:
                    setattr(match, field, data[field])
        match.checked_at = iso(now)


_OVERLAY_FIELDS = ("logo", "rating", "style", "abv")   # tracked in info["u_overlay"] and cleared when the
                                        # match is gone -- only while the field still holds the
                                        # overlaid value, so a style/abv the shop scraped itself stays


def _drop_overlay(info: dict) -> None:
    """Remove what the previous match wrote: canonical identity and the tracked rating/logo. Also runs
    before a new match is written, so a switch to a beer without a name or logo keeps nothing of the
    old one (round 3, finding D)."""
    info.pop("u_name", None)
    info.pop("u_brewery", None)
    info.pop("match_weak", None)
    for field, value in info.pop("u_overlay", {}).items():
        if info.get(field) == value:
            info.pop(field, None)


def _clear_shop_match(info: dict) -> None:
    """Drop a shop/menu/manual n: pair's stale identity overlay once its match is gone (code review
    round 2, finding B) -- a removed corrections.yaml same_as entry, or an untappd_id: null block,
    must not leave the previous run's canonical name/brewery, or its Untappd url/rating/logo,
    showing the wrong beer forever. style/abv go too, but only while they still hold the value the
    overlay wrote: a shop can genuinely scrape its own, and that different value stays.

    A full shop run's own sighting always resets info["url"] to the shop's own product page before
    apply_shop_matches runs (rules._update_info) -- so by the time this runs, url may already look
    nothing like an Untappd url even though rating/logo still need clearing (round 3, finding B2):
    they are popped via info["u_overlay"] (the exact fields the overlay wrote, set by
    apply_shop_matches below) instead, independent of the url check. A field is popped only if it
    still holds the value the overlay itself wrote -- e.g. Yerevan City re-sends its own shop photo
    into info["logo"] every run it finds the item, via that same _update_info, BEFORE this runs, so
    a fresher, already-refreshed value must not be clobbered."""
    _drop_overlay(info)
    if UNTAPPD_BEER_RE.search(info.get("url") or ""):
        if info.get("shop_url"):
            info["url"] = info["shop_url"]
        else:
            info.pop("url", None)


def apply_shop_matches(state: State) -> None:
    """Overlay a matched Untappd beer's rating/style/abv/logo/url onto every shop/menu/manual pair
    that shares its key (v1.1 §3, v1.2 beer identity), after this run's merge. The shop's own
    product link already reached info via Sighting.shop_url like any other field; only Untappd's
    data needs to move in here. The Untappd beer's own canonical name/brewery go into separate
    info["u_name"]/["u_brewery"] fields instead of overwriting info["name"]/["brewery"] (code
    review): the digest and rules.py's brand classification must keep using the shop's own,
    familiar text -- only site_data.py prefers the canonical identity for display. A shop/menu/
    manual "n:" pair with no active match has any previous match's identity cleared (_clear_shop_
    match) -- a bar's own "u:"-keyed pair never goes through shop_matches at all, so it is untouched.
    info["u_overlay"] records exactly which of _OVERLAY_FIELDS this overlay wrote (and their
    values), so _clear_shop_match can later pop precisely those, regardless of the current url.
    info["match_weak"] carries the match's weak flag (round 3, finding C2) for site_data's row."""
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            if rec.info.get("kind") not in ("shop", "menu", "manual"):
                continue
            match = state.shop_matches.get(key)
            if match is None or match.untappd_beer_id is None:
                if key.startswith("n:"):
                    _clear_shop_match(rec.info)
                continue
            _drop_overlay(rec.info)
            rec.info["url"] = match.url
            overlay = {}
            beer = state.beers.get(f"u:{match.untappd_beer_id}")   # the beer page, read for a manual link too
            for field in ("logo", "rating", "style", "abv"):
                value = getattr(match, field)
                if value is None and beer is not None:
                    value = getattr(beer, field)
                if value is not None:
                    rec.info[field] = value
                    if field in _OVERLAY_FIELDS:
                        overlay[field] = value
            rec.info["u_overlay"] = overlay
            rec.info["match_weak"] = match.weak
            name, brewery = match.name or (beer and beer.name), match.brewery or (beer and beer.brewery)
            if name:
                rec.info["u_name"] = name
            if brewery:
                rec.info["u_brewery"] = brewery


def apply_untappd_country(state: State) -> None:
    """The country from an Untappd beer page onto every pair of that beer (a bar's own u: pair, or a
    shop row matched to it) and onto other beers of the same brewery: it beats the shop's own
    "Country of origin" text. Unmatched shop rows keep theirs.
    shortcut: a match later blocked (untappd_id: null) leaves Untappd's country on that shop row until
    the shop's own next page read; fine for a display-only field"""
    by_brewery: dict[str, str] = {}
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            beer = state.beers.get(key)
            if key.startswith("u:") and beer and beer.country and rec.info.get("brewery"):
                by_brewery.setdefault(rec.info["brewery"], beer.country)
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            beer_key = key
            if not key.startswith("u:"):
                match = state.shop_matches.get(key)
                if match is None or match.untappd_beer_id is None:
                    continue
                beer_key = f"u:{match.untappd_beer_id}"
            beer = state.beers.get(beer_key)
            country = (beer.country if beer else None) or by_brewery.get(
                rec.info.get("u_brewery") or rec.info.get("brewery") or "")
            if country and (key.startswith("u:") or beer_key != key):
                rec.info["country"] = country


BOARD_FIELDS = ("style", "abv", "ibu")   # what a hand-entered board may state itself


FILLABLE_KINDS = ("manual", "checkin")   # a check-in's own sighting never carries style/ABV/rating either


def apply_known_beer_info(state: State) -> None:
    """A hand-entered or check-in Untappd beer borrows its label and rating from the same beer seen
    elsewhere (a menu, a check-in, a matched shop item) or from the cached beer page: nothing is
    fetched for manual entries themselves, and rules._backfill_checkin only reaches a check-in
    re-sighted the same run. Every field fills only what that pair's own source left out; its own stay."""
    fields = ("logo", "rating") + BOARD_FIELDS
    known: dict[str, dict] = {}
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            if key.startswith("u:") and rec.info.get("kind") != "manual":
                got = known.setdefault(key, {})
                for field in fields:
                    if got.get(field) is None and rec.info.get(field) is not None:
                        got[field] = rec.info[field]
    for pairs in state.pairs.values():
        for key, rec in pairs.items():
            if rec.info.get("kind") not in FILLABLE_KINDS or not key.startswith("u:"):
                continue
            got = dict(known.get(key, {}))
            beer = state.beers.get(key)
            for field in fields:
                if got.get(field) is None and beer is not None and getattr(beer, field) is not None:
                    got[field] = getattr(beer, field)
            for field, value in got.items():
                if value is not None and rec.info.get(field) is None:
                    rec.info[field] = value


# --- alerts ------------------------------------------------------------------

TRANSIENT_ERRORS = frozenset({"network", "http"})
TRANSIENT_ALERT_STREAK = 3   # ~1 day of consecutive failures before paging the admin


def update_alerts(alerter: Alerter, state: State, outcome: MergeOutcome, client: UntappdClient | None,
                  corrections_errors: Sequence[str]) -> None:
    """One admin alert per series: queued on the first failure, resolved when the source is ok again."""
    for key in outcome.ok:
        alerter.resolve(f"source:{key}")
    blocked = client is not None and client.blocked
    for key, error in outcome.failed:
        if blocked and key.startswith("untappd") and error in ("cloudflare", "blocked"):
            continue   # covered by the single Cloudflare alert
        if error in TRANSIENT_ERRORS and state.source(key).fail_streak < TRANSIENT_ALERT_STREAK:
            continue
        alerter.alert(f"source:{key}", f"{key}: не удалось получить данные ({error})", dedupe_by_key=True)
    for key, reason in outcome.tripped:
        alerter.alert(f"source:{key}", f"{key}: сработал предохранитель ({TRIP_RU.get(reason, reason)}), "
                                       "результат отброшен")
    for key in outcome.accepted:
        alerter.alert(f"source:{key}", f"{key}: 3 прогона подряд одно и то же новое меню — принял его молча")
    if blocked:
        alerter.alert("untappd:cloudflare", CLOUDFLARE_ALERT)
    elif client is not None and client.responded:
        alerter.resolve("untappd:cloudflare")
    current = {f"corrections:{e}" for e in corrections_errors}
    for key in [k for k in state.alerts if k.startswith("corrections:") and k not in current]:
        alerter.resolve(key)
    for error in corrections_errors:
        alerter.alert(f"corrections:{error}", error)


def digest_alerts(alerter: Alerter, outcome: SendOutcome) -> None:
    if outcome.status == "sent":
        alerter.resolve("digest")
        alerter.resolve("digest:migrate")
    elif outcome.status == "rejected":
        alerter.alert("digest", f"Telegram не принял сводку ({outcome.description}): отметка отменена, "
                                "сводка уйдёт в следующий прогон")
        if outcome.migrate_to_chat_id is not None:
            alerter.alert("digest:migrate", f"чат переехал, новый id: {outcome.migrate_to_chat_id} — "
                                            "поменяйте TELEGRAM_CHAT_ID")
    else:
        alerter.alert("digest", f"сводка, возможно, не дошла ({outcome.description})")


def monthly_alerts(alerter: Alerter, outcome: SendOutcome) -> None:
    if outcome.status == "sent":
        alerter.resolve("monthly")
    elif outcome.status == "rejected":
        alerter.alert("monthly", f"Telegram не принял итоги месяца ({outcome.description}): отметка отменена, "
                                 "итоги уйдут в следующий прогон")
    else:
        alerter.alert("monthly", f"итоги месяца, возможно, не дошли ({outcome.description})")


# --- v1.1: weekly admin report of untracked venues seen in check-ins ---------

def _week_start(now: datetime, tz: ZoneInfo = YEREVAN) -> str:
    local = to_local(now, tz).date()
    return (local - timedelta(days=local.weekday())).isoformat()


def _discovery_period(config: Config, now: datetime) -> str:
    """The local date identifying the current report period: the day itself while the owner's
    temporary daily-cadence window (discovery_daily_until) is active, otherwise the Monday of the
    week -- compared against state.discovery.last_report_date to decide "already reported"."""
    tz = config.city.tz
    today = local_date(now, tz)
    if config.settings.discovery_daily_active(today):
        return today
    return _week_start(now, tz)


def _discovery_due(state: State, config: Config, now: datetime) -> bool:
    tz = config.city.tz
    local = to_local(now, tz)
    if config.settings.discovery_daily_active(local_date(now, tz)):
        due_since = datetime(local.year, local.month, local.day, DISCOVERY_HOUR, tzinfo=tz)
    else:
        monday = local.date() - timedelta(days=local.weekday())
        due_since = datetime(monday.year, monday.month, monday.day, DISCOVERY_HOUR, tzinfo=tz)
    if local < due_since:
        return False
    return state.discovery.last_report_date != _discovery_period(config, now)


def _checkins_ru(n: int) -> str:
    """Russian plural of "чекин": 1 чекин, 2-4 чекина, else чекинов (11-14 also чекинов)."""
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        form = "чекин"
    elif 2 <= n10 <= 4 and not (12 <= n100 <= 14):
        form = "чекина"
    else:
        form = "чекинов"
    return f"{n} {form}"


def build_discovery_report(state: State, config: Config, now: datetime) -> tuple[str, list[int]] | None:
    """Untracked venues (no place in places.yaml, enabled or disabled) with >= 3 check-ins in the last
    30 days, not reported before. Capped at DISCOVERY_MAX_VENUES lines and MAX_TEXT chars (Telegram's
    limit): venues left out of a capped message are NOT marked reported, so they are reconsidered
    (and may rank higher) next week.

    I-3: the project's scope is Yerevan, not Armenia -- a venue in another Armenian city (Gyumri, ...)
    is excluded here just like a foreign one, even though its country is also "Armenia" (M-1)."""
    reported = set(state.discovery.reported)
    candidates = []
    for vid_str, rec in state.venues.items():
        vid = int(vid_str)
        if vid in config.known_venue_ids or vid in reported or not is_target_city(rec.city, config.city, rec.country):
            continue
        recent = rec.recent_activity(now)
        if len(recent) >= DISCOVERY_MIN_CHECKINS:
            candidates.append((vid, rec, recent))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (-len(c[2]), c[1].name))
    header = "🍺 Новые места по чекинам (за 60 дней):"
    footer = "\nДобавить в список — напиши Claude."
    lines: list[str] = []
    included: list[int] = []
    for vid, rec, recent in candidates[:DISCOVERY_MAX_VENUES]:
        last = to_local(parse_iso(max(c["at"] for c in recent)), config.city.tz).strftime("%d.%m")
        line = f"• {html.escape(rec.name)} — {_checkins_ru(len(recent))}, последний {last} — {html.escape(rec.url)}"
        omitted = len(candidates) - len(lines) - 1
        tail = f"\n…и ещё {omitted}" if omitted else ""
        if len(header) + 1 + len("\n".join([*lines, line])) + len(tail) + len(footer) > MAX_TEXT:
            break
        lines.append(line)
        included.append(vid)
    omitted = len(candidates) - len(lines)
    tail = f"\n…и ещё {omitted}" if omitted else ""
    text = header + "\n" + "\n".join(lines) + tail + footer
    return text, included


def discovery_alerts(alerter: Alerter, outcome: SendOutcome) -> None:
    if outcome.status == "sent":
        alerter.resolve("discovery")
    else:
        alerter.alert("discovery", f"еженедельный отчёт о новых местах, возможно, не дошёл ({outcome.description})")


# --- reply tracking (getUpdates) and delete-if-unreplied ---------------------

def _is_target_chat(chat: Mapping, chat_id_env: str) -> bool:
    """Match an update's chat against TELEGRAM_CHAT_ID: the documented numeric id (compared as text,
    since Telegram's JSON int and the env string otherwise never compare equal), or -- the group is
    public, @yerevan_beer -- an "@username" form, matched against the chat's own username."""
    if str(chat.get("id")) == str(chat_id_env):
        return True
    username = chat.get("username")
    return bool(username) and str(chat_id_env).lstrip("@").lower() == str(username).lower()


def track_digest_replies(state: State, env: Mapping[str, str], deps: Deps) -> bool:
    """Poll getUpdates for replies to the currently tracked digest message (last_message_id), so a
    later delete-if-unreplied check knows whether to spare it. No webhook is configured: in privacy
    mode the bot still receives messages that reply to its own. Returns whether polling succeeded
    this run -- on any failure (network, HTTP, 429, 409 Conflict) tracking is skipped and the caller
    must treat the reply status as unknown (never delete on unknown). Telegram keeps updates for only
    ~24h, so a reply older than that is simply unseen -- an accepted limitation. Only ids are ever
    read from a message; text and sender fields are never stored (public repo)."""
    chat_id_env = env["TELEGRAM_CHAT_ID"]
    target_id = state.digest.last_message_id
    for _ in range(REPLY_POLL_MAX_PAGES):
        updates = deps.get_updates(env["TELEGRAM_BOT_TOKEN"], state.telegram_offset)
        if updates is None:
            return False
        if not updates:
            return True
        for update in updates:
            state.telegram_offset = update["update_id"] + 1
            message = update.get("message") or {}
            reply_to = message.get("reply_to_message")
            if (target_id is not None and reply_to is not None and reply_to.get("message_id") == target_id
                    and _is_target_chat(message.get("chat") or {}, chat_id_env)):
                state.digest.last_replied = True
    return True


# --- run ---------------------------------------------------------------------

def _save_push(repo: Path, state: State, deps: Deps, message: str, checkin_log: list | None = None) -> bool:
    """checkin_log (Phase 1), when given, is saved and committed together with state.json."""
    save_state(repo / STATE_FILE, state)
    paths = [STATE_FILE]
    if checkin_log is not None:
        save_checkin_log(repo / CHECKINS_FILE, checkin_log)
        paths.append(str(CHECKINS_FILE))
    try:
        return deps.push(repo, paths, message)
    except GitError:
        return False


def _fatal_untracked(repo: Path, text: str, send: Callable[[str], SendOutcome]) -> None:
    """Dedup a fatal alert when no state.json can be trusted (corrupt state.json, failed pull): the hash
    lives in an untracked marker file instead. Fine on a Mac; a fresh CI checkout starts without it."""
    path = repo / FATAL_FILE
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    prev = path.read_text(encoding="utf-8").strip() if path.exists() else None
    if prev != digest:
        send(html.escape(text))   # sent with parse_mode HTML
    path.write_text(digest + "\n", encoding="utf-8")


def _telegram_enabled(repo: Path) -> bool:
    """Read only city.telegram_enabled from places.yaml; defaults to True when missing or unreadable."""
    try:
        root = yaml.safe_load((repo / "places.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return True
    city = root.get("city") if isinstance(root, dict) else None
    if isinstance(city, dict) and city.get("telegram_enabled") is False:
        return False
    return True


def run(repo: Path, now: datetime, env: Mapping[str, str], deps: Deps, dry_run: bool = False,
        no_digest: bool = False) -> int:
    """0 done; 1 git pull/push failed (nothing sent); 2 cannot run (settings, config, state, corrections)."""
    telegram_enabled = _telegram_enabled(repo)
    needed = () if dry_run or not telegram_enabled else ADMIN_ENV_KEYS if no_digest else ENV_KEYS
    missing = [k for k in needed if not env.get(k)]
    if missing:
        print(f"не заданы переменные окружения: {', '.join(missing)}", file=sys.stderr)
        return 2

    def to_admin(text: str) -> SendOutcome:
        if not telegram_enabled:
            print(text, file=sys.stderr)
            return SendOutcome("sent")
        return deps.send(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_ADMIN_CHAT_ID"], text)

    def fatal(text: str, code: int, state: State | None = None) -> int:
        """Dedup once per series: with a loadable state use its own alerts (persisted, so it survives a
        fresh CI checkout); without one (corrupt state.json, or a failed pull) an untracked marker file."""
        print(text, file=sys.stderr)
        if not dry_run:
            if state is not None:
                alerter = Alerter(state)
                alerter.alert("fatal", text)
                alerter.flush(to_admin)
                _save_push(repo, state, deps, f"state {iso(now)}: авария")
            else:
                _fatal_untracked(repo, text, to_admin)
        return code

    if not dry_run:
        try:
            deps.pull(repo)
        except CheckoutError as e:   # not a clean main: nothing is fetched, saved or pushed
            return fatal(str(e), 2)
        except GitError as e:
            return fatal(f"git pull не прошёл: {e}", 1)
        telegram_enabled = telegram_enabled and _telegram_enabled(repo)
    try:   # first: a broken places.yaml or corrections.yaml then dedups its alert through state.alerts
        state = load_state(repo / STATE_FILE, now)
    except ValueError as e:
        return fatal(str(e), 2)
    try:
        config = load_config(repo / "places.yaml")
    except ConfigError as e:
        return fatal(str(e), 2, state)
    load = load_corrections(repo / "corrections.yaml", state.corrections_snapshot, set(config.places),
                            config.city.currency.decimals)
    if load.corrections is None:
        return fatal(load.errors[0], 2, state)
    corrections = load.corrections
    if load.raw is not None:
        state.corrections_snapshot = load.raw

    alerter = Alerter(state)
    alerter.resolve("fatal")   # reached the end of loading: the fatal series is over
    (repo / FATAL_FILE).unlink(missing_ok=True)
    apply_aliases(state, corrections.aliases)
    merge_places(state, {old: p.id for p in config.places.values() for old in p.merged_from})
    apply_same_as(state, corrections, now)   # v1.2 beer identity: manual override, wins over local/search
    match_shop_beers_locally(state, now)     # v1.2 beer identity: zero-page match, before search
    tz = config.city.tz
    stats_only: list[Checkin] = []
    # Allow the initial site-only baseline before the first daytime schedule.
    first_site_run = not config.city.telegram_enabled and state.untappd.last_attempt is None
    if not first_site_run and not UNTAPPD_HOURS[0] <= to_local(now, tz).time() < UNTAPPD_HOURS[1]:
        # a GitHub cron that fires hours late lands at night: it must not spend the day's Untappd budget
        untappd_results, client = [], None
    elif untappd_due(state.untappd, now, tz):
        untappd_results, client = collect_untappd(state, config, corrections, now, deps, alerter, stats_only=stats_only)
    elif dry_run and config.city.id == "yerevan":
        # A preview cannot save the evening slot or account for pages on the next runner.
        untappd_results, client = [], None
    else:   # Phase 2a: already collected today -- consider a small evening top-up instead
        # Another runner may start from the last successful push if saving tonight's results fails.
        # Claim the evening pass first, without persisting this run's other in-memory changes.
        if (config.city.id == "yerevan" and _topup_due(state.untappd, now, tz)
                and to_local(now, tz).time() >= YEREVAN_TOPUP_START
                and state.untappd.pages_today < config.settings.effective_daily_pages(local_date(now, tz))):
            reserved = load_state(repo / STATE_FILE, now)
            reserved.untappd.topup_date = local_date(now, tz)
            if not _save_push(repo, reserved, deps, f"reserve evening pass {reserved.untappd.topup_date}"):
                return 1
        untappd_results, client = collect_untappd_topup(state, config, corrections, now, deps, alerter,
                                                      stats_only=stats_only)
    results = [*untappd_results, *collect_shops(state, config, corrections, now, deps.http),
               manual_result(corrections, config, now)]
    # Phase 1: the check-in log (data/checkins.json) -- local-city venues only (our places, plus any
    # discovered venue the city check has confirmed is in the configured country), opted-out usernames purged.
    # Non-essential to the core run: a load/merge failure alerts and leaves the file untouched (never
    # overwritten with an empty result) rather than risk losing the accumulated log.
    local_venue_ids = config.known_venue_ids | {
        int(vid) for vid, rec in state.venues.items() if rec.country == config.city.country
        and (config.city.id == "yerevan" or is_target_city(rec.city, config.city, rec.country))}
    checkin_log = None
    try:
        previous = load_checkin_log(repo / CHECKINS_FILE)
        known = {e.id for e in previous}
        # Prefer existing records and the normal feed over a duplicate from a compact list.
        rows = [c for c in stats_only if c.checkin_id not in known]
        rows.extend(c for r in results for c in r.checkins)
        if config.city.id == "yerevan":
            rows = _verified_observations(state, config, rows, now)
        else:
            rows = resolve_fallback_authors(rows, {c.checkin_id for c in rows}, state.excluded_checkins)
        checkin_log = record_checkins(previous, rows, local_venue_ids, corrections.hide_users, now, tz=tz,
                                      excluded=state.excluded_checkins if config.city.id == "yerevan" else None)
    except Exception as e:
        alerter.alert("checkins:load", f"data/checkins.json не читается: {type(e).__name__}: {e}",
                      dedupe_by_key=True)
    else:
        alerter.resolve("checkins:load")
    # Keep the city of a confirmed venue while its check-ins can still contribute to the year.
    logged_venues = {entry.venue_id for entry in checkin_log or []}
    bar_only, bar_beers, attributed, bar_venues = {}, {}, frozenset(), frozenset()
    bar_since = None
    if config.city.id == "yerevan":
        local = to_local(now, tz)
        year = local.year - 1 if local.month == 1 else local.year
        bar_since = min(now - timedelta(days=LOG_KEEP_DAYS), datetime(year, 1, 1, tzinfo=tz))
        bar_venues = frozenset(_city_ids(state, config))
        if checkin_log is not None:
            cutoff = local_date(bar_since, tz)
            state.excluded_checkins = {k: day for k, day in state.excluded_checkins.items() if day >= cutoff}
            excluded_ids = {c.checkin_id for c in rows if checkin_fingerprint(c.checkin_id) in state.excluded_checkins}
            if state.excluded_checkins:
                excluded_ids.update(r["id"] for v in state.venues.values() for r in v.checkins
                                    if r.get("bar_only") and checkin_fingerprint(r["id"]) in state.excluded_checkins)
            attributed = frozenset(known | {e.id for e in checkin_log} | excluded_ids)
            # Remember the number, not the author, while a new venue is waiting for its city check.
            bar_only = {(c.venue_id, c.checkin_id): c.created_at for c in rows
                        if not c.from_beer_page and not c.author_conflict and c.venue_id is not None
                        and not c.at_home and c.checkin_id not in attributed
                        and c.exact_time and c.created_at <= now}
            bar_beers = {(c.venue_id, c.checkin_id): c.beer_id for c in rows
                         if (c.venue_id, c.checkin_id) in bar_only and c.exact_time}
    activity = []
    if stats_only and checkin_log is not None:
        # Keep only accepted IDs/times for the next activity ranking. Never merge as a beer source.
        accepted = {(e.id, e.venue_id, e.username, e.time) for e in checkin_log}
        activity = checkins_to_venue_checkins([
            c for c in stats_only if not c.from_beer_page and c.venue_id in config.known_venue_ids and (
                (c.venue_id, c.checkin_id) in bar_only or
                (c.checkin_id, c.venue_id, c.username, iso(c.created_at)) in accepted)])
    record_venues(state, results, now, config.known_venue_ids | logged_venues, extra_activity=activity,
                  bar_only=bar_only, bar_beers=bar_beers, attributed=attributed, bar_since=bar_since,
                  bar_venues=bar_venues)
    outcome = merge_results(state, results, config, corrections, now)
    apply_shop_matches(state)   # v1.1 §3: overlay this run's (or an earlier) Untappd match onto shop rows
    apply_known_beer_info(state)   # hand-entered beers borrow label/rating from the same beer elsewhere
    apply_untappd_country(state)   # Untappd's country (beer page / same brewery) beats a shop's own
    prune(state, now)
    update_alerts(alerter, state, outcome, client, load.errors)
    review_year = None
    if checkin_log is not None:   # Phase 3: also non-essential -- an alert, never a broken run
        try:
            stats = build_stats_data(state, config, checkin_log, now)
            write_stats_data(repo / STATS_DATA, stats)
            review_year = (stats.get("year") or {}).get("year")
        except Exception as e:
            alerter.alert("stats:build", f"не удалось собрать site/stats.json: {type(e).__name__}: {e}",
                          dedupe_by_key=True)
        else:
            alerter.resolve("stats:build")
    site_data = build_site_data(state, config, now, review_year=review_year, corrections=corrections)
    write_site_data(repo / SITE_DATA, site_data)

    polled_ok = True   # getUpdates outcome this run; False (a failure) blocks deletion below regardless of replies
    if not dry_run and not no_digest and telegram_enabled:
        polled_ok = track_digest_replies(state, env, deps)

    drop_stale_events(state, now, tz)
    digest = None
    if telegram_enabled and not no_digest and (dry_run or is_due(state, config.settings, now, tz)):
        digest = build_digest(state, config, config.settings, now, tz)
    if telegram_enabled and no_digest and not dry_run and is_due(state, config.settings, now, tz):
        # `send-digest` announces these rows after the deploy: the site shows them as new already
        announced = copy.deepcopy(state)
        preview = build_digest(announced, config, config.settings, now, tz)
        if preview:
            mark_sent(announced, preview, now, tz)
            write_site_data(repo / SITE_DATA, build_site_data(announced, config, now, review_year=review_year, corrections=corrections))
    if dry_run:   # the digest that would go out now, ignoring the time gate; nothing saved or sent
        print(digest.html if digest else "нет сводки")
        month = month_pending(state, now, tz) if telegram_enabled else None
        monthly = build_monthly(state, config, checkin_log or [], month) if month else None
        if monthly:
            print(f"\n{monthly}")
        text = alerter.pending_text()
        if text:
            print(text)
        print(json.dumps(site_data, ensure_ascii=False))
        return 0

    discovery_msg = None
    if telegram_enabled and _discovery_due(state, config, now):
        built = build_discovery_report(state, config, now)
        if built is not None:
            discovery_msg, venue_ids = built
            state.discovery.reported.extend(venue_ids)
        state.discovery.last_report_date = _discovery_period(config, now)

    # Spec §7: the sent mark is pushed before sending, so a failed push sends nothing.
    mark = mark_sent(state, digest, now, tz) if digest else None
    if not _save_push(repo, state, deps, f"state {iso(now)}", checkin_log):
        return 1
    pushed = state.to_dict()
    # The discovery report's own bookkeeping (reported ids, last_report_date) was pushed above already,
    # with no rollback on a failed send (unlike the digest mark below): the report is a small addition
    # to the admin, not a public announcement, so re-sending it next run if it did not arrive is fine,
    # and it must not depend on -- or be skipped by -- the digest branch below (its own rollback and
    # possible early "push failed" return must not silently drop the report).
    if discovery_msg:
        discovery_alerts(alerter, to_admin(discovery_msg))
    if digest:
        pushed = _announce(repo, state, digest, mark, env, deps, alerter, polled_ok, pushed, now)
        if pushed is None:
            return 1
        # the marks are settled now: rebuild so the rows just announced carry 🆕/⭐
        write_site_data(repo / SITE_DATA, build_site_data(state, config, now, review_year=review_year, corrections=corrections))
    return _finish(repo, state, deps, alerter, to_admin, pushed, now)


def _announce(repo: Path, state: State, digest: Digest, mark: SentMark, env: Mapping[str, str], deps: Deps,
              alerter: Alerter, polled_ok: bool, pushed: dict, now: datetime) -> dict | None:
    """Send a digest whose mark is already pushed; settle the outcome in `state` (rollback if rejected,
    else remember the message and delete the unreplied previous one). Returns the state as last pushed
    (`pushed`, or the rolled-back state), or None when the rollback push failed."""
    chat = env["TELEGRAM_ADMIN_CHAT_ID"] if digest.to_admin else env["TELEGRAM_CHAT_ID"]
    sent = deps.send(env["TELEGRAM_BOT_TOKEN"], chat, digest.html, button=(BUTTON_TEXT, env["SITE_URL"]))
    if sent.status == "rejected":   # surely not delivered: undo the mark (spec §7 step 4)
        rollback(state, mark)
        if not _save_push(repo, state, deps, f"state {iso(now)}: сводка не принята, отметка отменена"):
            return None
        pushed = state.to_dict()
    elif sent.status == "sent":   # remembered so `edit-last-digest` can find and edit this message later
        prev = mark.digest   # the digest record as it stood before this run's mark_sent (spec: owner's
                             # decision -- replace the group's previous digest, unless someone replied)
        if (polled_ok and not digest.to_admin and not prev.last_to_admin and prev.last_message_id is not None
                and prev.last_message_id != sent.message_id and not prev.last_replied
                and prev.last_sent_at is not None
                and age_days(parse_iso(prev.last_sent_at), now) * 24 < DELETE_WINDOW_HOURS):
            deleted = deps.delete_message(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], prev.last_message_id)
            if deleted.status != "sent":
                print(f"не удалось удалить прошлую сводку: {deleted.description}", file=sys.stderr)
        state.digest.last_message_id = sent.message_id
        state.digest.last_to_admin = digest.to_admin
        state.digest.last_replied = False
    digest_alerts(alerter, sent)
    return pushed


def _finish(repo: Path, state: State, deps: Deps, alerter: Alerter, to_admin: Callable[[str], SendOutcome],
            pushed: dict, now: datetime) -> int:
    """Flush the admin alerts and push what changed since `pushed`; the exit code of a run."""
    alert_outcome = alerter.flush(to_admin)
    # alert hashes changed after the last push: push them too
    if state.to_dict() != pushed and not _save_push(repo, state, deps, f"state {iso(now)}: предупреждения"):
        return 1
    # an admin alert that surely or possibly did not arrive: fail the job so GitHub emails
    return 1 if alert_outcome is not None and alert_outcome.status != "sent" else 0


def _send_monthly(repo: Path, state: State, deps: Deps, env: Mapping[str, str], alerter: Alerter, month: str,
                  text: str, to_admin: bool, now: datetime) -> dict | None:
    """The «итоги месяца» message, own sent mark (pushed before sending, undone if Telegram rejects it).
    Returns the state as last pushed, or None when a push failed."""
    before = state.monthly_last
    state.monthly_last = month
    if not _save_push(repo, state, deps, f"state {iso(now)}: итоги месяца"):
        return None
    pushed = state.to_dict()
    chat = env["TELEGRAM_ADMIN_CHAT_ID"] if to_admin else env["TELEGRAM_CHAT_ID"]
    sent = deps.send(env["TELEGRAM_BOT_TOKEN"], chat, text,
                     button=(MONTHLY_BUTTON, env["SITE_URL"].rstrip("/") + "/stats.html"))
    if sent.status == "rejected":
        state.monthly_last = before
        if not _save_push(repo, state, deps, f"state {iso(now)}: итоги месяца не приняты, отметка отменена"):
            return None
        pushed = state.to_dict()
    monthly_alerts(alerter, sent)
    return pushed


def send_digest(repo: Path, now: datetime, env: Mapping[str, str], deps: Deps) -> int:
    """CLI: the digest half of a run, for after the site is deployed (`run --no-digest` came first): reply
    tracking, the due check, the sent mark, the send, deleting the unreplied previous digest.
    0 done (or nothing due); 1 git failed / an admin alert did not arrive; 2 cannot run."""
    if not _telegram_enabled(repo):
        return 0
    missing = [k for k in ENV_KEYS if not env.get(k)]
    if missing:
        print(f"не заданы переменные окружения: {', '.join(missing)}", file=sys.stderr)
        return 2
    try:
        deps.pull(repo)
        state = load_state(repo / STATE_FILE, now)
        config = load_config(repo / "places.yaml")
    except GitError as e:
        print(f"git pull не прошёл: {e}", file=sys.stderr)
        return 1
    except (ValueError, ConfigError) as e:
        print(str(e), file=sys.stderr)
        return 2

    if not config.city.telegram_enabled:
        return 0

    def to_admin(text: str) -> SendOutcome:
        return deps.send(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_ADMIN_CHAT_ID"], text)

    tz = config.city.tz
    alerter = Alerter(state)
    polled_ok = track_digest_replies(state, env, deps)
    drop_stale_events(state, now, tz)
    digest = build_digest(state, config, config.settings, now, tz) if is_due(state, config.settings, now, tz) else None
    month = monthly_due(state, now, tz)
    monthly = None
    if month:
        try:
            monthly = build_monthly(state, config, load_checkin_log(repo / CHECKINS_FILE), month)
        except Exception as e:   # non-essential: the daily digest must not depend on it
            print(f"итоги месяца не собраны: {type(e).__name__}: {e}", file=sys.stderr)
    monthly_to_admin = state.digest.sent_count < config.settings.preview_digests   # same preview rule as the digest
    mark = mark_sent(state, digest, now, tz) if digest else None
    if not _save_push(repo, state, deps, f"state {iso(now)}: сводка"):   # the mark is pushed before sending
        return 1
    pushed = state.to_dict()
    if digest:
        pushed = _announce(repo, state, digest, mark, env, deps, alerter, polled_ok, pushed, now)
        if pushed is None:
            return 1
    if monthly:   # right after the daily digest, as its own message
        pushed = _send_monthly(repo, state, deps, env, alerter, month, monthly, monthly_to_admin, now)
        if pushed is None:
            return 1
    return _finish(repo, state, deps, alerter, to_admin, pushed, now)


# --- edit-last-digest: edit an already-sent digest message in place, no new message -----------

def _rebuild_last_digest(state: State, config: Config, last_sent_at: str) -> Digest | None:
    """Rebuild the digest last sent at `last_sent_at`: on a copy of state, exactly the pairs and
    brewery_new records notified at that moment become pending again (notified_at None), and every
    other currently-pending record (a real event from a later run) is suppressed so it cannot leak
    into the rebuild. `now=parse_iso(last_sent_at)` keeps the header's date the original send day."""
    copy_state = copy.deepcopy(state)
    for pairs in copy_state.pairs.values():
        for rec in pairs.values():
            if rec.notified_at == last_sent_at:
                rec.notified_at = None
            elif rec.notified_at is None:
                rec.notified_at = "suppressed"
    for rec in copy_state.brewery_new.values():
        if rec.notified_at == last_sent_at:
            rec.notified_at = None
        elif rec.notified_at is None:
            rec.notified_at = "suppressed"
    return build_digest(copy_state, config, config.settings, now=parse_iso(last_sent_at))


def edit_last_digest(repo: Path, message_id: int | None, env: Mapping[str, str],
                     edit: Callable[..., SendOutcome] = edit_message) -> int:
    """CLI: edit today's already-sent digest message in place to the current text format -- no new
    message, no notification. Read-only: never writes state.json, never commits.
    0 done (edit accepted); 1 the edit was rejected or its outcome is unknown; 2 cannot run."""
    if not _telegram_enabled(repo):
        return 2
    missing = [k for k in ENV_KEYS if not env.get(k)]
    if missing:
        print(f"не заданы переменные окружения: {', '.join(missing)}", file=sys.stderr)
        return 2
    try:
        config = load_config(repo / "places.yaml")
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 2
    try:
        state = load_state(repo / STATE_FILE, utcnow())
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2

    if message_id is not None and message_id <= 0:
        print("--message-id должен быть положительным числом", file=sys.stderr)
        return 2
    msg_id = message_id if message_id is not None else state.digest.last_message_id
    if msg_id is None:
        print("нет номера сообщения: укажите --message-id или дождитесь новой сводки", file=sys.stderr)
        return 2

    last_sent_at = state.digest.last_sent_at
    digest = _rebuild_last_digest(state, config, last_sent_at) if last_sent_at else None
    if digest is None:
        print("нет последней сводки для правки", file=sys.stderr)
        return 2

    chat = env["TELEGRAM_ADMIN_CHAT_ID"] if state.digest.last_to_admin else env["TELEGRAM_CHAT_ID"]
    outcome = edit(env["TELEGRAM_BOT_TOKEN"], chat, msg_id, digest.html, button=(BUTTON_TEXT, env["SITE_URL"]))
    status = f"правка сводки: {outcome.status}"
    print(f"{status} ({outcome.description})" if outcome.description else status)
    return 0 if outcome.status == "sent" else 1


def monthly_preview(repo: Path, month: str | None) -> int:
    """CLI: print the «итоги месяца» HTML for `month` (default: the previous month). Read-only."""
    month = month or previous_month(utcnow())
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        print("--month должен быть вида YYYY-MM", file=sys.stderr)
        return 2
    try:
        config = load_config(repo / "places.yaml")
        state = load_state(repo / STATE_FILE, utcnow())
        text = build_monthly(state, config, load_checkin_log(repo / CHECKINS_FILE), month)
    except (ValueError, ConfigError) as e:
        print(str(e), file=sys.stderr)
        return 2
    print(text or f"нет чекинов за {month}")
    return 0


def yearly_preview(repo: Path, year: int | None) -> int:
    """CLI: print the «итоги года» HTML for `year` (default: current year, or previous year in January). Read-only."""
    try:
        now = utcnow()
        config = load_config(repo / "places.yaml")
        state = load_state(repo / STATE_FILE, now)
        local_now = to_local(now, config.city.tz)
        target_year = year if year is not None else (local_now.year - 1 if local_now.month == 1 else local_now.year)
        text = build_yearly(state, config, load_checkin_log(repo / CHECKINS_FILE), target_year)
    except (ValueError, ConfigError) as e:
        print(str(e), file=sys.stderr)
        return 2
    print(text or f"нет чекинов за {target_year}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m taps")
    commands = parser.add_subparsers(dest="command", required=True)
    cmd = commands.add_parser("run", help="один прогон: сбор, сайт, сводка")
    cmd.add_argument("--dry-run", action="store_true", help="ничего не отправлять и не коммитить")
    cmd.add_argument("--no-digest", action="store_true", help="не слать сводку (её шлёт send-digest)")
    cmd.add_argument("--repo", type=Path, default=Path("."), help="папка репозитория")
    send_cmd = commands.add_parser("send-digest", help="послать сводку, если пора (после публикации сайта)")
    send_cmd.add_argument("--repo", type=Path, default=Path("."), help="папка репозитория")
    edit_cmd = commands.add_parser("edit-last-digest", help="править в чате последнюю уже отправленную сводку")
    edit_cmd.add_argument("--message-id", type=int, default=None,
                          help="номер сообщения (иначе последнее отправленное)")
    edit_cmd.add_argument("--repo", type=Path, default=Path("."), help="папка репозитория")
    preview_cmd = commands.add_parser("monthly-preview", help="показать итоги месяца, ничего не отправляя")
    preview_cmd.add_argument("--month", default=None, help="месяц YYYY-MM (иначе прошлый)")
    preview_cmd.add_argument("--repo", type=Path, default=Path("."), help="папка репозитория")
    year_cmd = commands.add_parser("yearly-preview", help="показать итоги года, ничего не отправляя")
    year_cmd.add_argument("--year", type=int, default=None, help="год YYYY (иначе текущий, в январе прошлый)")
    year_cmd.add_argument("--repo", type=Path, default=Path("."), help="папка репозитория")
    args = parser.parse_args(argv)
    if args.command == "run":
        return run(args.repo, utcnow(), os.environ, Deps(), dry_run=args.dry_run, no_digest=args.no_digest)
    if args.command == "send-digest":
        return send_digest(args.repo, utcnow(), os.environ, Deps())
    if args.command == "monthly-preview":
        return monthly_preview(args.repo, args.month)
    if args.command == "yearly-preview":
        return yearly_preview(args.repo, args.year)
    return edit_last_digest(args.repo, args.message_id, os.environ)
