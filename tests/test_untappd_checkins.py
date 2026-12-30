from dataclasses import replace
from datetime import datetime, timezone

import pytest
from bs4 import BeautifulSoup

from taps.config import Config, Place, Settings
from taps.fetch import FetchError
from taps.model import VenueCheckin
from taps.sources.untappd_checkins import (
    Checkin, checkins_to_sightings, checkins_to_venue_checkins, fetch_venue_checkins, is_armenia_location,
    is_yerevan_city, parse_checkins, parse_compact_checkins, parse_venue_location, parse_venue_meta,
    supplemental_checkins,
)
from tests.helpers import fixture_text

NOW = datetime(2024, 11, 1, 10, 0, tzinfo=timezone.utc)
CRAFT_STORY_URL = "https://untappd.com/v/craft-story/12281551"


def place(pid, venue_id, source="untappd_checkins"):
    return Place(id=pid, name=pid.title(), kind="bar", sources={source: {"slug": pid, "venue_id": venue_id}})


CRAFT_STORY = place("craft-story", 12281551)
CONFIG = Config(
    places={p.id: p for p in (CRAFT_STORY, place("vertigo", 11856429))},
    breweries=(),
    settings=Settings(),
)

# Real markup from dargett_brewery.html; the purchase venue differs from the check-in venue.
AT_HOME_HTML = """
<div class="item" id="checkin_1528967315" data-checkin-id="1528967315"><div class="checkin"><div class="top">
<p class="text"><a href="/user/user1" class="user">User</a> is drinking a
<a href="/b/dargett-brewery-pilsner-la-rapsodia/1518439">Pilsner (La Rapsodia)</a> by
<a href="/Dargett">Dargett Brewery</a> at <a href="/v/at-home/9917985">Untappd at Home</a></p>
<div class="checkin-comment"><p class="purchased">Purchased at <a href="/v/total-wine-more/115678">Total Wine</a></p>
<div class="rating-serving"><p class="serving"><img alt="Bottle"><span>Bottle</span></p></div></div>
</div><div class="feedback"><div class="bottom">
<a href="/user/user1/checkin/1528967315" class="time timezoner">Sun, 16 Nov 2025 00:44:33 +0000</a>
</div></div></div></div>
"""


class FakeClient:
    def __init__(self, html=None, error=None):
        self.html, self.error, self.urls = html, error, []

    def get(self, url):
        self.urls.append(url)
        if self.error:
            raise self.error
        return self.html


def by_id(checkins):
    return {c.checkin_id: c for c in checkins}


def test_craft_story_count_and_order():
    checkins = parse_checkins(fixture_text("untappd/craftstory_checkins.html"))
    assert len(checkins) == 20                 # 31 data-checkin-id attributes, 20 div.item blocks
    assert len({c.checkin_id for c in checkins}) == 20
    assert (checkins[0].checkin_id, checkins[-1].checkin_id) == (1429774602, 1418981193)
    assert {c.venue_id for c in checkins} == {12281551}


def test_craft_story_checkin_fields():
    c = by_id(parse_checkins(fixture_text("untappd/craftstory_checkins.html")))[1429774602]
    assert c == Checkin(
        checkin_id=1429774602, beer_id=5698328, beer_name="Black Is Beautiful Volume 2",
        brewery="Omnipollo", venue_id=12281551, venue_name="Craft Story", serving="Can",
        at_home=False, created_at=datetime(2024, 10, 31, 15, 50, 9, tzinfo=timezone.utc),
        venue_url="https://untappd.com/v/craft-story/12281551",
        beer_url="https://untappd.com/b/omnipollo-black-is-beautiful-vol-2-ipa/5698328",
        logo="https://assets.untappd.com/site/beer_logos/beer-5698328_a6ee7_sm.jpeg",
        username="user16", rating=4.0,
    )


def test_craft_story_servings_and_brewery_links():
    checkins = by_id(parse_checkins(fixture_text("untappd/craftstory_checkins.html")))
    assert checkins[1426811517].serving == "Draft"
    assert checkins[1419725361].serving == "Bottle"
    assert checkins[1426387350].serving is None           # no p.serving in this check-in
    assert checkins[1426387350].brewery == "Brauhaus Bevog"
    assert checkins[1419750295].brewery == "BlakStoc"     # brewery link in /w/<slug>/<id> form
    assert checkins[1426799004].beer_name == "NORTHERN STAR™ // CHOCOLATE, CARAMEL & BISCUIT PORTER"
    assert checkins[1419438214].brewery == "Steppe & Wind Meadery (Степь и Ветер)"


def test_vertigo_markup():
    # Items are "item " / "item fade-out-gradient" with an extra inner div; same fields otherwise.
    checkins = parse_checkins(fixture_text("untappd/vertigo_checkins.html"))
    assert [c.checkin_id for c in checkins] == [1515988927, 1505021426, 1505016023, 1502696702, 1497179096]
    first = checkins[0]
    assert (first.beer_id, first.beer_name, first.brewery) == (326032, "O'Hara's Double IPA", "O'Hara's Brewery")
    assert (first.venue_id, first.venue_name, first.serving) == (11856429, "Vertigo Bar & Bottleshop", None)
    assert first.created_at == datetime(2025, 9, 24, 20, 46, 45, tzinfo=timezone.utc)
    assert (checkins[-1].beer_name, checkins[-1].serving) == ("Leshy / Леший", "Can")


