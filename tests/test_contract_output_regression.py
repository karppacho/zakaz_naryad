"""Exercise the stock modal backdrop separately from its export controls."""

import os
from contextlib import closing
from pathlib import Path

import pytest

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

pytestmark = pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_CONTRACT_EDGE") != "1",
    reason="Optional isolated headless Edge integration",
)

_BASE = "Gamma"
_URL = "https://one-c.example.invalid:8443/Gamma/ru/"
_EDGE = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
_FIXTURE = Path(__file__).parent / "fixtures/contract_check/edge-contract-forms.html"
_CAPTION_WITHOUT_MIRROR = """remove => {
    const open = window.exportDialog;
    window.exportDialog = function () {
        open();
        const mirror = document.querySelector('#fixture-output .toplineBoxTitle');
        if (remove) mirror.remove();
        else mirror.textContent = '';
    };
}"""
_CSS_ONLY_CAPTION = """() => {
    document.head.insertAdjacentHTML('beforeend', '<style>.fixture-actual-caption::before { content: attr(data-caption) }</style>');
    const open = window.exportDialog;
    window.exportDialog = function () {
        open();
        const heading = document.querySelector('#fixture-output .toplineBox');
        heading.querySelector('.toplineBoxTitle').remove();
        const caption = heading.querySelector('.fixture-actual-caption');
        caption.dataset.caption = caption.textContent;
        caption.textContent = '';
    };
}"""
_NATIVE_MENU = """() => {
    const renderList = window.openList;
    window.openList = name => {
        renderList(name);
        document.querySelector('[id$="_allActionsФормаКоманднаяПанель"]').classList.add('press', 'pressCommand', 'pressMore');
    };
    window.actions = () => {
        const more = document.querySelector('[id$="_allActionsФормаКоманднаяПанель"]');
        const prefix = more.id.split('_')[0];
        view.insertAdjacentHTML('beforeend', `
            <button id="foreignExport">Вывести список...</button>
            <div class="cloud panelsBorder panelsShadow jumpsV zoom100" id="${more.id}_submenu">
                <div class="frameSubmenu"><div class="submenu">
                    <div class="submenuBlock" id="${prefix}_popup_ФормаВывестиСписок">
                        <div class="submenuName" id="export">Вывести список...</div>
                    </div>
                </div></div>
            </div>`);
        document.querySelector('#foreignExport').onclick = () => fixtureExportActions.push('foreign command');
        document.querySelector('#export').onclick = exportDialog;
    };
}"""
_DIALOG = r"""({onlySelected, caption, legacy = false, delayedCaption = false, layout = null}) => {
    window.fixtureExportActions = [];
    window.fixtureNativeTitleTexts = [];
    window.fixtureTrustedExportInputs = [];
    for (const type of ['pointerdown', 'keydown', 'beforeinput', 'focusin']) {
        document.addEventListener(type, event => {
            if (event.isTrusted && event.target.closest('#fixture-output')) fixtureTrustedExportInputs.push(type);
        }, true);
    }
    window.exportDialog = function () {
        document.querySelector('#export').remove();
        const displayed = delayedCaption ? '' : caption;
        const form = `
            <div class="IWeb" id="form50_container">
                <div class="mainGroup fullSize" id="form50_mainGroup">
                    <label class="field fieldNoBorder" id="form50_DocumentTypeElement">
                        <div class="inputs"><div class="inputsBox dots">
                            <input class="editInput" id="form50_DocumentTypeElement_i0" value="Табличный документ">
                        </div></div>
                        <div class="btn zoomI iDLB" id="form50_DocumentTypeElement_DLB">Формат</div>
                    </label>
                    <div class="press pressCommand" id="form50_CheckAll">Все колонки</div>
                    <div class="checkbox zoomI ${onlySelected ? 'select' : ''}" id="form50_OnlySelectedElement">Только выделенные</div>
                    <div class="press pressCommand pressDefault" id="form50_Ok">ОК</div>
                    <div class="press pressCommand" ${legacy ? 'id="form50_Cancel"' : ''} data-fixture-cancel><span>Отмена</span></div>
                </div>
            </div>`;
        const panel = legacy ? `<section id="fixture-output" role="dialog">
            <h1 class="toplineBoxTitle" id="VW_page50headerTopLine_title" title="${displayed}">${displayed}</h1>${form}
        </section>` : `<div class="cloud panelsBorder panelsShade" id="fixture-output">
            <div class="fullSize IWeb">
                <div class="frameTopline flex"><div class="topline flex flex-ai-center">
                    <div class="toplineCenter flex flex-1-1-auto flex-ai-center">
                        <div class="toplineBox">
                            <div class="toplineBoxTitle" style="position:absolute; left:-10000px">${displayed}</div>
                            <span class="fixture-actual-caption">${displayed}</span>
                        </div>
                    </div>
                </div></div>
                <div class="absolute">${form}</div>
            </div>
        </div>`;
        document.querySelector('#mainSurface').insertAdjacentHTML('beforeend', `
            <div id="modalSurface" class="surface surfaceBlack" style="min-height:1px"></div>
            ${panel}`);
        if (!legacy) {
            const title = document.querySelector('#fixture-output .toplineBox');
            fixtureNativeTitleTexts.push(title.innerText.trim().replace(/\s+/g, ' '));
        }
        if (layout) document.querySelector(layout.selector).style[layout.property] = layout.value;
        window.finishExportTitle = () => {
            for (const node of document.querySelectorAll('#fixture-output .toplineBoxTitle, .fixture-actual-caption')) {
                node.textContent = caption;
            }
        };
        document.querySelector('#form50_DocumentTypeElement_DLB').onclick = () => {
            document.querySelector('#fixture-output').insertAdjacentHTML('beforeend', `
                <div id="editDropDown"><ol class="eddList"><li listindex="0">
                    <span class="eddText">Текстовый документ</span>
                </li></ol></div>
                <button id="foreignFormat">Текстовый документ</button>`);
            document.querySelector('#foreignFormat').onclick = () => fixtureExportActions.push('foreign');
            document.querySelector('.eddText').onclick = () => {
                fixtureExportActions.push('format');
                document.querySelector('#editDropDown').remove();
                document.querySelector('#form50_DocumentTypeElement_i0').value = 'Текстовый документ';
                if (layout?.selector === '#form50_CheckAll') document.querySelector('#form50_CheckAll').style.display = '';
            };
        };
        document.querySelector('#form50_CheckAll').onclick = () => fixtureExportActions.push('all');
        document.querySelector('[data-fixture-cancel]').onclick = () => {
            fixtureExportActions.push('cancel');
            document.querySelector('#fixture-output').remove();
            document.querySelector('#modalSurface').remove();
        };
        document.querySelector('#form50_Ok').onclick = () => {
            fixtureExportActions.push('submit');
            document.querySelector('#fixture-output').remove();
            report(active);
        };
    };
}"""


