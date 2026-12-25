"""Read-only proof of the driver search and filters against isolated markup."""

import pytest
import test_contract_check_edge as edge
from test_driver_browser import driver_browser  # noqa: F401 - shared isolated Edge fixture

from zakaz.contract_check_browser import _DRIVER_FILTER_STATE

pytestmark = edge.pytestmark
PRIMARY = "form36_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"
SECONDARY = "form36_СписокСтрокаПоиска_i0"
LIST_PANEL = "form36_СписокКоманднаяПанельСписокСтрокаПоиска_i0"
TOGGLE = "form36_ПользовательскиеНастройкиЭлемент1Использование"
OTHER_TOGGLE = "form36_СписокПользовательскиеНастройкиЭлемент2Использование"
PRIVATE = "PRIVATE-DRIVER-FILTER-TEST"


def _input(identifier, *, hidden=False, value=""):
    visibility = " hidden" if hidden else ""
    return f'<input id="{identifier}" value="{value}"{visibility}>'


def _toggle(identifier, *, checked=False, hidden=False):
    styles = 'checkbox zoomI select' if checked else 'checkbox zoomI'
    visibility = " hidden" if hidden else ""
    return f'<button type="button" class="{styles}" id="{identifier}"{visibility}>{PRIVATE}</button>'


def _search_wrapper(fields):
    return f'<div id="{PRIMARY[:-3]}">{fields}</div>'


@pytest.fixture
def snapshot(driver_browser):  # noqa: F811
    with driver_browser.new_context(offline=True, service_workers="block") as context:
        page = context.new_page()

        def read(source, *, outside=""):
            page.set_content(
                f'<section id="page12">{source}<div id="form36_Список"></div></section>{outside}'
            )
            previous = page.locator("body").inner_html()
            state = page.locator('[id="form36_Список"]').evaluate(_DRIVER_FILTER_STATE)
            assert page.locator("body").inner_html() == previous
            assert PRIVATE not in str(state)
            return state

        yield read


def test_filter_hints_expose_only_known_labels_and_setting_numbers(snapshot):
    source = _input(PRIMARY) + _toggle(TOGGLE, checked=True) + _toggle(OTHER_TOGGLE, checked=True)
    source += f'<span id="{TOGGLE}#title_text">Статус:</span>'
    source += f'<span id="{OTHER_TOGGLE}#title_text">{PRIVATE}</span>'
    assert snapshot(source)["filterHints"] == ["1:Статус", "2:—"]


@pytest.mark.parametrize(("fields", "expected"), [
    (_input(PRIMARY) + _input(LIST_PANEL, hidden=True),
     {"reason": "ready", "searches": 2, "visibleSearches": 1, "hiddenSearches": 1}),
    (_input(PRIMARY) + _input(LIST_PANEL, hidden=True, value=PRIVATE), {"reason": "filled"}),
    (_input(PRIMARY) + _input(LIST_PANEL), {"reason": "ambiguous"}),
    (_input(PRIMARY) + _input(SECONDARY, hidden=True),
     {"reason": "ready", "searches": 2, "visibleSearches": 1, "hiddenSearches": 1}),
    (_input(PRIMARY) + _input(SECONDARY), {"reason": "ambiguous", "visibleSearches": 2}),
    (_input(PRIMARY, hidden=True), {"reason": "missing", "hiddenSearches": 1}),
    (_input(PRIMARY) + _input(PRIMARY, hidden=True), {"reason": "ambiguous", "unknownSearches": 1}),
    (_input(PRIMARY) + _input(SECONDARY, hidden=True, value=PRIVATE), {"reason": "filled"}),
    (_input(PRIMARY, value=PRIVATE) + _input(SECONDARY, hidden=True), {"reason": "filled"}),
    (_input(PRIMARY) + _input("form36_ДополнительнаяСтрокаПоиска_i0", hidden=True),
     {"reason": "ambiguous", "unknownSearches": 1, "hiddenSearches": 0}),
    (_input(PRIMARY) + _input(PRIMARY[:-1] + "1", hidden=True),
     {"reason": "ambiguous", "unknownSearches": 1, "searchI1Companions": 1, "hiddenSearchInputCount": 1}),
    (_search_wrapper(_input(PRIMARY) + f'<textarea id="{PRIMARY[:-1]}1" hidden></textarea>'),
     {"reason": "ready", "searches": 1, "hiddenSearches": 0, "searchI1Companions": 1}),
    (_search_wrapper(f'<textarea id="{PRIMARY}"></textarea>' + _input(PRIMARY[:-1] + "1", hidden=True)),
     {"reason": "ready", "searches": 1, "hiddenSearches": 0, "searchI1Companions": 1}),
    (_input(PRIMARY) + f'<textarea id="{PRIMARY[:-1]}1" hidden></textarea>',
     {"reason": "ambiguous", "unknownSearches": 1}),
    (_input(PRIMARY) + f'<textarea id="{PRIMARY[:-1]}1"></textarea>',
     {"reason": "ambiguous", "visibleSearches": 2}),
    (_input(PRIMARY) + f'<textarea id="{PRIMARY[:-1]}1" hidden>{PRIVATE}</textarea>', {"reason": "filled"}),
    (_input(PRIMARY[:-1] + "1"), {"reason": "search_control", "unknownSearches": 1, "searchI1Companions": 0}),
    (_search_wrapper(_input(PRIMARY) + f'<textarea id="{PRIMARY}" hidden></textarea>'),
     {"reason": "ready", "searches": 1, "hiddenSearches": 0,
      "searchInputCount": 1, "searchTextareaCount": 1, "hiddenSearchTextareaCount": 1}),
    (_input(PRIMARY) + f'<textarea id="{PRIMARY}" hidden>{PRIVATE}</textarea>', {"reason": "filled"}),
    (_input(PRIMARY) + f'<span><textarea id="{PRIMARY}" hidden></textarea></span>',
     {"reason": "ambiguous", "unknownSearches": 1}),
])
def test_driver_search_identity(snapshot, fields, expected):
    state = snapshot(fields)
    assert {key: state[key] for key in expected} == expected


