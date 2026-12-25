"""Start the auxiliary reader on the home screen, not an already prepared journal."""

import shutil
import sys
import threading
from pathlib import Path

import pytest
from test_base_export_browser import NUMBER, PERIOD, URL, _intercepted_forms
from test_one_c_list import pytestmark as pytestmark
from test_one_c_register import REGISTER_COLUMNS

from zakaz import base_export_browser
from zakaz.base_export import ExportError, ExportStore, Period
from zakaz.base_export_browser import fetch_browser_pdf, refresh_browser_register
from zakaz.one_c_register import order_register
from zakaz.one_c_worker import _load_helpers


@pytest.fixture(scope="module")
def isolated_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    _, launcher = _load_helpers(Path(__file__).resolve().parents[1] / "tools/windows_1c")
    executable = launcher.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    if not executable:
        pytest.skip("Needs installed Chrome or Chromium")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=str(executable), headless=True, chromium_sandbox=True,
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
                  "--proxy-server=127.0.0.1:9"],
        )
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def forms(isolated_browser, tmp_path):
    with _intercepted_forms(isolated_browser, tmp_path) as forms:
        yield forms


def _show_home(page, *, filter_name="Сегодня"):
    # Keep the existing native report, paging and PDF handlers, but detach their
    # nodes until the real navigation clicks have opened the correct journal.
    page.evaluate("""filterName => {
        const surface = document.querySelector('#mainSurface');
        const tabs = document.querySelector('#openedCell_cont');
        const journal = tabs.querySelector('.openedItem.select');
        tabs.replaceChildren();
        list.remove();
        tabs.insertAdjacentHTML('beforebegin',
            '<section id="openedCell" class="openedHor panelsBorder">' +
            '<button id="openedCell_cmd_HOME" class="openedItem openedHome select">' +
            '<span class="openedHomeTitle">Начальная страница</span></button></section>');
        document.querySelector('#openedCell').append(tabs);
        const home = document.querySelector('#openedCell_cmd_HOME');
        const themes = document.querySelector('#themesCellLimiter');
        themes.innerHTML = '<div class="themeBox"><button class="themeBoxName">Автосервис</button></div>';
        window.homeActions = [];
        themes.querySelector('button').onclick = () => {
            homeActions.push('Автосервис');
            themes.insertAdjacentHTML('afterend',
                '<div class="functionItem"><button class="functionItemBox">Заказ-наряд</button></div>');
            const link = document.querySelector('.functionItemBox');
            link.onclick = () => {
                homeActions.push('Заказ-наряд');
                link.parentElement.remove();
                home.classList.remove('select');
                tabs.append(journal);
                surface.append(list);
                const nav = [...list.querySelectorAll('.turn')];
                for (const turn of nav)
                    turn.addEventListener('click', () => turns.push(turn.title));
                render(registerReportRows.slice(0, 1));
                nav.forEach(turn => turn.classList.add('disabled'));
                addFilter(filterName);
                const chip = list.querySelector('.trainItem');
                chip.querySelector('.trainClose').onclick = () => {
                    closedFilters.push(chip.textContent);
                    chip.hidden = true;
                    // The updated native grid starts at the end; the chip stays in the DOM.
                    nav[3].onclick();
                };
            };
        };
    }""", filter_name)
    assert page.locator(".openedItem.dots, input[id$='СтрокаПоиска_i0']").count() == 0
    assert page.locator('.openedItem.select[title="Начальная страница"]').count() == 0


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
def test_home_to_last_page_then_complete_register_and_pdf(forms, tmp_path, base):
    backend, pages, requests = forms
    page = pages[base]
    _show_home(page)
    if base == "Gamma":
        page.evaluate("""() => {
            document.querySelector('#openedCell_cont').append(document.querySelector('#openedCell_cmd_HOME'));
        }""")
    store, stop = ExportStore(tmp_path, base), threading.Event()
    snapshot = refresh_browser_register(backend, store, PERIOD, stop)
    assert [row.number for row in snapshot.rows] == [NUMBER, "26122180002"]
    assert all(row.reason == base for row in snapshot.rows)
    assert page.evaluate("turns") == ["В начало", "Следующая страница", "В начало"]
    assert page.locator(".trainItem").count() == 1 and page.locator(".trainItem").is_hidden()

    job = next(item for item in store.pending_pdfs() if item.key.number == NUMBER)
    path = fetch_browser_pdf(backend, store, job, stop)
    assert path.is_file() and path.parent.parent == store.directory
    assert job not in store.pending_pdfs()
    assert requests and set(requests) == {f"{URL}/{base}/ru/order.pdf"}
    assert page.evaluate("[homeActions,closedFilters,input.value,queries,opened,printCount,writes]") == [
        ["Автосервис", "Заказ-наряд"], ["Сегодня"], "", [NUMBER], [NUMBER], 1, 0,
    ]
    assert page.locator("#openedCell_cont .select").get_attribute("title") == "Заказ-наряд"
    assert page.locator('.turn[title="В начало"].disabled').count() == 1
    assert not backend._auxiliary_restore_pending
    for other in set(pages) - {base}:
        assert pages[other].evaluate("[queries,opened,printCount,writes]") == [[], [], 0, 0]