def test_vertigo_compact_list_adds_nothing():
    # The left-column div.venue-activity list repeats the stream's check-ins without venue and serving.
    html = fixture_text("untappd/vertigo_checkins.html")
    soup = BeautifulSoup(html, "html.parser")
    compact = [int(a["href"].rsplit("/", 1)[1]) for a in soup.select("div.venue-activity span.time a")]
    assert compact == [c.checkin_id for c in parse_checkins(html)]


def test_at_home_and_purchase_venue():
    [c] = parse_checkins(AT_HOME_HTML)
    assert c.at_home is True
    assert (c.venue_id, c.venue_name, c.beer_id, c.serving) == (9917985, "Untappd at Home", 1518439, "Bottle")


def test_brewery_page_at_home_and_no_venue():
    checkins = by_id(parse_checkins(fixture_text("untappd/dargett_brewery.html")))
    assert len(checkins) == 20
    assert (checkins[1528967315].at_home, checkins[1528967315].venue_id) == (True, 9917985)
    assert (checkins[1528921986].at_home, checkins[1528921986].venue_id) == (False, 645961)
    no_venue = checkins[1528687768]
    assert (no_venue.venue_id, no_venue.venue_name, no_venue.at_home) == (None, None, False)
    assert checkins[1528689976].serving == "Taster"


def test_parse_checkins_reads_username_and_rating():
    checkins = by_id(parse_checkins(fixture_text("untappd/craftstory_checkins.html")))
    c = checkins[1429774602]
    assert (c.username, c.rating) == ("user16", 4.0)


def test_parse_checkins_rating_is_none_when_absent():
    [c] = parse_checkins(AT_HOME_HTML)
    assert c.username == "user1"
    assert c.rating is None


def test_parse_checkins_survives_a_malformed_rating_without_losing_other_checkins():
    """One odd data-rating (bad markup, a future Untappd change) must not fail the whole page."""
    bad = AT_HOME_HTML.replace("1528967315", "1").replace(
        '<div class="rating-serving"><p class="serving"><img alt="Bottle"><span>Bottle</span></p></div>',
        '<div class="rating-serving"><p class="serving"><img alt="Bottle"><span>Bottle</span></p>'
        '<div class="caps " data-rating="N/A"></div></div>')
    other = AT_HOME_HTML.replace("1528967315", "2")
    checkins = by_id(parse_checkins(bad + other))
    assert checkins[1].rating is None
    assert checkins[2].rating is None   # the AT_HOME_HTML fixture itself has no rating markup


def test_parse_checkins_rating_of_zero_means_no_ratings_yet():
    html = AT_HOME_HTML.replace(
        '<div class="rating-serving"><p class="serving"><img alt="Bottle"><span>Bottle</span></p></div>',
        '<div class="rating-serving"><p class="serving"><img alt="Bottle"><span>Bottle</span></p>'
        '<div class="caps " data-rating="0"></div></div>')
    [c] = parse_checkins(html)
    assert c.rating is None


def test_browser_rewritten_time():
    # In a browser, refreshTime(".timezoner", "D MMM YY") turns the time into a date only.
    html = AT_HOME_HTML.replace("Sun, 16 Nov 2025 00:44:33 +0000", "6 Nov 25")
    [c] = parse_checkins(html)
    assert c.created_at == datetime(2025, 11, 6, tzinfo=timezone.utc)


def test_skips_duplicates_and_broken_items():
    no_beer = '<div class="item" data-checkin-id="5"><p class="text">no links</p><a class="time">6 Nov 25</a></div>'
    bad_time = AT_HOME_HTML.replace("1528967315", "6").replace("Sun, 16 Nov 2025 00:44:33 +0000", "2 hours ago")
    no_time = AT_HOME_HTML.replace("1528967315", "7").replace('class="time timezoner"', 'class="other"')
    html = AT_HOME_HTML + AT_HOME_HTML + no_beer + bad_time + no_time
    assert [c.checkin_id for c in parse_checkins(html)] == [1528967315]
    assert parse_checkins("<html><body>Nothing here</body></html>") == []


