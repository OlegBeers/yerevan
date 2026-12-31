"""The RU | EN interface of site/index.html, run for real: Chrome driven by Playwright, the page and its data.json served
from memory (no network). Skipped where neither the installed Chrome nor Playwright's Chromium can be launched."""
import base64
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

PAGE = Path(__file__).resolve().parent.parent / "site" / "index.html"
ORIGIN = "https://taps.test"
CYRILLIC = re.compile(r"[\u0400-\u04FF]")
TABS = ("tab-all", "tab-bars", "tab-shops", "tab-venues")
SHOP_IDS = ("beercity", "parma")
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def make_data(*, generated_ago=timedelta(hours=5), rows=None):
    """A data.json with every kind of row, place and venue the page draws. All names are Latin, so any Cyrillic that shows
    up on the English page is interface text nobody translated."""
    now = datetime.now(timezone.utc)

    def ago(**delta):
        return (now - timedelta(**delta)).isoformat(timespec="seconds")

    def place(id, name, section, **kw):
        return {"id": id, "name": name, "kind": "shop" if section == "shops" else "bar", "section": section,
                "last_ok": None, "menu_updated_at": None, "failing": False, "failing_days": 0, "logo": None,
                "verified": False, "untappd_url": None, "address": None, "map_url": None, **kw}

    def row(place_id, name, badge, hours=10, **kw):
        return {"place_id": place_id, "section": "shops" if place_id in SHOP_IDS else "bars", "beer_key": f"n:{name.lower()}",
                "name": name, "brewery": "Test Brewery", "style": None, "style_group": None, "abv": None, "ibu": None,
                "rating": None, "price_amd": None, "volume_ml": None, "container": None, "url": None, "serving": None,
                "shop_url": None, "country": None, "servings": None, "style_inferred": False, "badge": badge,
                "since": now.date().isoformat(), "since_at": ago(hours=hours), "seen_days_ago": None, "new": False,
                "star": False, "by": None, "beer_logo": None, "shop_name": None, "match_via": None, **kw}

    map_url = "https://yandex.com/maps/?text=Test"
    places = [
        place("gargoyle", "Gargoyle Bar", "bars", verified=True, address="1 Test St", map_url=map_url,
              untappd_url="https://untappd.com/v/gargoyle-bar/1", last_ok=ago(seconds=5), menu_updated_at=ago(days=2)),
        place("beatles", "Beatles Pub", "bars", failing=True, failing_days=3, last_ok=ago(days=3), map_url=map_url,
              menu_updated_at=ago(days=1)),
        place("ferment", "Ferment Bar", "bars", failing=True, menu_updated_at=ago(seconds=5)),
        place("newbar", "New Bar", "bars"),
        place("beercity", "Beer City", "shops", address="2 Test Ave", last_ok=ago(days=1)),
        place("parma", "Parma", "shops", last_ok=ago(days=5)),
    ]
    rows = rows if rows is not None else [
        row("gargoyle", "Test IPA", "menu", hours=3, style="IPA", style_group="IPA", abv=6.5, ibu=60, rating=4.25,
            price_amd=2800, volume_ml=400, container="draft", url="https://untappd.com/b/test-ipa/1", new=True,
            star=True, country="Armenia"),
        row("beatles", "Dark Stout", "checkin", hours=30, style="Stout", style_group="Stout", abv=8.0, rating=3.9,
            serving="Draft", seen_days_ago=0),
        row("beatles", "Tiny Ale", "checkin", hours=31, serving="Taster", seen_days_ago=1),
        row("beatles", "Cask Ale", "checkin", hours=32, serving="Cask", seen_days_ago=5),
        row("beatles", "Mystery Ale", "checkin", hours=33),
        row("ferment", "Friend Sour", "manual", hours=40, by="Ivan"),
        row("ferment", "Anon Gose", "manual", hours=41),
        row("beercity", "Shop Pils", "shop", hours=50, style="Pilsner", style_group="Pilsner", style_inferred=True,
            container="can", volume_ml=500, price_amd=900, country="Czech Republic", shop_url="https://shop.test/pils"),
        row("parma", "Odd Lager", "shop", hours=51, container="tin", price_amd=700, country="Freedonia"),
        # one beer at a bar (two servings) and at a shop (called something else there): one card, two place lines
        row("gargoyle", "Multi Beer", "menu", hours=60, group_key="u:99", beer_key="u:99", abv=5.0, price_amd=2800,
            container="draft", servings=[{"container": "draft", "price_amd": 2800},
                                         {"container": "bottle", "price_amd": 1500, "volume_ml": 330}]),
        row("beercity", "Multi Beer", "shop", hours=61, group_key="u:99", shop_name="Multi Beer 0.33l", match_via="search",
            container="bottle", price_amd=1500, volume_ml=330, shop_url="https://shop.test/multi"),
    ]
    venues = [{"name": f"Venue {n}", "url": None, "logo": None, "verified": False, "checkins_30d": n,
               "last_checkin": ago(days=n) if n != 22 else None, "tracked": n % 2 == 1,
               "address": "3 Test Rd" if n < 5 else None, "map_url": map_url} for n in (1, 2, 5, 11, 21, 22)]
    return {"generated_at": (now - generated_ago).isoformat(timespec="seconds"), "started_at": "2026-08-01T00:00:00+00:00",
            "hot_rating": 4.1, "places": places, "rows": rows, "venues": venues, "matches": []}


# every string the page shows, wherever it hides: text, tooltips, labels, placeholders, the title and the description
STRINGS_JS = """() => {
  const out = [document.title, document.querySelector('meta[name=description]').content];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode())
    if (!['SCRIPT', 'STYLE'].includes(n.parentElement.tagName) && n.textContent.trim()) out.push(n.textContent.trim());
  for (const el of document.querySelectorAll('[aria-label],[title],[placeholder]')) {
    if (el.closest('.lang button')) continue;   // "Русский" / "English": each language is named in its own
    for (const a of ['aria-label', 'title', 'placeholder']) if (el.hasAttribute(a)) out.push(el.getAttribute(a));
  }
  return out;
}"""


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as playwright:
        for options in ({"channel": "chrome"}, {}):   # the installed Chrome first, then Playwright's own Chromium
            try:
                browser = playwright.chromium.launch(**options)
                break
            except sync_api.Error:
                continue
        else:
            pytest.skip("no Chrome or Chromium to run the page in")
        yield browser
        browser.close()


@pytest.fixture
def open_page(browser):
    """open_page(...) -> (page, problems): the page loaded with its data, and the list that collects script errors."""
    contexts = []

    def open_page(data=None, *, locale="en-US", query="", width=1280, status=200, storage_blocked=False, spanish_city=False):
        context = browser.new_context(locale=locale, viewport={"width": width, "height": 900})
        context.set_default_timeout(5000)   # everything is served from memory: a broken page should fail fast
        contexts.append(context)
        if storage_blocked:
            context.add_init_script("Object.defineProperty(window, 'localStorage', "
                                    "{ get() { throw new DOMException('blocked', 'SecurityError'); } });")
        page = context.new_page()
        problems = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.on("console", lambda msg: problems.append(msg.text) if msg.type == "error" and status == 200 else None)

        def serve(route):
            url = urlsplit(route.request.url)
            if url.path.endswith("/index.html"):
                html = PAGE.read_text(encoding="utf-8")
                if spanish_city:
                    html = html.replace("<body>", """<body data-city='{"id":"valencia","languages":["ru","en","es"]}'>""")
                route.fulfill(body=html, content_type="text/html; charset=utf-8")
            elif url.path.endswith("/data.json"):
                route.fulfill(status=status, json=data if data is not None else make_data())
            elif url.netloc.startswith("fonts."):
                route.fulfill(body="", content_type="text/css")
            elif url.netloc == "logo.test" and url.path == "/ok.png":
                route.fulfill(body=PNG, content_type="image/png")
            else:
                route.abort()

        page.route("**/*", serve)
        page.goto(f"{ORIGIN}/index.html{query}")
        page.wait_for_selector("#rows > *")
        return page, problems

    yield open_page
    for context in contexts:
        context.close()


def strings(page):
    return page.evaluate(STRINGS_JS)


def text(page, selector):
    return " ".join((page.text_content(selector) or "").split())


def titles(page, selector):
    return page.eval_on_selector_all(selector, "els => els.map((e) => e.title)")


def venue_lines(page):
    return page.eval_on_selector_all("#venues li", "lis => lis.map((li) => [...li.querySelectorAll('.meta')].map((m) => m.textContent))")


def lang_state(page):
    return (page.get_attribute("html", "lang"),
            [page.get_attribute(f".lang [data-lang={lang}]", "aria-pressed") for lang in ("ru", "en")])


@pytest.mark.parametrize("locale, expected", [
    ("ru-RU", "ru"), ("ru", "ru"), ("en-US", "en"), ("en-GB", "en"), ("uk-UA", "en"), ("hy-AM", "en"), ("de-DE", "en"),
])
def test_the_first_visit_follows_the_browsers_language(open_page, locale, expected):
    page, problems = open_page(locale=locale)
    assert lang_state(page) == (expected, ["true", "false"] if expected == "ru" else ["false", "true"])
    assert text(page, "#tab-all") == ("🔎Всё пиво" if expected == "ru" else "🔎All beer")
    assert page.title() == ("Ереван на кранах" if expected == "ru" else "Yerevan on Tap")
    assert problems == []


def test_a_language_in_the_url_wins_over_the_browser_and_is_remembered(open_page):
    page, problems = open_page(locale="ru-RU", query="?lang=en")
    assert lang_state(page) == ("en", ["false", "true"])
    assert page.evaluate("localStorage.getItem('yerevan.lang')") == "en"
    page.goto(f"{ORIGIN}/index.html")            # next visit, no ?lang=: the remembered choice beats the browser's
    page.wait_for_selector("#rows > *")
    assert lang_state(page) == ("en", ["false", "true"])
    page.goto(f"{ORIGIN}/index.html?lang=RU")    # the URL beats the remembered choice; case does not matter
    page.wait_for_selector("#rows > *")
    assert lang_state(page) == ("ru", ["true", "false"])
    assert page.evaluate("localStorage.getItem('yerevan.lang')") == "ru"
    assert problems == []


@pytest.mark.parametrize("query", ["?lang=es", "?lang=fr", "?lang=", "?lang=toString", "?lang=__proto__", "?lang=constructor"])
def test_an_unknown_language_in_the_url_is_ignored(open_page, query):
    page, problems = open_page(locale="ru-RU", query=query)
    assert lang_state(page) == ("ru", ["true", "false"])
    assert page.evaluate("localStorage.getItem('yerevan.lang')") is None
    assert problems == []


