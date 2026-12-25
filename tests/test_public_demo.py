"""Check the public example using the same parser as the bot."""

from decimal import Decimal
from pathlib import Path

import pytest

from zakaz.config import Settings
from zakaz.parser import parse_order

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "docs" / "demo"


def test_demo_matches_text_sample():
    draft = parse_order((ROOT / "examples" / "order_001.txt").read_text(encoding="utf-8"))
    assert (draft.source_number, draft.plate, draft.mileage) == ("001", "А001АА00", 48200)
    assert draft.model == "Kia Rio"
    assert draft.total == sum(w.amount for w in draft.works) == Decimal("2000")
    assert [w.amount for w in draft.works] == [1500, 500]
    assert draft.works[1].part_codes == ["AF-001"]
    html = (DEMO / "index.html").read_text(encoding="utf-8")
    for value in (draft.model, "А001АА", draft.source_number, "AF-001"):
        assert value in html


@pytest.mark.parametrize("filename", [".env.example", ".env.windows.example"])
def test_example_config_has_no_access_or_automatic_submission(filename, monkeypatch):
    import os

    for key in list(os.environ):
        if key.startswith("ZAKAZ_"):
            monkeypatch.delenv(key)
    config = Settings(_env_file=ROOT / filename)
    assert not config.worker_ids and config.admin_id is None and not config.bot_username
    assert not config.one_c_url and not config.one_c_read_enabled and not config.one_c_write_enabled
    assert not config.one_c_fill_preview_enabled and not config.auto_submit
    assert config.ocr_provider == "disabled" and not config.work_suggest_enabled
    for secret in (config.bot_token, config.openai_api_key, config.gemini_api_key, config.stels_password):
        assert secret is None or not secret.get_secret_value()


def test_offline_demo():
    import shutil
    import sys

    from zakaz.one_c_worker import _load_helpers

    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    _, launcher = _load_helpers(ROOT / "tools" / "windows_1c")
    chrome = launcher.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    if not chrome:
        pytest.skip("Chrome or Chromium is required to exercise the demo")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(chrome), headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 844}, offline=True)
        external = []
        page.on("request", lambda r: external.append(r.url) if r.url.startswith(("http:", "https:")) else None)
        page.goto((DEMO / "index.html").as_uri())
        assert page.locator("#submit").is_disabled()
        page.locator('[data-volume="4.5"]').click()
        assert page.locator("#litres").inner_text() == "4,5 л"
        page.locator("#submit").click()
        assert page.locator("#status").inner_text() == "Подтверждён"
        page.get_by_role("button", name="Начать заново").click()
        assert page.locator("#submit").is_disabled()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not external
        browser.close()