def test_checkins_to_sightings():
    checkins = parse_checkins(fixture_text("untappd/craftstory_checkins.html"))
    checkins += parse_checkins(fixture_text("untappd/vertigo_checkins.html"))
    checkins += parse_checkins(AT_HOME_HTML)
    sightings = checkins_to_sightings(checkins, CONFIG, "untappd_checkins", NOW, {})
    assert len(sightings) == 25                                   # at-home venue is not in config
    assert {s.place_id for s in sightings} == {"craft-story", "vertigo"}
    s = next(s for s in sightings if s.checkin_id == 1429774602)
    assert (s.place_id, s.source, s.kind, s.beer_key) == ("craft-story", "untappd_checkins", "checkin", "u:5698328")
    assert (s.name, s.title, s.brewery, s.untappd_beer_id) == (
        "Black Is Beautiful Volume 2", "Omnipollo Black Is Beautiful Volume 2", "Omnipollo", 5698328)
    assert s.seen_at == datetime(2024, 10, 31, 15, 50, 9, tzinfo=timezone.utc)   # check-in time, not now
    assert (s.serving, s.at_home, s.url) == (
        "Can", False, "https://untappd.com/b/omnipollo-black-is-beautiful-vol-2-ipa/5698328")
    assert (s.rating, s.style, s.abv, s.brewery_id) == (None, None, None, None)  # personal ratings never used


def test_checkins_to_sightings_url_falls_back_to_short_form_without_a_beer_href():
    no_href = Checkin(1, 2, "X", "Y", 12281551, "Craft Story", None, False, NOW)   # beer_url unset
    [s] = checkins_to_sightings([no_href], CONFIG, "untappd_checkins", NOW, {})
    assert s.url == "https://untappd.com/beer/2"


def test_checkins_to_sightings_source_and_at_home_passthrough():
    home = place("home", 9917985)
    config = Config(places={"home": home}, breweries=(), settings=Settings())
    no_venue = Checkin(1, 2, "X", "Y", None, None, None, False, NOW)
    [s] = checkins_to_sightings(parse_checkins(AT_HOME_HTML) + [no_venue], config, "untappd_brewery", NOW, {})
    assert (s.source, s.kind, s.at_home, s.place_id, s.serving) == ("untappd_brewery", "checkin", True, "home", "Bottle")


def test_checkins_to_sightings_maps_venue_of_menu_place():
    # Brewery-page check-ins at a place with a menu still map; rules drop them later.
    config = Config(places={"cs": place("cs", 12281551, "untappd_menu")}, breweries=(), settings=Settings())
    sightings = checkins_to_sightings(
        parse_checkins(fixture_text("untappd/craftstory_checkins.html")), config, "untappd_brewery", NOW, {})
    assert len(sightings) == 20 and {s.place_id for s in sightings} == {"cs"}


def test_fetch_ok():
    client = FakeClient(fixture_text("untappd/craftstory_checkins.html"))
    result = fetch_venue_checkins(client, CRAFT_STORY, CONFIG, NOW, {})
    assert client.urls == [CRAFT_STORY_URL]
    assert (result.key, result.source, result.ok, result.error, result.place_id) == (
        "untappd_checkins:craft-story", "untappd_checkins", True, None, "craft-story")
    assert len(result.sightings) == 20
    assert {s.place_id for s in result.sightings} == {"craft-story"}
    assert result.sightings[0].checkin_id == 1429774602
    assert result.venue_meta == {
        "venue_id": 12281551, "name": "Craft-Story", "url": CRAFT_STORY_URL,
        "logo": None, "verified": False,   # M-6: a generic Foursquare category icon is not a real logo
    }
    assert len(result.venue_checkins) == 20
    assert all(vc.venue_id == 12281551 for vc in result.venue_checkins)


def test_fetch_carries_raw_checkins_for_schedule_and_log():
    """Phase 2 (overflow/quiet scheduling) and Phase 1 (the check-in log) both need the raw per-check-in
    data (username, rating, venue) beyond what Sighting/VenueCheckin expose."""
    html = fixture_text("untappd/craftstory_checkins.html")
    result = fetch_venue_checkins(FakeClient(html), CRAFT_STORY, CONFIG, NOW, {})
    assert result.checkins == parse_checkins(html)


def test_fetch_error():
    for kind in ("cloudflare", "network", "blocked"):
        result = fetch_venue_checkins(FakeClient(error=FetchError(kind, CRAFT_STORY_URL)), CRAFT_STORY, CONFIG, NOW, {})
        assert (result.key, result.ok, result.error, result.sightings) == (
            "untappd_checkins:craft-story", False, kind, [])


def test_fetch_empty_page():
    result = fetch_venue_checkins(FakeClient("<html><body></body></html>"), CRAFT_STORY, CONFIG, NOW, {})
    assert (result.key, result.source, result.ok, result.error, result.sightings) == (
        "untappd_checkins:craft-story", "untappd_checkins", False, "empty", [])
    assert result.venue_meta is None and result.venue_checkins == []


# --- multi-venue places (v1.1) -------------------------------------------------

class FakeMultiClient:
    """Like FakeClient, but returns different html per url (each venue page of a multi-venue place)."""

    def __init__(self, by_url: dict[str, str]):
        self.by_url, self.urls = by_url, []

    def get(self, url):
        self.urls.append(url)
        return self.by_url[url]


