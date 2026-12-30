from datetime import datetime, timedelta, timezone

from taps.checkin_log import CheckinLogEntry
from taps.config import Config, Place, Settings
from taps.stats_data import build_stats_data
from taps.state import BeerRec, PairRec, ShopMatchRec, VenueRec, empty_state

NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)


def entry(id, days_ago=0, venue_id=1, username="ann", beer_id=100, brewery="Dargett", rating=None):
    return CheckinLogEntry(id=id, time=(NOW - timedelta(days=days_ago)).isoformat(timespec="seconds"),
                          venue_id=venue_id, username=username, beer_id=beer_id, brewery=brewery, rating=rating)


CONFIG = Config(places={"dors": Place(id="dors", name="Dors Bar", kind="bar",
                                      sources={"untappd_checkins": {"slug": "dors", "venue_id": 1}})},
                breweries=(), settings=Settings())


def all_period(state, config, log, now=NOW):
    return build_stats_data(state, config, log, now)["periods"]["all"]


# --- top-level shape and periods ------------------------------------------------------------------

def test_build_stats_data_has_generated_at_first_record_at_and_the_three_periods():
    log = [entry(1, days_ago=200), entry(2, days_ago=1)]
    data = build_stats_data(empty_state(NOW), CONFIG, log, NOW)
    assert data["generated_at"] == NOW.isoformat(timespec="seconds")
    assert data["first_record_at"] == (NOW - timedelta(days=200)).isoformat(timespec="seconds")
    assert set(data["periods"]) == {"30d", "90d", "all"}


def test_first_record_at_is_none_for_an_empty_log():
    assert build_stats_data(empty_state(NOW), CONFIG, [], NOW)["first_record_at"] is None


def test_periods_filter_by_age_but_all_time_keeps_everything():
    log = [entry(1, days_ago=10), entry(2, days_ago=50), entry(3, days_ago=100), entry(4, days_ago=200)]
    data = build_stats_data(empty_state(NOW), CONFIG, log, NOW)
    assert data["periods"]["30d"]["summary"]["checkins"] == 1
    assert data["periods"]["90d"]["summary"]["checkins"] == 2
    assert data["periods"]["all"]["summary"]["checkins"] == 4


# --- summary -----------------------------------------------------------------------------------

def test_summary_counts_checkins_people_venues_beers_breweries_and_avg_rating():
    log = [
        entry(1, username="ann", beer_id=100, brewery="Dargett", venue_id=1, rating=4.0),
        entry(2, username="bob", beer_id=200, brewery="Gyumri", venue_id=2, rating=3.0),
        entry(3, username="ann", beer_id=100, brewery="Dargett", venue_id=1, rating=None),
    ]
    state = empty_state(NOW)
    state.venues["2"] = VenueRec("Pub", "url", city="Yerevan", country="Armenia")
    summary = all_period(state, CONFIG, log)["summary"]
    assert summary == {"checkins": 3, "people": 2, "venues": 2, "beers": 2, "breweries": 2, "avg_rating": 3.5}


def test_summary_avg_rating_is_none_when_no_checkin_carries_a_rating():
    log = [entry(1, rating=None), entry(2, rating=None)]
    assert all_period(empty_state(NOW), CONFIG, log)["summary"]["avg_rating"] is None


# --- venues ranking ------------------------------------------------------------------------------

def test_venues_ranking_orders_by_checkins_and_reports_visitors_rating_and_top_beer():
    log = [
        entry(1, venue_id=1, username="ann", beer_id=100),
        entry(2, venue_id=1, username="bob", beer_id=100),
        entry(3, venue_id=1, username="bob", beer_id=100, rating=4.5),
        entry(4, venue_id=2, username="ann", beer_id=200, rating=3.0),
    ]
    state = empty_state(NOW)
    state.venues["2"] = VenueRec("Pub", "url", city="Yerevan", country="Armenia")
    venues = all_period(state, CONFIG, log)["venues"]
    assert [v["venue_id"] for v in venues] == [1, 2]
    dors = venues[0]
    assert (dors["name"], dors["checkins"], dors["unique_visitors"], dors["avg_rating"]) == ("Dors Bar", 3, 2, 4.5)
    assert dors["top_beer"]["beer_id"] == 100


