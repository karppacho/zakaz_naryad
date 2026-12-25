"""Verify native saved-order PDF lookup with an isolated history database."""

import os
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_one_c_list import PLATE as BROWSER_PLATE
from test_one_c_list import chromium, order_list, session  # noqa: F401
from test_one_c_pdf import printed_form

from zakaz.fleet_store import HistoryStore
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_list import find_orders
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_test_save import _saved_creation_heading
from zakaz.one_c_worker import (
    HistoryOrderDocument,
    OneCSavedPdfWaiting,
    OneCUnavailableError,
    _BrowserSession,
)
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument
from zakaz.storage import Base

PLATE = "А123ВС77"
NUMBER = "26120480007"
DAY = date(2026, 12, 4)
ORDER = OrderCandidate(NUMBER, "04.12.2026 13:15:30", PLATE, mileage=321, total=Decimal("525"))


@pytest.fixture
async def browser(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'history.db'}")
    async with engine.begin() as con:
        await con.run_sync(Base.metadata.create_all)
    raw = SimpleNamespace(history=AsyncMock(), history_order_with_pdf=AsyncMock())
    try:
        yield CachedHistoryReader(HistoryStore(async_sessionmaker(engine)), raw)
    finally:
        await engine.dispose()


def document(*, snapshot_order=ORDER, printed_order=ORDER, verified=True):
    pdf = printed_form(f"ЗАКАЗ-НАРЯД № {printed_order.number} от {printed_order.date.split()[0]}",
                       f"Гос. №: {printed_order.plate}")
    snapshot = OneCSnapshot(document=SnapshotDocument(number=snapshot_order.number, date=snapshot_order.date),
                            vehicle_display=snapshot_order.plate, plate=snapshot_order.plate,
                            mileage=snapshot_order.mileage, source_identity_verified=verified)
    return HistoryOrderDocument(snapshot=snapshot, pdf=pdf)


async def lookup(browser):
    return await browser.saved_order_pdf(PLATE, NUMBER, day=DAY, mileage=321, total=Decimal("525"))


async def test_exact_verified_cached_document_needs_no_browser(browser):
    other_day = replace(ORDER, date="03.12.2026")
    await browser.store.save_history(PLATE, (other_day, ORDER))
    assert await browser.store.save_document(ORDER, document())
    assert await lookup(browser) == (ORDER, document().pdf)
    browser.reader.history.assert_not_awaited()
    browser.reader.history_order_with_pdf.assert_not_awaited()


async def test_live_exact_order_lookup_preserves_existing_history_and_cache(browser):
    old = replace(ORDER, number="26120380002", date="03.12.2026")
    await browser.store.save_history(PLATE, (old,))
    old_document = document(snapshot_order=old, printed_order=old)
    assert await browser.store.save_document(old, old_document)
    previous_history = await browser.store.history_with_time(PLATE)
    previous_document = await browser.store.document(old)
    browser.reader.history.return_value = (replace(ORDER, number=NUMBER + "1"),
                                            replace(ORDER, date="03.12.2026"),
                                            replace(ORDER, plate="М123ВС97"), ORDER)
    browser.reader.history_order_with_pdf.return_value = document()

    assert await lookup(browser) == (ORDER, document().pdf)
    browser.reader.history.assert_awaited_once_with(PLATE, refresh=True, saved_order=True)
    browser.reader.history_order_with_pdf.assert_awaited_once_with(ORDER, saved_order=True)
    assert await browser.store.history_with_time(PLATE) == previous_history
    assert await browser.store.document(old) == previous_document
    assert await browser.store.orders_by_number(PLATE, NUMBER) == ()


@pytest.mark.parametrize("orders", [
    (replace(ORDER, number=NUMBER + "1"),),
    (replace(ORDER, plate="М123ВС97"),),
    (replace(ORDER, date="03.12.2026"),),
    (ORDER, replace(ORDER, date="04.12.2026 14:15:30", mileage=322)),
    (replace(ORDER, mileage=322),),
    (replace(ORDER, total=Decimal("526")),),
])
async def test_missing_ambiguous_or_mismatched_list_identity_is_never_printed(browser, orders):
    browser.reader.history.return_value = orders
    assert await lookup(browser) is None
    browser.reader.history_order_with_pdf.assert_not_awaited()