MULTI = Place(id="beer-academy", name="Beer Academy", kind="brewpub", sources={
    "untappd_checkins": {"venues": [
        {"slug": "beer-academy", "venue_id": 12281551, "address": "Московян 8"},
        {"slug": "vertigo", "venue_id": 11856429, "address": "Абовяна 10"},
    ]},
})
MULTI_CONFIG = Config(places={"beer-academy": MULTI}, breweries=(), settings=Settings())
MAIN_URL, BRANCH_URL = "https://untappd.com/v/beer-academy/12281551", "https://untappd.com/v/vertigo/11856429"


def test_fetch_multi_venue_merges_both_venues():
    client = FakeMultiClient({
        MAIN_URL: fixture_text("untappd/craftstory_checkins.html"),   # its own check-ins carry venue_id 12281551
        BRANCH_URL: fixture_text("untappd/vertigo_checkins.html"),
    })
    result = fetch_venue_checkins(client, MULTI, MULTI_CONFIG, NOW, {})
    assert client.urls == [MAIN_URL, BRANCH_URL]                      # both venues fetched (Untappd budget)
    assert result.ok and result.error is None
    assert len(result.sightings) == 25                                # 20 + 5, all mapped to the one place
    assert {s.place_id for s in result.sightings} == {"beer-academy"}
    assert len(result.venue_checkins) == 25
    assert result.venue_meta == {                                     # the main (first) venue's own page
        "venue_id": 12281551, "name": "Beer Academy", "url": MAIN_URL, "logo": None, "verified": False,
    }


def test_fetch_multi_venue_second_venue_failure_fails_the_whole_result():
    client = FakeMultiClient({MAIN_URL: fixture_text("untappd/craftstory_checkins.html"),
                              BRANCH_URL: "<html><body></body></html>"})
    result = fetch_venue_checkins(client, MULTI, MULTI_CONFIG, NOW, {})
    assert (result.ok, result.error, result.sightings) == (False, "empty", [])


def test_checkins_to_venue_checkins():
    checkins = parse_checkins(fixture_text("untappd/craftstory_checkins.html"))
    checkins += parse_checkins(AT_HOME_HTML)   # at-home checkin must be dropped
    checkins += [Checkin(1, 2, "X", "Y", None, None, None, False, NOW)]   # no venue must be dropped
    vcs = checkins_to_venue_checkins(checkins)
    assert len(vcs) == 20
    assert all(isinstance(vc, VenueCheckin) for vc in vcs)
    vc = next(vc for vc in vcs if vc.checkin_id == 1429774602)
    assert (vc.venue_id, vc.venue_name, vc.venue_url, vc.at) == (
        12281551, "Craft Story", "https://untappd.com/v/craft-story/12281551",
        datetime(2024, 10, 31, 15, 50, 9, tzinfo=timezone.utc))


def test_parse_venue_meta_verified_with_photo_logo():
    meta = parse_venue_meta(fixture_text("untappd/vertigo_checkins.html"))
    assert meta == {
        "logo": "https://assets.untappd.com/venuelogos/venue_11856429_fb656e75_bg_176.png?v=1",
        "verified": True,
    }


def test_parse_venue_meta_unverified():
    meta = parse_venue_meta(fixture_text("untappd/craftstory_checkins.html"))
    assert meta["verified"] is False
    assert meta["logo"] is None   # M-6: generic Foursquare category icon, not a real venue logo


def test_parse_venue_meta_generic_category_icon_is_not_a_logo():
    html = ('<div class="venue-header"><div class="logo">'
           '<img src="https://ss3.4sqi.net/img/categories_v2/nightlife/pub_bg_512.png"></div></div>')
    assert parse_venue_meta(html) == {"logo": None, "verified": False}


def test_parse_venue_meta_missing_header_is_none():
    assert parse_venue_meta("<html><body>Nothing</body></html>") is None


# --- v1.1 city check: venue location -------------------------------------------------------------

FOREIGN_VENUE_HTML = """
<script type="application/ld+json">
{"@context":"http:\\/\\/schema.org\\/","@type":"Location","name":"Old Tbilisi Brewery",
 "address":{"@type":"PostalAddress","streetAddress":"1 Rustaveli Ave","addressLocality":"Tbilisi",
 "addressCountry":"Georgia"}}
</script>
"""


@pytest.mark.parametrize("fixture", ["craftstory_checkins.html", "vertigo_checkins.html", "gargoyle_menu.html"])
def test_parse_venue_location_from_yerevan_fixtures_is_armenia(fixture):
    loc = parse_venue_location(fixture_text(f"untappd/{fixture}"))
    assert loc is not None and is_armenia_location(loc) is True


def test_parse_venue_location_foreign_country():
    loc = parse_venue_location(FOREIGN_VENUE_HTML)
    assert loc == {"locality": "Tbilisi", "country": "Georgia"}
    assert is_armenia_location(loc) is False


def test_parse_venue_location_missing_block_is_none():
    assert parse_venue_location("<html><body>Nothing</body></html>") is None
    assert is_armenia_location(None) is False


# --- I-1: type safety against unexpected JSON-LD shapes ------------------------------------------