def test_venue_name_falls_back_to_state_venues_for_an_untracked_venue():
    state = empty_state(NOW)
    state.venues["99"] = VenueRec(name="Discovered Bar", url="https://untappd.com/v/x/99", city="Yerevan", country="Armenia")
    venues = all_period(state, CONFIG, [entry(1, venue_id=99)])["venues"]
    assert venues[0]["name"] == "Discovered Bar"


# --- top beers / breweries / styles ---------------------------------------------------------------

def test_top_beers_and_breweries_ranked_by_checkins():
    log = [entry(1, beer_id=100, brewery="Dargett"), entry(2, beer_id=100, brewery="Dargett"),
          entry(3, beer_id=200, brewery="Gyumri")]
    period = all_period(empty_state(NOW), CONFIG, log)
    assert period["top_beers"] == [{"beer_id": 100, "name": None, "brewery": "Dargett", "checkins": 2},
                                   {"beer_id": 200, "name": None, "brewery": "Gyumri", "checkins": 1}]
    assert period["top_breweries"] == [{"brewery": "Dargett", "checkins": 2}, {"brewery": "Gyumri", "checkins": 1}]


def test_top_beers_uses_the_beer_name_known_from_state_beers():
    state = empty_state(NOW)
    state.beers["u:100"] = BeerRec(first_seen_city=NOW.isoformat(timespec="seconds"), name="Cherry Ale", style="Fruit Beer")
    top = all_period(state, CONFIG, [entry(1, beer_id=100)])["top_beers"]
    assert top[0]["name"] == "Cherry Ale"


def test_top_beers_falls_back_to_the_beer_name_known_from_a_pair():
    state = empty_state(NOW)
    state.pairs["dors"] = {"u:100": PairRec(first_seen=NOW.isoformat(timespec="seconds"),
                                            last_seen=NOW.isoformat(timespec="seconds"),
                                            info={"name": "Cherry Ale", "style": "Fruit Beer"})}
    top = all_period(state, CONFIG, [entry(1, beer_id=100)])["top_beers"]
    assert top[0]["name"] == "Cherry Ale"


def test_top_styles_uses_the_shared_style_family_helper_with_an_unknown_bucket():
    state = empty_state(NOW)
    state.beers["u:100"] = BeerRec(first_seen_city=NOW.isoformat(timespec="seconds"), style="IPA - Imperial / Double")
    state.beers["u:200"] = BeerRec(first_seen_city=NOW.isoformat(timespec="seconds"), style="Stout - American")
    log = [entry(1, beer_id=100), entry(2, beer_id=200), entry(3, beer_id=300)]   # 300: no known style
    styles = all_period(state, CONFIG, log)["top_styles"]
    assert {"style": "DIPA", "checkins": 1} in styles
    assert {"style": "Stout", "checkins": 1} in styles
    assert {"style": None, "checkins": 1} in styles


# --- brewery origin (Armenian vs imported) --------------------------------------------------------

def test_brewery_origin_buckets_by_the_known_beer_country_with_an_unknown_bucket():
    state = empty_state(NOW)
    state.beers["u:100"] = BeerRec(first_seen_city=NOW.isoformat(timespec="seconds"), country="Armenia")
    state.beers["u:200"] = BeerRec(first_seen_city=NOW.isoformat(timespec="seconds"), country="Belgium")
    log = [entry(1, beer_id=100, brewery="Dargett"), entry(2, beer_id=200, brewery="Rodenbach"),
          entry(3, beer_id=300, brewery="Mystery")]   # 300: no known country
    origin = all_period(state, CONFIG, log)["brewery_origin"]
    assert origin == {"armenian": 1, "imported": 1, "unknown": 1}


