"""site/stats.html run for real: Chrome driven by Playwright, the page and its stats.json served from
memory (no network). Skipped where neither the installed Chrome nor Playwright's Chromium can be launched."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

PAGE = Path(__file__).resolve().parent.parent / "site" / "stats.html"
ORIGIN = "https://taps.test"
CYRILLIC = re.compile(r"[Ѐ-ӿ]")


def make_stats(*, first_record_ago=timedelta(days=200)):
    """A stats.json with distinct numbers per period, so switching periods is visibly observable."""
    now = datetime.now(timezone.utc)

    def period(checkins, venue_checkins, venue_visitors):
        return {
            "summary": {"checkins": checkins, "people": 2, "venues": 1, "beers": 2, "breweries": 2,
                       "avg_rating": 4.25},
            "venues": [{"venue_id": 1, "name": "Dors Bar", "checkins": venue_checkins,
                       "unique_visitors": venue_visitors, "avg_rating": 4.25,
                       "top_beer": {"beer_id": 100, "name": "Cherry Ale"}}],
            "top_beers": [{"beer_id": 100, "name": "Cherry Ale", "brewery": "Dargett", "checkins": checkins},
                         {"beer_id": 200, "name": None, "brewery": "Gyumri", "checkins": 1}],
            "top_breweries": [{"brewery": "Dargett", "checkins": checkins}, {"brewery": "Gyumri", "checkins": 1}],
            "top_styles": [{"style": "IPA", "checkins": checkins}, {"style": None, "checkins": 1}],
            "brewery_origin": {"armenian": 1, "imported": 1, "unknown": 0},
            "new_beers": [{"beer_id": 200, "name": None, "brewery": "Gyumri"}],
            "new_breweries": [{"brewery": "Gyumri"}],
            "people": [
                {"rank": 1, "username": "annadrinks", "profile_url": "https://untappd.com/user/annadrinks",
                 "checkins": checkins, "unique_beers": 2, "venues": 1},
                {"rank": 2, "username": "bobbeer", "profile_url": "https://untappd.com/user/bobbeer",
                 "checkins": 1, "unique_beers": 1, "venues": 1},
            ],
        }

    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "first_record_at": (now - first_record_ago).isoformat(timespec="seconds"),
        "periods": {"30d": period(3, 3, 2), "90d": period(5, 5, 2), "all": period(9, 9, 2)},
    }


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as playwright:
        for options in ({"channel": "chrome"}, {}):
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
    contexts = []

    def open_page(data=None, *, locale="en-US", query="", width=1280):
        context = browser.new_context(locale=locale, viewport={"width": width, "height": 900})
        context.set_default_timeout(5000)
        contexts.append(context)
        page = context.new_page()
        problems = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.on("console", lambda msg: problems.append(msg.text) if msg.type == "error" else None)

        def serve(route):
            url = urlsplit(route.request.url)
            if url.path.endswith("/stats.html"):
                route.fulfill(body=PAGE.read_text(encoding="utf-8"), content_type="text/html; charset=utf-8")
            elif url.path.endswith("/stats.json"):
                route.fulfill(json=data if data is not None else make_stats())
            elif url.netloc.startswith("fonts."):
                route.fulfill(body="", content_type="text/css")
            else:
                route.abort()

        page.route("**/*", serve)
        page.goto(f"{ORIGIN}/stats.html{query}")
        page.wait_for_selector("#summary .stat-tile")
        return page, problems

    yield open_page
    for context in contexts:
        context.close()


def text(page, selector):
    return " ".join((page.text_content(selector) or "").split())


def tile_nums(page):
    return page.eval_on_selector_all("#summary .stat-tile .num", "els => els.map((e) => e.textContent)")


STRINGS_JS = """() => {
  const out = [document.title, document.querySelector('meta[name=description]').content];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode())
    if (!['SCRIPT', 'STYLE'].includes(n.parentElement.tagName) && n.textContent.trim()) out.push(n.textContent.trim());
  for (const el of document.querySelectorAll('[aria-label],[title]')) {
    if (el.closest('.lang button')) continue;
    for (const a of ['aria-label', 'title']) if (el.hasAttribute(a)) out.push(el.getAttribute(a));
  }
  return out;
}"""


def strings(page):
    return page.evaluate(STRINGS_JS)


def test_the_page_loads_showing_bars_and_the_30_day_period_by_default(open_page):
    page, problems = open_page()
    assert page.get_attribute("#tab-bars", "aria-pressed") == "true"
    assert page.get_attribute("#period-30d", "aria-pressed") == "true"
    assert tile_nums(page)[0] == "3"   # 30d summary.checkins from make_stats()
    assert text(page, "#bars-list .card .card-name") == "Dors Bar"
    assert problems == []


def test_switching_the_period_updates_the_summary_and_the_venue_card(open_page):
    page, problems = open_page()
    page.click("#period-90d")
    assert page.get_attribute("#period-90d", "aria-pressed") == "true"
    assert page.get_attribute("#period-30d", "aria-pressed") == "false"
    assert tile_nums(page)[0] == "5"
    page.click("#period-all")
    assert tile_nums(page)[0] == "9"
    assert problems == []


def test_switching_to_the_people_tab_shows_the_leaderboard(open_page):
    page, problems = open_page()
    page.click("#tab-people")
    assert page.get_attribute("#tab-people", "aria-pressed") == "true"
    assert page.is_hidden("#bars-section") and page.is_visible("#people-section")
    rows = page.locator("#people-list > li")
    assert rows.count() == 2
    first = rows.nth(0)
    assert first.locator(".lb-rank").inner_text() == "1"
    link = first.locator("a")
    assert link.inner_text() == "annadrinks"
    assert link.get_attribute("href") == "https://untappd.com/user/annadrinks"
    assert "3" in first.locator(".meta").inner_text()   # checkins for the default (30d) period
    assert problems == []


def test_switching_to_the_beer_tab_shows_top_beers_breweries_styles_and_origin(open_page):
    page, problems = open_page()
    page.click("#tab-beer")
    assert page.is_visible("#beer-section")
    assert "Cherry Ale" in text(page, "#top-beers")
    assert "Dargett" in text(page, "#top-breweries")
    assert "IPA" in text(page, "#top-styles")
    origin_nums = page.eval_on_selector_all("#brewery-origin .stat-tile .num", "els => els.map((e) => e.textContent)")
    assert origin_nums == ["1", "1", "0"]
    assert problems == []


def test_the_back_link_points_to_the_beer_list(open_page):
    page, problems = open_page()
    assert page.get_attribute("a.back-link", "href") == "index.html"
    assert problems == []


def test_the_language_switch_updates_tabs_periods_and_html_lang(open_page):
    page, problems = open_page(locale="ru-RU")
    assert page.get_attribute("html", "lang") == "ru"
    assert text(page, "#tab-bars") == "🍻 Бары"
    assert text(page, "#period-30d") == "30 дней"
    page.click(".lang [data-lang=en]")
    assert page.get_attribute("html", "lang") == "en"
    assert text(page, "#tab-bars") == "🍻 Bars"
    assert text(page, "#period-30d") == "30 days"
    assert problems == []


@pytest.mark.parametrize("width", [1280, 375])
def test_the_english_page_has_no_russian_left_on_any_tab(open_page, width):
    page, problems = open_page(width=width)
    for tab in ("tab-bars", "tab-beer", "tab-people"):
        page.click(f"#{tab}")
        left = [s for s in strings(page) if CYRILLIC.search(s)]
        assert left == [], (tab, left)
    assert problems == []


def test_the_footnote_names_the_first_record_date(open_page):
    page, problems = open_page(locale="ru-RU")
    assert "подтверждённые заведения Еревана" in text(page, "#coverage")
    assert "с именем пользователя и местом" in text(page, "#coverage")
    page.click(".lang [data-lang=en]")
    assert "username and a venue" in text(page, "#coverage")
    page.click(".lang [data-lang=ru]")
    assert "с" in text(page, "#footnote") and re.search(r"\d\d\.\d\d\.\d{4}", text(page, "#footnote"))
    assert problems == []


def test_the_people_tab_shows_the_opt_out_note(open_page):
    page, problems = open_page(locale="ru-RU")
    page.click("#tab-people")
    assert "@oleg_sorokin" in text(page, "#people-note")
    assert problems == []


def test_city_switch_links_to_stats_pages_and_respects_language(open_page):
    page, problems = open_page(locale="ru-RU")
    assert page.get_attribute('#city-switch [data-city-link="yerevan"]', "aria-current") == "page"
    assert page.get_attribute('#city-switch [data-city-link="valencia"]', "href") == "https://olegbeers.github.io/valencia/stats.html?lang=ru"
    page.click(".lang [data-lang=en]")
    assert page.get_attribute('#city-switch [data-city-link="valencia"]', "href") == "https://olegbeers.github.io/valencia/stats.html?lang=en"
    assert problems == []


def make_year_stats():
    data = make_stats()
    data["year"] = {
        "year": 2026, "first_record_at": "2026-09-23T12:00:00+00:00",
        "summary": {"checkins": 120, "people": 25, "venues": 8, "beers": 60, "breweries": 18,
                    "avg_rating": 4.05, "catalog_beers": 410},
        "top_venues": [{"venue_id": 1, "name": "Dors Bar", "checkins": 45, "unique_visitors": 15,
                        "avg_rating": 4.10, "top_beer": {"beer_id": 100, "name": "Cherry Ale"}}],
        "best_beers": [{"beer_id": 100, "name": "Cherry Ale", "brewery": "Dargett", "avg_rating": 4.40, "ratings": 5}],
        "best_beers_min": 3,
        "top_local_brewery": {"brewery": "Dargett", "checkins": 50},
        "top_imported_brewery": {"brewery": "Brewlok", "checkins": 20},
        "top_style": {"style": "IPA", "checkins": 35},
        "weekdays": {"busiest": 5, "checkins": 32, "counts": [10, 12, 14, 18, 22, 32, 12]},
        "people": [
            {"rank": 1, "username": "annadrinks", "profile_url": "https://untappd.com/user/annadrinks",
             "first_checkin_date": "2026-10-04",
             "checkins": 18, "unique_beers": 14, "venues": 5, "avg_rating": 4.15,
             "top_style": "IPA", "top_brewery": "Dargett"},
        ],
    }
    return data


def test_year_tab_renders_awards_personal_card_deep_link_and_translations(open_page):
    page, problems = open_page(make_year_stats(), locale="ru-RU", width=320)
    assert page.is_visible("#tab-year")
    assert "2026" in text(page, "#tab-year")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.click("#tab-year")
    assert page.get_attribute("#tab-year", "aria-pressed") == "true"
    assert page.is_hidden("#summary") and page.is_visible("#year-section")
    assert "Пивные итоги 2026 года" in text(page, "#year-title")
    assert "23.09.2026" in text(page, "#year-sample")
    assert "30.09.2026" in text(page, "#year-sample")
    assert "410" in text(page, "#year-summary")
    assert "суббота" in text(page, "#year-weekdays")
    note = "#my-year-box #year-scope"
    assert page.is_visible(note)
    assert "Untappd at Home" in text(page, note) and "без указания места" in text(page, note)

    # Personal lookup accepts Untappd profile URL or @handle
    page.fill("#year-user", "https://untappd.com/user/AnnaDrinks")
    assert "@annadrinks" in text(page, "#my-year-result")
    assert "#1 в выборке" in text(page, "#my-year-result")
    assert "Первый учтённый чекин 04.10.2026" in text(page, ".my-year-card")
    assert "Регулярный сбор с 30.09.2026" in text(page, ".my-year-card")
    assert "Данные неполные" in text(page, ".my-year-card")
    assert page.is_visible(note) and "Untappd at Home" in text(page, note)
    assert text(page, ".year-city") == "Ереван · 2026"
    assert page.is_visible(".my-year-art .ararat") and page.is_hidden(".my-year-art .coast")
    assert "Любимый стиль: IPA" in text(page, "#my-year-result")
    assert "Любимая пивоварня: Dargett" in text(page, "#my-year-result")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    # Copy failure keeps focus on Share card button without dirtying page URL
    page.evaluate("""() => {
      Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
      document.execCommand = () => false;
    }""")
    share_btn = page.locator("[data-share-card]")
    share_btn.focus()
    page.keyboard.press("Space")
    assert "Не удалось скопировать ссылку" in text(page, "#my-year-result")
    assert page.evaluate("Boolean(document.activeElement && document.activeElement.dataset.shareCard)")

    # English translation has zero Cyrillic on the Year tab too
    page.click(".lang [data-lang=en]")
    left = [s for s in strings(page) if CYRILLIC.search(s)]
    assert left == [], left

    # Deep link ?tab=year&user=annadrinks opens the Year tab and preloads the personal card
    page.goto(f"{ORIGIN}/stats.html?tab=year&user=annadrinks&lang=en")
    page.wait_for_selector("#my-year-result .my-year-card")
    assert page.get_attribute("#tab-year", "aria-pressed") == "true"
    assert "#1 in this sample" in text(page, "#my-year-result")
    assert "First recorded check-in 04.10.2026" in text(page, ".my-year-card")
    assert "Regular tracking since 30.09.2026" in text(page, ".my-year-card")
    assert "Partial data" in text(page, ".my-year-card")
    assert "Untappd at Home" in text(page, note) and "without a venue" in text(page, note)
    assert problems == []


def test_year_personal_card_wraps_long_taste_chips_at_320px_and_protects_async_share_and_focus(open_page):
    data = make_year_stats()
    data["year"]["people"].append({
        "rank": 2,
        "username": "longtaste",
        "profile_url": "https://untappd.com/user/longtaste",
        "checkins": 12,
        "unique_beers": 10,
        "venues": 4,
        "avg_rating": 4.0,
        "top_style": "Бельгийский крепкий тёмный эль",
        "top_brewery": "Медоварня Традиции Предков и Экспериментальная Пивоварня",
    })
    page, problems = open_page(data, locale="ru-RU", width=320)
    page.click("#tab-year")
    page.fill("#year-user", "longtaste")
    assert "Медоварня Традиции Предков" in text(page, "#my-year-result")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    # Switching handle before async clipboard resolves never shows copied status on the new user
    page.evaluate("""() => {
      window.__resolveClip = null;
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: () => new Promise((resolve) => { window.__resolveClip = resolve; }) },
        configurable: true,
      });
    }""")
    page.click("[data-share-card]")
    page.fill("#year-user", "annadrinks")
    page.evaluate("() => window.__resolveClip()")
    page.wait_for_timeout(30)
    assert text(page, "[data-share-card]") == "Поделиться карточкой"

    # When copy succeeds and user moves focus to @username profile link, timer reset does not drop focus
    page.evaluate("""() => {
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: () => Promise.resolve() },
        configurable: true,
      });
    }""")
    page.click("[data-share-card]")
    page.wait_for_function("() => document.querySelector('[data-share-card]')?.textContent.includes('скопирована')")
    profile_link = page.locator(".my-year-card a")
    profile_link.focus()
    assert page.evaluate("document.activeElement === document.querySelector('.my-year-card a')")
    page.wait_for_timeout(2650)
    assert text(page, "[data-share-card]") == "Поделиться карточкой"
    assert page.evaluate("document.activeElement === document.querySelector('.my-year-card a')")
    assert problems == []



def test_year_card_without_rating_keeps_labels_aligned_and_share_button_compact(open_page):
    data = make_year_stats()
    user = "very_long_username_for_testing"
    data["year"]["people"][0].update(username=user, avg_rating=None, top_style=None, top_brewery=None)
    page, problems = open_page(data, locale="ru-RU")
    page.click("#tab-year")
    page.fill("#year-user", user)
    card = page.locator(".my-year-card")
    assert card.locator(".num").last.inner_text() == "нет данных"
    # The system fallback can be wider than Manrope even at the same font size.
    page.add_style_tag(content=".my-year-card .no-rating .num { letter-spacing: .1em; }")
    for width in (354, 375, 780, 1280):
        page.set_viewport_size({"width": width, "height": 800})
        assert card.evaluate("""card => {
          const labels = [...card.querySelectorAll('.label')].map(el => el.getBoundingClientRect().top);
          const rating = card.querySelector('.stat-tile:last-child .num');
          return Math.max(...labels) - Math.min(...labels) < 1 && rating.scrollWidth <= rating.clientWidth;
        }"""), width
        if width >= 780:
            assert card.evaluate("""card => {
              const button = card.querySelector('.share-btn').getBoundingClientRect();
              return button.height === 44 && card.getBoundingClientRect().bottom - button.bottom === 22;
            }"""), width
    assert problems == []


def test_valencia_year_card_has_local_art_and_wraps_at_mobile_width(open_page):
    data = make_year_stats()
    data["city"] = {"id": "valencia", "timezone": "Europe/Madrid", "languages": ["ru", "en", "es"]}
    page, problems = open_page(data, width=375)
    page.click("#tab-year")
    page.click(".lang [data-lang=es]")
    page.fill("#year-user", "annadrinks")
    assert text(page, ".year-city") == "Valencia · 2026"
    assert "Solo contamos los check-ins públicos con usuario y local" in text(page, "#coverage")
    assert "30.09.2026" not in text(page, "#year-sample")
    assert "30.09.2026" not in text(page, ".my-year-card")
    assert page.is_visible(".my-year-art .coast") and page.is_hidden(".my-year-art .ararat")
    for width, columns in [(320, 2), (375, 4), (768, 4), (1280, 4)]:
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator(".my-year-card .summary-grid").evaluate(
            "el => getComputedStyle(el).gridTemplateColumns.split(' ').length") == columns
    assert problems == []


def test_bars_show_total_named_subset_and_no_invented_visitors(open_page):
    data = make_stats()
    bars = data["periods"]["30d"]["venues"]
    bars[0].update(checkins=90, named_checkins=5, unique_visitors=3)
    bars.append(dict(name="Pub", checkins=7, unique_visitors=0, named_checkins=0, avg_rating=None, top_beer=None))
    page, problems = open_page(data, locale="ru-RU", width=320)
    cards = page.locator("#bars-list .card")
    assert "90 чекинов · с ником 5" in cards.first.inner_text()
    assert "Разных ников 3" in cards.first.inner_text()
    assert "с ником 0" in cards.last.inner_text() and "человек" not in cards.last.inner_text()
    page.click(".lang [data-lang=en]")
    assert "90 check-ins · 5 with a username" in cards.first.inner_text()
    assert "0 people" not in cards.last.inner_text()
    assert not problems


def test_bar_summary_is_local_and_archive_dates_are_explained(open_page):
    data = make_year_stats()
    period = data["periods"]["30d"]
    period["journal_summary"] = dict(period["summary"], checkins=6)
    data["year"]["weekdays"]["date_only"] = 38
    page, problems = open_page(data, locale="ru-RU")
    assert "чекины без ника" in text(page, "#coverage")
    for tab in ["people", "beer", "bars"]:
        page.click("#tab-" + tab)
        assert tile_nums(page)[0] == ("3" if tab == "bars" else "6")
    page.click("#tab-year")
    assert "38 старых отметок" in text(page, "#year-weekdays")
    page.click(".lang [data-lang=en]")
    assert "38 older check-ins" in text(page, "#year-weekdays")
    assert not problems