def test_parse_venue_location_json_ld_as_a_list_of_items():
    """Some pages wrap JSON-LD objects in a list instead of a bare object."""
    html = """<script type="application/ld+json">
    [{"@type":"BreadcrumbList"}, {"@type":"Location","address":{"addressLocality":"Yerevan Հայաստան"}}]
    </script>"""
    loc = parse_venue_location(html)
    assert loc == {"locality": "Yerevan", "country": "Armenia"}


def test_parse_venue_location_list_of_non_dict_items_is_ignored():
    html = '<script type="application/ld+json">["just", "a", "list", "of", "strings"]</script>'
    assert parse_venue_location(html) is None


def test_parse_venue_location_string_address_is_ignored():
    html = ('<script type="application/ld+json">'
           '{"@type":"Location","address":"1 Rustaveli Ave, Tbilisi"}</script>')
    assert parse_venue_location(html) is None


def test_parse_venue_location_garbage_html_is_none():
    assert parse_venue_location("<<<not even html>>>") is None
    assert parse_venue_location("") is None


# --- M-1: derive country from the text after the city in addressLocality -------------------------

def test_parse_venue_location_derives_armenia_from_locality_suffix():
    html = ('<script type="application/ld+json">'
           '{"@type":"Location","address":{"addressLocality":"Gyumri Հայաստան"}}</script>')
    assert parse_venue_location(html) == {"locality": "Gyumri", "country": "Armenia"}


def test_parse_venue_location_derives_armenia_from_english_suffix():
    html = ('<script type="application/ld+json">'
           '{"@type":"Location","address":{"addressLocality":"Yerevan Armenia"}}</script>')
    assert parse_venue_location(html) == {"locality": "Yerevan", "country": "Armenia"}


def test_parse_venue_location_unrecognized_suffix_is_left_alone():
    html = ('<script type="application/ld+json">'
           '{"@type":"Location","address":{"addressLocality":"Some Place"}}</script>')
    assert parse_venue_location(html) == {"locality": "Some Place", "country": None}


def test_parse_venue_location_explicit_country_is_not_overridden():
    assert parse_venue_location(FOREIGN_VENUE_HTML) == {"locality": "Tbilisi", "country": "Georgia"}


# --- I-3: Yerevan-only visibility, distinct from "is Armenia" ------------------------------------

@pytest.mark.parametrize("city, yerevan", [
    ("Yerevan", True), ("Ереван", True), ("Երևան", True), ("Gyumri", False), (None, False), ("", False),
])
def test_is_yerevan_city(city, yerevan):
    assert is_yerevan_city(city) is yerevan


@pytest.mark.parametrize("loc, armenia", [
    ({"locality": "Yerevan Հայաստան", "country": None}, True),
    ({"locality": "Ереван", "country": None}, True),
    ({"locality": "Tbilisi", "country": None}, False),           # no country field: decided from the city
    ({"locality": "Yerevan", "country": "Georgia"}, False),      # a country field, if present, wins
])
def test_is_armenia_location_rules(loc, armenia):
    assert is_armenia_location(loc) is armenia


def test_fetch_other_venue_is_bad_response():
    # All check-ins name another venue id (e.g. Untappd merged the venue): fail loudly, not "ok with 0".
    moved = place("craft-story", 99)
    config = Config(places={"craft-story": moved}, breweries=(), settings=Settings())
    result = fetch_venue_checkins(FakeClient(fixture_text("untappd/craftstory_checkins.html")), moved, config, NOW, {})
    assert (result.ok, result.error, result.sightings) == (False, "bad_response", [])


def test_checkin_time_prefers_data_gregtime_over_relative_text():
    """Live pages (2026-09) rewrite fresh check-in times to e.g. '3 hours ago'; the exact time stays in
    data-gregtime. Without it, a busy brewery page parsed to zero check-ins."""
    from taps.sources.untappd_checkins import parse_checkins
    html = """<div class="item " data-checkin-id="1603604272"><div class="">
      <div class="checkin"><div class="top">
      <p class="text"><a href="/user/anon" class="user">User</a> is drinking an
        <a href="/b/dargett-brewery-india-pale-ale-vertigo/1518447">India Pale Ale (Vertigo)</a> by
        <a href="/Dargett">Dargett Brewery</a> at <a href="/v/dargett-craft-brewery/4640403">Dargett Craft Brewery</a></p>
      <p class="serving"><span>Draft</span></p></div>
      <div class="bottom"><a href="/user/anon/checkin/1603604272" class="time timezoner"
        data-gregtime="Thu, 24 Sep 2026 11:24:43 +0000">3 hours ago</a></div></div></div></div>"""
    [c] = parse_checkins(html)
    assert c.checkin_id == 1603604272 and c.venue_id == 4640403 and c.serving == "Draft"
    assert c.created_at.isoformat() == "2026-09-24T11:24:43+00:00"