def test_owned_secondary_search_is_not_a_second_visible_search(snapshot):
    secondary = "form36_ПанельВодителейСтрокаПоиска"
    main = _input(PRIMARY)

    def control(value="", *, hidden=True):
        field = _input(secondary + "_i0", hidden=hidden, value=value).replace("<input ", '<input class="editInput" ')
        visibility = " hidden" if hidden else ""
        return f'<label id="{secondary}"{visibility}>{field}</label>'

    assert snapshot(main + control())["reason"] == "ready"
    assert snapshot(main + control() + _toggle(TOGGLE, checked=True))["reason"] == "active"
    assert snapshot(main + control(PRIVATE))["reason"] == "filled"
    assert snapshot(main + control(hidden=False))["reason"] == "ambiguous"
    assert snapshot(main, outside=control())["reason"] == "ambiguous"
    assert snapshot(main + control() + control())["reason"] == "ambiguous"
    assert snapshot(main + control() + _input(SECONDARY, hidden=True))["reason"] == "ambiguous"
    password = control().replace('<input ', '<input type="password" ')
    assert snapshot(main + password)["reason"] == "ambiguous"
    plain = control().replace('class="editInput"', '')
    assert snapshot(main + plain)["reason"] == "ambiguous"
    clear = plain.replace("</label>", f'<button id="{secondary}_CLR"></button></label>')
    assert snapshot(main + clear)["reason"] == "ready"
    assert snapshot(main + _input(secondary + "_i0", hidden=True))["reason"] == "ambiguous"


def test_driver_filter_proof_priorities(snapshot):
    visible = _toggle(TOGGLE, checked=True)
    assert snapshot(_input(PRIMARY) + _input(LIST_PANEL, hidden=True) + visible)["reason"] == "active"
    assert snapshot(_input(PRIMARY) + visible, outside=_input(LIST_PANEL, hidden=True))["reason"] == "ambiguous"
    hidden = _toggle(OTHER_TOGGLE, checked=True, hidden=True)
    active = snapshot(_input(PRIMARY) + _input(SECONDARY, hidden=True) + visible + hidden)
    assert active["reason"] == "active"
    assert active["activeIds"] == active["toggleIds"] == sorted([TOGGLE, OTHER_TOGGLE])
    assert (active["active"], active["visibleActive"], active["unknown"]) == (2, 1, 0)

    before_clear = snapshot(_input(PRIMARY) + visible + _toggle(OTHER_TOGGLE, hidden=True))
    after_clear = snapshot(_input(PRIMARY) + _toggle(TOGGLE) + _toggle(OTHER_TOGGLE, hidden=True))
    assert before_clear["toggleIds"] == after_clear["toggleIds"] == active["toggleIds"]
    assert before_clear["activeIds"] == [TOGGLE] and after_clear["activeIds"] == []
    assert (before_clear["reason"], after_clear["reason"]) == ("active", "ready")

    assert snapshot(_input(PRIMARY) + _input(SECONDARY) + visible)["reason"] == "ambiguous"
    assert snapshot(_input(PRIMARY, value=PRIVATE) + visible)["reason"] == "filled"
    state = snapshot(_input(PRIMARY) + visible + f'<button id="{OTHER_TOGGLE}" class="select"></button>')
    assert state["reason"] == "filter_control"
    assert state["unknown"] == 1 and state["activeIds"] == state["toggleIds"] == [TOGGLE]


def test_driver_hidden_marks_and_invalid_active_ids(snapshot):
    mark = f'<div id="form36_СписокСостояниеПросмотра" hidden><span class="trainItem">{PRIVATE}</span></div>'
    assert snapshot(_input(PRIMARY) + mark)["reason"] == "marks"

    invalid = TOGGLE.replace("Элемент1", "ЭлементXYZ")
    for markup in (
        _toggle(invalid, checked=True),
        _toggle(TOGGLE) + _toggle(TOGGLE, checked=True, hidden=True),
        f'<button id="{TOGGLE}" class="checkbox select" aria-checked="false"></button>',
    ):
        state = snapshot(_input(PRIMARY) + markup)
        assert state["reason"] == "filter_control" and state["unknown"] > 0
        assert state["activeIds"] == state["toggleIds"] == []

    outside = snapshot(_input(PRIMARY), outside=_toggle(TOGGLE, checked=True))
    assert outside["reason"] == "filter_control" and outside["unknown"] == 1
    assert outside["activeIds"] == outside["toggleIds"] == []

    foreign_search = _input(SECONDARY.replace("form36", "form42"), hidden=True, value=PRIVATE)
    state = snapshot(_input(PRIMARY), outside=foreign_search)
    assert state["reason"] == "ready" and state["searches"] == 1 and state["hiddenSearches"] == 0

    similar_prefix = TOGGLE.replace("form36", "form360")
    state = snapshot(_input(PRIMARY) + _toggle(TOGGLE) + _toggle(similar_prefix, checked=True))
    assert state["reason"] == "ready" and state["activeIds"] == [] and state["toggleIds"] == [TOGGLE]
