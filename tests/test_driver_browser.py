"""Offline checks for the third, explicitly requested 1C list export."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
import test_contract_check_edge as edge

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import (
    NATIVE_CONTRACT_COLUMNS,
    NATIVE_STATUS_COLUMNS,
    ContractSourceError,
)

pytestmark = edge.pytestmark


@pytest.fixture(scope="module")
def driver_browser():
    if not edge.EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(
            executable_path=str(edge.EDGE), headless=True, chromium_sandbox=True,
            args=["--disable-background-networking", "--disable-component-update",
                  "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=127.0.0.1:9"],
        )
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def driver_page(driver_browser):
    context = driver_browser.new_context(service_workers="block")
    body = edge._FIXTURE.read_text(encoding="utf-8")
    context.route("**/*", lambda route: route.fulfill(
        status=200, content_type="text/html; charset=utf-8", body=body,
    ) if route.request.url == edge.Beta else route.abort())
    try:
        yield context.new_page()
    finally:
        context.close()


@pytest.mark.parametrize(("layout", "title"), [
    ("qualified", "Список водителей"), ("grouped", "Список водителей"), ("reused", "Список водителей"),
    *((layout, "Водители") for layout in ("qualified", "grouped", "unqualified", "filter", "reused", "disabled", "short")),
])
def test_direct_driver_export(driver_page, monkeypatch, layout, title):
    page = driver_page
    config = json.dumps({
        "reportTitle": "Список",
        "statusColumns": NATIVE_STATUS_COLUMNS["Beta"],
        "contractColumns": NATIVE_CONTRACT_COLUMNS,
        "journalCount": "total",
        "journalOffset": 0,
        "driverLayout": layout,
        "driverTitle": title,
        "reportReady": True,
    })
    page.add_init_script(f"window.fixtureDirectConfig = {config}")
    page.goto(edge.Beta)
    if layout == "reused":
        page.evaluate("openDriverList(); showHome()")
    lease = browser.preserve_contract_form(page, base="Beta", url=edge.Beta)
    attempts = []
    owner_thread = threading.get_ident()
    verify_pair = browser._verified_direct_export
    verify_drivers = browser.verify_driver_export

    def observe_pair(kind, text, captured_at, base, attempt_id, visible):
        assert threading.get_ident() != owner_thread
        result = verify_pair(kind, text, captured_at, base, attempt_id, visible)
        attempts.append(attempt_id)
        return result

    def observe_drivers(text, **kwargs):
        assert threading.get_ident() != owner_thread
        attempts.append(kwargs["attempt_id"])
        return verify_drivers(text, **kwargs)

    monkeypatch.setattr(browser, "_verified_direct_export", observe_pair)
    monkeypatch.setattr(browser, "verify_driver_export", observe_drivers)
    if layout in ("unqualified", "short"):
        monkeypatch.setattr(browser, "_REPORT_SECONDS", 5)
    expected_error = {
        "unqualified": "задолженност",
        "short": "количество",
        "filter": "пустой поиск|отбор",
        "reused": "уже открыт",
    }.get(layout)
    steps = browser.collect_contract_lists(page, base="Beta", url=edge.Beta, with_drivers=layout != "disabled")
    try:
        if expected_error:
            with pytest.raises(ContractSourceError, match=f"Водители.*(?:{expected_error})"):
                edge._drain_contract_steps(lease, steps)
        else:
            package = edge._drain_contract_steps(lease, steps)
            if layout == "disabled":
                assert package.drivers is None
            else:
                assert [(terms, debt) for _, terms, debt in package.drivers.rows] == [
                    ("Аренда", "Долг: тест 1"), ("Выкуп", "Долг: тест 2"),
                ]
                assert package.drivers.base == "Beta"
                assert package.drivers.expected_count == (2 if layout == "qualified" else None)
                assert package.drivers.attempt_id == attempts[0]
    finally:
        lease.restore()
        lease.verify_origin()

    exported_drivers = layout not in ("filter", "reused", "disabled")
    assert len(attempts) == 2 + exported_drivers
    assert len(set(attempts)) == 1
    assert page.evaluate("counters.exports") == ["statuses", "contracts"] + (["drivers"] if exported_drivers else [])
    assert page.evaluate("counters.checkedAll") == 2 + exported_drivers
    assert page.evaluate("counters.pageTurns") == 0
    assert page.evaluate("window.fixtureContractEvents") == []
    assert page.evaluate("active") == "home"
    assert page.evaluate("window.closedTools") == [
        "report", "statuses", "report", "contracts",
    ] + (["report"] if exported_drivers else []) + (["drivers"] if exported_drivers or layout == "filter" else [])
    assert page.locator("#openedCell_cont .openedItemTitle").all_text_contents() == (
        [title] if layout == "reused" else []
    )


@pytest.mark.parametrize(("scenario", "error"), [
    ("late-search", None),
    ("foreign-mark", None),
    ("inactive-toggle", None),
    ("missing-search", "поиск не появился"),
    ("duplicate-search", "поиск неоднозначен"),
    ("renamed-search", "поле поиска не подтверждено"),
    ("search-filled", "поиск заполнен"),
    ("hidden-mark", "есть метки отбора"),
    ("hidden-active-toggle", "включён отбор"),
    ("unknown-toggle", "состояние отбора не подтверждено"),
    ("busy", "форма загружается"),
    ("change-before-export", "поиск заполнен"),
])
def test_driver_filter_proof(driver_page, monkeypatch, caplog, scenario, error):
    page = driver_page
    config = json.dumps({
        "driverLayout": "qualified",
        "driverTitle": "Список водителей",
        "reportReady": True,
    })
    page.add_init_script(f"""
        window.fixtureDirectConfig = {config};
        window.addEventListener("DOMContentLoaded", () => {{
            const scenario = {json.dumps(scenario)};
            const marker = "PRIVATE-DRIVER-FILTER-TEST";
            const open = window.openDriverList;
            window.openDriverList = () => {{
                open();
                const search = document.querySelector('#view input[id*="СтрокаПоиска"]');
                const prefix = search.id.split('_')[0];
                const grid = document.getElementById(prefix + "_Список");
                const filter = prefix + "_ПользовательскиеНастройкиЭлемент7Использование";
                const viewState = prefix + "_СписокСостояниеПросмотра";
                if (scenario === "late-search") {{
                    search.hidden = true;
                    setTimeout(() => search.hidden = false, 350);
                }} else if (scenario === "foreign-mark") {{
                    document.querySelector('#themesCellLimiter').insertAdjacentHTML(
                        'afterend', '<div class="trainItem">' + marker + '</div>');
                }} else if (scenario === "inactive-toggle") {{
                    search.insertAdjacentHTML('afterend',
                        '<label id="' + filter + '#title_text">' + marker + '</label>' +
                        '<button id="' + filter + '" class="checkbox zoomI" aria-checked="false">Отбор</button>');
                }} else if (scenario === "missing-search") {{
                    search.remove();
                }} else if (scenario === "duplicate-search") {{
                    const other = search.cloneNode();
                    other.id = prefix + "_ДополнительнаяСтрокаПоиска_i0";
                    other.hidden = true;
                    search.after(other);
                }} else if (scenario === "renamed-search") {{
                    search.id = prefix + "_ФормаКоманднаяПанельСписокСтрокаПоиска_i1";
                }} else if (scenario === "search-filled") {{
                    search.value = marker;
                }} else if (scenario === "hidden-mark") {{
                    search.insertAdjacentHTML('afterend', '<div id="' + viewState +
                        '" hidden><span class="trainItem">' + marker + '</span></div>');
                }} else if (scenario === "hidden-active-toggle") {{
                    search.insertAdjacentHTML('afterend', '<button id="' + filter +
                        '" class="checkbox zoomI select" hidden>' + marker + '</button>');
                }} else if (scenario === "unknown-toggle") {{
                    search.insertAdjacentHTML('afterend', '<button id="' + filter +
                        '" class="unknown">' + marker + '</button>');
                }} else if (scenario === "busy") {{
                    grid.setAttribute('aria-busy', 'true');
                }} else if (scenario === "change-before-export") {{
                    document.getElementById(prefix + "_allActionsФормаКоманднаяПанель")
                        .addEventListener('click', () => search.value = marker);
                }}
                window.syntheticDriverSearch = search;
            }};
        }});
    """)
    page.goto(edge.Beta)
    monkeypatch.setattr(browser, "_DRIVER_FORM_SECONDS", 1.0, raising=False)
    lease = browser.preserve_contract_form(page, base="Beta", url=edge.Beta)
    try:
        source = browser._ContractPage(page, "Beta", edge.Beta)
        with ThreadPoolExecutor(max_workers=1) as pool:
            steps = source._driver_list(uuid4().hex, pool)
            if error:
                with pytest.raises(ContractSourceError, match=error) as failure:
                    edge._drain_contract_steps(lease, steps)
                assert "полей поиска:" in str(failure.value)
                assert "PRIVATE-DRIVER-FILTER-TEST" not in str(failure.value) + caplog.text
                if scenario in ("search-filled", "change-before-export"):
                    assert page.evaluate("window.syntheticDriverSearch.value") == "PRIVATE-DRIVER-FILTER-TEST"
            else:
                export = edge._drain_contract_steps(lease, steps)
                assert len(export.rows) == export.expected_count == 2
    finally:
        lease.restore()
        lease.verify_origin()

    assert page.evaluate("counters.exports") == ([] if error else ["drivers"])
    assert page.evaluate("active") == "home"