@pytest.mark.parametrize("fault", ["foreign_form", "other_filter"])
def test_home_navigation_never_takes_over_another_form_or_filter(forms, tmp_path, fault):
    backend, pages, requests = forms
    page = pages["Beta"]
    _show_home(page, filter_name="Мои ремонты")
    if fault == "foreign_form":
        page.evaluate("""() => {
            document.querySelector('#openedCell_cmd_HOME').classList.remove('select');
            document.querySelector('#openedCell_cont').innerHTML =
                '<button class="openedItem dots select" title="Договоры">Договоры</button>';
        }""")
    store = ExportStore(tmp_path, "Beta")
    with pytest.raises(ExportError):
        refresh_browser_register(backend, store, PERIOD, threading.Event())
    assert page.evaluate("homeActions") == ([] if fault == "foreign_form" else ["Автосервис", "Заказ-наряд"])
    assert page.evaluate("[closedFilters,turns,queries,opened,printCount,writes]") == [[], [], [], [], 0, 0]
    assert not requests and not (store.directory / "register.json").exists()


def test_hidden_copy_of_removed_today_chip_is_not_proof_of_a_clear_journal(forms, tmp_path):
    backend, pages, requests = forms
    page = pages["Gamma"]
    _show_home(page)
    page.evaluate("""() => {
        document.addEventListener('click', event => {
            if (!event.target.matches('.trainClose')) return;
            const chip = event.target.closest('.trainItem');
            chip.replaceWith(chip.cloneNode(true));
        });
    }""")
    store = ExportStore(tmp_path, "Gamma")
    with pytest.raises(ExportError):
        refresh_browser_register(backend, store, PERIOD, threading.Event())
    assert page.evaluate("[closedFilters,queries,opened,printCount,writes]") == [["Сегодня"], [], [], 0, 0]
    assert not requests and not (store.directory / "register.json").exists()


def test_cancel_after_home_navigation_blocks_retry_until_original_home_returns(forms, tmp_path, monkeypatch):
    backend, pages, requests = forms
    store, stop = ExportStore(tmp_path, "Beta"), threading.Event()
    page = pages[store.base]
    _show_home(page)
    open_list = base_export_browser._list_field

    def cancel_after_open(*args, **kwargs):
        field = open_list(*args, **kwargs)
        stop.set()
        return field

    with monkeypatch.context() as patch:
        patch.setattr(base_export_browser, "_list_field", cancel_after_open)
        with pytest.raises(ExportError):
            refresh_browser_register(backend, store, PERIOD, stop)
    assert stop.is_set()
    pending = backend._auxiliary_restore_pending[store.base]
    with pytest.raises(ExportError, match="^restore$"):
        refresh_browser_register(backend, store, PERIOD, threading.Event())
    assert backend._auxiliary_restore_pending[store.base] is pending
    assert page.evaluate("[homeActions,closedFilters,turns,queries,opened,printCount,writes]") == [
        ["Автосервис", "Заказ-наряд"], ["Сегодня"], [], [], [], 0, 0,
    ]
    assert not requests and not (store.directory / "register.json").exists()
    assert not (store.directory / "pdf").exists()
    # Simulate the operator restoring that same home, not a second automated navigation.
    page.evaluate("""() => {
        list.remove();
        document.querySelector('#openedCell_cont .select').remove();
        document.querySelector('#openedCell_cmd_HOME').classList.add('select');
    }""")
    pending.verify_restored_origin()