@pytest.fixture
def gamma_page():
    if not _EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        with closing(playwright.chromium.launch(
            executable_path=str(_EDGE), headless=True, chromium_sandbox=True,
            args=["--disable-background-networking", "--disable-component-update",
                  "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=127.0.0.1:9"],
        )) as edge:
            context = edge.new_context(service_workers="block")
            body = _FIXTURE.read_text(encoding="utf-8")
            context.route("**/*", lambda route: route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=body,
            ) if route.request.url == _URL else route.abort())
            page = context.new_page()
            page.goto(_URL)
            yield page


def _step(lease, steps):
    lease.before_step()
    try:
        next(steps)
    finally:
        lease.after_step()


@pytest.mark.parametrize("legacy", [False, True])
def test_native_export_backdrop_allows_both_complete_lists_and_restores_home(gamma_page, legacy):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "legacy": legacy,
                            "caption": "Вывод списка" if legacy else "Вывести список"})
    if not legacy:
        page.evaluate(_NATIVE_MENU)
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while True:
            try:
                _step(lease, steps)
            except StopIteration as finished:
                assert finished.value.statuses.witness.row_count == 3
                assert finished.value.contracts.witness.row_count == 1
                break

    lease.restore()
    lease.verify_origin()
    assert page.evaluate("fixtureExportActions") == ["format", "all", "submit", "format", "all", "submit"]
    assert page.evaluate("fixtureTrustedExportInputs") == []
    if not legacy:
        assert page.evaluate("fixtureNativeTitleTexts") == ["Вывести список Вывести список"] * 2
    assert not page.locator("#modalSurface").count()
    assert page.locator("#openedCell_cmd_HOME").evaluate("node => node.classList.contains('select')")


