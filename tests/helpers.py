import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_text(rel: str) -> str:
    return (FIXTURES / rel).read_text(encoding="utf-8")


def fixture_json(rel: str):
    return json.loads(fixture_text(rel))


def gargoyle_tab(html: str, menu_id: str = "203568") -> str:
    """Make the captured menu identify the tab requested by a fake client."""
    html = html.replace(' selected="TRUE"', '')
    return html.replace(f'option value="{menu_id}"', f'option selected="TRUE" value="{menu_id}"')