# A verified venue's main page (Gargoyle, redacted real page) shows the drink menu instead of the check-in
# stream: no div.item, only the compact left-column div.venue-activity list (5 latest check-ins).
GARGOYLE = place("gargoyle", 12252462)
GARGOYLE_URL = "https://untappd.com/v/gargoyle/12252462"


def test_verified_venue_menu_page_has_no_stream_items():
    assert parse_checkins(fixture_text("untappd/gargoyle_verified_main.html")) == []


def test_parse_compact_checkins_verified_venue():
    checkins = parse_compact_checkins(fixture_text("untappd/gargoyle_verified_main.html"), 12252462, "Gargoyle Bar",
                                      "https://untappd.com/v/gargoyle-bar/12252462")
    assert [c.checkin_id for c in checkins] == [1604660080, 1604422118, 1604322106, 1604279097, 1604264075]
    first = checkins[0]
    assert (first.beer_id, first.beer_name, first.brewery) == (6745209, "Rare Bird. Mosaic / Motueka", "Plan B Brewery")
    assert (first.venue_id, first.venue_name, first.serving, first.at_home) == (12252462, "Gargoyle Bar", None, False)
    assert first.created_at == datetime(2026, 9, 27, 17, 7, 27, tzinfo=timezone.utc)
    assert first.beer_url == "https://untappd.com/b/plan-b-brewery-rare-bird-mosaic-motueka/6745209"
    assert first.rating == 3.75   # the check-in's own rating


def test_parse_compact_checkins_without_the_list_is_empty():
    assert parse_compact_checkins("<html></html>", 1, "X", "u") == []


def test_compact_activity_uses_the_checkin_author_and_respects_privacy_and_duplicates():
    from taps.checkin_log import record_checkins

    html = fixture_text("untappd/gargoyle_verified_main.html").replace("/user/anon/", "/user/Alex_3/")
    rows = parse_compact_checkins(html, 12252462, "Gargoyle", GARGOYLE_URL)
    assert [c.username for c in rows] == ["Alex_3"] * 5
    now = datetime(2026, 9, 28, tzinfo=timezone.utc)
    assert len(record_checkins([], rows + rows, {12252462}, set(), now)) == 5
    assert record_checkins([], rows, {12252462}, {"@alex_3"}, now) == []


def test_compact_activity_accepts_server_time_and_keeps_missing_authors_anonymous():
    html = fixture_text("untappd/beatles_menu.html")
    rows = parse_compact_checkins(html, 2162817, "Beatles", "url")
    assert len(rows) == 5
    assert rows[0].username == "user16"
    assert rows[0].created_at == datetime(2025, 7, 19, 12, 55, 23, tzinfo=timezone.utc)
    html = html.replace("/user/user16/checkin/1497512942", "/checkin/1497512942")
    rows = parse_compact_checkins(html, 2162817, "Beatles", "url")
    assert rows[0].checkin_id == 1497512942 and rows[0].username is None


def test_compact_activity_never_replaces_checkin_time_with_a_short_browser_date():
    html = fixture_text("untappd/beatles_menu.html").replace("Sat, 19 Jul 2025 12:55:23 +0000", "19 Jul 25")
    rows = parse_compact_checkins(html, 2162817, "Beatles", "url")
    assert rows and 1497512942 not in {c.checkin_id for c in rows}


def test_venue_photos_fill_only_missing_compact_author_by_id():
    from taps.checkin_log import record_checkins

    html = fixture_text("untappd/gargoyle_verified_main.html")
    photos, activity = html.split('<div class="venue-activity">')
    photos = photos.replace("/user/anon/", "/user/Photo-3/")
    activity = activity.replace("/user/anon/checkin/", "/checkin/").replace(
        'href="/checkin/1604264075"', 'href="/user/Known/checkin/1604264075"')
    html = photos + '<div class="venue-activity">' + activity
    rows = parse_compact_checkins(html, 12252462, "Gargoyle", GARGOYLE_URL)
    assert [c.username for c in rows] == [None, None, None, "Photo-3", "Known"]
    assert supplemental_checkins(html, 12252462, "Gargoyle", GARGOYLE_URL) == rows
    now = datetime(2026, 9, 28, tzinfo=timezone.utc)
    assert record_checkins([], rows, set(), set(), now) == []
    log = record_checkins([], rows, {12252462}, {"@photo-3"}, now)
    assert [(e.id, e.username) for e in log] == [(1604264075, "Known")]


def test_venue_photos_fill_only_missing_stream_author_without_another_request():
    html = fixture_text("untappd/craftstory_checkins.html")
    expected = parse_checkins(html)
    html = html.replace('href="/user/user16"', 'href="#"').replace(
        '/user/user16/checkin/1429774602', '/checkin/1429774602')
    html = html.replace('href="/checkin/1429774602"', 'href="/user/Photo_3/checkin/1429774602/"', 1)
    expected[0] = replace(expected[0], username="Photo_3", fallback_author=True)
    client = FakeClient(html)
    result = fetch_venue_checkins(client, CRAFT_STORY, CONFIG, NOW, {})
    assert client.urls == [CRAFT_STORY_URL]
    assert result.checkins == expected
    assert supplemental_checkins(html, 12281551, "Craft Story", CRAFT_STORY_URL) == expected