def test_switching_repaints_in_place_and_keeps_the_filters_the_sort_and_the_open_tab(open_page):
    page, problems = open_page()
    page.evaluate("window.notReloaded = true")
    page.click("#tab-bars")
    page.fill("#search", "ipa")
    page.select_option("#sort", "rating")
    page.check("#only-new")
    page.click("#places .place:nth-child(2)")      # Gargoyle Bar

    def state():
        return (page.input_value("#search"), page.input_value("#sort"), page.is_checked("#only-new"),
                page.get_attribute("[data-section][aria-pressed=true]", "data-section"),
                text(page, "#places .place[aria-pressed=true]"), text(page, "#rows .beer"))

    before = state()
    assert before[:4] == ("ipa", "rating", True, "bars") and "Gargoyle Bar" in before[4]
    assert text(page, "#count") == "Showing 1 of 8"
    page.click(".lang [data-lang=ru]")
    assert state() == before and page.evaluate("window.notReloaded") is True
    assert text(page, "#count") == "Показано 1 из 8"
    assert [text(page, f"#sort option:nth-child({i})") for i in (1, 2, 3, 4)] == ["по новизне", "по рейтингу", "по крепости", "по цене"]
    page.click(".lang [data-lang=en]")
    assert state() == before and text(page, "#count") == "Showing 1 of 8"
    assert [text(page, f"#sort option:nth-child({i})") for i in (1, 2, 3, 4)] == ["newest", "rating", "ABV", "price"]
    assert problems == []


def test_the_switch_updates_html_lang_the_buttons_the_static_texts_and_what_it_remembers(open_page):
    page, problems = open_page(locale="ru-RU")
    page.click(".lang [data-lang=en]")
    assert lang_state(page) == ("en", ["false", "true"])
    assert page.evaluate("localStorage.getItem('yerevan.lang')") == "en"
    assert page.title() == "Yerevan on Tap"
    assert page.get_attribute("meta[name=description]", "content").startswith("Craft beer in Yerevan")
    assert page.get_attribute("#search", "placeholder") == "Name, style or brewery"
    assert page.get_attribute("#to-top", "aria-label") == "Back to top"
    page.click(".lang [data-lang=ru]")
    assert lang_state(page) == ("ru", ["true", "false"])
    assert page.evaluate("localStorage.getItem('yerevan.lang')") == "ru"
    assert page.get_attribute("#search", "placeholder") == "Название, стиль или пивоварня"
    assert problems == []


@pytest.mark.parametrize("width", [1280, 375])   # a table and cards
def test_the_english_page_has_no_russian_left_on_any_tab(open_page, width):
    page, problems = open_page(width=width)
    for tab in TABS:
        page.click(f"#{tab}")
        page.click(".lang [data-lang=ru]")           # the switch repaints whatever tab is open
        page.click(".lang [data-lang=en]")
        left = [s for s in strings(page) if CYRILLIC.search(s)]
        assert left == [], (tab, left)
    page.click("#tab-all")
    page.fill("#search", "no such beer")            # the "nothing found" message
    assert text(page, "#rows") == "Nothing found — try a different search or filter."
    assert [s for s in strings(page) if CYRILLIC.search(s)] == []
    assert problems == []


@pytest.mark.parametrize("width", [1280, 375])
def test_the_russian_page_has_no_english_interface_text_left(open_page, width):
    """The mirror image: a word that slipped past t() would stay in English on the Russian page."""
    page, problems = open_page(locale="ru-RU", width=width)
    words = re.compile(r"\b(?:today|yesterday|ago|updated|checked|menu|seen|draft|bottle|shop|listed|Showing|Beers|Nothing|"
                       r"Where|Appeared|Legend|Sources|Section|Language|Search|Sort|Back)\b")
    for tab in TABS:
        page.click(f"#{tab}")
        left = [s for s in strings(page) if words.search(s)]
        assert left == [], (tab, left)
    assert problems == []


def test_russian_wording_on_screen_is_what_the_page_has_always_said(open_page):
    page, problems = open_page(locale="ru-RU")
    assert text(page, "#count") == "Позиций: 10"
    assert text(page, "#updated") == "обновлено 5 ч назад"
    assert text(page, "#legend-star") == "⭐ — возможно, впервые в Ереване (с тех пор, как следим, с 01.08)"
    assert text(page, "#legend-hot") == "🔥 — рейтинг Untappd от 4.1"
    assert [text(page, f"thead th:nth-child({i})") for i in range(1, 9)] == [
        "Пиво", "Стиль", "Крепость", "IBU", "Рейтинг", "Цена", "Где", "Появилось"]
    rows = text(page, "#rows")
    for wanted in ("✅меню", "чекин", "👀розлив, видели сегодня", "👀дегустационный, видели вчера", "👀из бочки, видели 5 дней назад",
                   "✍️со слов (Ivan)", "🛒в магазине", "в магазине: Multi Beer 0.33l", "Чехия", "Freedonia", "Армения",
                   "розлив · 2800 ֏", "бутылка 330 мл · 1500 ֏", "банка 500 мл · 900 ֏", "400 мл · 2800 ֏"):
        assert wanted in rows, wanted
    assert titles(page, "#rows .chip-flag") == ["возможно, впервые в Ереване", "новинка за 7 дней"]
    assert "Верифицирован в Untappd" in titles(page, "#rows .verified")
    assert titles(page, "#rows .hot") == ["рейтинг Untappd"] and titles(page, "#rows .inferred") == ["определено по названию"]
    assert page.get_attribute("#rows .map-pin", "aria-label") == "Открыть на Яндекс Картах: 1 Test St"
    page.click("#tab-bars")
    tips = titles(page, "#places .place")
    assert tips[1].startswith("1 Test St · меню обновлено 2 дня назад · проверено сегодня в ")
    assert tips[2] == "меню обновлено вчера · не удалось проверить 3 дня"
    assert tips[3] == "меню обновлено сегодня · последняя проверка не удалась"
    assert tips[4] == "ещё не проверялось"
    assert text(page, "#places .place:first-child") == "Все"
    page.click("#tab-shops")
    tips = titles(page, "#places .place")
    assert re.fullmatch(r"2 Test Ave · проверено вчера в \d\d:\d\d", tips[1])
    assert re.fullmatch(r"проверено \d\d\.\d\d в \d\d:\d\d", tips[2])
    page.click("#tab-venues")
    lines = venue_lines(page)
    assert [line[0] for line in lines] == ["1 чекин за 60 дней", "2 чекина за 60 дней", "5 чекинов за 60 дней",
                                            "11 чекинов за 60 дней", "21 чекин за 60 дней", "22 чекина за 60 дней"]
    assert all(re.fullmatch(r"последний \d\d\.\d\d", line[1]) for line in lines[:5]) and len(lines[5]) == 1
    assert text(page, "#venues li:nth-child(1) .tracked-badge") == "в списке"
    assert page.get_attribute("#venues li:nth-child(6) .map-pin", "aria-label").startswith("Открыть на Яндекс Картах: ")   # no address: the pin alone
    assert problems == []


def test_english_wording_on_screen(open_page):
    page, problems = open_page()
    assert text(page, "#count") == "Beers: 10"
    assert text(page, "#updated") == "updated 5 h ago"
    assert text(page, "#legend-star") == "⭐ — possibly the first time in Yerevan (since we started tracking on 01.08)"
    assert text(page, "#legend-hot") == "🔥 — Untappd rating of 4.1 or higher"
    assert [text(page, f"thead th:nth-child({i})") for i in range(1, 9)] == [
        "Beer", "Style", "ABV", "IBU", "Rating", "Price", "Where", "Appeared"]
    rows = text(page, "#rows")
    for wanted in ("✅menu", "check-in", "👀draft, seen today", "👀taster, seen yesterday", "👀cask, seen 5 days ago",
                   "✍️reported by Ivan", "🛒in the shop", "shop name: Multi Beer 0.33l", "Czech Republic", "Freedonia", "Armenia",
                   "draft · 2800 ֏", "bottle 330 ml · 1500 ֏", "can 500 ml · 900 ֏", "400 ml · 2800 ֏"):
        assert wanted in rows, wanted
    assert titles(page, "#rows .chip-flag") == ["possibly the first time in Yerevan", "new in the last 7 days"]
    assert "Verified on Untappd" in titles(page, "#rows .verified")
    assert titles(page, "#rows .hot") == ["Untappd rating"] and titles(page, "#rows .inferred") == ["guessed from the name"]
    assert page.get_attribute("#rows .map-pin", "aria-label") == "Open in Yandex Maps: 1 Test St"
    page.click("#tab-bars")
    tips = titles(page, "#places .place")
    assert tips[1].startswith("1 Test St · menu updated 2 days ago · checked today at ")
    assert tips[2] == "menu updated yesterday · couldn't check for 3 days"
    assert tips[3] == "menu updated today · last check failed"
    assert tips[4] == "not checked yet"
    assert text(page, "#places .place:first-child") == "All"
    page.click("#tab-venues")
    lines = venue_lines(page)
    assert [line[0] for line in lines] == ["1 check-in in the last 60 days", "2 check-ins in the last 60 days",
                                            "5 check-ins in the last 60 days", "11 check-ins in the last 60 days",
                                            "21 check-ins in the last 60 days", "22 check-ins in the last 60 days"]
    assert all(re.fullmatch(r"last check-in \d\d\.\d\d", line[1]) for line in lines[:5])
    assert text(page, "#venues li:nth-child(1) .tracked-badge") == "listed"
    assert text(page, "#venues li:nth-child(1) .map-link") == "3 Test Rd"
    assert page.get_attribute("#venues li:nth-child(6) .map-pin", "aria-label").startswith("Open in Yandex Maps: ")   # no address: the pin alone
    assert page.get_attribute("#venues li:nth-child(1) .map-link", "aria-label") == "Open in Yandex Maps: 3 Test Rd"
    assert problems == []


def test_an_empty_list_says_so_in_either_language(open_page):
    page, problems = open_page(make_data(rows=[]))
    assert text(page, "#rows") == "Nothing here yet." and text(page, "#count") == "Beers: 0"
    page.click(".lang [data-lang=ru]")
    assert text(page, "#rows") == "Пока пусто." and text(page, "#count") == "Позиций: 0"
    assert problems == []


@pytest.mark.parametrize("lang, days, checkins", [
    ("ru", {0: "дней", 1: "день", 2: "дня", 3: "дня", 4: "дня", 5: "дней", 10: "дней", 11: "дней", 12: "дней", 13: "дней",
            14: "дней", 15: "дней", 20: "дней", 21: "день", 22: "дня", 25: "дней", 100: "дней", 101: "день", 111: "дней",
            112: "дней", 121: "день"},
     ["чекинов", "чекин", "чекина", "чекинов", "чекин"]),
    ("en", {0: "days", 1: "day", 2: "days", 5: "days", 11: "days", 21: "days"},
     ["check-ins", "check-in", "check-ins", "check-ins", "check-ins"]),
])
def test_counted_words_take_the_form_their_language_needs(open_page, lang, days, checkins):
    page, problems = open_page(query=f"?lang={lang}")
    for n, form in days.items():
        assert page.evaluate(f"plural({n}, 'unit.day')") == form, n
    assert page.evaluate("days(3)") == ("3 дня" if lang == "ru" else "3 days")
    assert page.evaluate("[0, 1, 2, 5, 21].map((n) => plural(n, 'unit.checkin'))") == checkins
    assert problems == []


