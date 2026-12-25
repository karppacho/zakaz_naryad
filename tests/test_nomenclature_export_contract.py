from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError


@pytest.mark.parametrize("base, columns", [("Beta", ()), ("Gamma", ()), ("Alpha", ("Код",))])
def test_nomenclature_rejects_other_bases_and_order_column_parameters(base, columns):
    check_source = Mock()
    with pytest.raises(ContractSourceError):
        browser.export_native_text(
            None, base=base, title="Номенклатура", prefix="form5", check_source=check_source,
            validate=lambda value: value, cancelled=Event(), selected_columns=columns,
        )
    check_source.assert_not_called()


@pytest.mark.parametrize("prefer_excel", [False, True])
def test_nomenclature_binds_native_export_and_only_opts_in_to_excel(monkeypatch, prefer_excel):
    page = Mock()
    lease = Mock()
    acquire = Mock(return_value=lease)
    check_source = Mock()
    monkeypatch.setattr(browser, "preserve_contract_form", acquire)

    def download(target, kind, *, validate, recheck):
        assert target == "excel-target"
        assert kind == "nomenclature"
        yield from recheck()
        return validate(b"synthetic workbook").result()

    def export(kind, title, prefix, *, validate, check_source, export_origin, download_excel,
               selected_columns, column_headers):
        assert (kind, title, prefix) == ("nomenclature", "Номенклатура", "form5")
        assert export_origin and not selected_columns and not column_headers
        check_source()
        if prefer_excel:
            return (yield from download_excel("excel-target"))
        assert download_excel is None
        yield
        return validate("synthetic TSV", None).result()

    monkeypatch.setattr(
        browser, "_ContractPage",
        lambda *_: SimpleNamespace(_export=export, _download_directory_excel=download),
    )
    result = browser.export_native_text(
        page, base="Alpha", title="Номенклатура", prefix="form5", check_source=check_source,
        validate=lambda text: ("text", text), validate_excel=(lambda data: ("excel", data)) if prefer_excel else None,
        cancelled=Event(),
    )

    assert result == (("excel", b"synthetic workbook") if prefer_excel else ("text", "synthetic TSV"))
    assert acquire.call_args.kwargs["export_origin"] == ("Номенклатура", "form5")
    assert check_source.call_count == (4 if prefer_excel else 3)
    lease.restore.assert_called_once_with()
    lease.verify_origin.assert_called_once_with()


@pytest.mark.parametrize("prefer_excel, state, expected_excel", [
    (False, "ready", False), (True, "ready", True), (True, "absent", False),
])
def test_nomenclature_uses_owned_menu_without_vehicle_sections(
    monkeypatch, prefer_excel, state, expected_excel,
):
    prefix = "form5"
    text_item, excel_item, popup, more = Mock(), Mock(), Mock(), Mock()
    text_item.count.return_value = excel_item.count.return_value = popup.count.return_value = 1
    popup.evaluate.return_value = state
    popup.locator.return_value.filter.return_value = excel_item
    more.evaluate.return_value = "confirmed"
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=iter(range(3)).__next__))

    def await_target(probe, *_args, **_kwargs):
        for _ in range(2):
            yield
            result = probe()
            if result is not None:
                return result
        pytest.fail("Confirmed menu did not produce its expected command")

    page = Mock()
    page.locator.return_value = popup
    source = SimpleNamespace(page=page, _await=await_target)
    steps = browser._ContractPage._directory_menu_item(
        source, "nomenclature", prefix, more, lambda: text_item, Mock(), Mock(), prefer_excel=prefer_excel,
    )
    with pytest.raises(StopIteration) as finished:
        while True:
            next(steps)

    selected = finished.value.value
    if expected_excel:
        assert isinstance(selected, browser._DirectoryExcelCommand)
        assert selected.target is excel_item
    else:
        assert selected is text_item
    assert more.evaluate.call_args.args[0] == browser._NOMENCLATURE_MENU
    assert browser._NOMENCLATURE_MENU != browser._FLEET_MENU
    if not prefer_excel:
        popup.evaluate.assert_not_called()