def test_photo_cannot_override_known_author_via_duplicate_compact_activity():
    entry = """<li><span class="time"><a href="/checkin/1">Thu, 24 Sep 2026 11:24:43 +0000</a></span>
        <a href="/b/ipa/8">IPA</a></li>"""
    known = entry.replace("/checkin/1", "/user/Known/checkin/1")
    html = f"""<div class="venue-page" data-venue-id="7"></div>
        <div class="venue-activity">{known}{entry}</div>
        <div class="venue-photos"><div class="photo-boxes"><a href="/user/Other/checkin/1"></a></div></div>"""
    assert [c.username for c in parse_compact_checkins(html, 7, "Pub", "url")] == ["Known", None]


def test_venue_photos_require_unambiguous_local_links_and_complete_activity():
    def item(cid, venue="7", stamp="Thu, 24 Sep 2026 11:24:43 +0000"):
        return f"""<div class="item" data-checkin-id="{cid}"><p class="text">
        <a href="/b/ipa/8">IPA</a><a href="/v/pub/{venue}">Pub</a></p>
        <a class="time">{stamp}</a></div>"""

    page = '<div class="venue-page" data-venue-id="7"></div>'
    rows = "".join(item(i) for i in range(1, 9)) + item(9, "8") + item(10, stamp="24 Sep 26")
    photos = """<div class="venue-photos"><div class="photo-boxes">
      <a href="/user/Alex/checkin/1"></a><a href="/user/Alex/checkin/1"></a>
      <a href="/user/Alex/checkin/2"></a><a href="/user/Bob/checkin/2"></a><a href="/user/Alex/checkin/2"></a>
      <a href="https://example.org/user/Bob/checkin/3"></a><a href="/user/Anon/checkin/4"></a>
      <a href="/user/anonymous/checkin/5"></a><a href="/user/a%2Fb/checkin/6"></a>
      <a href="/user/Alex/checkin/7?extra"></a><a href="/user/Alex/checkin/9"></a>
      <a href="/user/Alex/checkin/10"></a><a href="/user/Alex/checkin/11"></a>
    </div><a href="/user/Alex/checkin/8"></a></div>"""
    expected = parse_checkins(rows)
    assert parse_checkins(rows + photos) == expected
    expected[0] = replace(expected[0], username="Alex", fallback_author=True)
    assert parse_checkins(page + rows + photos) == expected


def test_supplemental_feed_requires_exact_time_and_matching_public_venue():
    def item(cid, venue, time="Thu, 24 Sep 2026 11:24:43 +0000"):
        return f"""<div class="item" data-checkin-id="{cid}"><p class="text">
        <a href="/user/visitor">Visitor</a><a href="/b/ipa/8">IPA</a>{venue}</p>
        <a class="time">{time}</a></div>"""

    pub = '<a href="/v/pub/7">Pub</a>'
    rows = (item(1, pub) + item(2, pub, "24 Sep 26") + item(3, "") + item(4, '<a href="/v/other/8">Other</a>')
            + item(5, '<a href="/v/pub/7">Untappd at Home</a>'))
    page = '<div class="venue-page" data-venue-id="7"></div>'
    assert [c.checkin_id for c in supplemental_checkins(page + rows, 7, "Pub", "url")] == [1]
    anonymous = item(6, pub).replace('<a href="/user/visitor">Visitor</a>', '')
    [extra] = supplemental_checkins(page + anonymous, 7, "Pub", "url")
    assert extra.checkin_id == 6 and extra.username is None and extra.exact_time
    assert supplemental_checkins(rows, 7, "Pub", "url") == []
    assert supplemental_checkins(page + rows, 8, "Other", "url") == []


def test_short_date_cannot_overwrite_an_exact_checkin_from_another_feed():
    from taps.checkin_log import record_checkins

    html = fixture_text("untappd/vertigo_checkins.html")
    when = datetime(2025, 9, 25, tzinfo=timezone.utc)
    [exact] = [c for c in supplemental_checkins(html, 11856429, "Vertigo", "url") if c.checkin_id == 1515988927]
    dated = html.replace("Wed, 24 Sep 2025 20:46:45 +0000", "24 Sep 25")
    [short] = [c for c in parse_checkins(dated) if c.checkin_id == exact.checkin_id]
    assert short.created_at.hour == 0
    log = record_checkins([], [exact, short], {11856429}, set(), when)
    assert log[0].time == exact.created_at.isoformat()
    assert record_checkins(log, [short], {11856429}, set(), when) == log


def test_morning_compact_feed_does_not_assume_the_requested_venue_after_a_redirect():
    client = FakeClient(fixture_text("untappd/beatles_menu.html"))
    config = Config(places={"gargoyle": GARGOYLE}, breweries=(), settings=Settings())
    result = fetch_venue_checkins(client, GARGOYLE, config, NOW, {})
    assert not result.ok and not result.checkins and not result.venue_checkins