@pytest.mark.parametrize("remove", [True, False])
def test_visible_native_caption_does_not_require_a_hidden_copy(gamma_page, caplog, remove):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список"})
    page.evaluate(_CAPTION_WITHOUT_MIRROR, remove)
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps, caplog.at_level("INFO", logger=browser.__name__):
        while not page.locator("#fixture-output").count():
            _step(lease, steps)
        lease.log_export_diagnostic("native caption fixture")
        assert lease.native_export_dialog(), caplog.text
        with pytest.raises(ContractSourceError, match="только выделенных"):
            while True:
                _step(lease, steps)

    lease.restore()
    lease.verify_origin()
    assert page.evaluate("fixtureExportActions") == ["format", "all", "cancel"]


def test_css_generated_caption_uses_passive_bound_confirmation_before_export(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список"})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_CSS_ONLY_CAPTION)
    probes = []

    def observe(*subject):
        probes.append(subject)
        assert page.evaluate("fixtureExportActions") == []
        assert page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].allowed === null")
        assert page.locator("#fixture-output .toplineBox").inner_text() == ""
        yield
        return True

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_caption=observe)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        with pytest.raises(ContractSourceError, match="только выделенных"):
            while True:
                _step(lease, steps)

    lease.restore()
    lease.verify_origin()
    assert probes == [(_BASE, "statuses", "form12_Список", "form50",
                       "openedCell_cmd_00000000-0000-0000-0000-000000000003")]
    assert page.evaluate("fixtureExportActions") == ["format", "all", "cancel"]
    assert page.evaluate("fixtureTrustedExportInputs") == []


def test_unconfirmed_caption_does_not_repeat_probe_or_open_dropdown(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список"})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_CSS_ONLY_CAPTION)
    probes = []

    def observe(*subject):
        probes.append(subject)
        yield
        return False

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_caption=observe)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not probes:
            _step(lease, steps)
        for _ in range(4):
            _step(lease, steps)

    assert lease.export_dialog_pending()
    assert len(probes) == 1
    assert page.evaluate("fixtureExportActions") == []


@pytest.mark.parametrize("replacement", ["heading", "form", "css content", "user input"])
def test_positive_caption_proof_is_rejected_if_its_subject_changed(gamma_page, replacement):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список"})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_CSS_ONLY_CAPTION)

    def observe(*_):
        yield
        if replacement == "user input":
            page.locator("#fixture-output .toplineBox").click()
        else:
            page.evaluate("""mutation => {
                if (mutation === 'css content') {
                    document.querySelector('.fixture-actual-caption').dataset.caption = 'Другая форма';
                } else {
                    const selector = mutation === 'heading' ? '#fixture-output .toplineBox' : '#form50_container';
                    const element = document.querySelector(selector);
                    element.replaceWith(element.cloneNode(true));
                }
            }""", replacement)
        return True

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_caption=observe)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        with pytest.raises(ContractSourceError, match="вне подтверждённого|изменилось при проверке"):
            while True:
                _step(lease, steps)

    assert page.evaluate("fixtureExportActions") == []


def test_hidden_title_is_not_eligible_for_a_native_caption_probe(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список",
                            "layout": {"selector": ".fixture-actual-caption", "property": "visibility", "value": "hidden"}})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_CSS_ONLY_CAPTION)
    page.evaluate("""() => {
        const open = window.exportDialog;
        window.exportDialog = function () {
            open();
            document.querySelector('#fixture-output .toplineBox').style.visibility = 'hidden';
        };
    }""")

    def unexpected_probe(*_):
        pytest.fail("Hidden title must not be sent for passive confirmation")

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_caption=unexpected_probe)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not page.locator("#fixture-output").count():
            _step(lease, steps)
        for _ in range(3):
            _step(lease, steps)

    assert lease.export_dialog_pending()
    assert page.evaluate("fixtureExportActions") == []


def test_replacing_caption_after_passive_confirmation_stops_export(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список"})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_CSS_ONLY_CAPTION)

    def observe(*_):
        yield
        return True

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_caption=observe)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not lease.native_export_dialog():
            _step(lease, steps)
        page.evaluate("""() => {
            const caption = document.querySelector('.fixture-actual-caption');
            caption.replaceWith(caption.cloneNode(true));
        }""")
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            _step(lease, steps)

    assert page.evaluate("fixtureExportActions") == []


