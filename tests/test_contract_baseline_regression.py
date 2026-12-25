"""Exercise the initial order journal in an isolated browser, never in live 1C."""

import os
from pathlib import Path

import pytest

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

pytestmark = pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_CONTRACT_EDGE") != "1",
    reason="Optional isolated headless Edge integration",
)

_EDGE = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
_URL = "https://one-c.example.invalid:8443/Alpha/ru/"
_SEARCH = '[id="form31_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]'
_FIXTURE = """
<!doctype html>
<meta charset="utf-8">
<nav id="themesCellLimiter">Автосервис</nav>
<div id="openedCell_cont">
    <button id="openedCell_cmd_00000000-0000-0000-0000-000000000001"
        class="openedItem dots select" title="Заказ-наряд" onclick="show(this, 'page31')"
        ><span class="openedItemTitle dots">Заказ-наряд</span></button>
    <button id="openedCell_cmd_00000000-0000-0000-0000-000000000002"
        class="openedItem dots" title="Договоры" onclick="show(this, 'page32')">Договоры</button>
</div>
<section id="page31">
    <h1 id="VW_page31headerTopLine_title" class="toplineBoxTitle" title="Заказ-наряд" hidden>Заказ-наряд</h1>
    <div class="toplineBoxTitle">Заказ-наряд</div>
    <input id="form31_ФормаКоманднаяПанельСписокСтрокаПоиска_i0" value="TEST SEARCH">
    <div id="form31_СписокСостояниеПросмотра"><span class="trainItem">Сегодня</span></div>
    <div id="form31_Список" class="grid"><div class="gridContent">
        <div class="gridHead"><div class="gridLine">
            <div class="gridBox">Номер</div><div class="gridBox">Дата заказ-наряда</div>
            <div class="gridBox">Гос. номер</div>
        </div></div>
        <div class="gridBody"><div class="gridLineEmpty">Нет строк</div></div>
    </div></div>
</section>
<section id="page32" hidden>
    <h1 id="VW_page32headerTopLine_title" class="toplineBoxTitle" title="Договоры">Договоры</h1>
</section>
<script>
function show(tab, pageId) {
    for (const candidate of document.querySelectorAll('.openedItem')) {
        candidate.classList.toggle('select', candidate === tab);
    }
    for (const candidate of document.querySelectorAll('section')) {
        candidate.hidden = candidate.id !== pageId;
    }
}
</script>
"""


@pytest.fixture(scope="module")
def edge():
    if not _EDGE.is_file():
        pytest.skip("Microsoft Edge is not installed")
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        instance = runtime.chromium.launch(executable_path=str(_EDGE), headless=True)
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def journal(edge):
    with edge.new_page() as page:
        def route_1c(route):
            if route.request.url == _URL:
                route.fulfill(content_type="text/html; charset=utf-8", body=_FIXTURE)
            else:
                route.abort()

        page.route("**/*", route_1c)
        page.goto(_URL)
        yield page


def _lease(page):
    return browser.preserve_contract_form(page, base="Alpha", url=_URL)


def _show_contracts(page, lease):
    lease.perform(page.get_by_role("button", name="Договоры"), "click", expected=("tab", "Договоры"))
    lease.after_step()
    assert page.locator("#page32").is_visible()


def test_order_journal_is_a_safe_baseline_and_restores_its_search_and_filter(journal):
    lease = _lease(journal)
    browser._ContractPage(journal, "Alpha", _URL)._menu_surface()
    _show_contracts(journal, lease)
    lease.restore()
    lease.verify_origin()
    assert journal.locator("#page31").is_visible()
    assert journal.locator(_SEARCH).input_value() == "TEST SEARCH"
    assert journal.locator(".trainItem").inner_text() == "Сегодня"


@pytest.mark.parametrize("sabotage", [
    "document.querySelector('input').focus()",
    "document.querySelector('input').remove()",
    "document.querySelector('.gridBox:last-child').textContent = 'Неизвестная колонка'",
    "document.querySelector('.openedItem.select').title = 'Заказ-наряд (создание)'",
    "document.querySelector('.openedItem.select').append(document.querySelector('.openedItemTitle').cloneNode(true))",
    "document.querySelector('h1').title = 'Заказ-наряд (создание)'",
    "document.body.append(document.querySelector('#page31 > div.toplineBoxTitle'))",
    "document.querySelector('#page31 > div.toplineBoxTitle').textContent = 'Автомобили'",
])
def test_similar_or_editing_form_is_not_a_supported_baseline(journal, sabotage):
    journal.evaluate(sabotage)
    with pytest.raises(ContractSourceError, match="Исходная форма"):
        _lease(journal)


@pytest.mark.parametrize("changed", [False, True])
def test_selected_order_journal_must_remount_with_original_filters(journal, monkeypatch, changed):
    lease = _lease(journal)
    _show_contracts(journal, lease)
    journal.evaluate("""() => {
        window.returns = 0;
        const tab = document.querySelector('.openedItem[title="Заказ-наряд"]');
        tab.onclick = () => {
            window.returns++;
            show(tab, 'page31');
            window.remount = document.getElementById('page31');
            window.remount.remove();
        };
    }""")

    def remount(_ms):
        journal.evaluate("""changed => {
            if (changed) window.remount.querySelector('input').value = 'CHANGED';
            document.body.append(window.remount);
        }""", changed)

    monkeypatch.setattr(journal, "wait_for_timeout", remount)
    if changed:
        with pytest.raises(ContractSourceError):
            lease.restore()
    else:
        lease.restore()
        lease.verify_origin()
        assert journal.locator(_SEARCH).input_value() == "TEST SEARCH"
    assert journal.evaluate("window.returns") == 1
    assert journal.locator("#page31").is_visible()


def test_changed_order_journal_does_not_trigger_a_restore_click(journal):
    lease = _lease(journal)
    _show_contracts(journal, lease)
    journal.locator(_SEARCH).evaluate("(field) => { field.value = 'CHANGED'; }")
    with pytest.raises(ContractSourceError, match="Форма 1С изменилась"):
        lease.restore()
    assert journal.locator("#page32").is_visible()