def test_a_browser_that_blocks_local_storage_still_gets_a_working_switch(open_page):
    page, problems = open_page(locale="ru-RU", storage_blocked=True)
    assert lang_state(page) == ("ru", ["true", "false"])
    page.click(".lang [data-lang=en]")
    assert lang_state(page) == ("en", ["false", "true"]) and text(page, "#count") == "Beers: 10"
    page, problems_with_url = open_page(locale="ru-RU", query="?lang=en", storage_blocked=True)
    assert lang_state(page) == ("en", ["false", "true"])
    assert problems == [] and problems_with_url == []


def test_the_load_error_is_translated_and_follows_the_switch(open_page):
    page, _ = open_page(status=500)
    assert text(page, "#updated") == "no data"
    assert text(page, "#rows") == "Could not load the data. Please refresh the page in a minute."
    page.click(".lang [data-lang=ru]")
    assert text(page, "#updated") == "нет данных"
    assert text(page, "#rows") == "Не удалось загрузить данные. Обновите страницу через минуту."


def test_the_stale_banner_and_the_update_line_follow_the_language(open_page):
    page, problems = open_page(make_data(generated_ago=timedelta(hours=60)))
    assert page.is_visible("#stale-banner")
    assert re.fullmatch(r"⚠️ The data is out of date: last updated \d\d\.\d\d at \d\d:\d\d\.", text(page, "#stale-banner"))
    assert text(page, "#updated") == "updated 2 days ago"
    page.click(".lang [data-lang=ru]")
    assert page.is_visible("#stale-banner")
    assert re.fullmatch(r"⚠️ Данные устарели: последнее обновление \d\d\.\d\d в \d\d:\d\d\.", text(page, "#stale-banner"))
    assert text(page, "#updated") == "обновлено 2 дня назад"
    page, _ = open_page(make_data(generated_ago=timedelta(minutes=20)))
    assert not page.is_visible("#stale-banner") and text(page, "#updated") == "updated less than an hour ago"
    assert problems == []


def test_a_shared_language_link_follows_the_switch_and_a_plain_link_stays_plain(open_page):
    page, problems = open_page(query="?lang=en")
    page.click(".lang [data-lang=ru]")
    assert urlsplit(page.url).query == "lang=ru"
    page.reload()
    page.wait_for_selector("#rows > *")
    assert lang_state(page) == ("ru", ["true", "false"])
    page, _ = open_page(locale="ru-RU")
    page.click(".lang [data-lang=en]")
    assert urlsplit(page.url).query == ""
    assert problems == []


