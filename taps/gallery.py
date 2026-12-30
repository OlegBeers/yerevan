"""Offline reconciliation of permitted Untappd photo records. Never fetch pages or update the checkout."""
import argparse
import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from taps.checkin_log import (
    CheckinLogEntry, checkin_fingerprint, load_checkin_log, normalize_username, save_checkin_log,
)
from taps.config import Config, load_config
from taps.corrections import load_corrections
from taps.sources.untappd_checkins import AT_HOME, _created_at, valid_photo_user
from taps.state import State, load_state, save_state
from taps.stats_data import _city_ids
from taps.timeutil import iso, local_date, parse_iso, utcnow


def _entry(photo: dict, vid: int, observation: dict, now: datetime) -> CheckinLogEntry | None:
    """A gallery timestamp belongs to a photo. Use only the original check-in time in the log."""
    venue = photo.get("venue")
    if isinstance(venue, list) and len(venue) == 1:
        venue = venue[0]
    user, beer, brewery = (photo.get(key) for key in ("user", "beer", "brewery"))
    if not all(isinstance(v, dict) for v in (venue, user, beer, brewery)):
        return None
    if (type(venue.get("venue_id")) is not int or venue["venue_id"] != vid
            or AT_HOME in str(venue.get("venue_name", "")).casefold()
            or type(user.get("is_private")) is not int or user["is_private"] != 0):
        return None
    name, bid, brewer = user.get("user_name"), beer.get("bid"), brewery.get("brewery_name")
    cid = observation["id"]
    if (not isinstance(name, str) or not valid_photo_user(name)
            or type(bid) is not int or bid <= 0 or bid != observation.get("beer_id", bid)
            or not isinstance(brewer, str) or not brewer.strip()):
        return None
    stamp = parse_iso(observation["at"])
    if "checkin_url" in photo and photo["checkin_url"] != f"https://untappd.com/user/{name}/checkin/{cid}":
        return None
    if observation.get("date_only") or "checkin_time" in photo:
        if "checkin_url" not in photo:
            return None
        try:
            exact = parse_iso(photo.get("checkin_time"))
        except (TypeError, ValueError, OverflowError):
            return None
        if exact.date() != stamp.date() or (not observation.get("date_only") and stamp != exact):
            return None
        stamp = exact
    raw = photo.get("created_at")
    taken = _created_at(raw, require_time=True) if isinstance(raw, str) else None
    if not taken or not stamp <= taken <= now or taken - stamp > timedelta(minutes=5):
        return None
    return CheckinLogEntry(cid, iso(stamp), vid, name, bid, brewer.strip())


def gallery_entries(state: State, config: Config, log, photos: list, hidden_users, now: datetime) -> list[CheckinLogEntry]:
    """Only attribute an existing bar observation. Ambiguous records and opt-outs fail closed."""
    if config.city.id != "yerevan":
        return []
    hidden = {normalize_username(name) for name in hidden_users}
    known = {e.id for e in log}
    venues = _city_ids(state, config)
    targets = defaultdict(list)
    for key, venue in state.venues.items():
        for row in venue.checkins:
            if row.get("bar_only"):
                targets[row["id"]].append((int(key), row))
    candidates = defaultdict(set)
    for photo in photos:
        cid = photo.get("checkin_id") if isinstance(photo, dict) else None
        if type(cid) is not int or cid in known or len(targets.get(cid, ())) != 1:
            continue
        (vid, row), = targets[cid]
        if vid not in venues or checkin_fingerprint(cid) in state.excluded_checkins:
            continue
        candidates[cid].add(_entry(photo, vid, row, now))
    return [e for cid in sorted(candidates) if len(candidates[cid]) == 1
            for e in candidates[cid] if e and normalize_username(e.username) not in hidden]


def preview(repo: Path, photos: list, dest: Path, now: datetime) -> int:
    """Stage only the two data files in a new directory for review, never a release."""
    dest = dest.resolve()
    if dest.is_relative_to(repo.resolve()):
        raise ValueError("Каталог сверки должен находиться вне репозитория")
    config = load_config(repo / "places.yaml")
    rules = load_corrections(repo / "corrections.yaml", None, set(config.places), config.city.currency.decimals)
    if (config.city.id != "yerevan" or not (repo / "corrections.yaml").is_file()
            or not rules.corrections or rules.errors or not isinstance(photos, list)):
        raise ValueError("Проверьте город, правила скрытия и формат галереи")
    state = load_state(repo / "state.json", now)
    log = load_checkin_log(repo / "data/checkins.json")
    if not log:
        raise ValueError("Пустой журнал")
    # Process known and newly identified opt-outs alike, before the anonymous flags are removed.
    hidden = {normalize_username(name) for name in rules.corrections.hide_users}
    matches = gallery_entries(state, config, log, photos, (), now)
    for entry in log + matches:
        if normalize_username(entry.username) in hidden:
            state.excluded_checkins[checkin_fingerprint(entry.id)] = local_date(parse_iso(entry.time), config.city.tz)
    added = {e.id: e for e in matches if checkin_fingerprint(e.id) not in state.excluded_checkins}
    visible = [e for e in log if checkin_fingerprint(e.id) not in state.excluded_checkins]
    for venue in state.venues.values():
        kept = []
        for row in venue.checkins:
            cid = row["id"]
            if row.get("bar_only") and (cid in added or checkin_fingerprint(cid) in state.excluded_checkins):
                if row.get("stats_only"):
                    continue
                if cid in added:
                    row["at"] = added[cid].time
                row.pop("bar_only")
                row.pop("beer_id", None)
                row.pop("date_only", None)
            kept.append(row)
        venue.checkins = kept
    dest.mkdir(mode=0o700)
    save_checkin_log(dest / "data/checkins.json", visible + list(added.values()))
    save_state(dest / "state.json", state)
    return len(added)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gallery", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    count = preview(Path.cwd(), json.loads(args.gallery.read_text(encoding="utf-8")), args.destination, utcnow())
    print(f"В копии восстановлено записей: {count}")
