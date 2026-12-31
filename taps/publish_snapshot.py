"""Rebuild Yerevan Pages from committed data. No collection, git writes or messages."""
from pathlib import Path

from taps.checkin_log import load_checkin_log, record_checkins
from taps.config import load_config
from taps.corrections import load_corrections
from taps.site_data import build_site_data, write_site_data
from taps.state import load_state
from taps.stats_data import build_stats_data, write_stats_data
from taps.timeutil import parse_iso, utcnow


def publish_snapshot(repo: Path) -> None:
    config = load_config(repo / "places.yaml")
    published_at = utcnow()
    state = load_state(repo / "state.json", published_at)
    # The manual source is processed on every run, even with no sightings.
    now = parse_iso(state.sources["manual"].last_ok)
    rules = load_corrections(repo / "corrections.yaml", None, set(config.places), config.city.currency.decimals)
    if config.city.id != "yerevan" or not rules.corrections or rules.errors or not (repo / "corrections.yaml").is_file():
        raise ValueError("Неверный город или некорректные правила")
    log = record_checkins(load_checkin_log(repo / "data/checkins.json"), [], set(),
                          rules.corrections.hide_users, now, tz=config.city.tz, excluded=state.excluded_checkins)
    stats = build_stats_data(state, config, log, now)
    data = build_site_data(state, config, now, review_year=(stats["year"] or {}).get("year"),
                           corrections=rules.corrections, published_at=published_at, checkin_log=log)
    if not log or not data["rows"]:
        raise ValueError("Пустой журнал или список пива")
    write_stats_data(repo / "site/stats.json", stats)
    write_site_data(repo / "site/data.json", data)


if __name__ == "__main__":
    publish_snapshot(Path.cwd())