# --- new breweries/beers first seen in the period -------------------------------------------------

def test_new_beers_and_breweries_are_those_first_seen_within_the_period():
    log = [entry(1, days_ago=200, beer_id=100, brewery="Dargett"),    # first seen long ago
          entry(2, days_ago=10, beer_id=200, brewery="Gyumri")]      # first seen recently: new in 30d
    data = build_stats_data(empty_state(NOW), CONFIG, log, NOW)
    new_30d = data["periods"]["30d"]["new_beers"]
    assert [b["beer_id"] for b in new_30d] == [200]
    assert data["periods"]["30d"]["new_breweries"] == [{"brewery": "Gyumri"}]
    assert [b["beer_id"] for b in data["periods"]["all"]["new_beers"]] == [100, 200]   # everything is "new" all-time


def test_a_beer_re_seen_in_the_period_is_not_new_if_first_seen_earlier():
    log = [entry(1, days_ago=200, beer_id=100), entry(2, days_ago=1, beer_id=100)]
    new_30d = build_stats_data(empty_state(NOW), CONFIG, log, NOW)["periods"]["30d"]["new_beers"]
    assert new_30d == []


# --- people leaderboard --------------------------------------------------------------------------

def test_leaderboard_requires_at_least_three_checkins_and_reports_unique_beers_and_venues():
    log = [
        entry(1, username="ann", beer_id=100, venue_id=1), entry(2, username="ann", beer_id=100, venue_id=1),
        entry(3, username="ann", beer_id=200, venue_id=2),
        entry(4, username="bob", beer_id=100, venue_id=1), entry(5, username="bob", beer_id=200, venue_id=1),
    ]
    state = empty_state(NOW)
    state.venues["2"] = VenueRec("Pub", "url", city="Yerevan", country="Armenia")
    people = all_period(state, CONFIG, log)["people"]
    assert [p["username"] for p in people] == ["ann"]   # bob has only 2 check-ins: below the minimum
    ann = people[0]
    assert (ann["rank"], ann["checkins"], ann["unique_beers"], ann["venues"]) == (1, 3, 2, 2)
    assert ann["profile_url"] == "https://untappd.com/user/ann"


def test_leaderboard_ranks_by_checkins_then_username_and_caps_at_100():
    log = []
    cid = 1
    for i in range(101):
        username = f"user{i:03d}"
        for _ in range(3):
            log.append(entry(cid, username=username, beer_id=cid))
            cid += 1
    people = all_period(empty_state(NOW), CONFIG, log)["people"]
    assert len(people) == 100
    assert [p["rank"] for p in people] == list(range(1, 101))


# --- year in review -------------------------------------------------------------------------------

def test_year_review_uses_previous_year_in_january_and_current_year_otherwise():
    dec_now = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
    jan_now = datetime(2027, 1, 5, 10, 0, tzinfo=timezone.utc)
    log = [CheckinLogEntry(id=1, time="2026-11-15T12:00:00+00:00", venue_id=1, username="ann",
                           beer_id=100, brewery="Dargett", rating=4.0)]
    assert build_stats_data(empty_state(dec_now), CONFIG, log, dec_now)["year"]["year"] == 2026
    assert build_stats_data(empty_state(jan_now), CONFIG, log, jan_now)["year"]["year"] == 2026
    feb_now = datetime(2027, 2, 1, 10, 0, tzinfo=timezone.utc)
    assert build_stats_data(empty_state(feb_now), CONFIG, log, feb_now)["year"] is None
    log.append(CheckinLogEntry(2, "2027-01-10T11:00:00+00:00", 1, "ann", 101, "Dargett"))
    assert build_stats_data(empty_state(feb_now), CONFIG, log, feb_now)["year"]["year"] == 2027


