"""Merge source results into state: pairs, events and silent baselines (spec §6)."""
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime

from taps.breaker import evaluate, result_keys
from taps.config import Config, Place
from taps.corrections import Corrections
from taps.model import SOURCE_KINDS, Serving, Sighting, SourceResult, strip_color, u_key, untappd_n_key, with_servings
from taps.shop_filter import classify
from taps.state import BeerRec, BreweryNewRec, PairRec, SourceRec, State, resolve_alias
from taps.timeutil import age_days, iso, parse_iso, to_local

CHECKIN_EVENT_DAYS = 7     # older check-ins are stored silently
CHECKIN_KEEP_DAYS = 21     # older check-ins are ignored
MANUAL_EVENT_DAYS = 3      # older manual entries are stored silently
TRIP_REASONS = ("shrink", "mass_new", "list_mass_new")   # breaker trips; any other discard is a failure
INFO_FIELDS = ("title", "name", "brewery", "style", "abv", "ibu", "rating", "price_amd", "volume_ml", "container",
               "url", "shop_url", "logo", "country", "country_checked", "menu_id", "shop_item_id", "manual_id",
               "manual_by", "manual_date")
SERVING_FIELDS = ("container", "price_amd", "volume_ml")   # the first serving, as single-serving readers see it
ITEM_BASE_FIELDS = ("title", "name", "url", "shop_url", "logo", "shop_item_id")   # which shop item a pair is shown as
# what a pair remembers of each of its shop items (info["items"]): Beer City reads volume and container from a product
# page only once, so a later run's bare sighting of a known item must not lose them
BREWERY_INFO_FIELDS = ("name", "brewery", "style", "abv", "url")
CHECKIN_BACKFILL_FIELDS = ("style", "abv", "ibu", "rating")   # filled from a menu pair when the check-in lacks them
# Who may rewrite a pair's display fields: menus and shops over check-ins over manual entries.
KIND_RANK = {"manual": 0, "checkin": 1}


@dataclass
class MergeOutcome:
    events: list[tuple[str, str]] = field(default_factory=list)       # (place_id, beer_key) new pending events
    brewery_events: list[str] = field(default_factory=list)           # beer_keys added to state.brewery_new
    failed: list[tuple[str, str]] = field(default_factory=list)       # (source_key, error)
    tripped: list[tuple[str, str]] = field(default_factory=list)      # (source_key, reason)
    accepted: list[str] = field(default_factory=list)                 # source keys accepted after repeated trips
    ok: list[str] = field(default_factory=list)                       # source keys merged (merge or baseline)


def merge_results(state: State, results: Sequence[SourceResult], config: Config, corrections: Corrections,
                  now: datetime) -> MergeOutcome:
    merger = _Merger(state, config, corrections, now)
    merger.apply_hide()
    for result in results:
        if result.ok and result.source == "untappd_menu":
            # A vanished selector can otherwise look like a successful single-tab read.
            previous = state.sources.get(result.key)
            tabs = set(result.menu_tab_updates)
            if config.city.id != "valencia":
                tabs.update(s.menu_id for s in result.sightings if s.menu_id)
            if not result.full or (previous and set(previous.seen_menu_ids) - tabs):
                result = replace(result, ok=False, error="incomplete")
        verdict = evaluate(result, state, now)
        if verdict.action == "discard":
            target = merger.out.tripped if verdict.reason in TRIP_REASONS else merger.out.failed
            target.append((result.key, verdict.reason))
            continue
        merger.merge(result, baseline=verdict.action == "baseline")
        if verdict.reason == "accepted":
            merger.out.accepted.append(result.key)
        merger.out.ok.append(result.key)
    merger.reconcile_manual()
    return merger.out


def _rank(kind: str | None) -> int:
    return KIND_RANK.get(kind, 2)


def _set_list(info: dict, name: str, values: list) -> None:
    """A list a source sends whole: a value that left it is gone."""
    if values:
        info[name] = values
    else:
        info.pop(name, None)


def _set_servings(info: dict, s: Sighting) -> None:
    rows = [asdict(serving) for serving in s.servings]
    for row in rows:
        if not row["shop_url"]:
            del row["shop_url"]
    _set_list(info, "servings", rows)