def test_same_native_journal_for_all_three_bases_with_last_row_offscreen(isolated_browser, tmp_path):
    stop = threading.Event()
    period = Period(PERIOD.first.replace(day=1), PERIOD.last)
    with _intercepted_forms(isolated_browser, tmp_path, scenario="last-arrow") as (backend, pages, requests):
        baseline = None
        for base in ("Alpha", "Beta", "Gamma"):
            page = pages[base]
            if base == "Alpha":
                rows = order_register(page, backend.launcher, stop, include_unindexed=True)
            else:
                _show_home(page)
                store = ExportStore(tmp_path, base)
                rows = refresh_browser_register(backend, store, period, stop).rows
                assert store.snapshot(require_current=True).rows == rows
            assert len(rows) == 3 and all(row.reason == base for row in rows)
            values = [(r.number, r.date, r.plate, r.mileage, r.vin, r.total) for r in rows]
            if baseline is None:
                baseline = values
            assert values == baseline
            assert page.evaluate("registerSubmittedHeaders") == list(REGISTER_COLUMNS)
            assert page.evaluate("fixtureExportActions").count("submit") == 1
            assert page.evaluate("[arrowClicks, writes]") == [[1], 0]
        assert not requests


def _cover_journal_command(page, mode):
    """The command is visible immediately, but the overlay owns pointer events."""
    page.evaluate("""mode => {
        window.commandEvents = [];
        document.querySelector('.themeBoxName').addEventListener('click', () => {
            const command = document.querySelector('.functionItem > .functionItemBox');
            const cover = document.createElement('div');
            cover.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:transparent';
            cover.onclick = () => commandEvents.push('overlay-click');
            document.body.append(cover);
            commandEvents.push('covered');
            command.addEventListener('click', () => commandEvents.push('original-click'));
            if (mode === 'blocked') return;
            setTimeout(() => {
                if (mode === 'replaced') {
                    const other = command.cloneNode(false);
                    other.textContent = 'Договоры';
                    other.onclick = () => commandEvents.push('foreign-click');
                    command.replaceWith(other);
                    commandEvents.push('replaced');
                }
                cover.remove();
                commandEvents.push('uncovered');
            }, mode === 'delayed' ? 4500 : 800);
        });
    }""", mode)


def test_home_waits_for_pointer_before_opening_journal_once(forms, tmp_path):
    backend, pages, requests = forms
    store = ExportStore(tmp_path, "Beta")
    page = pages[store.base]
    _show_home(page)
    _cover_journal_command(page, "delayed")
    period = Period(PERIOD.first.replace(day=1), PERIOD.last)
    snapshot = refresh_browser_register(backend, store, period, threading.Event())
    assert [row.number for row in snapshot.rows] == [NUMBER, "26122180002", "26122080003"]
    assert store.snapshot(require_current=True) == snapshot
    assert page.evaluate("commandEvents") == ["covered", "uncovered", "original-click"]
    assert page.evaluate("[homeActions,closedFilters,turns,queries,opened,printCount,writes]") == [
        ["Автосервис", "Заказ-наряд"], ["Сегодня"], ["В начало", "Следующая страница", "В начало"], [], [], 0, 0,
    ]
    assert not requests and not backend._auxiliary_restore_pending


@pytest.mark.parametrize("mode", ["blocked", "replaced"])
def test_home_never_clicks_obstructed_or_replaced_command(forms, tmp_path, mode):
    backend, pages, requests = forms
    store = ExportStore(tmp_path, "Gamma")
    page = pages[store.base]
    _show_home(page)
    _cover_journal_command(page, mode)
    with pytest.raises(ExportError):
        refresh_browser_register(backend, store, PERIOD, threading.Event())
    assert page.evaluate("commandEvents") == (
        ["covered", "replaced", "uncovered"] if mode == "replaced" else ["covered"]
    )
    assert page.evaluate("[homeActions,closedFilters,turns,queries,opened,printCount,writes]") == [
        ["Автосервис"], [], [], [], [], 0, 0,
    ]
    assert not requests and not (store.directory / "register.json").exists()