def test_year_review_computes_awards_weekdays_and_privacy_safe_personal_cards():
    state = empty_state(NOW)
    state.venues["2"] = VenueRec("Pub", "url", city="Yerevan", country="Armenia")
    state.beers["u:100"] = BeerRec(first_seen_city=NOW.isoformat(timespec="seconds"),
                                   name="Apricot Ale", style="Fruit Beer", country="Armenia")
    state.beers["u:200"] = BeerRec(first_seen_city=NOW.isoformat(timespec="seconds"),
                                   name="Hop Bomb", style="IPA - Imperial / Double", country="Belgium")
    state.pairs["dors"] = {"u:100": PairRec(first_seen="2026-09-01T10:00:00+00:00",
                                            last_seen="2026-09-20T10:00:00+00:00", info={"name": "Apricot Ale"})}
    # Saturday 2026-09-19 in Asia/Yerevan -> weekday 5
    log = [
        CheckinLogEntry(id=1, time="2026-09-19T15:00:00+00:00", venue_id=1, username="ann",
                        beer_id=200, brewery="Brussels Brew", rating=4.5),
        CheckinLogEntry(id=2, time="2026-09-19T16:00:00+00:00", venue_id=1, username="ann",
                        beer_id=200, brewery="Brussels Brew", rating=4.0),
        CheckinLogEntry(id=3, time="2026-09-18T16:00:00+00:00", venue_id=2, username="ann",
                        beer_id=100, brewery="Dargett", rating=4.25),
        CheckinLogEntry(id=4, time="2026-09-19T17:00:00+00:00", venue_id=1, username="bob",
                        beer_id=100, brewery="Dargett", rating=3.75),
    ]
    year = build_stats_data(state, CONFIG, log, NOW)["year"]
    assert year["summary"]["catalog_beers"] == 1
    assert year["top_local_brewery"] == {"brewery": "Dargett", "checkins": 2}
    assert year["top_imported_brewery"] == {"brewery": "Brussels Brew", "checkins": 2}
    assert year["top_style"] == {"style": "DIPA", "checkins": 2}
    assert year["weekdays"]["busiest"] == 5 and year["weekdays"]["checkins"] == 3
    assert [p["username"] for p in year["people"]] == ["ann"]
    ann = year["people"][0]
    assert ann["first_checkin_date"] == "2026-09-18"
    assert ann["top_style"] == "DIPA" and ann["top_brewery"] == "Brussels Brew"
    assert ann["venues"] == 2 and "venue_id" not in ann and "top_venue" not in ann


def test_personal_start_date_uses_the_first_in_scope_local_day_without_time():
    entries = [CheckinLogEntry(i, ts, venue, "anna", 100, "brewery") for i, (ts, venue) in enumerate([
        ("2026-01-01T10:00:00+00:00", 99),
        ("2026-09-20T19:00:00+00:00", 1),
        ("2026-09-19T20:24:19+00:00", 1),
        ("2026-09-21T09:00:00+00:00", 1),
    ])]
    person = build_stats_data(empty_state(NOW), CONFIG, entries, NOW)["year"]["people"][0]
    assert person["first_checkin_date"] == "2026-09-20"
    assert person["checkins"] == 3