def _refresh_board_servings(rec: PairRec, s: Sighting) -> None:
    """A check-in owns the pair but brings no serving data, so a hand-entered board that lists several servings
    (or did until now) keeps supplying them. A board with a single serving leaves the pair as it was."""
    if s.servings or rec.info.get("servings"):
        rec.info.update({f: getattr(s, f) for f in SERVING_FIELDS if getattr(s, f) is not None})
        _set_servings(rec.info, s)


def _drop(rec: PairRec) -> None:
    """Hidden or filtered: not shown on the site and never an event, even after the hide is lifted."""
    rec.info["hidden"] = True
    rec.info.pop("menu_changes", None)
    if rec.notified_at is None:
        rec.notified_at = "suppressed"


class _Merger:
    def __init__(self, state: State, config: Config, corrections: Corrections, now: datetime):
        self.state, self.config, self.corrections, self.now = state, config, corrections, now
        self.stamp = iso(now)
        self.out = MergeOutcome()
        # ⭐ compares with the beers known before this call: their keys and the n-keys of Untappd beers
        self.known = set(state.beers) | {b.n_key for b in state.beers.values() if b.n_key}
        # a place stays new until each of its own sources had a first successful run
        self.new_places = {
            p.id for p in config.places.values()
            if any(k not in state.sources or not state.sources[k].baseline_done for k in p.source_keys())
        }
        self.hidden = {(p, resolve_alias(k, corrections.aliases)) for p, k in corrections.hide}
        self._manual_touched: set[tuple[str, str]] | None = None

    def reconcile_manual(self) -> None:
        """Manual entries cover every place at once: a pair not in this run's result is no longer reported."""
        if self._manual_touched is None:
            return
        touched = self._manual_touched
        for place_id, pairs in self.state.pairs.items():
            for key, pair in pairs.items():
                if pair.info.get("source") != "manual":
                    continue
                pair.last_in_result = (place_id, key) in touched
                if not pair.last_in_result and pair.event_at is not None and pair.notified_at is None:
                    pair.notified_at = "suppressed"

    def apply_hide(self) -> None:
        """A hide works at once, also for pairs whose source is not fetched in this run."""
        for place_id, key in self.hidden:
            rec = self.state.pair(place_id, key)
            if rec is not None:
                _drop(rec)

    def merge(self, result: SourceResult, baseline: bool) -> None:
        rec = self.state.source(result.key)
        previous_read_at = rec.last_ok   # before this merge overwrites it below
        if result.source == "untappd_brewery_list":
            self._brewery_list(result, rec, baseline)
        elif result.source == "untappd_menu" and result.place_id in self.config.places:
            self._menu(result, rec, baseline)
        else:
            self._sightings(result, rec, baseline)
        if SOURCE_KINDS.get(result.source) == "checkin" and result.checkins:
            self._update_checkin_schedule(rec, result.checkins, previous_read_at)
        rec.baseline_done, rec.last_ok, rec.fail_streak, rec.last_error = True, self.stamp, 0, None
        if result.full:
            rec.last_count = len(result_keys(result))
            rec.last_full = self.stamp
        tabs = {s.menu_id for s in result.sightings if s.menu_id}
        if self.config.city.id == "valencia":
            tabs.update(result.menu_tab_updates)
        rec.seen_menu_ids = sorted(tabs)
        rec.menu_updated_at = iso(result.menu_updated_at) if result.menu_updated_at else None

    def _menu(self, result: SourceResult, rec: SourceRec, baseline: bool) -> None:
        """Diff actual menu membership, independent of check-in ownership and digest events."""
        place = self.config.places[result.place_id]
        pairs = self.state.pairs.get(place.id, {})
        previous = {k for k, p in pairs.items() if p.last_in_result and p.info.get("source") == result.source}
        hidden = {k for k, p in pairs.items() if p.info.get("hidden")}
        tabs = set(result.menu_tab_updates) | {s.menu_id for s in result.sightings if s.menu_id}
        comparable = (not baseline and place.kind != "shop" and rec.last_full and rec.last_full == rec.last_ok
                      and parse_iso(rec.last_full) < self.now and len(previous) == rec.last_count > 0
                      and tabs == set(rec.seen_menu_ids))
        self._sightings(result, rec, baseline)
        today = to_local(self.now, self.config.city.tz).date()
        for key, pair in pairs.items():
            info = pair.info
            changes = [c for c in info.get("menu_changes", ()) if 0 <= (today - date.fromisoformat(c["date"])).days < 7]
            listed = pair.last_in_result and info.get("source") == result.source
            if (comparable and listed != (key in previous) and key not in hidden
                    and not info.get("hidden") and info.get("name")):
                changes.append(dict(name=info["name"], date=today.isoformat(), kind="added" if listed else "removed"))
            _set_list(info, "menu_changes", changes)

    def _update_checkin_schedule(self, rec: SourceRec, checkins: Sequence, previous_read_at: str | None) -> None:
        """Phase 2 budget-aware coverage, per check-in source (spec):
        overflow -- the oldest check-in currently on the page is newer than the page's own previous
        read, meaning more than the ~25 shown may have arrived since (a possible gap: run.py's evening
        top-up target); quiet -- the newest check-in id is unchanged since the last read (run.py reads
        a quiet source only every second day once this has held for long enough)."""
        newest_id = max(c.checkin_id for c in checkins)
        oldest_at = min(c.created_at for c in checkins)
        rec.checkin_overflow = previous_read_at is not None and oldest_at > parse_iso(previous_read_at)
        if newest_id != rec.last_checkin_id:
            rec.last_checkin_id = newest_id
            rec.quiet_since = None
        elif rec.quiet_since is None:
            rec.quiet_since = self.stamp

    def _sightings(self, result: SourceResult, rec: SourceRec, baseline: bool) -> None:
        tabs = set(rec.seen_menu_ids)   # menu tabs of the previous successful run
        touched: set[tuple[str, str]] = set()
        # a partial Beer City run only scouts for new arrivals: items already known keep their stored data,
        # except one whose product page was just read to backfill its country (country_checked)
        partial_shop = result.source == "beercity" and not result.full
        known_items = set(self.state.shop_items.get(result.place_id, {})) if partial_shop else set()
        def trusted(s: Sighting) -> bool:   # a partial Beer City run re-trusts only new items and country backfills
            return not (partial_shop and s.shop_item_id in known_items and not s.country_checked)

        for s, key, table, base in self._per_beer(result.sightings, partial_shop, trusted):
            place = self.config.places.get(s.place_id)
            if place is None:
                continue
            if self._ignored_checkin(s, place, key):
                continue
            silent = (baseline
                      or (s.menu_id is not None and s.menu_id not in tabs)
                      or (place.id in self.new_places and s.source not in place.sources and s.kind != "manual"))
            if partial_shop:
                old = self.state.pair(place.id, key)
                if old and (not old.last_in_result or old.in_stock is False):
                    old.info["partial_only"] = True
            self._pair(s, place, key, silent, first=(place.id, key) not in touched, refresh=trusted(s),
                       table=table, base=base)
            touched.add((place.id, key))
        if result.source == "manual":
            self._manual_touched = touched
        elif result.full and result.place_id is not None:
            for key, pair in self.state.pairs.get(result.place_id, {}).items():
                if pair.info.get("source") == result.source:
                    if result.source == "beercity":
                        pair.info.pop("partial_only", None)
                    present = (result.place_id, key) in touched
                    if result.source == "untappd_menu" and not present:
                        self._remove_from_menu(pair, result, rec.last_ok)
                    pair.last_in_result = present

    def _remove_from_menu(self, pair: PairRec, result: SourceResult, last_ok: str | None) -> None:
        if pair.event_at is not None and pair.notified_at is None:
            pair.notified_at = "suppressed"
        if "menu_removed_at" in pair.info:
            return
        if not pair.last_in_result and last_ok:
            # Older state already confirmed absence but did not store the first removal.
            pair.info["menu_removed_at"] = last_ok
            return
        # Never borrow the most recent timestamp of an unrelated tab. A missing
        # or ambiguous origin leaves only the current successful read as evidence.
        changed = result.menu_updated_at
        if result.menu_tab_updates or pair.info.get("menu_id"):
            tab = pair.info.get("menu_id") if pair.info.get("menu_updated_at") else None
            changed = result.menu_tab_updates.get(tab)
        if not changed or not parse_iso(pair.last_seen) < changed <= self.now:
            changed = self.now
        pair.info["menu_removed_at"] = iso(changed)

    def _per_beer(self, sightings: list[Sighting], partial: bool,
                  trusted: Callable[[Sighting], bool]) -> list[tuple[Sighting, str, dict | None, bool]]:
        """(sighting, beer key, item table, shows the first serving's item) in order. The shop items of one beer
        key become one sighting (a partial run sees them one at a time): see _merge_items."""
        groups: dict[object, tuple[str, list[Sighting]]] = {}
        for i, s in enumerate(sightings):
            key = self._key(s)
            shop = s.kind == "shop" and s.shop_item_id is not None
            groups.setdefault((s.place_id, key) if shop and not partial else i, (key, []))[1].append(s)
        return [self._merge_items(items, key, partial) if items[0].shop_item_id is not None and items[0].kind == "shop"
                and trusted(items[0]) else (items[0], key, None, True) for key, items in groups.values()]

    def _item_table(self, place_id: str, key: str) -> dict[str, dict]:
        """Per shop item of the pair: container, volume, price and stock. A pair from before the table has one item's
        data in its own fields."""
        rec = self.state.pairs.get(place_id, {}).get(key)
        if rec is None:
            return {}
        if "items" in rec.info:
            return rec.info["items"]
        item_id = rec.info.get("shop_item_id")
        single = sum(1 for k in self.state.shop_items.get(place_id, {}).values() if k == key) == 1
        if not (item_id and single):
            return {}
        return {item_id: {**{f: rec.info.get(f) for f in SERVING_FIELDS}, "in_stock": rec.in_stock}}

    def _merge_items(self, items: list[Sighting], key: str, partial: bool) -> tuple[Sighting, str, dict, bool]:
        """One sighting for the shop items sold under one beer key (a keg and a bottle, two packs). Each item keeps its
        own container, volume and price (a bare sighting of a known item brings the stored ones back); the servings
        are the in-stock items, smallest first, and the first serving's item gives the product link, name and
        photo. A full run lists every item there is; a partial one only adds what it saw to the table."""
        old = self._item_table(items[0].place_id, key)
        table = dict(old) if partial else {}
        for s in items:
            prev = old.get(s.shop_item_id, {})
            known = {f: getattr(s, f) if getattr(s, f) is not None else prev.get(f) for f in SERVING_FIELDS}
            if s.source in ("cervezasonline", "estucerveza"):
                # Spanish feeds describe the current package on every full listing.
                known = {f: getattr(s, f) for f in SERVING_FIELDS}
                known["shop_url"] = s.shop_url
            if s.price_amd is None and known["price_amd"] is not None:
                # A carried price has no confirmation in this catalogue.
                known["unverified_price"] = True
            table[s.shop_item_id] = {**known, "in_stock": s.in_stock}
        live = {i: e for i, e in table.items() if e["in_stock"]} or table
        order = sorted(live, key=lambda i: (live[i]["volume_ml"] is None, live[i]["volume_ml"] or 0,
                                            live[i]["price_amd"] is None, live[i]["price_amd"] or 0))
        by_id = {s.shop_item_id: s for s in items}
        base = by_id.get(order[0], items[0])
        flags = [s.in_stock for s in items if s.in_stock is not None]
        fill = {f: next((getattr(s, f) for s in [base, *items] if getattr(s, f) is not None), None)
                for f in ("brewery", "abv", "country")}
        merged = replace(base, in_stock=any(flags) if flags else None, **fill,
                         country_checked=True if any(s.country_checked for s in items) else base.country_checked)
        servings = [Serving(live[i]["container"], live[i]["price_amd"], live[i]["volume_ml"],
                            live[i].get("shop_url")) for i in order]
        return with_servings(merged, servings), key, table, order[0] in by_id

    def _ignored_checkin(self, s: Sighting, place: Place, key: str) -> bool:
        """A check-in is ignored when poured at home or too old to matter, or -- per beer, at a place
        with an authoritative (native Untappd) menu (spec §6) -- when it is a beer the place's current
        menu already lists: such a check-in merges into that existing menu pair with no new pair and no
        event, same as before. A beer not (or no longer) on the menu becomes a normal check-in sighting,
        since even a native menu can lag days behind what is actually poured (owner report: a beer
        bought and checked in at Gargoyle that the bot never saw). A buy.am delivery listing is not the
        taproom's own tap list (menu_is_authoritative is false for it), so it never blocks check-ins.
        The serving no longer matters in any kind of place (v1.1): a bottle, can or unlabelled check-in
        is as good a sighting as a draft pour, in a bar or brewpub just like it already was in a shop."""
        if s.kind != "checkin":
            return False
        if s.at_home or age_days(s.seen_at, self.now) > CHECKIN_KEEP_DAYS:
            return True
        if self.config.city.id == "valencia" and s.seen_at > self.now:
            return True
        rec = self.state.pairs.get(place.id, {}).get(key)
        if rec and rec.info.get("source") == "untappd_menu" and not rec.last_in_result:
            removed_at = rec.info.get("menu_removed_at")
            if not removed_at:  # first run after upgrade may be check-ins only
                menu = self.state.sources.get(f"untappd_menu:{place.id}")
                removed_at = menu.last_ok if menu else None
            return not removed_at or s.seen_at <= parse_iso(removed_at)
        listed = bool(place.menu_is_authoritative and rec and rec.info.get("kind") == "menu" and rec.last_in_result)
        if listed and s.seen_at <= self.now:
            # Evidence of this beer at this venue, not evidence of a particular serving or price.
            previous = rec.info.get("menu_checkin_at")
            if not previous or s.seen_at > parse_iso(previous):
                rec.info["menu_checkin_at"] = iso(s.seen_at)
        return listed

    def _key(self, s: Sighting) -> str:
        key = resolve_alias(s.beer_key, self.corrections.aliases)
        if s.shop_item_id is None:
            return key
        items = self.state.shop_items.setdefault(s.place_id, {})
        if s.shop_item_id not in items:   # a shop item keeps the key it was first stored under
            if s.source == "parma" and strip_color(key) == key:
                at_place = self.state.pairs.get(s.place_id, {})
                colored = sorted(k for k in at_place if k != key and strip_color(k) == key)
                if colored and key not in at_place:
                    key = colored[0]      # "Dahook 0.5L" joins the known "Dahook light 0.5L"
            items[s.shop_item_id] = key
        return items[s.shop_item_id]

    def _pair(self, s: Sighting, place: Place, key: str, silent: bool, first: bool, refresh: bool = True,
              table: dict | None = None, base: bool = True) -> None:
        pairs = self.state.pairs.setdefault(place.id, {})
        rec = pairs.get(key)
        # a sighting that lacks brand (Beer City/Parma only fetch it for genuinely new items) falls back
        # to the brand already on file, so the shop filter keeps classifying the item the same way.
        brand = s.brewery if s.brewery is not None else (rec.info.get("brewery") if rec is not None else None)
        drop = (place.id, key) in self.hidden or (
            s.kind == "shop" and not classify(s.title, brand, self.corrections.not_craft, s.category)[0])
        nk = self._n_key(s, key)
        if rec is None:
            notified = "baseline" if silent else "suppressed" if drop or self._suppressed(s, place, nk) else None
            rec = pairs[key] = PairRec(first_seen=self.stamp, last_seen=self.stamp, star=self._star(key, nk),
                                       notified_at=notified, in_stock=s.in_stock)
        else:
            rec.last_seen = self.stamp
            if refresh and s.in_stock is not None and (first or s.in_stock):   # one item in stock is enough
                rec.in_stock = s.in_stock
        owner = rec.info.get("kind")
        # Only a successful menu read can mark a beer as removed. A subsequent check-in
        # can then show it as a sighting without inheriting the old menu's price.
        removed = s.kind == "checkin" and rec.info.get("source") == "untappd_menu" and not rec.last_in_result
        if removed:
            for name in (*SERVING_FIELDS, "servings", "menu_id", "menu_updated_at", "serving", "checkin_at", "menu_checkin_at",
                         "menu_removed_at", "menu_oldest_at"):
                rec.info.pop(name, None)
        if removed or owner is None or _rank(s.kind) >= _rank(owner):
            self._update_info(rec, s, key, refresh, table, base)
        elif s.kind == "manual" and owner == "checkin":
            _refresh_board_servings(rec, s)
        if drop:
            _drop(rec)
            return
        if rec.notified_at is None and rec.event_at is None:   # not an event yet (new, or never in stock)
            if silent:
                rec.notified_at = "baseline"
            elif rec.in_stock is not False:
                rec.event_at = self.stamp     # a new pair, or a shop item in stock for the first time
                self.out.events.append((place.id, key))
        self._remember(key, nk)

    def _update_info(self, rec: PairRec, s: Sighting, key: str, refresh: bool = True, table: dict | None = None,
                     base: bool = True) -> None:
        """A field the sighting lacks keeps its old value: shop product pages are read only once."""
        rec.last_in_result = True
        if not refresh:   # a partial Beer City resighting of a known item: seen again, but not re-trusted
            return
        old_checkin = rec.info.get("checkin_at")
        if s.source in ("cervezasonline", "estucerveza"):
            for field_name in SERVING_FIELDS:
                rec.info.pop(field_name, None)
        if s.source == "untappd_menu":
            rec.info.pop("menu_oldest_at", None)
            if s.menu_oldest_at and self.config.city.id == "valencia":
                rec.info["menu_oldest_at"] = iso(s.menu_oldest_at)
            if old_checkin and parse_iso(old_checkin) <= self.now:
                rec.info["menu_checkin_at"] = old_checkin
            # A complete menu replaces its pours. Never attach yesterday's pint price to today's bottle.
            for field_name in (*SERVING_FIELDS, "menu_id", "serving", "checkin_at", "menu_removed_at"):
                rec.info.pop(field_name, None)
            if s.menu_updated_at is None:
                rec.info.pop("menu_updated_at", None)
            else:
                rec.info["menu_updated_at"] = iso(s.menu_updated_at)
        rec.info.update({f: getattr(s, f) for f in INFO_FIELDS
                         if getattr(s, f) is not None and (base or f not in ITEM_BASE_FIELDS)})
        if s.kind == "shop" or s.source == "buyam":
            # The first serving can also inherit a price when a shop changes its product ID.
            if s.price_amd is None and rec.info.get("price_amd") is not None:
                rec.info["unverified_price"] = True
            else:
                rec.info.pop("unverified_price", None)
        if table is not None:
            rec.info["items"] = table
        rec.info.update(source=s.source, kind=s.kind)
        if s.kind == "checkin":
            if old_checkin is None or s.seen_at > parse_iso(old_checkin):
                rec.info["checkin_at"] = iso(s.seen_at)
                if s.serving is None:
                    rec.info.pop("serving", None)
                else:
                    rec.info["serving"] = s.serving
            self._backfill_checkin(rec, key)
        else:   # a check-in brings no serving data: it must not wipe the list a board gave
            _set_servings(rec.info, s)
        if s.kind == "manual":   # the ids of the merged entries are the board's whole answer too
            _set_list(rec.info, "manual_ids", list(s.manual_ids))
        rec.info.pop("hidden", None)      # set again by _drop while hidden or filtered

    def _backfill_checkin(self, rec: PairRec, key: str) -> None:
        """A check-in poured without menu details borrows style/abv/ibu/rating from a menu pair of the
        same beer, else (v1.1 §2) from the state.beers cache filled by run.fetch_bar_beer_pages (or
        run.fetch_shop_beer_pages for a shop-place check-in) for beers seen only in check-ins."""
        missing = [f for f in CHECKIN_BACKFILL_FIELDS if rec.info.get(f) is None]
        if not missing:
            return
        for pairs in self.state.pairs.values():
            menu_rec = pairs.get(key)
            if menu_rec is not None and menu_rec.info.get("kind") == "menu":
                for f in missing:
                    value = menu_rec.info.get(f)
                    if value is not None:
                        rec.info[f] = value
                return
        beer = self.state.beers.get(key)
        if beer is None:
            return
        for f in missing:
            value = getattr(beer, f, None)
            if value is not None:
                rec.info[f] = value

    def _suppressed(self, s: Sighting, place: Place, nk: str | None) -> bool:
        if s.kind == "manual":
            manual_date = date.fromisoformat(s.manual_date)
            if manual_date < to_local(parse_iso(self.state.started_at), self.config.city.tz).date():
                return True   # predates this state generation: likely already announced before it was lost
            days = (to_local(self.now, self.config.city.tz).date() - manual_date).days
            announced = any(m in self.state.announced_manual for m in s.manual_ids or (s.manual_id,))
            if announced or days > MANUAL_EVENT_DAYS:
                return True
        if s.kind == "checkin" and age_days(s.seen_at, self.now) > CHECKIN_EVENT_DAYS:
            return True
        # the same beer is already here, shown under a shop key matched to this Untappd id (search/local
        # match, or a corrections.yaml same_as override -- either way, state.shop_matches carries it)
        if s.untappd_beer_id is not None and any(
            self._matched_untappd_id(k) == s.untappd_beer_id for k in self.state.pairs.get(place.id, {})
        ):
            return True
        # the same beer is already here under another key (Untappd changed the id)
        return nk is not None and any(self._stored_n_key(k) == nk for k in self.state.pairs.get(place.id, {}))

    def _matched_untappd_id(self, key: str) -> int | None:
        match = self.state.shop_matches.get(key)
        return match.untappd_beer_id if match else None

    def _stored_n_key(self, key: str) -> str | None:
        if key.startswith("n:"):
            return key
        beer = self.state.beers.get(key)
        return beer.n_key if beer else None

    def _n_key(self, s: Sighting, key: str) -> str | None:
        """n-key for ⭐ and duplicates; a friend's spelling or an aliased shop title is not an Untappd name."""
        if key.startswith("n:"):
            return key
        if s.source == "manual" or s.untappd_beer_id is None:
            return None
        return self._untappd_n_key(s.brewery, s.name)

    def _untappd_n_key(self, brewery: str | None, name: str) -> str | None:
        nk = untappd_n_key(brewery, name, self.corrections.brewery_aliases)
        return None if nk == "n:" else nk

    def _star(self, key: str, nk: str | None) -> bool:
        return key not in self.known and nk not in self.known

    def _remember(self, key: str, nk: str | None) -> None:
        """beers: every accepted beer, with the n-key of an Untappd beer."""
        own_nk = nk if key.startswith("u:") else None
        beer = self.state.beers.get(key)
        if beer is None:
            self.state.beers[key] = BeerRec(first_seen_city=self.stamp, n_key=own_nk)
        elif beer.n_key is None:
            beer.n_key = own_nk

    def _brewery_list(self, result: SourceResult, rec: SourceRec, baseline: bool) -> None:
        """🏭: an id above the brewery's maximum is a new beer; a lower unknown id is remembered silently."""
        for b in result.brewery_beers:
            key = resolve_alias(u_key(b.untappd_beer_id), self.corrections.aliases)
            nk = self._untappd_n_key(b.brewery, b.name)
            if not baseline and b.untappd_beer_id > rec.max_beer_id and key not in self.state.brewery_new:
                info = {f: getattr(b, f) for f in BREWERY_INFO_FIELDS if getattr(b, f) is not None}
                self.state.brewery_new[key] = BreweryNewRec(brewery_id=b.brewery_id, found_at=self.stamp,
                                                            star=self._star(key, nk), info=info)
                self.out.brewery_events.append(key)
            self._remember(key, nk)
        rec.max_beer_id = max([rec.max_beer_id, *(b.untappd_beer_id for b in result.brewery_beers)])
