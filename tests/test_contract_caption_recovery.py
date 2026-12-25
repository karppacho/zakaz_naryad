from contextlib import closing
from types import SimpleNamespace

import pytest
from test_contract_output_regression import (
    _BASE,
    _CSS_ONLY_CAPTION,
    _DIALOG,
    _NATIVE_MENU,
    _URL,
    _step,
)
from test_contract_output_regression import gamma_page as gamma_page
from test_contract_output_regression import pytestmark as pytestmark

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

_BOXLESS_CAPTION = """state => {
    const open = window.exportDialog;
    window.exportDialog = function () {
        open();
        const title = document.querySelector('.fixture-actual-caption');
        title.style.display = state === 'transparent-span' ? 'inline' : 'contents';
        if (state === 'hidden') title.style.visibility = 'hidden';
        else if (state.startsWith('transparent')) title.style.color = 'rgba(0, 0, 0, 0)';
        else if (state === 'fill-transparent') title.style.webkitTextFillColor = 'color(srgb 0 0 0 / 0)';
        else if (state === 'clipped') {
            const wrapper = document.createElement('span');
            wrapper.style.display = 'inline-block';
            wrapper.style.clipPath = 'inset(100%)';
            title.replaceWith(wrapper);
            wrapper.append(title);
        } else if (state === 'foreign') title.textContent = 'Другая форма';
        else if (state === 'duplicate') title.after(title.cloneNode(true));
    };
}"""


@pytest.mark.parametrize("caption_state", [
    "visible", "hidden", "transparent", "transparent-span", "fill-transparent", "clipped", "foreign", "duplicate",
])
def test_export_caption_requires_visible_text_inside_title(gamma_page, monkeypatch, caption_state):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": True, "caption": "Вывести список"})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_BOXLESS_CAPTION, caption_state)

    def unexpected_native_caption(*_):
        pytest.fail("Expected the DOM alone to decide whether the caption is visible and exact")

    unpainted = caption_state in ("hidden", "transparent", "transparent-span", "fill-transparent", "clipped")
    native_caption = None if caption_state == "hidden" else unexpected_native_caption
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_caption=native_caption)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        if caption_state == "visible":
            with pytest.raises(ContractSourceError, match="только выделенных"):
                for _ in range(50):
                    _step(lease, steps)
        elif unpainted:
            for _ in range(30):
                _step(lease, steps)
            assert page.locator("#fixture-output").count() == 1
            assert lease.export_dialog_pending()
        else:
            with pytest.raises(ContractSourceError, match="вне подтверждённого"):
                for _ in range(30):
                    _step(lease, steps)

    if caption_state == "visible":
        lease.restore()
        lease.verify_origin()
        assert page.evaluate("fixtureExportActions") == ["format", "all", "cancel"]
    else:
        monkeypatch.setattr(browser, "_RESTORE_SECONDS", 0)
        with pytest.raises(ContractSourceError):
            lease.restore()
        assert page.evaluate("fixtureExportActions") == []


def test_visible_boxless_caption_exports_both_lists_and_restores_home(gamma_page):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список"})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_BOXLESS_CAPTION, "visible")
    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL)
    source = browser._ContractPage(page, _BASE, _URL)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps, pytest.raises(StopIteration) as finished:
        for _ in range(1000):
            _step(lease, steps)

    lease.restore()
    lease.verify_origin()
    assert finished.value.value.statuses.witness.row_count == 3
    assert finished.value.value.contracts.witness.row_count == 1
    assert page.evaluate("fixtureExportActions") == ["format", "all", "submit", "format", "all", "submit"]
    assert page.evaluate("fixtureTrustedExportInputs") == []
    assert page.locator("#modalSurface").count() == 0
    assert page.locator("#openedCell_cmd_HOME").evaluate("node => node.classList.contains('select')")


@pytest.mark.parametrize("proof", [True, False])
def test_late_caption_proof_permits_only_restoring_owned_dialog(gamma_page, monkeypatch, caplog, proof):
    page = gamma_page
    page.evaluate(_DIALOG, {"onlySelected": False, "caption": "Вывести список",
                            "layout": {"selector": "#fixture-output .toplineBox",
                                       "property": "visibility", "value": "hidden"}})
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_CSS_ONLY_CAPTION)
    clock = SimpleNamespace(now=0.0)
    probes = []

    def observe(*subject):
        probes.append(subject)
        yield
        return proof

    lease = browser.preserve_contract_form(page, base=_BASE, url=_URL, native_caption=observe)
    source = browser._ContractPage(page, _BASE, _URL)
    with caplog.at_level("INFO", logger=browser.__name__), closing(source.collect_lists(diagnostic_grid=True)) as steps:
        for _ in range(40):
            _step(lease, steps)
            if page.locator("#fixture-output").count():
                break
        else:
            pytest.fail("Expected the owned dialog to open")
        with monkeypatch.context() as patch:
            patch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: clock.now))
            _step(lease, steps)
            assert probes == []
            page.locator("#fixture-output .toplineBox").evaluate("node => node.style.visibility = ''")
            clock.now += browser._FORM_SECONDS + 1
            with pytest.raises(ContractSourceError, match="окно выбора формата"):
                for _ in range(5):
                    _step(lease, steps)

    assert probes == [(_BASE, "statuses", "form12_Список", "form50",
                       "openedCell_cmd_00000000-0000-0000-0000-000000000003")]
    assert "native caption probe started" in caplog.text
    assert f"native caption probe {'confirmed' if proof else 'unconfirmed'}" in caplog.text
    assert page.evaluate("fixtureExportActions") == []
    if proof:
        lease.restore()
        lease.verify_origin()
        assert page.evaluate("fixtureExportActions") == ["cancel"]
    else:
        monkeypatch.setattr(browser, "_RESTORE_SECONDS", 0)
        with pytest.raises(ContractSourceError):
            lease.restore()
        assert page.evaluate("fixtureExportActions") == []
