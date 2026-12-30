"""From the two real listing formats through state, including a repeat run without product calls."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from taps.config import ConfigError, load_config
from taps.corrections import Corrections
from taps.rules import merge_results
from taps.run import collect_shops
from taps.site_data import build_site_data, write_site_data
from taps.sources import cervezasonline, estucerveza
from taps.state import empty_state, load_state, save_state
from tests.helpers import fixture_text
from tests.test_fetch import FakeRaw, make_http

CONFIG = """city:
  id: valencia
  timezone: Europe/Madrid
  currency: {code: EUR, symbol: '€', decimals: 2, pattern: 'EUR|€'}
  maps_provider: google
  maps_query_prefix: Valencia, Spain
  telegram_enabled: false
places:
- id: boutique
  name: La Boutique de la Cerveza
  kind: shop
  sources: {estucerveza: {}}
- id: mercado
  name: CervezasOnline
  kind: shop
  sources: {cervezasonline: {}}
"""


@pytest.mark.parametrize("bad", [CONFIG.replace("EUR", "AMD"), CONFIG.replace("decimals: 2", "decimals: 0"),
                                 CONFIG.replace("kind: shop", "kind: bar")])
def test_dont_mix_euro_prices_with_dram_or_bar_menus(tmp_path, bad):
    path = tmp_path / "places.yaml"
    path.write_text(bad)
    with pytest.raises(ConfigError):
        load_config(path)


def test_euro_prices_survive_repeat_collection_merge_and_json_roundtrip(tmp_path, monkeypatch):
    now = datetime(2026, 12, 29, 9, tzinfo=timezone.utc)
    config_path = tmp_path / "places.yaml"
    config_path.write_text(CONFIG)
    config = load_config(config_path)
    monkeypatch.setattr(cervezasonline, "MIN_CARDS", 2)
    monkeypatch.setattr(estucerveza, "MIN_CARDS", 2)
    state = empty_state(now)
    robots = "User-agent: *\nDisallow: /*?q=\nDisallow: /lp/?idsite*"
    for i, price in enumerate(["3,25", "3,19"]):
        at = now + timedelta(hours=8 * i)
        pages = [robots, fixture_text("estucerveza/espana.html"), fixture_text("estucerveza/ipa.html"),
                 *(fixture_text("estucerveza/ipa.html").replace('value="114"', f'value="{n}"')
                   for n in (100, 102, 133, 120)),
                 robots, fixture_text("cervezasonline/page1.html"),
                 fixture_text("cervezasonline/page2.html").replace("3,25", price)]
        http, session, _ = make_http(*(FakeRaw(text=html) for html in pages))
        results = collect_shops(state, config, Corrections(), at, http)
        assert len(session.calls) == 10
        outcome = merge_results(state, results, config, Corrections(), at)
        assert outcome.ok == ["estucerveza:boutique", "cervezasonline:mercado"] and not outcome.events
        save_state(tmp_path / "state.json", state)
        state = load_state(tmp_path / "state.json", at)
        assert state.shop_items["mercado"]["7360"] == state.shop_items["mercado"]["7361"] == "n:averbode"
        write_site_data(tmp_path / "data.json", build_site_data(state, config, at))
        data = json.loads((tmp_path / "data.json").read_text())
        assert data["city"]["currency"] == {"code": "EUR", "symbol": "€", "decimals": 2}
        rows = {r["beer_key"]: r for r in data["rows"]}
        assert all(r["section"] == "shops" and r["badge"] == "shop" for r in rows.values())
        assert "n:althaia rabosa" not in rows
        assert rows["n:althaia mistral"]["price_amd"] == 4.35
        assert rows["n:3 monts"]["volume_ml"] == 750 and rows["n:3 monts"]["price_amd"] == 5.33
        assert rows["n:averbode"]["servings"] == [
            {"container": "bottle", "volume_ml": 330, "price_amd": float(price.replace(",", ".")),
             "shop_url": cervezasonline.BASE + "/ale/7360-averbode-33cl-5412186003013.html"},
            {"container": "bottle", "volume_ml": 750, "price_amd": 9.27,
             "shop_url": cervezasonline.BASE + "/ale/7361-averbode-75cl-5412186007370.html"},
        ]
