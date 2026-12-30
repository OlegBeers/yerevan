"""data/checkins.json: a compact rolling log of Untappd check-ins at Armenian venues, for stats.html.

Privacy (spec): only id, time, venue id, username, beer id, brewery name and the check-in's own rating
are stored -- no display names, avatars, photos, comments or per-user venue history. corrections.yaml
hide_users opts a username out entirely: never stored, and purged from an existing log."""
import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Collection

from taps.sources.untappd_checkins import Checkin
from taps.timeutil import YEREVAN, age_days, iso, local_date, parse_iso, to_local
from zoneinfo import ZoneInfo

LOG_KEEP_DAYS = 120   # a check-in older than this is pruned every run
USER_URL_RE = re.compile(r"^https?://(?:www\.)?untappd\.com/user/([^/?#]+)", re.IGNORECASE)


def checkin_fingerprint(cid: int) -> str:
    return hashlib.sha256(f"checkin:{cid}".encode()).hexdigest()


def resolve_fallback_authors(rows: list[Checkin], known: set[int], excluded: dict[str, str]) -> list[Checkin]:
    """Fallback links never take priority over opt-outs, the log or an explicit author."""
    blocked = known | {c.checkin_id for c in rows
                       if c.author_conflict or (c.username and c.exact_time and not c.fallback_author)}
    partial = {}
    for c in rows:
        if c.conflict_users:
            partial.setdefault(c.checkin_id, set()).update(map(normalize_username, c.conflict_users))
        if not c.exact_time and c.username:
            partial.setdefault(c.checkin_id, set()).add(normalize_username(c.username))
    seen = {}
    for c in rows:
        if c.fallback_author and c.exact_time:
            key = (c.venue_id, c.beer_id, c.created_at, normalize_username(c.username or ""))
            if (seen.setdefault(c.checkin_id, key) != key
                    or partial.get(c.checkin_id, set()) - {key[-1]}
                    or checkin_fingerprint(c.checkin_id) in excluded):
                blocked.add(c.checkin_id)
    return [replace(c, username=None, fallback_author=False)
            if c.fallback_author and c.checkin_id in blocked else c for c in rows]


def normalize_username(raw: str) -> str:
    """Case/format-insensitive comparison key for a hide_users entry or a parsed check-in username:
    strips a untappd.com/user/ profile URL down to the handle, drops a leading '@', and casefolds."""
    text = raw.strip()
    if m := USER_URL_RE.match(text):
        text = m.group(1)
    return text.lstrip("@").strip().casefold()


@dataclass(frozen=True)
class CheckinLogEntry:
    id: int
    time: str            # iso; the check-in's own time, not when it was read
    venue_id: int
    username: str
    beer_id: int
    brewery: str
    rating: float | None = None   # this check-in's own rating, never the beer's average


def load_checkin_log(path: Path) -> list[CheckinLogEntry]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [CheckinLogEntry(**json.loads(line)) for line in lines if line.strip()]


def save_checkin_log(path: Path, entries: list[CheckinLogEntry]) -> None:
    """One compact JSON record per line, in id order, for small git diffs."""
    ordered = sorted(entries, key=lambda e: e.id)
    text = "".join(json.dumps(asdict(e), ensure_ascii=False, sort_keys=True) + "\n" for e in ordered)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _entry(c: Checkin) -> CheckinLogEntry:
    return CheckinLogEntry(id=c.checkin_id, time=iso(c.created_at), venue_id=c.venue_id,
                           username=c.username, beer_id=c.beer_id, brewery=c.brewery, rating=c.rating)


def record_checkins(log: list[CheckinLogEntry], checkins: Collection[Checkin], armenia_venue_ids: Collection[int],
                    hidden_users: Collection[str], now: datetime, *, tz: ZoneInfo | None = None,
                    excluded: dict[str, str] | None = None) -> list[CheckinLogEntry]:
    """Merge newly seen check-ins into the log: kept only at an Armenian venue, with a username, not
    at-home, and not from an opted-out user (corrections.yaml hide_users) -- which also purges that
    user's existing entries. Deduped by check-in id (across venue and brewery-page sources), pruned to
    LOG_KEEP_DAYS (plus the active review year when `tz` is given: current year, and previous year
    through January), sorted by id (spec: small git diffs)."""
    armenia = set(armenia_venue_ids)
    hidden = {normalize_username(u) for u in hidden_users}
    known = {e.id: e for e in log}
    if excluded is not None:
        # Register opt-outs before resolving conflicting sources, including a snapshot with no fetch.
        for e in log:
            if normalize_username(e.username) in hidden:
                excluded[checkin_fingerprint(e.id)] = local_date(parse_iso(e.time), tz or YEREVAN)
        for c in checkins:
            if ((normalize_username(c.username or "") in hidden
                 or any(normalize_username(name) in hidden for name in c.conflict_users))
                    and not (c.fallback_author and c.checkin_id in known)):
                excluded[checkin_fingerprint(c.checkin_id)] = local_date(c.created_at, tz or YEREVAN)
        checkins = resolve_fallback_authors(list(checkins), set(known), excluded)
    by_id = {e.id: e for e in log if normalize_username(e.username) not in hidden
             and not (excluded and checkin_fingerprint(e.id) in excluded)}
    conflicts = {c.checkin_id for c in checkins if c.author_conflict}
    for c in checkins:
        if c.venue_id is None or c.at_home or not c.username:
            continue
        if c.venue_id not in armenia or normalize_username(c.username) in hidden:
            continue
        cid = c.checkin_id
        if excluded is None:  # Other cities keep the original merge and date-only policy.
            if c.exact_time or cid not in by_id:
                by_id[cid] = _entry(c)
            continue
        if not c.exact_time or c.created_at > now or cid in conflicts or checkin_fingerprint(cid) in excluded:
            continue
        old = by_id.get(cid)
        if old is None:
            by_id[cid] = _entry(c)
        elif ((old.venue_id, old.beer_id, normalize_username(old.username), parse_iso(old.time))
              != (c.venue_id, c.beer_id, normalize_username(c.username), c.created_at)):
            # Keep a previous confirmed record. Two conflicting new observations prove neither.
            conflicts.add(cid)
            if cid in known:
                by_id[cid] = known[cid]
            else:
                del by_id[cid]
        else:
            by_id[cid] = replace(old, brewery=old.brewery or c.brewery,
                                 rating=c.rating if c.rating is not None else old.rating)
    min_year = None
    if tz is not None:
        local_now = to_local(now, tz)
        min_year = local_now.year - 1 if local_now.month == 1 else local_now.year
    kept = []
    for e in by_id.values():
        ts = parse_iso(e.time)
        if age_days(ts, now) <= LOG_KEEP_DAYS or (min_year is not None and to_local(ts, tz).year >= min_year):
            kept.append(e)
    return sorted(kept, key=lambda e: e.id)
