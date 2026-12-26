"""A failed handoff must not turn a verified bot search into an operator search."""

import logging
from decimal import Decimal
from threading import Event
from unittest.mock import Mock

import pytest
from test_one_c_list import NATIVE_PAGING, PLATE
from test_one_c_list import chromium as chromium
from test_one_c_list import order_list as order_list
from test_one_c_list import pytestmark as browser_only
from test_one_c_list import session as session
from test_one_c_pdf import printed_form
from test_prefetch_diagnostics import ORDER
from test_prefetch_diagnostics import workflow as workflow

from zakaz import one_c_list, one_c_pdf
from zakaz.one_c_list import OrderSearchGridLoading, find_orders
from zakaz.one_c_search import OrderCandidate, validated_plate
from zakaz.one_c_worker import OneCReadError
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument

OTHER = "А123ВС00"


@pytest.fixture
def successive_pdfs(order_list, session, monkeypatch, request):
    page, _, stop = order_list
    return_mode = getattr(request, "param", "delay")
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""returnMode => {
        window.closedOrders = [];
        window.restoredOrders = [];
        window.clears = 0;
        window.backspaces = 0;
        window.listSelections = 0;
        const listTab = document.querySelector('#openedCell_cmd_list');
        const activateList = listTab.onclick;
        listTab.onclick = () => { window.listSelections++; activateList(); };
        const submit = input.onkeydown;
        input.onkeydown = event => {
            if (event.key === 'Enter') {
                window.dataPages = [input.value === other[2] ? [other] : [rowB, rowA]];
                submit(event);
            } else if (event.key === 'Backspace' && input.value) {
                // The native toolbar can empty the input without delivering the
                // trusted input event expected by the previous replacement path.
                event.preventDefault();
                input.value = '';
                window.backspaces++;
            }
        };
        const clear = document.createElement('button');
        clear.id = input.id.replace(/_i0$/, '_CLR');
        clear.textContent = 'Очистить';
        clear.onclick = () => {
            window.clears++;
            input.value = '';
            input.dispatchEvent(new Event('input', {bubbles:true}));
            grid.setAttribute('aria-busy','true');
            setTimeout(() => {
                render(window.items);
                grid.setAttribute('aria-busy','false');
            }, 400);
        };
        input.after(clear);
        body.ondblclick = event => {
            const number = event.target.closest('.gridLine').firstChild.textContent;
            const row = window.items.find(values => values[0] === number);
            window.opened.push(number);
            list.hidden = true;
            card.hidden = false;
            card.innerHTML = '<h1 id="VW_page2headerTopLine_title" class="toplineBoxTitle"></h1>' +
                '<input id="form7_ТС1_i0">';
            const title = 'Заказ-наряд ' + row[0] + ' от ' + row[1];
            const heading = card.querySelector('h1');
            heading.title = heading.textContent = title;
            const vehicle = card.querySelector('input');
            vehicle.value = row[2];
            const tab = document.createElement('div');
            tab.id = 'openedCell_cmd_11111111-2222-3333-4444-555555555555';
            tab.className = 'openedItem dots select';
            tab.title = tab.textContent = title;
            const close = document.createElement('span');
            close.className = 'ico iHoverRound openedClose';
            close.style.cssText = 'display:inline-block;width:12px;height:12px';
            close.onclick = () => {
                window.closedOrders.push(number);
                tab.remove();
                card.hidden = true;
                list.hidden = false;
                if (returnMode === 'away') {
                    list.hidden = true;
                    addEventListener('keydown', () => { window.foreignKeys++; });
                    window.foreignKeys = 0;
                    document.body.insertAdjacentHTML('beforeend', '<input id="operatorField" value="Чужой ввод">');
                    document.getElementById('operatorField').focus();
                } else if (returnMode === 'replacement') {
                    input.replaceWith(input.cloneNode(true));
                } else {
                    const title = list.querySelector('h1');
                    title.hidden = true;
                    setTimeout(() => {
                        title.hidden = false;
                        window.restoredOrders.push(number);
                    }, 300);
                }
            };
            tab.append(close);
            document.getElementById('openedCell_cont').append(tab);
        };
    }""", return_mode)
    printed = []

    def read_current(plate, cancelled, *, expected, for_pdf):
        _, frame, _ = session._page_and_form()
        metadata = frame.evaluate(session.document.DOCUMENT_READ_SCRIPT)
        identity = session.document._identity(metadata, history=True)
        assert expected.matches_heading(identity["number"], identity["date"]) and not cancelled.is_set()
        assert validated_plate(metadata["general"]["vehicle"]) == plate and for_pdf
        return OneCSnapshot(document=SnapshotDocument(number=identity["number"], date=identity["date"]),
                            vehicle_display=plate, plate=plate)

    def print_order(browser, selected, cancelled):
        _, frame, _ = browser._page_and_form()
        identity = browser.document._identity(frame.evaluate(browser.document.DOCUMENT_READ_SCRIPT), history=True)
        assert selected.matches_heading(identity["number"], identity["date"]) and not cancelled.is_set()
        pdf = printed_form(f"Заказ-наряд № {selected.number} от {selected.date}", f"Гос. №: {selected.plate}")
        one_c_pdf._verify_pdf(pdf, selected)
        if return_mode == "preview":
            page.evaluate("card.insertAdjacentHTML('beforeend', '<div id=form9_SpreadsheetDocument>PDF</div>')")
        printed.append(selected.number)
        return pdf

    monkeypatch.setattr(session, "read_current", read_current)
    monkeypatch.setattr(one_c_pdf, "export_history_pdf", print_order)
    first = OrderCandidate("Т-002", "16.11.2026 14:01:00", PLATE, 100095, ("осмотр",), Decimal("700"))
    second = OrderCandidate("ЧУЖОЙ", "17.11.2026 14:01:00", OTHER, 12, ("другая машина",), Decimal("100"))
    assert session.prefetch_history_order(PLATE, first, stop).pdf
    assert page.evaluate("window.closedOrders") == ([] if return_mode == "preview" else [first.number])
    assert page.locator(one_c_list._SEARCH.replace(":visible", "")).input_value() == PLATE
    return page, stop, first, second, printed


@browser_only
def test_next_prefetch_waits_for_its_owned_search_to_clear(successive_pdfs, session):
    page, stop, first, second, printed = successive_pdfs
    assert page.evaluate("window.restoredOrders") == [first.number]
    assert session.prefetch_history_order(OTHER, second, stop).pdf
    assert page.evaluate("window.queries") == [PLATE, OTHER]
    assert page.evaluate("window.clears") == 1
    assert page.evaluate("window.backspaces") == 0
    assert page.evaluate("window.opened") == page.evaluate("window.closedOrders") == printed == [
        first.number, second.number,
    ]
    assert page.evaluate("window.closedFilters") == [] and page.evaluate("window.writes") == 0
    assert page.evaluate("window.restoredOrders") == [first.number, second.number]
    assert page.evaluate("window.listSelections") == 1


@browser_only
@pytest.mark.parametrize("handoff", ["normal", "busy", "operator", "cancel", "missing_clear"])
def test_saved_order_number_and_plate_share_only_a_confirmed_native_search(
    successive_pdfs, session, monkeypatch, handoff,
):
    page, stop, first, _, printed = successive_pdfs
    order = OrderCandidate("25122880011", "28.12.2025 09:11:12", PLATE, mileage=12300)
    page.evaluate("""({number, date, handoff}) => {
        rowA[0] = number;
        rowA[1] = date;
        rowA[3] = '12 300';
        const keydown = input.onkeydown;
        input.onkeydown = event => {
            if (event.key === 'Backspace' && input.value && handoff === 'busy') {
                window.backspaces++;
                grid.setAttribute('aria-busy', 'true');
                setTimeout(() => grid.setAttribute('aria-busy', 'false'), 300);
            } else keydown(event);
        };
        if (handoff === 'missing_clear') document.querySelector('[id$="_CLR"]').remove();
    }""", {"number": order.number, "date": order.date, "handoff": handoff})
    original = one_c_list._scan

    def interrupt(field, plate, mode, **kwargs):
        state = original(field, plate, mode, **kwargs)
        if mode == "searchCleared" and state["state"] == "loading":
            if handoff == "operator":
                page.locator(one_c_list._SEARCH).fill("Личный запрос")
            elif handoff == "cancel":
                stop.set()
        return state

    def lookup():
        return one_c_list.find_single_order_number(page, session.launcher, order, stop, refresh=True)

    if handoff in {"operator", "cancel", "missing_clear"}:
        with monkeypatch.context() as patch:
            patch.setattr(one_c_list, "_scan", interrupt)
            with pytest.raises(OneCReadError):
                lookup()
        assert page.evaluate("window.queries") == [PLATE]
        assert page.evaluate("window.backspaces") == 0
        if handoff != "cancel":
            expected = PLATE if handoff == "missing_clear" else "Личный запрос"
            assert page.locator(one_c_list._SEARCH).input_value() == expected
            assert page.evaluate("window.writes") == 0
            return
        assert stop.is_set()
        stop.clear()
        page.wait_for_function("grid.getAttribute('aria-busy') === 'false'")

    _, chunk, index = lookup()
    assert chunk["rows"][index]["number"] == order.number
    assert find_orders(page, session.launcher, PLATE, stop).complete_for(PLATE)
    assert page.evaluate("window.queries") == [PLATE, order.number, PLATE]
    assert page.evaluate("window.clears") == 2
    assert page.evaluate("window.backspaces") == page.evaluate("window.writes") == 0
    assert page.evaluate("window.opened") == printed == [first.number]


@browser_only
@pytest.mark.parametrize("event", ["cancel", "foreign_focus", "filter", "retyped", "grid", "form"])
def test_next_prefetch_stops_without_a_new_submission_if_clear_is_interrupted(
    successive_pdfs, session, monkeypatch, caplog, event,
):
    page, stop, first, second, printed = successive_pdfs
    original = one_c_list._scan
    interrupted = False

    def interrupt(field, plate, mode, **kwargs):
        nonlocal interrupted
        result = original(field, plate, mode, **kwargs)
        if not interrupted and mode == "searchCleared" and result["state"] == "loading":
            interrupted = True
            if event == "cancel":
                stop.set()
            elif event == "foreign_focus":
                page.evaluate("""() => {
                    document.body.insertAdjacentHTML('beforeend', '<input id="operatorField" value="Чужой ввод">');
                    const operator = document.getElementById('operatorField');
                    window.foreignKeys = 0;
                    operator.onkeydown = () => { window.foreignKeys++; };
                    operator.focus();
                }""")
            elif event == "filter":
                page.evaluate("addFilter('Сегодня')")
            elif event == "retyped":
                search = page.locator(one_c_list._SEARCH)
                search.fill("Чужой поиск")
                search.fill("")
            elif event == "grid":
                page.evaluate("grid.replaceWith(grid.cloneNode(true))")
            else:
                page.evaluate("""() => {
                    const form = document.createElement('section');
                    form.id = 'pageOther'; list.before(form); form.append(list);
                }""")
        return result

    monkeypatch.setattr(one_c_list, "_scan", interrupt)
    with caplog.at_level(logging.INFO), pytest.raises(OneCReadError):
        session.prefetch_history_order(OTHER, second, stop)
    assert interrupted
    assert "1C prefetch PDF search substage native_clear_wait (OneCReadError)" in caplog.messages
    assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.opened") == page.evaluate("window.closedOrders") == printed == [first.number]
    assert page.evaluate("window.closedFilters") == [] and page.evaluate("window.writes") == 0
    if event == "foreign_focus":
        assert page.locator("#operatorField").input_value() == "Чужой ввод"
        assert page.evaluate("window.foreignKeys") == 0
    if event == "filter":
        assert page.locator(".trainItem").inner_text().strip() == "Сегодня"
    if event in {"cancel", "retyped"}:
        stop.clear()
        assert page.evaluate("window.clears") == 1
        assert session.prefetch_history_order(OTHER, second, stop).pdf
        assert page.evaluate("window.queries") == [PLATE, OTHER]
        assert page.evaluate("window.clears") == 1 and page.evaluate("window.backspaces") == 0
        assert page.evaluate("window.opened") == page.evaluate("window.closedOrders") == printed == [
            first.number, second.number,
        ]


@browser_only
@pytest.mark.parametrize("case", ["missing", "duplicate", "changed_query", "stale_grid", "cloned_field"])
def test_native_clear_does_not_fall_back_to_backspace_or_retry_an_uncertain_click(
    successive_pdfs, session, monkeypatch, caplog, case,
):
    page, stop, first, second, printed = successive_pdfs
    clear = page.locator('[id$="СтрокаПоиска_CLR"]')
    if case == "missing":
        clear.evaluate("el => el.remove()")
    elif case == "duplicate":
        clear.evaluate("el => el.after(el.cloneNode(true))")
    elif case == "changed_query":
        original = one_c_list._scan

        def intervene(field, plate, mode, **kwargs):
            result = original(field, plate, mode, **kwargs)
            if mode == "watchClear" and result["state"] == "submit":
                page.locator(one_c_list._SEARCH).fill("Личный поиск")
            return result

        monkeypatch.setattr(one_c_list, "_scan", intervene)
    elif case == "stale_grid":
        clear.evaluate("el => el.onclick = () => { input.value = ''; window.clears++; }")
        monkeypatch.setattr(one_c_list, "_SEARCH_CLEAR_WAIT", 0.6)
    else:
        clear.evaluate("""el => el.onclick = () => {
            window.clears++; input.value = ''; input.replaceWith(input.cloneNode(true));
        }""")

    with caplog.at_level(logging.INFO), pytest.raises(OneCReadError):
        session.prefetch_history_order(OTHER, second, stop)
    if case in {"missing", "duplicate"}:
        assert "1C prefetch PDF search substage native_clear_control (OneCReadError)" in caplog.messages
    if case == "changed_query":
        assert page.evaluate("input.value") == "Личный поиск"
    if case == "stale_grid":
        assert "1C prefetch PDF search substage native_clear_wait (OrderSearchGridLoading)" in caplog.messages
        with pytest.raises(OneCReadError):
            session.prefetch_history_order(OTHER, second, stop)
    if case == "cloned_field":
        with caplog.at_level(logging.INFO), pytest.raises(OrderSearchGridLoading):
            session.prefetch_history_order(OTHER, second, stop)
        assert "1C prefetch PDF search substage native_clear_stale_grid (OrderSearchGridLoading)" in caplog.messages
    assert page.evaluate("window.clears") == (1 if case in {"stale_grid", "cloned_field"} else 0)
    assert page.evaluate("window.backspaces") == 0
    assert page.evaluate("window.closedFilters") == [] and page.evaluate("window.writes") == 0
    assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.opened") == page.evaluate("window.closedOrders") == printed == [first.number]


@browser_only
def test_pointerdown_without_native_mousedown_or_click_can_be_retried(successive_pdfs, session, monkeypatch):
    page, stop, first, second, printed = successive_pdfs
    button = page.locator('[id$="СтрокаПоиска_CLR"]')
    handle_type = type(button.element_handle())

    def abort_after_pointerdown(handle, **_kwargs):
        bounds = handle.bounding_box()
        page.evaluate("""() => {
            const clear = document.querySelector('[id$="СтрокаПоиска_CLR"]');
            clear.addEventListener('pointerdown', event => event.preventDefault(), {capture:true,once:true});
        }""")
        page.mouse.move(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
        page.mouse.down()
        page.mouse.move(0, 0)
        page.mouse.up()
        raise TimeoutError("synthetic pointerdown without a native command")

    with monkeypatch.context() as patch:
        patch.setattr(handle_type, "click", abort_after_pointerdown)
        with pytest.raises(TimeoutError):
            session.prefetch_history_order(OTHER, second, stop)
    assert page.evaluate("window.clears") == 0
    assert page.evaluate("input.value") == PLATE
    assert page.evaluate("window.queries") == [PLATE]
    assert session.prefetch_history_order(OTHER, second, stop).pdf
    assert page.evaluate("window.clears") == 1
    assert page.evaluate("window.backspaces") == 0
    assert page.evaluate("window.opened") == page.evaluate("window.closedOrders") == printed == [
        first.number, second.number,
    ]


@browser_only
@pytest.mark.parametrize("successive_pdfs", ["away", "replacement"], indirect=True)
def test_unconfirmed_return_preserves_printed_pdf_and_does_not_navigate_again(successive_pdfs, session, caplog):
    page, stop, first, second, printed = successive_pdfs
    with caplog.at_level(logging.INFO), pytest.raises(OneCReadError):
        session.prefetch_history_order(OTHER, second, stop)
    if page.locator(one_c_list._SEARCH).count():
        assert "1C prefetch PDF search substage unowned_search (OneCReadError)" in caplog.messages
    assert page.evaluate("window.listSelections") == 1
    assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.opened") == page.evaluate("window.closedOrders") == printed == [first.number]
    assert page.evaluate("window.closedFilters") == [] and page.evaluate("window.writes") == 0


@browser_only
@pytest.mark.parametrize("successive_pdfs", ["preview"], indirect=True)
def test_preview_left_visible_does_not_close_the_card_or_repeat_the_pdf(successive_pdfs, session):
    page, stop, first, second, printed = successive_pdfs
    with pytest.raises(OrderSearchGridLoading):
        session.prefetch_history_order(OTHER, second, stop)
    assert page.locator("#form9_SpreadsheetDocument").is_visible()
    assert not page.evaluate("window.closedOrders")
    assert page.evaluate("window.listSelections") == 1
    assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.opened") == printed == [first.number]


@browser_only
def test_prefetch_waits_for_an_already_visible_order_list_to_finish_loading(order_list, session, monkeypatch):
    page, _, stop = order_list
    page.evaluate("document.querySelector('#openedCell_cmd_list').click(); grid.setAttribute('aria-busy','true')")
    original = one_c_list._scan
    loading = []

    def finish_loading(field, plate, mode, **kwargs):
        result = original(field, plate, mode, **kwargs)
        if mode == "identity" and result["state"] == "loading":
            loading.append(mode)
            page.evaluate("grid.setAttribute('aria-busy','false')")
        return result

    monkeypatch.setattr(one_c_list, "_scan", finish_loading)
    selected = OrderCandidate("Т-002", "16.11.2026 14:01:00", PLATE, 100095, ("осмотр",), Decimal("700"))
    print_pdf = Mock(return_value=b"%PDF-test")
    monkeypatch.setattr("zakaz.one_c_pdf.export_history_pdf", print_pdf)
    snapshot = OneCSnapshot(document=SnapshotDocument(number=selected.number, date=selected.date),
                            vehicle_display=PLATE, plate=PLATE)
    monkeypatch.setattr(session, "read_current", Mock(return_value=snapshot))

    assert session.prefetch_history_order(PLATE, selected, stop).pdf == b"%PDF-test"
    assert loading == ["identity"]
    assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.opened") == [selected.number]
    assert page.evaluate("window.writes") == 0
    print_pdf.assert_called_once()


@browser_only
def test_failed_prefetch_search_does_not_try_to_close_an_unopened_card(order_list, session, caplog):
    page, _, stop = order_list
    page.evaluate("document.querySelector('#openedCell_cmd_list').click(); input.value = 'Личный поиск'")
    with caplog.at_level(logging.INFO), pytest.raises(OneCReadError, match="действующий поиск"):
        session.prefetch_history_order(ORDER.plate, ORDER, stop)

    assert caplog.messages[-1] == "1C prefetch PDF failed at order_search (OneCReadError)"
    assert not any("tab cleanup" in message for message in caplog.messages)
    assert page.evaluate("input.value") == "Личный поиск"
    assert page.evaluate("window.queries") == []
    assert page.evaluate("window.opened") == []
    assert page.evaluate("window.writes") == 0


@browser_only
@pytest.mark.parametrize("subsequent_state", ["operator", "filter", "field", "grid", "form", "modal", "cancel", "busy"])
def test_prefetch_does_not_touch_a_changed_or_still_loading_list(
    order_list, session, monkeypatch, caplog, subsequent_state,
):
    page, _, stop = order_list
    page.evaluate("document.querySelector('#openedCell_cmd_list').click(); grid.setAttribute('aria-busy','true')")
    original = one_c_list._scan
    changes = {
        "operator": "input.value = 'Личный поиск'",
        "filter": "addFilter('Сегодня')",
        "field": "input.replaceWith(input.cloneNode(true))",
        "grid": "grid.replaceWith(grid.cloneNode(true))",
        "form": """() => {
            const form = document.createElement('section');
            form.id = 'pageOther'; list.before(form); form.append(list);
        }""",
        "modal": "document.body.insertAdjacentHTML('beforeend', '<button id=modalSurface>Чужое окно</button>')",
    }
    changed = False

    def interrupt(field, plate, mode, **kwargs):
        nonlocal changed
        result = original(field, plate, mode, **kwargs)
        if not changed and mode == "identity" and result["state"] == "loading":
            changed = True
            if subsequent_state == "cancel":
                stop.set()
            elif subsequent_state != "busy":
                page.evaluate("grid.setAttribute('aria-busy','false')")
                page.evaluate(changes[subsequent_state])
        return result

    monkeypatch.setattr(one_c_list, "_scan", interrupt)
    if subsequent_state == "busy":
        monkeypatch.setattr(one_c_list, "_PREFETCH_GRID_WAIT", 0)
    error_class = OrderSearchGridLoading if subsequent_state == "busy" else OneCReadError
    print_pdf = Mock()
    monkeypatch.setattr("zakaz.one_c_pdf.export_history_pdf", print_pdf)
    with caplog.at_level(logging.INFO), pytest.raises(error_class):
        session.prefetch_history_order(PLATE, ORDER, stop)

    assert changed
    assert caplog.messages[-1] == f"1C prefetch PDF failed at order_search ({error_class.__name__})"
    assert not any("tab cleanup" in message for message in caplog.messages)
    if subsequent_state == "operator":
        assert page.evaluate("input.value") == "Личный поиск"
    if subsequent_state == "filter":
        assert page.locator(".trainItem").inner_text().strip() == "Сегодня"
    assert page.evaluate("window.closedFilters") == []
    assert page.evaluate("window.queries") == []
    assert page.evaluate("window.opened") == []
    assert page.evaluate("window.writes") == 0
    print_pdf.assert_not_called()


@pytest.mark.parametrize("after_clear", ["submit", "unsupported"])
def test_new_query_is_not_typed_until_the_original_field_is_cleared(monkeypatch, after_clear):
    field = Mock()
    search = field.element_handle.return_value
    search.input_value.return_value = PLATE
    monkeypatch.setattr(one_c_list, "_list_field", lambda *args, **kwargs: field)
    actions = []
    search.press.side_effect = lambda key, **kwargs: actions.append(key)
    search.type.side_effect = lambda *_args, **kwargs: actions.append("type")

    def scan(element, query, mode, **kwargs):
        if mode == "nativeClearPending":
            return {"state": "none"}
        assert element is search and query == OTHER
        actions.append(mode)
        return {"state": {"watch": "replace", "watchEmpty": after_clear, "ownSearch": "applied",
                          "beforeSearch": "ready", "submitSearch": "ready"}[mode]}

    monkeypatch.setattr(one_c_list, "_scan", scan)
    if after_clear == "unsupported":
        with pytest.raises(OneCReadError):
            one_c_list._search_field(None, None, OTHER, Event())
        search.type.assert_not_called()
        assert "Enter" not in actions
    else:
        one_c_list._search_field(None, None, OTHER, Event())
        assert actions.count("Enter") == 1
        assert actions.index("Backspace") < actions.index("watchEmpty") < actions.index("type")
    search.dispose.assert_called_once()


def test_prefetch_does_not_replace_an_existing_query_with_backspace(monkeypatch):
    field = Mock()
    search = field.element_handle.return_value
    search.input_value.return_value = PLATE
    monkeypatch.setattr(one_c_list, "_list_field", Mock(return_value=field))
    monkeypatch.setattr(one_c_list, "_scan", Mock(side_effect=lambda *_args, **_kwargs: {
        "state": {"nativeClearPending": "none", "watch": "replace", "watchEmpty": "unsupported",
                  "watchFresh": "submit", "ownSearch": "applied", "beforeSearch": "ready",
                  "submitSearch": "ready"}[_args[2]],
    }))
    clear = Mock()
    monkeypatch.setattr(one_c_list, "_clear_repeated_search", clear)
    stop = Event()

    one_c_list._search_field(None, None, OTHER, stop, wait_for_ready=True)

    clear.assert_called_once_with(None, search, PLATE, stop, guarded=True)
    search.press.assert_called_once_with("Enter", timeout=3500)
    search.type.assert_called_once_with(OTHER, delay=35, timeout=3500)


def test_prefetch_search_timeout_does_not_open_or_print_until_a_later_attempt(workflow, monkeypatch):
    browser, actions = workflow
    field = Mock()
    search = field.element_handle.return_value
    search.input_value.return_value = PLATE
    search.click.side_effect = [TimeoutError("synthetic"), None]
    monkeypatch.setattr(one_c_list, "find_orders", find_orders)
    monkeypatch.setattr(one_c_list, "_list_field", lambda *args, **kwargs: field)
    monkeypatch.setattr(one_c_list, "_clear_repeated_search", Mock())
    monkeypatch.setattr(one_c_list, "_scan", lambda _field, _query, mode, **kwargs: {
        "state": {"nativeClearPending": "none", "watchFresh": "submit", "ownSearch": "applied",
                  "beforeSearch": "ready", "submitSearch": "ready"}[mode],
    })
    monkeypatch.setattr(one_c_list, "_wait_rows", lambda *_args, **_kwargs: {
        "rows": [{"number": ORDER.number, "date": ORDER.date}], "complete": True,
        "atStart": True, "atEnd": True,
    })
    with pytest.raises(TimeoutError):
        browser.prefetch_history_order(ORDER.plate, ORDER, Event())
    search.press.assert_not_called()
    actions.open.assert_not_called()
    actions.print.assert_not_called()

    assert browser.prefetch_history_order(ORDER.plate, ORDER, Event()).pdf
    actions.open.assert_called_once()
    actions.print.assert_called_once()


@browser_only
@pytest.mark.parametrize("interruption", ["unchanged", "operator", "same", "target", "field", "grid", "form", "clear"])
def test_timeout_before_first_edit_keeps_only_the_unchanged_owned_search(order_list, monkeypatch, interruption):
    page, launcher, stop = order_list
    assert find_orders(page, launcher, PLATE, stop).complete
    field = page.locator(one_c_list._SEARCH)
    handle_type = type(field.element_handle())

    def timeout(*_args, **_kwargs):
        if interruption in {"operator", "same", "target", "clear"}:
            field.fill("Личный запрос")
            if interruption != "operator":
                field.fill({"same": PLATE, "target": OTHER, "clear": ""}[interruption])
        elif interruption == "field":
            page.evaluate("input.replaceWith(input.cloneNode(true))")
        elif interruption == "grid":
            page.evaluate("grid.replaceWith(grid.cloneNode(true))")
        elif interruption == "form":
            page.evaluate("""() => {
                const form = document.createElement('section');
                form.id = 'pageOther'; list.before(form); form.append(list);
            }""")
        raise TimeoutError("synthetic click timeout")

    with monkeypatch.context() as patch:
        patch.setattr(handle_type, "click", timeout)
        with pytest.raises(TimeoutError):
            find_orders(page, launcher, OTHER, stop)

    assert page.evaluate("window.queries") == [PLATE]
    before = field.input_value()
    if interruption in {"unchanged", "clear"}:
        assert find_orders(page, launcher, OTHER, stop).complete
        assert page.evaluate("window.queries") == [PLATE, OTHER]
    else:
        with pytest.raises(OneCReadError, match="действующий поиск"):
            find_orders(page, launcher, OTHER, stop)
        assert field.input_value() == before
        assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.opened") == [] and page.evaluate("window.writes") == 0


@browser_only
@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("interruption", ["cancel", "typing_error"])
def test_unconfirmed_reservation_cannot_claim_later_operator_input(
    order_list, monkeypatch, previous, interruption,
):
    page, launcher, stop = order_list
    if previous:
        assert find_orders(page, launcher, PLATE, stop).complete
    field = page.locator(one_c_list._SEARCH)
    target_mode = "watchEmpty" if previous else "watch"
    original = one_c_list._scan
    reserved = []

    def interrupt(element, query, mode, **kwargs):
        result = original(element, query, mode, **kwargs)
        if mode == target_mode and result["state"] == "submit":
            reserved.append(mode)
            if interruption == "cancel":
                stop.set()
            else:
                patch.setattr(type(element), "type", Mock(side_effect=TimeoutError("synthetic")))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(one_c_list, "_scan", interrupt)
        with pytest.raises(OneCReadError if interruption == "cancel" else TimeoutError):
            find_orders(page, launcher, OTHER, stop)
    stop.clear()
    assert reserved == [target_mode]
    assert field.input_value() == ""
    field.fill(OTHER)
    third = "В456ЕК00"
    for mode in ("identity", "navigationReady", "watch", "watchFresh", "watchClear"):
        assert original(field, third, mode)["state"] == "operatorSearch"
    with pytest.raises(OneCReadError, match="действующий поиск"):
        find_orders(page, launcher, third, stop)
    assert field.input_value() == OTHER
    assert page.evaluate("window.queries") == ([PLATE] if previous else [])
    assert page.evaluate("window.opened") == [] and page.evaluate("window.writes") == 0