@pytest.mark.parametrize("legacy", [False, True])
def test_failed_export_cancels_only_its_own_dialog_and_returns_to_home(gamma_page, legacy):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "legacy": legacy,
                            "caption": "Вывод списка" if legacy else "Вывести список"})
    page.evaluate("""() => {
        const decoy = document.createElement('button');
        decoy.className = 'press pressCommand';
        decoy.textContent = 'Отмена';
        decoy.onclick = () => fixtureExportActions.push('foreign cancel');
        document.body.append(decoy);
    }""")
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        with pytest.raises(ContractSourceError, match="только выделенных"):
            while True:
                _step(lease, steps)

    lease.restore()
    lease.verify_origin()
    assert page.evaluate("fixtureExportActions") == ["format", "all", "cancel"]
    assert page.evaluate("fixtureTrustedExportInputs") == []
    assert not page.locator("#modalSurface").count()
    assert page.locator("#openedCell_cmd_HOME").evaluate("node => node.classList.contains('select')")


def test_restore_never_cancels_an_unrecognized_dialog(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывод отчёта"})
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            while True:
                _step(lease, steps)

    with pytest.raises(ContractSourceError, match="вне подтверждённого"):
        lease.restore()
    assert page.evaluate("fixtureExportActions") == []
    assert page.locator("#modalSurface").is_visible()


@pytest.mark.parametrize("replacement", ["#fixture-output", "#form50_container", "#form50_DocumentTypeElement_i0"])
def test_replaced_dialog_never_confirms_or_cancels_even_with_same_ids(gamma_page, replacement):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список"})
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not page.locator("#fixture-output").count():
            _step(lease, steps)
        page.evaluate("""selector => {
            const node = document.querySelector(selector);
            node.replaceWith(node.cloneNode(true));
            for (const [control, action] of [['[data-fixture-cancel]', 'cancel'], ['#form50_Ok', 'submit']]) {
                document.querySelector(control).onclick = () => fixtureExportActions.push('foreign ' + action);
            }
        }""", replacement)
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            _step(lease, steps)
    with pytest.raises(ContractSourceError, match="вне подтверждённого"):
        lease.restore()
    assert page.evaluate("fixtureExportActions") == []
    assert page.locator("#modalSurface").is_visible()


@pytest.mark.parametrize("nested", [False, True])
def test_native_menu_never_accepts_an_unbound_format_field(gamma_page, nested):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Другая форма"})
    page.evaluate(_NATIVE_MENU)
    page.evaluate("""nested => {
        const open = window.exportDialog;
        window.exportDialog = function () {
            open();
            const backdrop = document.querySelector('#modalSurface');
            document.querySelector('#form50_DocumentTypeElement_i0').value = 'Текстовый документ';
            if (nested) backdrop.append(document.querySelector('#fixture-output'));
            else backdrop.remove();
        };
    }""", nested)
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps, pytest.raises(ContractSourceError):
        for _ in range(50):
            _step(lease, steps)
    assert page.evaluate("fixtureExportActions") == []
    with pytest.raises(ContractSourceError):
        lease.restore()
    assert page.evaluate("fixtureExportActions") == []


@pytest.mark.parametrize("wait_for", ["caption", "submit command"])
def test_native_export_waits_for_required_native_markers_before_touching_controls(gamma_page, wait_for):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список",
                            "delayedCaption": wait_for == "caption"})
    if wait_for == "submit command":
        page.evaluate("""() => {
            const open = window.exportDialog;
            window.exportDialog = function () {
                open();
                const button = document.querySelector('#form50_Ok');
                const parent = button.parentElement;
                button.remove();
                window.finishExportTitle = () => parent.append(button);
            };
        }""")
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not page.locator("#fixture-output").count():
            _step(lease, steps)
        assert page.locator("#form50_DocumentTypeElement_DLB").is_visible()
        for _ in range(3):
            _step(lease, steps)
        assert page.evaluate("fixtureExportActions") == []
        assert lease._expected == ("dialog", "")
        page.evaluate("finishExportTitle()")
        with pytest.raises(ContractSourceError, match="только выделенных"):
            while True:
                _step(lease, steps)

    lease.restore()
    lease.verify_origin()
    assert page.evaluate("fixtureExportActions") == ["format", "all", "cancel"]


