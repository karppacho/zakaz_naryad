"""Recover a blocked 1C worker only from an independently verified browser form."""

import threading
from contextlib import closing

import pytest
from test_contract_check_edge import EDGE, _EdgeSession
from test_contract_check_edge import pytestmark as edge_only

from zakaz import contract_check_browser
from zakaz.one_c_worker import OneCUnavailableError

pytestmark = edge_only


def _interrupted_report(backend, page, base):
    with pytest.raises(OneCUnavailableError, match=f"Верните исходную форму {base}"):
        with closing(backend.collect_contract_base(base)) as steps:
            for _ in steps:
                page.wait_for_timeout(20)
    blocked_page, lease = backend._contract_restore_pending[base]
    assert blocked_page is page
    assert lease._interrupted and lease._expected == ("report", "")
    assert page.evaluate("counters.exports") == ["statuses"]
    assert page.evaluate("counters.documentReads") == 0
    return lease


def _surface(page):
    return page.evaluate("""() => ({
        active, focus: document.activeElement?.outerHTML,
        tabs: [...document.querySelectorAll('#openedCell .openedItem')].map(tab => tab.outerHTML),
        closed: window.closedTools, events: counters,
    })""")


def _assert_blocked(backend, page, base):
    before = _surface(page)
    with pytest.raises(OneCUnavailableError, match=f"Верните исходную форму {base}"):
        backend._require_contract_restore(page, base=base)
    assert base in backend._contract_restore_pending
    assert _surface(page) == before


def test_real_edge_unblocks_orders_only_after_a_verified_manual_return(tmp_path):
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")
    backend = _EdgeSession(tmp_path, include_gamma=True, direct_failure="foreign_report_title", report_title="Список")
    backend.report_available.set()
    try:
        backend.start()
        for base, page in (("Beta", backend.beta), ("Gamma", backend.gamma), ("Alpha", backend.manual)):
            original_url = page.url
            original_id = page.locator("#openedCell .openedItem.select").get_attribute("id")
            page.evaluate("""() => {
                window.hiddenReportReads = 0;
                const hiddenReport = document.createElement('textarea');
                hiddenReport.hidden = true;
                hiddenReport.id = 'form7_TextDocument';
                Object.defineProperty(hiddenReport, 'value', {get() { return ++hiddenReportReads; }});
                document.querySelector('#page7:not([hidden]), #page12:not([hidden])').append(hiddenReport);
            }""")
            lease = _interrupted_report(backend, page, base)
            owned = contract_check_browser._OWNED_UI[page]
            owned.report = ("form51_TextDocument", ("Список",), "Статусы ТС: Автомобили")
            _assert_blocked(backend, page, base)

            # A script returning to even the exact original DOM is not an operator action.
            page.evaluate("""origin => {
                window.reportTabs = [...opened.children].filter(tab => tab.id !== origin);
                document.getElementById(origin).click();
                reportTabs.forEach(tab => tab.remove());
            }""", original_id)
            assert lease.at_origin()
            _assert_blocked(backend, page, base)
            page.evaluate("opened.append(...reportTabs)")

            page.locator(f"#{original_id}").click()
            assert lease.at_origin()
            _assert_blocked(backend, page, base)  # The report and its caller still have open tabs.
            for title in ("Текстовый документ", "Статусы ТС: Автомобили"):
                page.locator(f'#openedCell_cont .openedItem[title="{title}"] .openedClose').click()
            page.locator(f"#{original_id}").click()

            wrong_page = backend.context.new_page()
            wrong_page.goto(page.url)
            try:
                _assert_blocked(backend, wrong_page, base)
            finally:
                wrong_page.close()

            # A changed URL or an in-page sign-in must not be enough, even with the same tab caption.
            page.evaluate("history.replaceState(null, '', '#other-page')")
            _assert_blocked(backend, page, base)
            page.evaluate("url => history.replaceState(null, '', url)", original_url)
            page.evaluate("""() => {
                const login = document.createElement('input');
                login.type = 'password'; login.id = 'authWindow'; document.body.append(login);
            }""")
            _assert_blocked(backend, page, base)
            page.evaluate("document.getElementById('authWindow').remove()")
            page.evaluate("""() => {
                window.originalWorkspace = document.getElementById('themesCellLimiter');
                originalWorkspace.replaceWith(originalWorkspace.cloneNode(true));
            }""")
            _assert_blocked(backend, page, base)
            page.evaluate("document.getElementById('themesCellLimiter').replaceWith(originalWorkspace)")

            assert lease.at_origin()
            page.evaluate("""() => {
                const modal = document.createElement('button');
                modal.id = 'modalSurface'; modal.textContent = 'Чужой диалог'; document.body.append(modal);
            }""")
            _assert_blocked(backend, page, base)
            page.evaluate("document.getElementById('modalSurface').remove()")
            lease._native_export_pending = True
            _assert_blocked(backend, page, base)
            lease._native_export_pending = False
            assert owned.report is not None

            if base == "Alpha":
                mileage = page.locator("#form7_Пробег_i0")
                mileage.evaluate("input => input.value = '999999'")
                _assert_blocked(backend, page, base)
                mileage.evaluate("input => input.value = '123456'")
                page.evaluate("""() => {
                    window.originalContainer = document.getElementById('form7_container');
                    originalContainer.replaceWith(originalContainer.cloneNode(true));
                }""")
                assert lease.at_origin()
                _assert_blocked(backend, page, base)
                page.evaluate("document.getElementById('form7_container').replaceWith(originalContainer)")
                page.locator("#form7_container").evaluate("node => node.classList.add('dirty')")
                assert lease.at_origin()
                _assert_blocked(backend, page, base)
                page.locator("#form7_container").evaluate("node => node.classList.remove('dirty')")
                page.evaluate("""() => {
                    window.originalHome = document.getElementById('openedCell_cmd_HOME');
                    originalHome.replaceWith(originalHome.cloneNode(true));
                }""")
                assert lease.at_origin()
                _assert_blocked(backend, page, base)
                page.evaluate("document.getElementById('openedCell_cmd_HOME').replaceWith(originalHome)")
                snapshot = backend.read_current("А123ВС799", threading.Event())
                assert snapshot.document.number == "TEST-001"
                assert snapshot.mileage == 123456 and snapshot.works[0].price == 100
                assert snapshot.materials[0].quantity_actual == 2
                assert backend._order_state(page) == backend.original_order
            else:
                before = _surface(page)
                backend._require_contract_restore(page, base=base)
                assert _surface(page) == before  # Proof and disposal must not click, close, focus or edit.
            assert base not in backend._contract_restore_pending
            assert owned.report is None
            assert page.evaluate("hiddenReportReads") == 0

        backend.manual.reload()
        _interrupted_report(backend, backend.manual, "Alpha")
        original_url = backend.manual.url
        backend.manual.reload()
        assert backend.manual.url == original_url
        assert backend._order_state(backend.manual) == backend.original_order
        _assert_blocked(backend, backend.manual, "Alpha")
        assert not backend.page_errors
    finally:
        backend.close()