def test_year_review_dedupes_shop_match_rec_merges_multi_venue_places_and_keeps_over_500_people():
    multi_cfg = Config(
        places={
            "academy": Place(
                id="academy",
                name="Beer Academy",
                kind="bar",
                sources={"untappd_checkins": {"venues": [
                    {"slug": "academy-1", "venue_id": 10},
                    {"slug": "academy-2", "venue_id": 11},
                ]}},
            ),
            "sas": Place(id="sas", name="SAS", kind="shop", sources={"sas": {}}),
        },
        breweries=(),
        settings=Settings(),
    )
    state = empty_state(NOW)
    state.pairs["academy"] = {"u:100": PairRec(first_seen="2026-09-01T10:00:00+00:00",
                                               last_seen="2026-09-20T10:00:00+00:00", info={})}
    state.pairs["sas"] = {
        "n:matched": PairRec(first_seen="2026-09-05T10:00:00+00:00",
                             last_seen="2026-09-20T10:00:00+00:00", info={}),
        "n:unmatched": PairRec(first_seen="2026-09-06T10:00:00+00:00",
                               last_seen="2026-09-20T10:00:00+00:00", info={}),
    }
    state.shop_matches["n:matched"] = ShopMatchRec(untappd_beer_id=100)
    state.shop_matches["n:unmatched"] = ShopMatchRec(untappd_beer_id=None)

    log = []
    cid = 1
    for i in range(505):
        username = f"user{i:03d}"
        log.append(CheckinLogEntry(id=cid, time="2026-09-19T15:00:00+00:00", venue_id=10,
                                   username=username, beer_id=100, brewery="Dargett", rating=4.0))
        log.append(CheckinLogEntry(id=cid + 1, time="2026-09-19T16:00:00+00:00", venue_id=11,
                                   username=username, beer_id=100, brewery="Dargett", rating=4.0))
        log.append(CheckinLogEntry(id=cid + 2, time="2026-09-19T17:00:00+00:00", venue_id=10,
                                   username=username, beer_id=100, brewery="Dargett", rating=4.0))
        cid += 3

    year = build_stats_data(state, multi_cfg, log, NOW)["year"]
    # u:100 in bar + n:matched -> u:100 in shop = 1 unique beer; plus n:unmatched = 2 total
    assert year["summary"]["catalog_beers"] == 2
    # Both venue IDs 10 and 11 belong to Beer Academy -> 1 place in summary, top_venues, and per-user cards
    assert year["summary"]["venues"] == 1
    assert len(year["top_venues"]) == 1 and year["top_venues"][0]["name"] == "Beer Academy"
    assert year["top_venues"][0]["checkins"] == 505 * 3
    assert len(year["people"]) == 505
    assert year["people"][0]["venues"] == 1



def test_year_excludes_other_cities_disabled_and_unknown_venues_and_merges_bottle_keys():
    from dataclasses import replace
    from taps.monthly import build_yearly

    state = empty_state(NOW)
    config = replace(CONFIG, known_venue_ids=frozenset({1, 3}))
    for vid, city in [(2, "Dilijan"), (3, "Yerevan"), (4, "Yerevan")]:
        state.venues[str(vid)] = VenueRec("Pub", "url", city=city, country="Armenia")
    state.pairs["dors"] = {k: PairRec(NOW.isoformat(), NOW.isoformat(), info={})
                           for k in ("n:lager", "n:lager g b")}
    log = [entry(i, venue_id=i) for i in range(1, 6)]
    year = build_stats_data(state, config, log, NOW)["year"]
    assert year["summary"]["catalog_beers"] == 1
    assert year["summary"]["checkins"] == year["summary"]["venues"] == 2
    assert not year["people"]
    assert "Чекинов: 2 · людей: 1 · мест: 2" in build_yearly(state, config, log, 2026)


def test_bar_only_counts_are_unique_within_period_and_do_not_change_personal_or_beer_rankings():
    state = empty_state(NOW)
    log = [entry(n, days_ago=50 if n == 3 else 1, rating=4) for n in (1, 2, 3)]
    original = build_stats_data(state, CONFIG, log, NOW)

    def mark(cid, days):
        return {"id": cid, "at": (NOW - timedelta(days=days)).isoformat(), "bar_only": True}

    state.venues["1"] = VenueRec("Bar", "url", checkins=[mark(3, 1), mark(4, 1), mark(4, 1), mark(5, 31),
                                                           mark(6, 91), mark(10, -1)])
    state.venues["2"] = VenueRec("Other", "url", city="Gyumri", country="Armenia", checkins=[mark(7, 1)])
    state.venues["4"] = VenueRec("Pub", "url", city="Yerevan", country="Armenia", checkins=[mark(8, 1)])
    data = build_stats_data(state, CONFIG, log, NOW)
    for period, count in [("30d", 4), ("90d", 6), ("all", 7)]:
        p = data["periods"][period]
        assert p["summary"]["checkins"] == count and p["summary"]["venues"] == 2
        assert p["venues"][0]["checkins"] == count-1
        assert p["venues"][0]["unique_visitors"] == 1 and p["venues"][0]["avg_rating"] == 4
        assert p["venues"][1]["unique_visitors"] == 0 and p["venues"][1]["top_beer"] is None
        for k in ["people", "top_beers", "top_breweries", "top_styles", "new_beers", "new_breweries"]:
            assert p[k] == original["periods"][period][k]
    y = data["year"]
    assert y["summary"]["checkins"] == 7 and y["summary"]["venues"] == 2
    assert sum(y["weekdays"]["counts"]) == 7 and y["people"] == original["year"]["people"]
    assert y["top_venues"][0]["checkins"] == 6 and y["top_venues"][0]["named_checkins"] == 3
    assert y["top_venues"][1]["named_checkins"] == 0


