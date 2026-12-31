"""Valencia: anonymous purchase mentions, separate from availability, visits and ratings."""
from collections.abc import Callable
from datetime import date, datetime
import logging

from taps.checkin_log import normalize_username
from taps.config import Config
from taps.corrections import Corrections
from taps.model import u_key
from taps.sources.untappd_checkins import parse_purchases
from taps.state import PurchaseRec, State, resolve_alias
from taps.timeutil import local_date, to_local


def recent_purchase(rec: PurchaseRec, config: Config, now: datetime) -> bool:
    today = to_local(now, config.city.tz).date()
    return 0 <= (today - date.fromisoformat(rec.checkin_date)).days < 7


def _hidden(place_id: str, beer_id: int, corrections: Corrections) -> bool:
    key = resolve_alias(u_key(beer_id), corrections.aliases)
    return any(p == place_id and resolve_alias(k, corrections.aliases) == key for p, k in corrections.hide)


def prepare_purchases(state: State, config: Config, corrections: Corrections, now: datetime) -> None:
    # A new opt-out invalidates all saved observations: we deliberately cannot identify the author.
    old_hidden = (state.corrections_snapshot or {}).get("hide_users") or []
    if corrections.hide_users - {normalize_username(str(u)) for u in old_hidden}:
        state.shop_purchases.clear()
    for key, rec in list(state.shop_purchases.items()):
        place = config.place_by_venue(rec.venue_id)
        if (not place or place.kind != "shop" or not recent_purchase(rec, config, now)
                or _hidden(place.id, rec.beer_id, corrections)):
            del state.shop_purchases[key]


def purchase_reader(state: State, config: Config, corrections: Corrections, now: datetime) -> Callable[[str], None]:
    """Observe existing successful responses including beer, brewery and venue pages. No fetches."""
    shops = {v: p.id for p in config.places.values() if p.kind == "shop" for v in p.venue_ids}

    def read(html: str) -> None:
        try:
            purchases = parse_purchases(html, set(shops))
        except Exception as error:  # optional observation must never break the original request
            logging.warning("Skipping purchase markup (%s)", type(error).__name__)
            return
        for vid, c in purchases:
            if c.created_at > now or (corrections.hide_users and (
                    not c.username or normalize_username(c.username) in corrections.hide_users)):
                continue
            if _hidden(shops[vid], c.beer_id, corrections):
                continue
            rec = PurchaseRec(vid, c.beer_id, c.beer_name, c.brewery, local_date(c.created_at, config.city.tz))
            key = f"{vid}:{c.beer_id}"
            old = state.shop_purchases.get(key)
            if recent_purchase(rec, config, now) and (not old or rec.checkin_date > old.checkin_date):
                state.shop_purchases[key] = rec
    return read
