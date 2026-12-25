"""A slow register must never authorize a second Save or a second click on a row."""

import os
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_one_c_fill_form import completed_editor, editor  # noqa: F401
from test_one_c_list import NATIVE_PAGING, chromium, order_list  # noqa: F401

from zakaz import one_c_list
from zakaz.one_c_fill_evidence import SavedReadback
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_test_save import save_new_test_order
from zakaz.one_c_worker import OneCReadError, _BrowserSession, _OrderFormLoading

ORDER = OrderCandidate("26121580003", "15.12.2026 10:54:36", "А123ВС799")
ROW = dict(number=ORDER.number, date=ORDER.date, plate=ORDER.plate)


def register(rows):
    return dict(rows=rows, complete=True, atStart=True, atEnd=True)


@pytest.fixture
def lookup(monkeypatch):
    stop = threading.Event()
    page = SimpleNamespace(frames=[], wait_for_timeout=Mock())
    browser = SimpleNamespace(
        launcher=object(), _page=lambda: page, _background_order_tab=lambda *_: nullcontext(page),
        _close_reactivated_saved_order=Mock(return_value=False),
        _vehicle_order_form=Mock(return_value=SavedReadback(124000, "Ремонт завершен")),
    )
    search, rows, opened = Mock(), Mock(), Mock()
    monkeypatch.setattr(one_c_list, "_search_field", search)
    monkeypatch.setattr(one_c_list, "_wait_rows", rows)
    monkeypatch.setattr(one_c_list, "open_verified_row", opened)

    def read():
        return _BrowserSession.read_saved_order_fields(browser, ORDER, object(), stop)

    return SimpleNamespace(read=read, stop=stop, page=page, browser=browser,
                           search=search, rows=rows, opened=opened)


def test_missing_then_partial_result_reloads_exact_number_and_opens_once(lookup):
    lookup.rows.side_effect = [register([]), dict(register([ROW]), complete=False), register([ROW])]
    assert lookup.read() == SavedReadback(124000, "Ремонт завершен")
    assert [call.args[2] for call in lookup.search.call_args_list] == [ORDER.number] * 3
    assert [call.kwargs.get("refresh", False) for call in lookup.search.call_args_list] == [False, True, True]
    lookup.opened.assert_called_once()


def test_permanently_missing_number_never_opens_or_saves(lookup):
    lookup.rows.return_value = register([])
    with pytest.raises(one_c_list.NonUniqueOrderNumber):
        lookup.read()
    assert lookup.search.call_count == 3
    lookup.opened.assert_not_called()


@pytest.mark.parametrize("stage", ["opening", "fields"])
def test_slow_form_only_polls_the_opened_card(lookup, stage):
    lookup.rows.return_value = register([ROW])
    expected = SavedReadback(124000, "Ремонт завершен")
    if stage == "opening":
        lookup.browser._close_reactivated_saved_order.side_effect = [_OrderFormLoading(), False]
    else:
        lookup.browser._vehicle_order_form.side_effect = [_OrderFormLoading(), expected]
    assert lookup.read() == expected
    lookup.search.assert_called_once()
    lookup.opened.assert_called_once()
    assert lookup.page.wait_for_timeout.call_count == 1


def test_slow_form_wait_is_bounded(lookup):
    lookup.rows.return_value = register([ROW])
    lookup.browser._vehicle_order_form.side_effect = _OrderFormLoading()
    with pytest.raises(_OrderFormLoading):
        lookup.read()
    lookup.opened.assert_called_once()
    assert 1 <= lookup.page.wait_for_timeout.call_count <= 10


@pytest.mark.parametrize("kind", ["duplicate", "other_vehicle", "other_date", "cancel", "different_page",
                                 "modal", "opened", "changed_card"])
def test_do_not_retry_an_unsafe_or_interrupted_read(lookup, kind):
    lookup.rows.return_value = register([ROW])
    if kind == "duplicate":
        lookup.rows.return_value = register([ROW, ROW])
    if kind == "other_vehicle":
        lookup.rows.return_value = register([dict(ROW, plate="М777КК777")])
    if kind == "other_date":
        lookup.rows.return_value = register([dict(ROW, date="15.12.2026 10:54:35")])
    if kind in {"cancel", "different_page", "modal"}:
        def forget():
            if kind == "cancel":
                lookup.stop.set()
            elif kind == "different_page":
                lookup.browser._page = lambda: object()
            else:
                lookup.browser.launcher = SimpleNamespace(allowed_url=lambda _: True)
                lookup.page.frames = [SimpleNamespace(url="test", locator=lambda _: SimpleNamespace(count=lambda: 1))]
            return register([])
        lookup.rows.side_effect = lambda *_: forget()
    if kind == "opened":
        lookup.opened.side_effect = TimeoutError()
    if kind == "changed_card":
        lookup.browser._vehicle_order_form.side_effect = OneCReadError("vehicle changed")
    with pytest.raises((OneCReadError, TimeoutError)):
        lookup.read()
    lookup.search.assert_called_once()
    assert lookup.opened.call_count == int(kind in {"opened", "changed_card"})


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in Chromium integration")
def test_register_appears_on_second_lookup_after_one_native_save(completed_editor):  # noqa: F811
    page, browser, plan = completed_editor
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""() => {
        const submit = input.onkeydown;
        input.onkeydown = event => {
            if (event.key !== 'Enter') return;
            if (window.queries.length) {
                window.dataPages = [[['26112080017','20.11.2026 11:00:00','А123ВС799','7 000','','']]];
                submit(event);
            } else {
                window.queries.push(input.value);
                body.innerHTML = '<div class="gridLineEmpty">Нет данных</div>';
                for (const turn of document.querySelectorAll('.turn')) turn.classList.add('disabled');
            }
        };
        const clear = document.createElement('button');
        clear.id = input.id.replace(/_i0$/, '_CLR');
        clear.textContent = 'Очистить';
        clear.onclick = () => { input.value = ''; render([rowA, rowB]); };
        input.after(clear);
        document.querySelector('#openedCell_cmd_list').onclick = () => {
            const draft = document.getElementById('page4');
            if (draft) draft.hidden = true;
            card.hidden = true;
            list.hidden = false;
        };
    }""")
    browser._background_order_tab = lambda *_: nullcontext(page)
    browser._close_reactivated_saved_order = lambda *_: False
    browser._vehicle_order_form = lambda *_args, **_kwargs: SavedReadback(7000, plan.header.status)
    browser.read_saved_order_fields = lambda *args: _BrowserSession.read_saved_order_fields(browser, *args)
    authorize = Mock(return_value=True)
    result = save_new_test_order(browser, plan, authorize_save=authorize)
    assert result.saved_number == "26112080017"
    assert result.save_evidence.readback_mileage == 7000
    authorize.assert_called_once()
    assert page.evaluate("window.queries") == [result.saved_number] * 2
    assert page.evaluate("window.opened") == [result.saved_number]
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]