def test_bar_only_counts_require_verified_city_and_respect_local_year_and_disabled_places():
    from dataclasses import replace
    state = empty_state(NOW)
    config = replace(CONFIG, known_venue_ids=frozenset({1, 2}))
    for vid in (1, 2, 3, 4):
        state.venues[str(vid)] = VenueRec("Pub", "url", city="Yerevan" if vid != 3 else None, country="Armenia",
            checkins=[{"id": vid, "at": "2025-12-31T21:10:00+00:00", "bar_only": True}])
    data = build_stats_data(state, config, [], NOW)
    assert data["year"]["summary"]["checkins"] == 2 and not data["year"]["people"]
    assert {v["venue_id"] for v in data["year"]["top_venues"]} == {1, 4}
    assert data["periods"]["30d"]["summary"]["checkins"] == 0
    assert data["periods"]["all"]["summary"]["people"] == 0
    assert build_stats_data(state, replace(config, city=replace(config.city, id="valencia")), [], NOW)["year"] is None


def test_period_tabs_use_same_city_filter_as_year():
    from dataclasses import replace
    state = empty_state(NOW)
    config = replace(CONFIG, known_venue_ids=frozenset({1, 3}))
    for vid, city in [(2, "Dilijan"), (3, "Yerevan"), (4, "Yerevan")]:
        state.venues[str(vid)] = VenueRec("Pub", "url", city=city, country="Armenia")
    state.venues["4"].checkins = [{"id": 8, "at": NOW.isoformat(), "bar_only": True, "date_only": True}]
    log = [entry(n, venue_id=n, beer_id=n) for n in range(1, 6)]
    stats = build_stats_data(state, config, log, NOW)
    for p in stats["periods"].values():
        assert {v["venue_id"] for v in p["venues"]} == {1, 4}
        assert p["summary"]["checkins"] == 3 and p["summary"]["venues"] == 2
        assert not p["people"] and p["journal_summary"]["checkins"] == 2
        assert {b["beer_id"] for b in p["top_beers"]} == {1, 4}
    assert stats["year"]["weekdays"]["date_only"] == 1


def test_first_appearance_and_start_date_ignore_out_of_town_and_excluded_records():
    from taps.checkin_log import checkin_fingerprint
    state = empty_state(NOW)
    state.venues["1"] = VenueRec("Pub", "url", checkins=[{"id": 4, "at": NOW.isoformat(), "bar_only": True}])
    state.excluded_checkins = {checkin_fingerprint(cid): "2026-09-24" for cid in (3, 4)}
    data = build_stats_data(state, CONFIG, [entry(1, 100, venue_id=99), entry(2), entry(3, 50)], NOW)
    assert data["first_record_at"] == NOW.isoformat()
    assert data["year"]["summary"]["checkins"] == data["periods"]["all"]["summary"]["checkins"] == 1
    assert [b["beer_id"] for b in data["periods"]["30d"]["new_beers"]] == [100]
    assert data["periods"]["90d"]["new_breweries"] == [{"brewery": "Dargett"}]