def test_export_guard_diagnostic_reports_structural_reason_without_field_values(gamma_page, caplog):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список"})
    page.evaluate("""() => {
        const open = window.exportDialog;
        window.exportDialog = function () {
            open();
            const input = document.querySelector('#form50_DocumentTypeElement_i0');
            const wrong = document.createElement('textarea');
            wrong.id = input.id;
            wrong.value = 'private diagnostic marker';
            input.replaceWith(wrong);
        };
    }""")
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not page.locator("#fixture-output").count():
            _step(lease, steps)
        assert lease.export_dialog_pending()
        with caplog.at_level("INFO", logger=browser.__name__):
            lease.log_export_diagnostic("dialog")
        assert "reason=control-tag format_tag=textarea report_tag=none" in caplog.text
        assert "private diagnostic marker" not in caplog.text
        assert page.evaluate("fixtureExportActions") == []


@pytest.mark.parametrize("mutation, reason", [
    ("duplicate rendered title", "caption-duplicate"),
    ("rendered mirror", "caption-duplicate"),
    ("mismatched title mirror", "caption-foreign"),
    ("mismatched rendered title", "caption-foreign"),
    ("moved required control", "control-scope"),
    ("duplicate required control", "control-ambiguous"),
    ("foreign format label", "format-label"),
])
def test_export_guard_logs_structural_conflict_on_rejected_transition(gamma_page, caplog, mutation, reason):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список"})
    page.evaluate("""mutation => {
        const open = window.exportDialog;
        window.exportDialog = function () {
            open();
            const title = document.querySelector('#fixture-output .toplineBox');
            const mirror = title.querySelector('.toplineBoxTitle');
            const ok = document.querySelector('#form50_Ok');
            switch (mutation) {
                case 'duplicate rendered title': title.append(' Вывести список'); break;
                case 'rendered mirror': mirror.removeAttribute('style'); break;
                case 'mismatched title mirror': mirror.textContent = 'Другая форма'; break;
                case 'mismatched rendered title': title.querySelector('.fixture-actual-caption').textContent = 'Другая форма'; break;
                case 'moved required control': document.body.append(ok); break;
                case 'duplicate required control': ok.after(ok.cloneNode(true)); break;
                case 'foreign format label': document.querySelector('#form50_DocumentTypeElement').id = 'foreignLabel'; break;
            }
        };
    }""", mutation)
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps, caplog.at_level("INFO", logger=browser.__name__):
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            while True:
                _step(lease, steps)

    assert f"stage=dialog reason={reason} format_tag=input" in caplog.text
    assert page.evaluate("fixtureExportActions") == []


@pytest.mark.parametrize("slot, selector, css, value, box, opacity, visibility", [
    ("format", "#form50_DocumentTypeElement_i0", "opacity", "0", "yes", "no", "yes"),
    ("cloud", "#fixture-output", "display", "contents", "no", "no", "no"),
    ("form", "#form50_container", "display", "contents", "no", "no", "no"),
    ("label", "#form50_DocumentTypeElement", "display", "contents", "no", "no", "no"),
    ("columns", "#form50_CheckAll", "display", "none", "no", "no", "no"),
])
def test_native_dialog_ignores_wrapper_boxes_and_checks_action_visibility_at_its_stage(
    gamma_page, caplog, slot, selector, css, value, box, opacity, visibility,
):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список",
                            "layout": {"selector": selector, "property": css, "value": value}})
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps, caplog.at_level("INFO", logger=browser.__name__):
        with pytest.raises(ContractSourceError, match="только выделенных"):
            while True:
                _step(lease, steps)

    lease.restore()
    lease.verify_origin()
    assert page.evaluate("fixtureExportActions") == ["format", "all", "cancel"]
    diagnostics = [record.message for record in caplog.records if "previous-dialog-gate" in record.message]
    assert len(diagnostics) == 1
    assert f"slot={slot} box={box} opacity_check={opacity} css_visibility_check={visibility}" in diagnostics[0]