@pytest.mark.parametrize("bad_document", [
    document(snapshot_order=replace(ORDER, date="04.12.2026 13:15:31")),
    document(snapshot_order=replace(ORDER, plate="М123ВС97")),
    document(snapshot_order=replace(ORDER, mileage=322)),
    document(verified=False),
    document(printed_order=replace(ORDER, date="03.12.2026")),
    document(printed_order=replace(ORDER, plate="М123ВС97")),
    document(printed_order=replace(ORDER, number=NUMBER + "1")),
    replace(document(), pdf=None),
])
async def test_mismatched_snapshot_or_print_cannot_be_returned(browser, bad_document):
    browser.reader.history.return_value = (ORDER,)
    browser.reader.history_order_with_pdf.return_value = bad_document
    assert await lookup(browser) is None


async def test_invalid_cached_pdf_falls_back_to_live_lookup(browser, monkeypatch):
    await browser.store.save_history(PLATE, (ORDER,))
    monkeypatch.setattr(browser.store, "document", AsyncMock(return_value=replace(document(), pdf=b"corrupt")))
    browser.reader.history.return_value = (ORDER,)
    browser.reader.history_order_with_pdf.return_value = document()
    assert await lookup(browser) == (ORDER, document().pdf)
    browser.reader.history.assert_awaited_once_with(PLATE, refresh=True, saved_order=True)


async def test_saved_pdf_reports_distinct_search_print_and_verification_phases(browser):
    browser.reader.history.return_value = (ORDER,)
    browser.reader.history_order_with_pdf.return_value = document()
    progress = AsyncMock()
    result = await browser.saved_order_pdf(PLATE, NUMBER, day=DAY, mileage=321, total=Decimal("525"),
                                           on_phase=progress)
    assert result == (ORDER, document().pdf)
    assert [call.args[0] for call in progress.await_args_list] == [
        "cached_lookup", "browser_wait", "search", "print", "verification",
    ]


async def test_unavailable_live_reader_can_be_retried_without_changing_history(browser):
    browser.reader.history.side_effect = OneCUnavailableError("1С недоступна.")
    with pytest.raises(OneCUnavailableError):
        await lookup(browser)
    assert await browser.store.history_with_time(PLATE) is None


@pytest.mark.parametrize(("modal", "caption"), [
    (True, "Заказ-наряд 26120480007"),
    (False, "Заказ-наряд (создание)"),
    (False, "Заказ-наряд 26120480007 *"),
    (False, "Заказ-наряд 26120480007"),
])
def test_saved_pdf_checks_all_alpha_frames_without_touching_open_document(modal, caption):
    def frame(url, has_modal=False, title=""):
        def locate(selector):
            if selector == "#modalSurface:visible":
                return SimpleNamespace(count=lambda: int(has_modal))
            return SimpleNamespace(evaluate_all=lambda _: [title])

        return SimpleNamespace(url=url, locator=locate)

    frames = [frame("alpha"), frame("alpha", modal, caption), frame("elsewhere", True)]
    backend = SimpleNamespace(launcher=SimpleNamespace(allowed_url=lambda url: url == "alpha"),
                              _page=lambda: SimpleNamespace(frames=frames))
    if modal or caption.endswith(("(создание)", "*")):
        with pytest.raises(OneCSavedPdfWaiting):
            _BrowserSession.require_saved_pdf_browser_idle(backend)
    else:
        _BrowserSession.require_saved_pdf_browser_idle(backend)


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in Chromium integration")
def test_refresh_requeries_same_plate_after_new_order_appears(order_list):  # noqa: F811
    page, launcher, stop = order_list
    assert [row.number for row in find_orders(page, launcher, BROWSER_PLATE, stop).candidates] == ["Т-001", "Т-002"]
    page.evaluate("window.items.push(['26120480007', ...rowB.slice(1)])")
    assert [row.number for row in find_orders(page, launcher, BROWSER_PLATE, stop).candidates] == ["Т-001", "Т-002"]

    found = find_orders(page, launcher, BROWSER_PLATE, stop, refresh=True)
    assert found.complete and [row.number for row in found.candidates] == ["Т-001", "Т-002", NUMBER]
    assert page.evaluate("window.queries") == [BROWSER_PLATE, BROWSER_PLATE]
    assert page.evaluate("window.writes") == 0