def test_fetch_verified_venue_falls_back_to_compact_list_in_one_page():
    client = FakeClient(fixture_text("untappd/gargoyle_verified_main.html"))
    config = Config(places={"gargoyle": GARGOYLE}, breweries=(), settings=Settings())
    result = fetch_venue_checkins(client, GARGOYLE, config, NOW, {})
    assert client.urls == [GARGOYLE_URL]                     # no second page (Untappd budget)
    assert result.ok and result.error is None
    assert len(result.sightings) == 5 and {s.place_id for s in result.sightings} == {"gargoyle"}
    assert len(result.checkins) == 5
    assert result.venue_meta["verified"] is True             # the header of the same page


def test_target_country_and_city_match_valencia_ignoring_accents():
    from taps.config import CityConfig
    from taps.sources.untappd_checkins import is_target_city, is_target_country
    vlc = CityConfig(
        id="valencia",
        timezone="Europe/Madrid",
        country="Spain",
        country_codes=("spain", "es"),
        country_suffixes=("spain", "españa"),
        city_markers=("valencia", "valència"),
    )
    assert is_target_country({"locality": "València", "country": "Spain"}, vlc)
    assert is_target_country({"locality": "Valencia", "country": "ES"}, vlc)
    assert not is_target_country({"locality": "Madrid", "country": "Armenia"}, vlc)
    from taps.sources.untappd_checkins import _split_locality
    assert _split_locality("Valencia, Spain", vlc) == ("Valencia", "Spain")
    assert is_target_city("València", vlc)
    assert is_target_city("Valencia", vlc)
    assert not is_target_city("Valencia", vlc, "Venezuela")
    assert not is_target_city("Valenciana", vlc)
    assert not is_target_country({"locality": "Valencia, Venezuela"}, vlc)
    assert not is_target_city("Alicante", vlc)
    assert not is_target_city("Yerevan", vlc)


def test_tagged_friend_is_not_the_author_or_the_brewery():
    html = AT_HOME_HTML.replace('<a href="/user/user1" class="user">User</a>', 'Someone').replace(
        '</p>', ' with <a href="/user/Friend">Friend</a></p>', 1)
    [row] = parse_checkins(html)
    assert row.username == "user1" and row.fallback_author
    [row] = parse_checkins(html.replace('/user/user1/checkin/', '/checkin/').replace(
        '<a href="/Dargett">Dargett Brewery</a>', ''))
    assert row.username is None and not row.brewery


def test_conflicting_authors_cannot_be_resolved_by_photos_or_a_duplicate():
    item = AT_HOME_HTML.replace("Untappd at Home", "Local pub")
    photos = '''<div class="venue-page" data-venue-id="9917985"></div>
    <div class="venue-photos"><div class="photo-boxes"><a href="/user/Other/checkin/1528967315"></a></div></div>'''
    for conflict in (item.replace("/user/user1/checkin/", "/user/Other/checkin/"),
                     item + item.replace("/user/user1", "/user/Other"),
                     item.replace("/checkin/1528967315", "/checkin/123")):
        [row] = parse_checkins(photos + conflict)
        assert row.username is None


def test_beer_page_requires_canonical_beer_matching_permalink_and_actual_venue():
    from taps.sources.untappd_checkins import beer_page_checkins
    canonical = '<link rel="canonical" href="https://untappd.com/b/dargett/1518439">'
    item = AT_HOME_HTML.replace('Untappd at Home', 'Pub')
    [row] = beer_page_checkins(canonical + item, 1518439)
    assert (row.checkin_id, row.venue_id, row.username) == (1528967315, 9917985, "user1")
    assert row.from_beer_page and row.fallback_author and row.rating is None
    extra_time = '<a class="time">Sun, 16 Nov 2025 00:44:33 +0000</a>'
    for bad in (AT_HOME_HTML, item.replace('<div class="bottom">', '<div class="bottom">' + extra_time),
                item.replace(' at <a href="/v/at-home/9917985">Pub</a>', ''),
                item.replace("/user/user1/checkin/", "/checkin/"), item.replace("/user/user1", "/user/anon"),
                item.replace("Sun, 16 Nov 2025 00:44:33 +0000", "16 Nov 25"),
                item.replace("/1518439", "/777"), item.replace("/user/user1/checkin/", "/user/Other/checkin/"),
                item + item.replace("/user/user1", "/user/Other")):
        assert not beer_page_checkins(canonical + bad, 1518439)
    assert not beer_page_checkins(item, 1518439)
    assert not beer_page_checkins(canonical.replace("1518439", "777") + item, 1518439)

def test_duplicate_with_an_exact_time_wins_in_either_order():
    dated = AT_HOME_HTML.replace("Sun, 16 Nov 2025 00:44:33 +0000", "16 Nov 25")
    [expected] = parse_checkins(AT_HOME_HTML)
    for items in (dated + AT_HOME_HTML, AT_HOME_HTML + dated):
        assert parse_checkins(items) == [expected]