def layout_data(*, broken_picture=False):
    """make_data() plus the beers a card has to cope with: a name that wraps to four lines beside a rating, a picture that
    loads (and, on request, one that does not: the browser logs that as an error), and a beer with a flag but no rating."""
    data = make_data()
    base = data["rows"][0]                                     # Test IPA: a hot rating and both flags
    when = lambda hours: (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    data["rows"] += [
        {**base, "name": "Carried Away (Apricot, Pear, Quince, Cardamom) Imperial Pastry Sour Ale", "beer_key": "n:long",
         "rating": 3.55, "new": False, "star": False, "since_at": when(4), "beer_logo": "https://logo.test/ok.png"},
        {**base, "name": "Fresh Unrated", "beer_key": "n:fresh", "rating": None, "star": False, "since_at": when(5)},
    ]
    if broken_picture:
        data["rows"].append({**base, "name": "Broken Picture", "beer_key": "n:broken", "rating": 3.2, "new": False, "star": False,
                             "since_at": when(6), "beer_logo": "https://logo.test/missing.png"})
    return data


CARDS_JS = """() => [...document.querySelectorAll('#rows .card')].map((card) => {
  const rect = (selector, root = card) => {
    const e = root.querySelector(selector);
    if (!e) return null;
    const r = e.getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
  };
  const kinds = (parent) => [...parent.children].map((c) => c.classList[0]);
  return {
    title: card.querySelector('.card-name').textContent.trim(),
    parts: kinds(card), head: kinds(card.querySelector('.card-head')),
    blocks: [...card.querySelectorAll('.place-block')].map(kinds),
    box: rect('.card-head'), name: rect('.card-name'), thumb: rect('.thumb'), slot: rect('.rate-slot'),
    chip: rect('.chip-rating'), hot: !!card.querySelector('.chip-rating.hot'),
    flags: [...card.querySelectorAll('.rate-slot .chip-flag')].map((f) => { const r = f.getBoundingClientRect(); return {left: r.left, right: r.right}; }),
    scroll: [card.scrollWidth, card.clientWidth],
  };
})"""


def cards(page):
    return {card["title"]: card for card in page.evaluate(CARDS_JS)}


BOX_JS = "e => { const r = e.getBoundingClientRect(); return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height}; }"


def box(page, selector):
    return page.eval_on_selector(selector, BOX_JS)


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_on_a_phone_the_language_switch_shares_the_title_line_as_a_compact_pill(open_page, lang):
    page, problems = open_page(width=375, query=f"?lang={lang}")
    title, switch, head = box(page, "h1"), box(page, ".lang"), box(page, ".head")
    assert title["right"] <= switch["left"] + 0.5                       # beside the title, not above or under it
    assert abs(switch["top"] - title["top"]) <= 2                       # aligned to the top of the line
    assert switch["bottom"] <= title["bottom"] + 1                      # no row of its own: the line is as tall as the title
    assert 26 <= switch["height"] <= 32                                 # a small pill
    assert abs(switch["right"] - head["right"]) <= 0.5                  # pinned to the right edge
    for selector in (".lang [data-lang=ru]", ".lang [data-lang=en]"):   # the finger still gets 44px
        area = page.eval_on_selector(selector, "e => { const s = getComputedStyle(e, '::after'); "
                                               "return [parseFloat(s.width), parseFloat(s.height)]; }")
        assert min(area) >= 44, (selector, area)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_a_long_title_wraps_under_itself_and_leaves_the_switch_where_it_is(open_page, lang):
    page, problems = open_page(width=375, query=f"?lang={lang}")
    before = box(page, ".lang")
    page.evaluate("document.querySelector('h1 [data-i18n=title]').textContent += ' Yerevan on Tap Yerevan on Tap'")
    after, title = box(page, ".lang"), box(page, "h1")
    assert title["height"] > 1.5 * before["height"]                     # it did wrap
    assert (after["top"], after["right"], after["height"]) == (before["top"], before["right"], before["height"])
    assert title["right"] <= after["left"] + 0.5
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
def test_every_control_is_at_least_44px_tall(open_page, width):
    page, problems = open_page(width=width)
    assert page.is_visible("#fresh-toggle")
    for selector in ("#tab-all", "#tab-bars", "#tab-shops", "#tab-venues", "#search", "#sort", ".toggle:not([hidden])", "#places .place"):
        heights = page.eval_on_selector_all(selector, "els => els.map((e) => e.getBoundingClientRect().height)")
        assert heights and min(heights) >= 44, (selector, heights)
    assert problems == []


def test_the_sort_label_hides_on_a_phone_so_sort_and_filters_share_a_row_but_keeps_naming_the_select(open_page):
    page, problems = open_page(width=375)
    label_box = box(page, 'label[for="sort"]')
    assert label_box["width"] <= 1 and label_box["height"] <= 1   # visually hidden, not removed
    assert page.eval_on_selector("#sort", "e => e.labels[0].textContent.trim()") == "Sort by"
    sort_box, filters_box = box(page, "#sort"), box(page, "#filters-toggle")
    assert abs(sort_box["top"] - filters_box["top"]) <= 2   # same row, no label pushing them apart
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []
    wide_page, wide_problems = open_page(width=700)   # above the 560px breakpoint: the label is back
    assert box(wide_page, 'label[for="sort"]')["width"] > 1
    assert wide_problems == []


def test_the_place_chips_fade_out_at_the_right_edge_and_the_last_chip_clears_the_fade(open_page):
    page, problems = open_page(width=375)
    mask = page.eval_on_selector("#places", "e => getComputedStyle(e).maskImage || getComputedStyle(e).webkitMaskImage")
    assert "linear-gradient" in mask
    page.eval_on_selector("#places", "e => { e.scrollLeft = e.scrollWidth; }")
    last, row = box(page, "#places .place:last-child"), box(page, "#places")
    assert row["right"] - last["right"] >= 23.5                           # scrolled to the end, the last chip is past the fade
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_every_card_has_the_same_anatomy(open_page, lang):
    page, problems = open_page(layout_data(broken_picture=True), width=375, query=f"?lang={lang}")
    page.wait_for_function("!document.querySelector('#rows img.thumb[src*=\"missing\"]')")   # the broken picture was swapped out
    shapes = page.evaluate(CARDS_JS)
    assert len(shapes) == 13
    order = ["chips", "shop-name"]   # no address line: the pin beside the name is the map link
    for shape in shapes:
        assert shape["parts"] in (["card-head", "meta", "place-blocks", "card-foot"], ["card-head", "place-blocks", "card-foot"]), shape["title"]
        assert shape["head"][:2] == ["thumb", "card-name"] and shape["head"][2:] in ([], ["rate-slot"]), shape["title"]
        assert shape["blocks"], shape["title"]
        for block in shape["blocks"]:
            assert block[0] == "pb-head" and block[1:] == [part for part in order if part in block[1:]], (shape["title"], block)
    assert [len(shape["blocks"]) for shape in shapes if shape["title"] == "Multi Beer"] == [2]   # one block per place
    assert all(abs(shape["thumb"]["width"] - 44) < 0.5 and abs(shape["thumb"]["height"] - 44) < 0.5 for shape in shapes)   # a photo, a tile or a broken picture: 44px
    assert len(problems) == 1 and problems[0].startswith("Failed to load resource")                # the broken picture, and nothing else


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_the_rating_chip_is_pinned_to_the_top_right_and_is_the_same_size_on_every_card(open_page, lang):
    page, problems = open_page(layout_data(), width=375, query=f"?lang={lang}")
    rated = [card for card in cards(page).values() if card["chip"]]
    assert len(rated) >= 3 and {card["hot"] for card in rated} == {True, False}   # hot and plain chips both
    assert len({(round(card["chip"]["width"], 1), round(card["chip"]["height"], 1)) for card in rated}) == 1
    for card in rated:
        assert abs(card["chip"]["right"] - card["box"]["right"]) <= 0.5, card["title"]           # the right edge of the card, always
        assert card["chip"]["top"] - card["box"]["top"] <= 12, card["title"]                     # in the top band, never under the name
        assert card["name"]["right"] <= card["slot"]["left"] - 11, card["title"]                  # the name stops before the chip
    hot = page.evaluate("[...document.querySelectorAll('#rows .chip-rating')].map((c) => [c.classList.contains('hot'), c.firstChild.textContent])")
    assert sorted(set(map(tuple, hot))) == [(False, "★"), (True, "🔥")]
    assert problems == []


def test_a_beer_without_a_rating_or_a_flag_gives_its_name_the_full_width(open_page):
    page, problems = open_page(layout_data(), width=375)
    everything = cards(page)
    bare = [card for card in everything.values() if not card["slot"]]
    assert len(bare) >= 5
    for card in bare:
        assert abs(card["name"]["right"] - card["box"]["right"]) <= 0.5, card["title"]           # no chip, no gap
    assert all(card["name"]["right"] < card["box"]["right"] - 40 for card in everything.values() if card["chip"])
    assert problems == []


def test_a_name_starts_at_the_same_place_on_every_card_and_a_long_one_wraps_in_its_column(open_page):
    page, problems = open_page(layout_data(), width=375)
    everything = cards(page)
    assert {round(card["name"]["left"] - card["box"]["left"], 1) for card in everything.values()} == {56.0}   # photo 44 + gap 12
    long = everything["Carried Away (Apricot, Pear, Quince, Cardamom) Imperial Pastry Sour Ale"]
    short = everything["Dark Stout"]
    assert long["name"]["height"] > 3 * 20                                                       # four lines or so
    assert abs((long["chip"]["top"] - long["box"]["top"]) - (short["chip"]["top"] - short["box"]["top"])) <= 1   # the chip did not move
    assert long["scroll"][0] <= long["scroll"][1]
    assert problems == []


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_the_new_and_first_time_flags_sit_left_of_the_rating_chip_and_do_not_shift_the_name(open_page, lang):
    page, problems = open_page(layout_data(), width=375, query=f"?lang={lang}")
    everything = cards(page)
    ipa = everything["Test IPA"]
    assert len(ipa["flags"]) == 2
    assert all(flag["right"] <= ipa["chip"]["left"] + 0.5 for flag in ipa["flags"])
    assert ipa["flags"][0]["right"] <= ipa["flags"][1]["left"] + 0.5
    assert abs(ipa["name"]["left"] - everything["Dark Stout"]["name"]["left"]) < 0.5           # the name starts where it always does
    fresh = everything["Fresh Unrated"]                                                          # a flag, no rating
    assert fresh["slot"] and not fresh["chip"] and len(fresh["flags"]) == 1
    assert abs(fresh["slot"]["right"] - fresh["box"]["right"]) <= 0.5
    titles_ = page.eval_on_selector_all("#rows .card:first-child .chip-flag", "els => els.map((e) => e.title)")
    assert titles_ == (["возможно, впервые в Ереване", "новинка за 7 дней"] if lang == "ru"
                       else ["possibly the first time in Yerevan", "new in the last 7 days"])
    assert problems == []


@pytest.mark.parametrize("lang, seen, sources", [
    ("ru", "розлив, видели сегодня", {"menu": "✅меню", "checkin": "чекин", "manual": "✍️со слов (Ivan)", "shop": "🛒в магазине"}),
    ("en", "draft, seen today", {"menu": "✅menu", "checkin": "check-in", "manual": "✍️reported by Ivan", "shop": "🛒in the shop"}),
])
def test_price_and_serving_pills_and_the_seen_note_belong_to_their_place_block(open_page, lang, seen, sources):
    page, problems = open_page(layout_data(), width=375, query=f"?lang={lang}")
    assert page.evaluate("[...document.querySelectorAll('#rows .chip-serving, #rows .chip-note')].every((c) => c.closest('.place-block'))")
    assert page.evaluate("[...document.querySelectorAll('#rows .card > *:not(.place-blocks)')].every((c) => !c.querySelector('.chip-serving, .chip-note'))")
    blocks = page.evaluate("""() => [...document.querySelectorAll('#rows .card')].map((card) => ({
      title: card.querySelector('.card-name').textContent.trim(),
      blocks: [...card.querySelectorAll('.place-block')].map((b) => ({
        place: b.querySelector('.pb-head').children[1].textContent,
        source: (b.querySelector('.chip-source') || {}).textContent || null,
        serving: [...b.querySelectorAll('.chip-serving')].map((c) => c.textContent),
        note: [...b.querySelectorAll('.chip-note')].map((c) => [c.textContent, c.firstChild.textContent]),
        order: [...b.children].map((c) => c.getBoundingClientRect().top),
        addressLine: !!b.querySelector('.map-link'), shopName: (b.querySelector('.shop-name') || {}).textContent || null,
      }))}))""")
    by_title = {card["title"]: card["blocks"] for card in blocks}
    assert not any(block["addressLine"] for card_blocks in by_title.values() for block in card_blocks)   # the pin is the only map link
    multi = by_title["Multi Beer"]
    bar, shop = multi
    assert bar["place"].startswith("Gargoyle Bar") and shop["place"] == "Beer City"
    unit = "мл" if lang == "ru" else "ml"
    bottle, draft = ("бутылка", "розлив") if lang == "ru" else ("bottle", "draft")
    assert bar["serving"] == [f"{draft} · 2800 ֏", f"{bottle} 330 {unit} · 1500 ֏"]               # each pill is this place's own
    assert shop["serving"] == [f"{bottle} 330 {unit} · 1500 ֏"] and shop["source"] == sources["shop"]
    assert shop["shopName"] == ("в магазине: Multi Beer 0.33l" if lang == "ru" else "shop name: Multi Beer 0.33l")
    assert bar["source"] == sources["menu"] and bar["shopName"] is None
    stout = by_title["Dark Stout"][0]                                                             # a check-in: a note, no price
    assert stout["serving"] == [] and stout["source"] == sources["checkin"]
    assert stout["note"] == [["👀" + seen, "👀"]]                                                 # the eyes are inside the pill
    assert by_title["Friend Sour"][0]["source"] == sources["manual"]
    for card_blocks in by_title.values():
        for block in card_blocks:
            assert block["order"] == sorted(block["order"])                                       # top to bottom: head, pills, shop name
    assert problems == []


def test_a_shop_source_chip_links_to_the_shops_own_page_only_when_it_differs_from_the_beers(open_page):
    page, problems = open_page(layout_data(), width=375)
    links = page.eval_on_selector_all("#rows a.chip-source", "els => els.map((e) => [e.textContent, e.href, e.target, e.rel])")
    hrefs = sorted(link[1] for link in links)
    assert hrefs == ["https://shop.test/multi", "https://shop.test/pils"]
    assert all(link[2] == "_blank" and "noopener" in link[3] for link in links)
    assert page.eval_on_selector_all("#rows .chip-source:not(a)", "els => els.length") >= 6      # menu, check-in, manual: plain chips
    assert problems == []


def test_a_card_ends_with_when_the_beer_appeared_below_its_places(open_page):
    page, problems = open_page(layout_data(), width=375)
    feet = page.evaluate("""() => [...document.querySelectorAll('#rows .card')].map((card) => {
      const foot = card.querySelector('.card-foot'), blocks = card.querySelector('.place-blocks');
      return [foot.textContent, foot === card.lastElementChild, foot.getBoundingClientRect().top >= blocks.getBoundingClientRect().bottom - 0.5];
    })""")
    assert len(feet) == 12 and all(last and below for _, last, below in feet)
    assert all(re.fullmatch(r"Appeared \d\d\.\d\d, \d\d:\d\d", text) for text, _, _ in feet)
    assert problems == []


def test_every_link_in_a_card_has_a_44px_hit_area(open_page):
    page, problems = open_page(layout_data(), width=375)
    heights = page.eval_on_selector_all("#rows .card a", "els => els.map((e) => [e.className || e.parentElement.className, "
                                                         "parseFloat(getComputedStyle(e, '::after').height)])")
    assert len(heights) >= 15 and min(height for _, height in heights) >= 44, sorted(heights, key=lambda h: h[1])[:3]
    assert problems == []


@pytest.mark.parametrize("width", [320, 375])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_no_card_overflows_on_a_phone_however_long_the_name_or_the_english(open_page, lang, width):
    page, problems = open_page(layout_data(), width=width, query=f"?lang={lang}")
    assert all(card["scroll"][0] <= card["scroll"][1] for card in cards(page).values())
    if width == 375:
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


TABLE_JS = """() => [...document.querySelectorAll('#rows tbody tr')].map((row) => {
  const cell = (i) => row.children[i];
  const rect = (e) => { const r = e.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height}; };
  const chip = row.querySelector('.chip-rating');
  return {
    title: row.querySelector('.beer').textContent.trim(),
    align: [3, 4, 5, 6].map((i) => getComputedStyle(cell(i - 1)).textAlign),
    figures: [3, 4, 5, 6].map((i) => getComputedStyle(cell(i - 1)).fontVariantNumeric),
    rating: chip ? rect(chip) : null,
    price: [...cell(5).querySelectorAll('.chip-serving')].map(rect),
    flagsIn: [...row.querySelectorAll('.chip-flag')].map((f) => f.closest('td').cellIndex),
    head: row.querySelector('.place-block .pb-head') ? rect(row.querySelector('.place-block .pb-head')) : null,
    name: row.querySelector('.place-block .pb-head').children[1].getBoundingClientRect().top,
    source: row.querySelector('.place-block .chip-source') ? row.querySelector('.place-block .chip-source').getBoundingClientRect().top : null,
    chips: [...row.querySelectorAll('.chip-serving, .chip-note, .chip-source')].map((c) => c.textContent).sort(),
  };
})"""


def test_table_numbers_are_right_aligned_in_tabular_figures_and_chips_share_their_edge(open_page):
    page, problems = open_page(layout_data(), width=1280)
    rows = {row["title"]: row for row in page.evaluate(TABLE_JS)}
    for row in rows.values():
        assert row["align"] == ["right"] * 4 and all("tabular-nums" in f for f in row["figures"]), row["title"]
    aligns = page.eval_on_selector_all("#rows thead th", "els => els.map((e) => getComputedStyle(e).textAlign)")
    assert aligns == ["left", "left", "right", "right", "right", "right", "left", "left"]
    rated = [row["rating"] for row in rows.values() if row["rating"]]
    assert len(rated) >= 3 and len({round(r["right"], 1) for r in rated}) == 1                  # one right edge, one size
    assert len({(round(r["width"], 1), round(r["height"], 1)) for r in rated}) == 1
    priced = [row["price"][0] for row in rows.values() if row["price"]]
    assert len(priced) >= 5 and len({round(p["right"], 1) for p in priced}) == 1
    assert problems == []


def test_a_table_place_block_keeps_its_source_on_the_line_of_the_place_name(open_page):
    page, problems = open_page(layout_data(), width=1280)
    rows = page.evaluate(TABLE_JS)
    # a long "reported by ..." chip may wrap under the name in a tight column, as it does on a phone; the others never do
    with_source = [row for row in rows if row["source"] is not None and row["title"] not in ("Friend Sour", "Anon Gose")]
    assert len(with_source) >= 8
    for row in with_source:
        assert abs(row["source"] - row["head"]["top"]) < 12, row["title"]                        # beside the name, not wrapped under it
        assert row["head"]["height"] < 34, row["title"]
    assert problems == []


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_the_flags_of_a_table_row_stand_beside_its_date_and_never_shift_the_name(open_page, lang):
    page, problems = open_page(layout_data(), width=1280, query=f"?lang={lang}")
    rows = {row["title"]: row for row in page.evaluate(TABLE_JS)}
    assert rows["Test IPA"]["flagsIn"] == [7, 7] and rows["Fresh Unrated"]["flagsIn"] == [7]
    assert rows["Dark Stout"]["flagsIn"] == []
    lefts = page.eval_on_selector_all("#rows tbody tr .beer", "els => els.map((e) => e.getBoundingClientRect().left)")
    assert len({round(left, 1) for left in lefts}) == 1                                          # every name starts in one place
    assert problems == []


def test_a_beer_carries_the_same_chips_in_the_table_and_in_its_card(open_page):
    """The table and the cards say the same about a beer: same sources, same servings, same seen-when notes."""
    wide, problems = open_page(layout_data(), width=1280)
    in_table = {row["title"]: row["chips"] for row in wide.evaluate(TABLE_JS)}
    narrow, more_problems = open_page(layout_data(), width=375)
    in_cards = narrow.evaluate("""() => Object.fromEntries([...document.querySelectorAll('#rows .card')].map((card) => [
      card.querySelector('.card-name').textContent.trim(),
      [...card.querySelectorAll('.chip-serving, .chip-note, .chip-source')].map((c) => c.textContent).sort()]))""")
    assert in_table == in_cards and len(in_table) == 12
    assert problems == [] and more_problems == []


VENUES_JS = """() => [...document.querySelectorAll('#venues .card')].map((card) => {
  const rect = (selector) => {
    const e = card.querySelector(selector);
    if (!e) return null;
    const r = e.getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, width: r.width, height: r.height};
  };
  const kinds = (parent) => [...parent.children].map((c) => c.classList[0]);
  return {parts: kinds(card), head: kinds(card.querySelector('.card-head')), box: rect('.card-head'), name: rect('.card-name'),
          logo: rect('.card-head > :first-child'), slot: rect('.rate-slot'), tag: rect('.tracked-badge'),
          title: card.querySelector('.card-name').textContent.trim(), scroll: [card.scrollWidth, card.clientWidth]};
})"""


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_a_venue_card_has_a_beer_cards_header_with_its_tag_pinned_to_the_top_right(open_page, lang):
    page, problems = open_page(width=375, query=f"?lang={lang}")
    page.click("#tab-venues")
    venues = page.evaluate(VENUES_JS)
    assert len(venues) == 6
    for venue in venues:
        assert venue["parts"] in (["card-head", "map-link", "meta", "meta"], ["card-head", "map-link", "meta"],   # an address line, or none:
                                  ["card-head", "meta", "meta"], ["card-head", "meta"])                        # the pin beside the name is the link
        assert venue["head"][:2] == ["avatar", "card-name"] and venue["head"][2:] in ([], ["rate-slot"])
        assert abs(venue["logo"]["width"] - 44) < 0.5 and abs(venue["logo"]["height"] - 44) < 0.5
        assert abs(venue["name"]["left"] - venue["box"]["left"] - 56) < 0.5                       # the name starts where a beer's does
        assert venue["scroll"][0] <= venue["scroll"][1]
        if venue["tag"]:                                                                          # listed: the tag, at the top right
            assert abs(venue["tag"]["right"] - venue["box"]["right"]) <= 0.5 and venue["name"]["right"] <= venue["slot"]["left"] - 11
        else:                                                                                     # not listed: no tag, no gap
            assert venue["slot"] is None and abs(venue["name"]["right"] - venue["box"]["right"]) <= 0.5
    assert [bool(venue["tag"]) for venue in venues] == [True, False, True, True, True, False]     # n % 2 == 1 is tracked
    assert len({round(venue["tag"]["width"], 1) for venue in venues if venue["tag"]}) == 1        # one size
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_the_map_pin_sits_on_the_line_of_the_place_name_with_a_44px_hit_area(open_page, lang, width):
    page, problems = open_page(layout_data(), width=width, query=f"?lang={lang}")
    where = "Открыть на Яндекс Картах: " if lang == "ru" else "Open in Yandex Maps: "
    blocks = page.evaluate("""() => [...document.querySelectorAll('#rows .place-block')].map((b) => {
      const r = (e) => { const x = e.getBoundingClientRect(); return {left: x.left, right: x.right, top: x.top, width: x.width, height: x.height}; };
      const pin = b.querySelector('.map-pin'), name = b.querySelector('.pb-name > :first-child'), line = b.querySelector('.map-link');
      return {name: name.textContent, pin: pin && r(pin), nameBox: r(name), label: pin && pin.getAttribute('aria-label'),
              title: pin && pin.title, line: line && line.textContent, head: r(b.querySelector('.pb-head'))};
    })""")
    pinned = [b for b in blocks if b["pin"]]
    assert "Beer City" in {b["name"] for b in blocks if not b["pin"]}                           # no map_url: no pin...
    assert all(b["line"] is None for b in blocks)                                               # no address line in a place block, pinned or not
    assert {b["name"] for b in pinned} >= {"Gargoyle Bar✓", "Beatles Pub"}
    for b in pinned:
        assert abs(b["pin"]["width"] - 44) < 0.5 and abs(b["pin"]["height"] - 44) < 0.5, b["name"]   # the hit area
        assert b["pin"]["left"] >= b["nameBox"]["right"] - 0.5, b["name"]                            # right after the name...
        assert abs((b["pin"]["top"] + 22) - (b["nameBox"]["top"] + b["nameBox"]["height"] / 2)) < 3, b["name"]   # ...on its line
        assert b["head"]["height"] < 34, b["name"]                                                    # the pin does not make the head taller
        assert b["label"].startswith(where)
    by_name = {b["name"]: b for b in pinned}
    assert by_name["Gargoyle Bar✓"]["title"] == "1 Test St" and by_name["Gargoyle Bar✓"]["label"] == where + "1 Test St"   # the pin carries the address
    assert by_name["Beatles Pub"]["title"] == ("на карте" if lang == "ru" else "on the map")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


@pytest.mark.parametrize("tab", ["tab-all", "tab-bars", "tab-shops"])
def test_the_bars_and_shops_tabs_draw_the_same_cards_as_all_beer(open_page, tab):
    page, problems = open_page(layout_data(), width=375)
    page.click(f"#{tab}")
    shapes = page.evaluate(CARDS_JS)
    assert len(shapes) >= 3
    for shape in shapes:
        assert shape["parts"][0] == "card-head" and shape["parts"][-1] == "card-foot" and "place-blocks" in shape["parts"], shape["title"]
        assert shape["scroll"][0] <= shape["scroll"][1], shape["title"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_a_phone_needs_no_sideways_scrolling_in_either_language(open_page, lang):
    page, problems = open_page(width=375, query=f"?lang={lang}")
    for tab in TABS:
        page.click(f"#{tab}")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), tab
    assert problems == []


def filters_data():
    """A small set of beers spanning distinct styles, countries and ways of serving, so the rating/serving/
    style/country filters each have more than one real value to click between."""
    data = make_data()
    base = data["rows"][0]   # Test IPA: already a complete row shape to spread the rest from
    when = lambda hours: (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    data["rows"] = [
        {**base, "name": "Hoppy IPA", "beer_key": "n:hoppy", "place_id": "gargoyle", "section": "bars",
         "style": "IPA", "style_group": "IPA", "country": "Armenia", "container": "draft",
         "rating": 4.25, "since_at": when(1), "new": False, "star": False},
        {**base, "name": "Silent Stout", "beer_key": "n:silent", "place_id": "beatles", "section": "bars",
         "style": "Stout", "style_group": "Stout", "country": "Georgia", "container": "bottle",
         "rating": None, "since_at": when(2), "new": False, "star": False},
        {**base, "name": "Crisp Pilsner", "beer_key": "n:crisp", "place_id": "parma", "section": "shops",
         "style": "Pilsner", "style_group": "Pilsner", "country": "Czech Republic", "container": "can",
         "rating": 4.0, "since_at": when(3), "new": False, "star": False},
        {**base, "name": "Amber IPA", "beer_key": "n:amber", "place_id": "beercity", "section": "shops",
         "style": "IPA", "style_group": "IPA", "country": "Georgia", "container": "bottle",
         "rating": 3.6, "since_at": when(4), "new": False, "star": False},
        {**base, "name": "Farmhouse Sour", "beer_key": "n:farmhouse", "place_id": "gargoyle", "section": "bars",
         "style": "Sour", "style_group": "Sour", "country": "Armenia", "container": None,
         "servings": [{"container": "draft", "price_amd": 2500, "volume_ml": None},
                      {"container": "can", "price_amd": 1800, "volume_ml": 330}],
         "rating": None, "since_at": when(5), "new": False, "star": False},
    ]
    return data


def test_filters_narrow_the_list_and_round_trip_through_the_url(open_page):
    page, problems = open_page(filters_data(), width=375)
    assert text(page, "#count") == "Beers: 5"
    page.click("#filters-toggle")
    assert page.get_attribute("#filters-toggle", "aria-expanded") == "true"
    page.click('#filter-style button:has-text("IPA")')
    assert text(page, "#count") == "Showing 2 of 5"          # Hoppy IPA and Amber IPA
    page.click('#filter-country button:has-text("Armenia")')  # Amber IPA is Georgia: drops out
    page.click('#filter-serve button:has-text("draft")')
    page.click('#filter-rating button:has-text("4.0+")')
    assert text(page, "#count") == "Showing 1 of 5"
    assert page.eval_on_selector_all(".card .card-name", "els => els.map((e) => e.textContent.trim())") == ["Hoppy IPA"]
    assert parse_qs(urlsplit(page.url).query) == {
        "style": ["IPA"], "country": ["Armenia"], "serve": ["draft"], "rating": ["4.0"]}
    assert page.get_attribute("#filters-badge", "hidden") is None
    assert text(page, "#filters-badge") == "4"
    # a phone still gets 44px touch targets for every filter control, panel open
    for selector in ("#filters-toggle", "#filter-rating button", "#filter-serve button",
                      "#filter-style button", "#filter-country button"):
        heights = page.eval_on_selector_all(selector, "els => els.map((e) => e.getBoundingClientRect().height)")
        assert heights and min(heights) >= 44, (selector, heights)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.click("#filters-toggle")   # close it: the removable summary row takes over
    assert page.is_hidden("#filters-panel") and page.is_visible("#active-filters-wrap")
    removable = page.eval_on_selector_all("#active-filters button", "els => els.map((e) => e.getBoundingClientRect().height)")
    assert len(removable) == 4 and min(removable) >= 44

    shared_query = urlsplit(page.url).query
    page.reload()
    page.wait_for_selector("#rows > *")
    assert urlsplit(page.url).query == shared_query
    assert text(page, "#count") == "Showing 1 of 5"
    assert page.eval_on_selector_all(".card .card-name", "els => els.map((e) => e.textContent.trim())") == ["Hoppy IPA"]
    page.click("#filters-toggle")   # the panel itself reopens closed; the filters it restored from the URL do not
    for selector in ('#filter-style button:has-text("IPA")', '#filter-country button:has-text("Armenia")',
                      '#filter-serve button:has-text("draft")', '#filter-rating button:has-text("4.0+")'):
        assert page.get_attribute(selector, "aria-pressed") == "true", selector

    page.click("#filters-toggle")   # close again: reset lives in the closed-panel summary row
    page.click("#filters-reset")
    assert text(page, "#count") == "Beers: 5"
    assert urlsplit(page.url).query == ""
    assert problems == []


def price_data():
    """Shop offers of the same beers in several shops, at several volumes, for the cheapest-per-litre chip and its sort."""
    base = make_data(rows=[])
    now = datetime.now(timezone.utc)

    def offer(place, name, group, price, ml, hours):
        return {"place_id": place, "section": "shops", "beer_key": group, "group_key": group, "name": name,
                "brewery": "Test Brewery", "style": None, "style_group": None, "abv": None, "ibu": None, "rating": None,
                "price_amd": price, "volume_ml": ml, "container": "bottle", "url": None, "serving": None, "shop_url": None,
                "country": None, "servings": None, "style_inferred": False, "badge": "shop",
                "since": now.date().isoformat(), "since_at": (now - timedelta(hours=hours)).isoformat(timespec="seconds"),
                "seen_days_ago": None, "new": False, "star": False, "by": None, "beer_logo": None, "shop_name": None,
                "match_via": None}

    bar = dict(offer("gargoyle", "Pair Ale", "u:1", 2500, 400, 9), section="bars", badge="menu", container="draft")
    base["rows"] = [
        offer("beercity", "Pair Ale", "u:1", 760, 330, 1),          # 2303 per litre
        offer("parma", "Pair Ale", "u:1", 1100, 500, 2),            # 2200 per litre: cheapest
        bar,                                                        # draught is another thing: never compared, never marked
        offer("beercity", "Solo Ale", "u:2", 900, 500, 3),          # one shop offer: nothing to compare with
        offer("beercity", "Tie Ale", "u:3", 600, 330, 4),           # 1818 per litre
        offer("parma", "Tie Ale", "u:3", 1000, 550, 5),             # 1818 per litre: tied for cheapest
        offer("beercity", "Tie Ale", "u:3", 1500, 500, 6),          # 3000
        offer("beercity", "Gap Ale", "u:4", 500, None, 7),          # no volume: ignored
        offer("parma", "Gap Ale", "u:4", 1200, 500, 8),             # the only comparable offer
        offer("parma", "Cheap Ale", "u:5", 1000, 1000, 10),         # 1000 per litre: the cheapest card
        offer("beercity", "Cheap Ale", "u:5", 1200, 1000, 11),
    ]
    return base


def cheapest_chips(page):
    return page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('#rows .card')].map((card) => [
      card.querySelector('.card-name').textContent.trim(),
      [...card.querySelectorAll('.place-block')].map((b) => [...b.querySelectorAll('.chip-serving, .chip-cheap')].map((c) => c.textContent).join('|'))
        .filter(Boolean)]))""")


@pytest.mark.parametrize("lang, word", [("en", "cheapest"), ("ru", "дешевле всего")])
def test_the_shop_offer_with_the_lowest_price_per_litre_carries_a_cheapest_chip(open_page, lang, word):
    page, problems = open_page(price_data(), width=375, query=f"?lang={lang}")
    chips = cheapest_chips(page)
    ml = {"en": "ml", "ru": "мл"}[lang]
    # 330 ml for 760 is 2303 per litre, 500 ml for 1100 is 2200: the half litre wins; the bar's draught is left out
    assert [c for c in chips["Pair Ale"] if "|" in c] == [f"bottle 500 {ml} · 1100 ֏|{word}".replace("bottle", {"en": "bottle", "ru": "бутылка"}[lang])]
    assert page.locator(".chip-cheap").count() == sum(1 for v in chips.values() for c in v if "|" in c) == 4
    assert not [c for c in chips["Solo Ale"] if "|" in c]                                           # one offer: no chip
    assert len([c for c in chips["Tie Ale"] if "|" in c]) == 2                                      # a tie marks both
    assert not [c for c in chips["Gap Ale"] if "|" in c]                                            # no volume: not compared, so only one offer
    assert problems == []


def test_a_cheapest_chip_never_makes_a_phone_scroll_sideways_in_either_language(open_page):
    for lang in ("ru", "en"):
        for width in (320, 375):
            page, problems = open_page(price_data(), width=width, query=f"?lang={lang}")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (lang, width)
            heights = page.eval_on_selector_all(".chip-cheap", "els => els.map((e) => e.getBoundingClientRect().height)")
            assert heights and max(heights) < 28, (lang, width, heights)                          # one line, like any chip
            assert problems == []


def test_the_table_marks_the_cheapest_offer_too(open_page):
    page, problems = open_page(price_data(), width=1280)
    marked = page.evaluate("""() => [...document.querySelectorAll('#rows tbody tr')].map((row) => [
      row.querySelector('.beer').textContent, [...row.querySelectorAll('.place-block')].filter((b) => b.querySelector('.chip-cheap'))
        .map((b) => b.querySelector('.chip-serving').textContent)])""")
    assert dict(marked)["Pair Ale"] == ["bottle 500 ml · 1100 ֏"] and dict(marked)["Solo Ale"] == []
    assert problems == []


@pytest.mark.parametrize("lang, label", [("en", "price"), ("ru", "по цене")])
def test_sorting_by_price_per_litre_puts_the_cheapest_litre_first_and_unpriced_beers_last(open_page, lang, label):
    data = price_data()
    data["rows"].append(dict(data["rows"][0], name="Bar Only", group_key="u:6", beer_key="u:6", section="bars", badge="menu",
                             price_amd=None, volume_ml=None, place_id="gargoyle"))
    page, problems = open_page(data, width=375, query=f"?lang={lang}")
    assert text(page, "#sort option:nth-child(4)") == label
    page.select_option("#sort", "litre")
    order = page.eval_on_selector_all(".card .card-name", "els => els.map((e) => e.textContent.trim())")
    # per litre: Cheap 1000, Solo 1800, Tie 1818, Pair 2200, Gap 2400 (the offer with a volume); no shop price: last
    assert order == ["Cheap Ale", "Solo Ale", "Tie Ale", "Pair Ale", "Gap Ale", "Bar Only"]
    assert problems == []


@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("width", [320, 375])
def test_the_longer_sort_option_keeps_sort_and_filters_on_one_row_of_a_phone(open_page, lang, width):
    page, problems = open_page(price_data(), width=width, query=f"?lang={lang}")
    page.select_option("#sort", "litre")
    sort_box, filters_box = box(page, "#sort"), box(page, "#filters-toggle")
    assert abs(sort_box["top"] - filters_box["top"]) <= 2 and sort_box["right"] <= filters_box["left"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


def test_spanish_city_language_when_data_fails(open_page):
    page, problems = open_page(locale="es-ES", status=503, spanish_city=True)
    assert page.locator("[data-lang=es]").is_visible()
    assert page.get_attribute("html", "lang") == "es"
    assert "No se pudieron cargar" in text(page, "#rows")
    assert problems == []


@pytest.mark.parametrize("lang, label", [("ru", "меню от"), ("en", "menu dated"), ("es", "carta del")])
def test_menu_badge_uses_its_own_date_in_city_time(open_page, lang, label):
    data = make_data()
    data["city"] = {"id": "valencia", "timezone": "Europe/Madrid", "languages": ["ru", "en", "es"]}
    data["rows"][0]["menu_updated_at"] = "2026-11-27T21:00:00Z"
    page, problems = open_page(data, width=320, query=f"?lang={lang}", spanish_city=True)
    badges = page.locator("#rows .chip-source").all_text_contents()
    assert sum(label + " 27.11.2026" in s for s in badges) == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == []


def test_delivery_never_uses_a_taproom_menu_date(open_page):
    data = make_data()
    data["rows"][0].update(source="buyam", menu_updated_at="2026-11-27T21:00:00Z")
    page, problems = open_page(data, query="?lang=ru")
    assert "Наличие сейчас не подтверждено" in text(page, '[data-i18n="legend.checkin"]')
    assert "доставка buy.am" in text(page, "#rows")
    assert "27.11.2026" not in text(page, "#rows")
    assert problems == []


def fav_data():
    data = make_data(rows=[])
    now = datetime.now(timezone.utc)
    def r(place_id, section, name, key, hours):
        return {"place_id": place_id, "section": section, "beer_key": key, "group_key": key,
                "name": name, "brewery": "Brew", "style": "IPA", "style_group": "IPA",
                "abv": 6.0, "ibu": 40, "rating": 3.8, "price_amd": None, "volume_ml": None,
                "container": "draft", "serving": None, "url": None, "beer_logo": None,
                "shop_name": None, "shop_brewery": None, "match_via": None, "match_weak": False,
                "shop_url": None, "country": "Spain", "servings": None, "style_inferred": False,
                "badge": "menu", "source": "untappd_menu",
                "since": "2026-09-20", "since_at": (now - timedelta(hours=hours)).isoformat(timespec="seconds"),
                "seen_days_ago": None, "new": False, "star": False, "by": None}
    data["rows"] = [
        r("gargoyle", "bars", "Alpha IPA", "u:101", 10),
        r("beatles", "bars", "Alpha IPA", "u:101", 12),
        r("beatles", "bars", "Beta Stout", "u:102", 14),
        r("dors", "bars", "Gamma Sour", "u:103", 16),
    ]
    return data


def test_favorites_save_filter_and_rank_where_to_go(open_page):
    page, problems = open_page(fav_data(), width=375, query="?lang=ru")
    page.locator('.fav-btn[aria-label*="Alpha IPA"]').click()
    page.locator('.fav-btn[aria-label*="Beta Stout"]').click()
    assert text(page, "#fav-badge") == "2"
    assert sorted(page.evaluate("JSON.parse(localStorage.getItem('yerevan.favs'))")) == ["u:101", "u:102"]

    page.click("#fav-toggle")
    assert page.get_attribute("#fav-toggle", "aria-pressed") == "true"
    assert page.is_visible("#fav-bar")
    assert sorted(page.eval_on_selector_all(".card .card-name", "els => els.map((e) => e.textContent.trim())")) == [
        "Alpha IPA", "Beta Stout"]
    where_chips = page.eval_on_selector_all(".fav-where .filter-chip", "els => els.map((e) => e.textContent.trim())")
    assert where_chips == ["Beatles Pub · 2", "Gargoyle Bar · 1"]

    page.locator(".fav-where .filter-chip").nth(1).click()
    assert page.eval_on_selector_all(".card .card-name", "els => els.map((e) => e.textContent.trim())") == ["Alpha IPA"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    # Separate storage namespace per city
    data_es = fav_data()
    data_es["city"] = {"id": "valencia", "timezone": "Europe/Madrid", "languages": ["ru", "en", "es"]}
    page_es, problems_es = open_page(data_es, width=375, query="?lang=es", spanish_city=True)
    page_es.locator('.fav-btn[aria-label*="Gamma Sour"]').click()
    assert page_es.evaluate("JSON.parse(localStorage.getItem('valencia.favs'))") == ["u:103"]
    assert page_es.evaluate("localStorage.getItem('yerevan.favs')") is None
    assert problems == [] and problems_es == []


def test_shared_favorites_url_keeps_own_storage_and_allows_saving(open_page):
    page, problems = open_page(fav_data(), width=1280, query="?lang=ru&fav=u:101,u:102")
    assert page.is_visible("#fav-bar")
    assert "Открыт чужой список (2)" in text(page, "#fav-bar")
    assert page.evaluate("localStorage.getItem('yerevan.favs')") is None

    page.get_by_role("button", name="Сохранить себе").click()
    assert sorted(page.evaluate("JSON.parse(localStorage.getItem('yerevan.favs'))")) == ["u:101", "u:102"]
    assert "fav=" not in page.url

    page2, problems2 = open_page(fav_data(), width=375, query="?lang=ru&fav=u:103")
    page2.get_by_role("button", name="К своему списку").click()
    assert "fav=" not in page2.url
    assert page2.get_attribute("#fav-toggle", "aria-pressed") == "false"
    assert page2.evaluate("localStorage.getItem('yerevan.favs')") is None
    assert problems == [] and problems2 == []


def test_favorites_empty_state_and_blocked_storage(open_page):
    page, problems = open_page(fav_data(), width=375, query="?lang=ru", storage_blocked=True)
    page.click("#fav-toggle")
    assert "В избранном пока пусто" in text(page, "#rows")
    page.click("#fav-toggle")
    page.locator('.fav-btn[aria-label*="Alpha IPA"]').click()
    assert text(page, "#fav-badge") == "1"
    page.click("#fav-toggle")
    assert page.eval_on_selector_all(".card .card-name", "els => els.map((e) => e.textContent.trim())") == ["Alpha IPA"]
    assert problems == []


def test_city_switch_preserves_supported_language_and_falls_back_from_es_to_en(open_page):
    page, problems = open_page(fav_data(), width=375, query="?lang=ru")
    assert page.get_attribute('#city-switch [data-city-link="yerevan"]', "aria-current") == "page"
    assert page.get_attribute('#city-switch [data-city-link="valencia"]', "href") == "https://olegbeers.github.io/valencia/?lang=ru"

    data_es = fav_data()
    data_es["city"] = {"id": "valencia", "timezone": "Europe/Madrid", "languages": ["ru", "en", "es"]}
    page_es, problems_es = open_page(data_es, width=375, query="?lang=es", spanish_city=True)
    assert page_es.get_attribute('#city-switch [data-city-link="valencia"]', "aria-current") == "page"
    assert page_es.get_attribute('#city-switch [data-city-link="yerevan"]', "href") == "https://olegbeers.github.io/yerevan/?lang=en"
    assert page_es.get_attribute('#city-switch [data-city-link="valencia"]', "href") == "https://olegbeers.github.io/valencia/?lang=es"
    assert page_es.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert problems == [] and problems_es == []


def test_favorites_cross_tab_sync_focus_share_failure_and_layout(open_page):
    data = fav_data()
    data["rows"][0].update(name="Franziskaner Premium Weissbier Naturtrüb", new=True, star=True, rating=4.12)
    data["rows"][1].update(name="Franziskaner Premium Weissbier Naturtrüb", new=True, star=True, rating=4.12)

    # 1. Explicitly measure the Franziskaner card (u:101) at 320px with 2 flags + rating
    page_layout, problems_layout = open_page(data, width=320, query="?lang=ru")
    metrics = page_layout.evaluate("""() => {
      const card = [...document.querySelectorAll('.card')].find(c => c.textContent.includes('Franziskaner'));
      const name = card.querySelector('.card-name');
      return { found: Boolean(card), nameH: name.getBoundingClientRect().height,
               nameW: name.getBoundingClientRect().width,
               overflow: document.documentElement.scrollWidth > window.innerWidth };
    }""")
    assert metrics["found"] and not metrics["overflow"] and metrics["nameW"] >= 60 and metrics["nameH"] < 200, metrics

    # 2. Cross-tab storage addition before clicking "Сохранить себе" is preserved + focus moves inside #fav-bar
    page, problems = open_page(data, width=320, query="?lang=ru&fav=u:102")
    page.evaluate("localStorage.setItem('yerevan.favs', JSON.stringify(['u:103']))")
    save_btn = page.get_by_role("button", name="Сохранить себе")
    save_btn.focus()
    page.keyboard.press("Space")
    assert sorted(page.evaluate("JSON.parse(localStorage.getItem('yerevan.favs'))")) == ["u:102", "u:103"]
    assert page.evaluate("document.activeElement && document.activeElement.dataset.favAction") == "share"

    # 3. Copy failure keeps focus on Share button and does not dirty URL; timer reset while focused on Clear keeps focus on Clear
    page.evaluate("""() => {
      Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
      document.execCommand = () => false;
    }""")
    share_btn = page.locator('[data-fav-action="share"]')
    share_btn.focus()
    page.keyboard.press("Space")
    assert "Не удалось скопировать ссылку" in text(page, "#fav-bar")
    assert "fav=" not in page.url
    assert page.evaluate("document.activeElement && document.activeElement.dataset.favAction") == "share"

    # Move focus to "Очистить" and wait for the 2.5s status reset timer to fire: focus must stay on "Очистить"
    page.locator('[data-fav-action="clear"]').focus()
    page.wait_for_function("() => document.querySelector('[data-fav-action=\"share\"]').textContent === 'Поделиться'")
    assert page.evaluate("document.activeElement && document.activeElement.dataset.favAction") == "clear"

    # 4. Keyboard Space activation on a heart keeps focus on that beer's heart button (not body)
    page.click("#fav-toggle")
    target = page.locator('.fav-btn[data-fav-key="u:103"]')
    target.focus()
    page.keyboard.press("Space")
    assert page.evaluate("document.activeElement && document.activeElement.dataset.favKey") == "u:103"

    # 5. Readable localStorage + failing setItem (QuotaExceededError) preserves multiple in-memory toggles
    page.evaluate("""() => {
      Storage.prototype.setItem = () => { throw new DOMException('Quota', 'QuotaExceededError'); };
    }""")
    page.locator('.fav-btn[data-fav-key="u:101"]').click()
    page.locator('.fav-btn[data-fav-key="u:103"]').click()
    assert text(page, "#fav-badge") == "3"
    assert problems == [] and problems_layout == []


@pytest.mark.parametrize("lang, label", [("es", "más barato"), ("ru", "дешевле всего")])
def test_valencia_shop_cent_prices_ties_servings_and_sort(open_page, lang, label):
    data = price_data()
    data["city"] = {"id": "valencia", "languages": ["ru", "en", "es"], "timezone": "Europe/Madrid",
                    "currency": {"code": "EUR", "symbol": "€", "decimals": 2}}
    a, b, bar, solo = data["rows"][:4]
    # 1.34 / 250 ml and 2.01 / 375 ml tie exactly despite rounding in binary floating point.
    a.update(price_amd=1.34, volume_ml=250, url="https://one.test/ale", shop_url="https://one.test/ale")
    b.update(price_amd=2.01, volume_ml=375, url="https://two.test/ale", shop_url="https://two.test/ale")
    bar.update(price_amd=0.5, volume_ml=500)
    solo.update(price_amd=2.6, volume_ml=500)
    data["rows"] = [a, b, bar, solo]
    page, problems = open_page(data, width=375, query=f"?lang={lang}", spanish_city=True)
    assert page.locator(".chip-cheap").count() == 0
    assert "2.60 €" in text(page, "#rows")
    assert page.eval_on_selector_all("#rows a.chip-source", "els => els.map(e => e.href)") == [
        "https://one.test/ale", "https://two.test/ale"]
    page.select_option("#sort", "litre")
    assert list(cheapest_chips(page)) == ["Solo Ale", "Pair Ale"]
    assert "Beer City, Parma" in text(page, "#footer-sources")
    assert problems == []
    b["servings"] = [{"price_amd": 2.01, "volume_ml": 375, "shop_url": "https://two.test/375"},
                     {"price_amd": 2.70, "volume_ml": 500, "shop_url": "https://two.test/500"}]
    page, problems = open_page(data, width=375, query=f"?lang={lang}", spanish_city=True)
    assert page.eval_on_selector_all("#rows a.chip-serving", "els => els.map(e => e.href)") == [
        "https://two.test/375", "https://two.test/500"]
    assert page.locator(".chip-cheap").all_text_contents() == [label, label]
    assert page.eval_on_selector_all(".chip-cheap", "els => els.map(e => e.previousElementSibling.textContent.slice(-6))") == [
        "1.34 €", "2.01 €"]
    assert problems == []


@pytest.mark.parametrize("lang,label", [("ru", "Итоги 2027"), ("en", "2027 Review"), ("es", "Resumen 2027")])
def test_only_link_to_a_published_review_in_its_language(open_page, lang, label):
    data = make_data()
    data["city"] = {"id": "valencia", "languages": ["ru", "en", "es"]}
    page, problems = open_page(data, query=f"?lang={lang}", spanish_city=True)
    assert not page.is_visible("#year-link") and not problems
    data["review_year"] = 2027
    page, problems = open_page(data, query=f"?lang={lang}", width=320, spanish_city=True)
    assert page.is_visible("#year-link") and label in text(page, "#year-link")
    assert page.get_attribute("#year-link", "href") == f"stats.html?tab=year&lang={lang}"
    assert not problems


@pytest.mark.parametrize("lang,warn", [("ru", "уточните наличие"), ("en", "check availability"),
                                        ("es", "consulta la disponibilidad")])
def test_valencia_freshness_uses_actual_evidence_per_venue(open_page, lang, warn):
    data = make_data()
    data["city"] = {"id": "valencia", "timezone": "Europe/Madrid", "languages": ["ru", "en", "es"]}
    menu, recent, old = data["rows"][:3]
    one, two = data["rows"][7:9]
    now = datetime.now(timezone.utc)
    fresh, expired = (now - timedelta(hours=3)).isoformat(), (now - timedelta(days=12)).isoformat()
    menu.update(menu_updated_at=expired, checked_at=fresh, checkin_at=fresh)
    recent.update(checkin_at=fresh)
    old.update(checkin_at=expired)
    # The client's clock trails the just-generated snapshot by one minute.
    data["generated_at"] = (now + timedelta(minutes=1)).isoformat()
    one.update(checked_at=data["generated_at"])
    two.update(checked_at=(now - timedelta(hours=25)).isoformat())
    undated = dict(menu, beer_key="u:888", name="Undated", menu_updated_at=None, checkin_at=None,
                   check_failed=True, checked_at="2026-12-30T09:16:02+00:00")
    failed = dict(two, name="Failed Shop", beer_key="n:failed", checked_at=fresh, check_failed=True, volume_ml=500)
    data["rows"] = [menu, recent, old, one, two, undated, failed]
    page, problems = open_page(data, width=320, query=f"?lang={lang}", spanish_city=True)
    assert box(page, "#fresh-toggle")["height"] >= 44
    assert warn in text(page, "#rows") and page.locator(".uncertain").count() == 5
    assert {"ru": "проверено 30.12 в 10:16", "en": "checked 30.12 at 10:16",
            "es": "comprobado 30.12 a las 10:16"}[lang] in text(page, "#rows")
    assert page.evaluate("shopOffers(ui.data.rows).length") == 1
    page.check("#only-fresh")
    visible = text(page, "#rows")
    assert all(name in visible for name in ("Test IPA", "Dark Stout", "Shop Pils"))
    assert all(name not in visible for name in ("Tiny Ale", "Odd Lager", "Undated", "Failed Shop"))
    assert page.locator(".chip-note").count() == 2 and page.is_visible("#fresh-help")
    assert not problems and page.evaluate("document.body.scrollWidth <= innerWidth")


@pytest.mark.parametrize("lang,width,label,warning,empty", [
    ("es", 320, "Comprada en Sarb", "Disponibilidad sin confirmar", "no hemos visto"),
    ("ru", 390, "Куплено в Sarb", "Наличие не подтверждено", "не видели"),
    ("en", 1280, "Purchased at Sarb", "Current stock is unconfirmed", "We found no"),
])
def test_valencia_purchases_separate_from_catalogue(open_page, lang, width, label, warning, empty):
    from zoneinfo import ZoneInfo
    data = make_data()
    data["city"] = {"id": "valencia", "timezone": "Europe/Madrid", "languages": ["ru", "en", "es"]}
    data["places"].append(dict(data["places"][-1], id="sarb", name="Sarb", tracks_purchases=True,
                               map_url="https://www.google.com/maps/search/?api=1&query=Sarb", address="Cuba 27"))
    today = datetime.now(ZoneInfo("Europe/Madrid")).date()
    purchase = dict(place_id="sarb", name="Orange <b>IPA</b>", brewery="SOMA", beer_id=22, checkin_date=str(today))
    data["purchases"] = [purchase, dict(purchase, name="Expired", checkin_date=str(today - timedelta(days=7)))]
    page, problems = open_page(data, width=width, query=f"?lang={lang}", spanish_city=True)
    assert not page.is_visible("#purchases")
    page.click("#tab-shops")
    assert not page.is_visible("#purchases li")
    page.click("#purchases summary")
    assert page.is_visible("#purchases li")
    panel = text(page, "#purchases")
    assert label in panel and warning in panel and today.strftime("%d.%m") in panel
    assert "Expired" not in panel and "Orange <b>IPA</b>" in panel and not page.locator("#purchases b").count()
    assert "Orange" not in text(page, "#rows") and "€" not in panel
    assert page.locator("#purchases .beer").get_attribute("href") == "https://untappd.com/beer/22"
    assert page.evaluate("document.body.scrollWidth <= innerWidth")
    page.fill("#search", "missing")
    assert not page.is_visible("#purchases")
    page.fill("#search", "soma")
    assert page.is_visible("#purchases li") and not page.is_visible(".empty")
    page.fill("#search", "")
    page.click("#places .place:nth-child(2)")
    assert not page.is_visible("#purchases")
    page.click("#places .place:last-child")
    assert page.is_visible("#purchases") and not text(page, "#count")
    assert page.is_visible("#place-guide")
    assert page.evaluate('document.querySelector("#place-guide").getBoundingClientRect().bottom <= '
                         'document.querySelector("#purchases").getBoundingClientRect().top')
    assert page.evaluate('!document.querySelector("#place-guide").innerText.includes(t("guide.none"))')
    for control in ("#only-fresh", "#only-new", "#fav-toggle"):
        page.click(control)
        assert page.is_visible("#purchases .meta") and not page.is_visible("#purchases li")
        assert page.evaluate('document.querySelector("#purchases").innerText === t("purchase.filters")')
        page.click(control)
    page.click("#tab-venues")
    assert not page.is_visible("#purchases")
    page.click("#tab-bars")
    assert not page.is_visible("#purchases")
    page.evaluate("ui.data.purchases = []")
    page.click("#tab-shops")
    page.fill("#search", "SARB")
    assert empty in text(page, "#purchases")
    page.fill("#search", "")
    page.click("#places .place:last-child")
    assert empty in text(page, "#purchases") and not page.is_visible(".empty")
    page.evaluate("""day => {
        ui.data.rows.push({...ui.data.rows[7], name:"Same IPA", place_id:"sarb", badge:"checkin", price_amd:null,
                           beer_key:"u:22", purchase_checkin_date:day});
        render();
    }""", str(today))
    assert label in text(page, "#rows") and not page.is_visible("#purchases")
    page.fill("#search", "sarb")
    assert "Same IPA" in text(page, "#rows")
    page.check("#only-fresh")
    assert label not in text(page, "#rows")
    assert not problems


@pytest.mark.parametrize("width", [320, 1280])
def test_guide_share_keeps_only_place_and_language_and_can_switch_sources(open_page, width):
    data = make_data()
    data["places"][0]["menu_changes"] = [{"kind": "removed", "name": "Last <IPA>", "date": "2026-12-30"},
                                          {"kind": "added", "name": "Test IPA", "date": "2026-12-31"}]
    data["rows"][1]["place_id"] = "gargoyle"
    page, problems = open_page(data, width=width, query="?place=gargoyle&lang=ru&user=private&style=IPA")
    assert page.locator("#tab-bars").get_attribute("aria-pressed") == "true"
    assert "Gargoyle" in text(page, "#guide-title")
    assert "1 Test St" in text(page, "#place-guide")
    page.locator("#place-guide summary").click()
    assert "Last <IPA>" in text(page, "#place-guide") and not page.locator("#place-guide ipa").count()
    page.evaluate("Object.defineProperty(navigator, 'share', {value: v => window.testShare=v})")
    page.locator("#place-guide .guide-actions button").first.click()
    assert parse_qs(urlsplit(page.evaluate("testShare.url")).query) == {"place": ["gargoyle"], "lang": ["ru"]}
    page.click("#filters-reset")
    page.locator(".guide-sources button").last.click()
    assert "Dark Stout" in text(page, "#rows") and "Test IPA" not in text(page, "#rows")
    page.locator("[data-lang=en]").click()
    assert "Check-ins only" in text(page, "#place-guide") and "Test IPA" not in text(page, "#rows")
    page.locator("#tab-shops").click()
    assert not page.is_visible("#place-guide") and "place=" not in page.url
    assert "Shop Pils" in text(page, "#rows")
    assert not problems and page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_reports_prepare_only_public_venue_and_beer_in_a_telegram_draft(open_page):
    data = make_data()
    data["rows"][0]["name"] = "One & Two + #3"
    page, problems = open_page(data, query="?lang=ru&place=gargoyle&secret=private", width=320)
    page.locator("#rows .report-link").first.click()
    dialog = page.locator("#report")
    assert dialog.is_visible() and dialog.locator("a").count() == 3
    url = urlsplit(dialog.locator("a").first.get_attribute("href"))
    assert (url.scheme, url.netloc, url.path) == ("https", "t.me", "/oleg_sorokin")
    draft = parse_qs(url.query)["text"][0]
    assert "Gargoyle Bar" in draft and "One & Two + #3" in draft and "private" not in draft
    assert "Этого пива уже нет" in draft
    page.keyboard.press("Escape")
    assert not dialog.is_visible()
    page.locator("#place-guide .guide-actions button").last.click()
    assert "null" not in dialog.inner_text()
    assert not dialog.locator("a").last.get_attribute("href")
    dialog.locator("select").select_option(index=1)
    assert "text=" in dialog.locator("a").last.get_attribute("href")
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    dialog.locator("button").click()
    assert not dialog.is_visible() and not problems


def test_only_recent_evidence_counts_even_when_the_snapshot_is_new(open_page):
    data = make_data()
    now = datetime.now(timezone.utc)
    def stamp(hours):
        return (now - timedelta(hours=hours)).isoformat()
    menu, recent, stale, unknown, delivery = data["rows"][:5]
    menu.update(source="untappd_menu", menu_updated_at=stamp(24), checked_at=stamp(1))
    recent.update(checkin_at=stamp(10))
    stale.update(badge="menu", source="untappd_menu", menu_updated_at=stamp(800), checked_at=stamp(1))
    unknown.update(badge="menu", source="untappd_menu", menu_updated_at=None)
    delivery.update(badge="menu", source="buyam", checked_at=stamp(25))
    shop, old = data["rows"][7:9]
    shop.update(checked_at=stamp(1))
    old.update(checked_at=None)
    data["rows"] = [menu, recent, stale, unknown, delivery, shop, old]
    page, problems = open_page(data, query="?lang=ru", width=320)
    assert page.locator('[data-age="old"]').count() == 1
    assert page.locator('[data-age="seen"]').count() == 1
    assert page.locator('[data-age="current"]').count() == 2
    assert page.evaluate("shopOffers(ui.data.rows).length") == 1
    page.check("#only-fresh")
    assert set(page.locator(".beer").all_text_contents()) == {"Test IPA", "Dark Stout", "Shop Pils"}
    assert not problems and page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_recent_beer_checkin_cannot_confirm_an_old_menu_pour(open_page):
    data = make_data()
    row = data["rows"][0]
    data["rows"] = [row]
    row.update(source="untappd_menu", menu_updated_at=(datetime.now(timezone.utc) - timedelta(days=14)).isoformat(),
               checkin_at=data["generated_at"])
    page, problems = open_page(data, query="?lang=ru&serve=draft", width=375)
    assert "Test IPA" in text(page, "#rows")
    page.check("#only-fresh")
    assert "Test IPA" not in text(page, "#rows")
    page.click("#filters-reset")
    assert "Test IPA" in text(page, "#rows") and not problems


def test_recent_manual_report_and_delivery_have_distinct_evidence(open_page):
    data = make_data()
    delivery, recent, old = [data["rows"][i] for i in (0, 5, 6)]
    delivery.update(source="buyam", checked_at=data["generated_at"])
    now = datetime.now(timezone.utc)
    recent.update(manual_date=str((now - timedelta(days=4)).date()))
    old.update(manual_date=str((now - timedelta(days=9)).date()))
    data["rows"] = [delivery, recent, old]
    page, problems = open_page(data, query="?lang=ru&place=gargoyle")
    assert page.is_visible("#place-guide") and not page.locator("#place-guide details").count()
    page.click("#tab-all")
    page.check("#only-fresh")
    assert set(page.locator(".beer").all_text_contents()) == {"Test IPA", "Friend Sour"}
    assert page.locator('[data-age="dated"]').count() == 1 and not problems


def test_date_only_checkin_does_not_claim_a_one_am_visit(open_page):
    data = make_data()
    data["city"] = {"id": "valencia", "timezone": "Europe/Madrid", "languages": ["ru", "en", "es"]}
    data["rows"] = [dict(data["rows"][1], checkin_at="2026-12-30T00:00:00+00:00")]
    page, problems = open_page(data, query="?lang=es", spanish_city=True)
    note = text(page, ".chip-note")
    assert "30.12" in note and "01:00" not in note and not problems