_REACTIVATE_SAVED_TAB = """() => {
    const identity = 'Заказ-наряд Т-002 от 16.11.2026 14:01:00';
    const bar = document.getElementById('openedCell_cont');
    const tabId = 'openedCell_cmd_11111111-1111-1111-1111-111111111111';
    const foreignId = 'openedCell_cmd_22222222-2222-2222-2222-222222222222';
    const reopenedId = 'openedCell_cmd_33333333-3333-3333-3333-333333333333';
    function tab(id, title, caption) {
        const element = document.createElement('button');
        element.id = id;
        element.className = 'openedItem dots';
        element.title = title;
        element.innerHTML = '<span class="openedItemTitle dots"></span><span class="openedItemNumber dots"></span>';
        element.firstChild.textContent = caption;
        bar.append(element);
        return element;
    }
    const stale = tab(tabId, 'Заказ-наряд (создание)', identity);
    tab(foreignId, 'Заказ-наряд (создание)', 'Заказ-наряд (создание)');
    const close = document.createElement('span');
    close.className = 'ico iHoverRound openedClose';
    close.style = 'display:inline-block;width:10px;height:10px';
    stale.append(close);
    window.closedSavedTabs = [];
    const oldList = document.getElementById('openedCell_cmd_list').onclick;
    const openList = () => {
        bar.querySelectorAll('.select').forEach(tab => tab.classList.remove('select'));
        oldList();
    };
    document.getElementById('openedCell_cmd_list').onclick = openList;
    close.onclick = () => { window.closedSavedTabs.push(tabId); stale.remove(); openList(); };
    card.innerHTML = `<section id="page7"><div id="VW_page7headerTopLine_title" class="toplineBoxTitle"
        title="${identity}">${identity}</div><div id="form7_container">
        <input id="form7_ТС1_i0" value="А123ВС799 - машина"></div></section>`;
    stale.classList.add('select');
    body.ondblclick = event => {
        window.opened.push(event.target.closest('.gridLine').firstChild.textContent);
        list.hidden = true;
        card.hidden = false;
        const active = stale.isConnected ? stale : tab(reopenedId, identity, identity);
        if (active !== stale) active.lastChild.remove();
        active.classList.add('select');
        if (window.holdModal) {
            document.body.insertAdjacentHTML('beforeend', '<div id="modalSurface">1С открыла окно</div>');
        }
    };
    return {tabId, foreignId};
}"""


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in Chromium integration")
@pytest.mark.parametrize("mode", ["owned", "ordinary-history", "dirty", "foreign", "modal", "wrong-date", "wrong-plate"])
def test_reactivated_tab_reopens_only_clean_exact_saved_order(order_list, session, monkeypatch, mode):  # noqa: F811
    page, launcher, stop = order_list
    tab = page.evaluate(_REACTIVATE_SAVED_TAB)
    if mode != "foreign":
        form = SimpleNamespace(frame=page.main_frame, tab_id=tab["tabId"], page_id="page7", prefix="form7")
        assert _saved_creation_heading(form, confirmed_number="Т-002") is not None
    if mode == "dirty":
        page.locator('#form7_ТС1_i0').dispatch_event("input")
    elif mode == "modal":
        page.evaluate("window.holdModal = true")
    elif mode == "wrong-date":
        page.evaluate("rowB[1] = '16.11.2026 14:02:00'")
    elif mode == "wrong-plate":
        page.locator('#form7_ТС1_i0').evaluate("field => field.value = 'М123ВС799 - машина'")
    selected = find_orders(page, launcher, BROWSER_PLATE, stop).candidates[1]

    def read_current(plate, cancelled, *, expected, for_pdf):
        raw = page.evaluate(session.document.DOCUMENT_READ_SCRIPT)
        heading = session.document._identity(raw, history=True)
        assert expected.matches_heading(heading["number"], heading["date"])
        return heading["number"]

    monkeypatch.setattr(session, "read_current", read_current)
    if mode == "owned":
        assert session.read_history(BROWSER_PLATE, selected, stop, for_pdf=True, saved_order=True) == "Т-002"
        assert page.evaluate("window.closedSavedTabs") == [tab["tabId"]]
        assert page.evaluate("window.opened") == ["Т-002", "Т-002"]
    else:
        with pytest.raises(session.document.DocumentReadBlocked):
            session.read_history(BROWSER_PLATE, selected, stop, for_pdf=True, saved_order=mode != "ordinary-history")
        assert page.evaluate("window.closedSavedTabs") == []
        assert page.locator(f'#{tab["tabId"]}').count() == 1
        assert page.evaluate("window.opened") == ["Т-002"]
    assert page.locator(f'#{tab["foreignId"]}').count() == 1
    assert page.evaluate("window.writes") == 0