@pytest.mark.parametrize("hidden", [False, True])
def test_export_fallback_is_only_used_for_owned_transparent_dropdown(gamma_page, hidden):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список",
                            "layout": {"selector": "#form50_DocumentTypeElement_DLB",
                                       "property": "opacity", "value": "0" if hidden else "1"}})
    page.evaluate(_NATIVE_MENU)
    invocations = []

    def invoke(base, kind, grid_id, dialog_prefix, caller_tab_id):
        invocations.append((base, kind, grid_id, dialog_prefix, caller_tab_id))
        assert page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].allowed.id") == "form50_DocumentTypeElement_DLB"
        yield
        page.evaluate("document.querySelector('#form50_DocumentTypeElement_DLB').click()")

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_format=invoke)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        with pytest.raises(ContractSourceError, match="только выделенных"):
            while True:
                _step(lease, steps)

    assert page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].allowed === null")
    assert len(invocations) == int(hidden)
    if hidden:
        assert invocations[0] == (_BASE, "statuses", "form12_Список", "form50",
                                  "openedCell_cmd_00000000-0000-0000-0000-000000000003")
    lease.restore()
    lease.verify_origin()
    assert page.evaluate("fixtureExportActions") == ["format", "all", "cancel"]
    assert page.evaluate("fixtureTrustedExportInputs") == []


@pytest.mark.parametrize("style, value", [("display", "none"), ("visibility", "hidden")])
def test_fully_hidden_dropdown_stays_idle_but_owned_dialog_can_cancel(gamma_page, style, value):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список",
                            "layout": {"selector": "#form50_DocumentTypeElement_DLB", "property": style, "value": value}})
    page.evaluate(_NATIVE_MENU)

    def unexpected_native(*_):
        pytest.fail("Completely hidden dropdown must not be sent to UIA")

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_format=unexpected_native)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not page.locator("#fixture-output").count():
            _step(lease, steps)
        assert lease.native_export_dialog()
        for _ in range(3):
            _step(lease, steps)
        assert page.evaluate("fixtureExportActions") == []

    lease.restore()
    lease.verify_origin()
    assert page.evaluate("fixtureExportActions") == ["cancel"]


def test_user_input_interrupts_native_fallback_and_disarms_its_target(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список",
                            "layout": {"selector": "#form50_DocumentTypeElement_DLB", "property": "opacity", "value": "0"}})
    page.evaluate(_NATIVE_MENU)
    callback = []

    def invoke(*_):
        callback.append("armed")
        try:
            yield
            pytest.fail("User interruption must stop the pending action")
        finally:
            callback.append("closed")

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_format=invoke)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        while not callback:
            _step(lease, steps)
        page.locator("#fixture-output .fixture-actual-caption").click()
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            _step(lease, steps)

    assert callback == ["armed", "closed"]
    assert page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].allowed === null")
    with pytest.raises(ContractSourceError, match="Результат штатного выбора формата"):
        lease.restore()
    assert page.evaluate("fixtureExportActions") == []


@pytest.mark.parametrize("not_dispatched", [True, False])
def test_native_failure_allows_cleanup_only_after_explicit_pre_dispatch_rejection(gamma_page, not_dispatched):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список",
                            "layout": {"selector": "#form50_DocumentTypeElement_DLB", "property": "opacity", "value": "0"}})
    page.evaluate(_NATIVE_MENU)
    error = browser.NativeExportNotDispatched if not_dispatched else ContractSourceError

    def invoke(*_):
        raise error("helper result")

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_format=invoke)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        with pytest.raises(error, match="helper result"):
            while True:
                _step(lease, steps)

    assert page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].allowed === null")
    if not_dispatched:
        lease.restore()
        lease.verify_origin()
        assert page.evaluate("fixtureExportActions") == ["cancel"]
    else:
        with pytest.raises(ContractSourceError, match="Результат штатного выбора формата"):
            lease.restore()
        with pytest.raises(ContractSourceError, match="Результат штатного выбора формата"):
            lease.verify_origin()
        assert page.evaluate("fixtureExportActions") == []


def test_native_ack_without_own_click_does_not_accept_an_unrelated_popup(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список",
                            "layout": {"selector": "#form50_DocumentTypeElement_DLB", "property": "opacity", "value": "0"}})
    page.evaluate(_NATIVE_MENU)

    def invoke(*_):
        yield
        page.evaluate("""() => {
            document.body.insertAdjacentHTML('beforeend', `<div id="editDropDown"><ol class="eddList">
                <li listindex="0"><span class="eddText">Текстовый документ</span></li></ol></div>`);
            document.querySelector('#editDropDown .eddText').onclick = () => fixtureExportActions.push('foreign menu');
        }""")

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_format=invoke)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        with pytest.raises(ContractSourceError, match="Не подтверждён результат штатного выбора формата"):
            while True:
                _step(lease, steps)

    assert page.evaluate("fixtureExportActions") == []
    with pytest.raises(ContractSourceError, match="Результат штатного выбора формата"):
        lease.restore()
