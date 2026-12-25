"""Exercise register diagnostics without connecting to a browser or 1C."""

import threading
from types import SimpleNamespace

import pytest

from zakaz import one_c_register as register
from zakaz.contract_check_browser import NativeExportRestoreError
from zakaz.contract_check_source import ContractSourceError
from zakaz.one_c_worker import OneCReadError, OneCReadWorker


@pytest.fixture
def reader(monkeypatch):
    source = {"title": "test", "prefix": "form1", "headers": ()}
    monkeypatch.setattr(register, "_list_field", lambda *args, **kwargs: object())
    monkeypatch.setattr(register, "_clear_bot_search", lambda *args: None)
    monkeypatch.setattr(register, "_read_source", lambda *args: source)
    monkeypatch.setattr(register, "_selected_register_columns", lambda source: ())
    monkeypatch.setattr(register, "_scan", lambda *args, **kwargs: source)

    def export(page, *, check_source, validate, **kwargs):
        check_source()
        return validate("synthetic export")

    monkeypatch.setattr(register, "export_native_text", export)
    return SimpleNamespace(frames=()), SimpleNamespace(allowed_url=lambda url: True)


@pytest.mark.parametrize("symbol, stage, error_type, wrapped", [
    ("_list_field", "navigation", OneCReadError, False),
    ("_clear_bot_search", "clear_search", ValueError, False),
    ("_read_source", "source", ContractSourceError, False),
    ("_scan", "source", ContractSourceError, True),
    ("_selected_register_columns", "columns", ContractSourceError, True),
    ("export_native_text", "output", ContractSourceError, True),
    ("export_native_text", "restore", NativeExportRestoreError, True),
    ("_parse_register", "parse", ContractSourceError, True),
    ("_parse_register", "parse", ValueError, False),
])
def test_register_classifies_failure_without_changing_exception_contract(
    reader, monkeypatch, symbol, stage, error_type, wrapped,
):
    error = error_type("test details not for logging")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(register, symbol, fail)
    with pytest.raises(OneCReadError if wrapped else error_type) as caught:
        register.order_register(*reader, threading.Event())

    assert str(caught.value) == str(error)
    if wrapped:
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is error
        assert caught.value.__suppress_context__
    else:
        assert caught.value is error
    assert register.register_failure_stage(caught.value) == stage


def test_register_classifies_foreground_modal_without_navigating(reader, monkeypatch):
    page, launcher = reader
    page.frames = [SimpleNamespace(url="test", locator=lambda _: SimpleNamespace(count=lambda: 1))]
    monkeypatch.setattr(register, "_list_field", lambda *args, **kwargs: pytest.fail("unexpected navigation"))
    with pytest.raises(OneCReadError) as caught:
        register.order_register(page, launcher, threading.Event())
    assert register.register_failure_stage(caught.value) == "modal"


@pytest.mark.parametrize("stage", [None, "test details not for logging", ["navigation"]])
def test_register_diagnostic_only_returns_allowlisted_codes(stage):
    error = OneCReadError("test details not for logging")
    error.register_stage = stage
    assert register.register_failure_stage(error) == "export"


@pytest.mark.parametrize("error_type", [OneCReadError, ValueError])
async def test_worker_preserves_register_stage_without_exposing_raw_errors(
    reader, monkeypatch, tmp_path, caplog, error_type,
):
    error = error_type("test details not for logging")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(register, "_list_field", fail)
    stop = threading.Event()
    backend = SimpleNamespace(
        start=lambda: None,
        pump=lambda: stop.wait(0.005),
        close=stop.set,
        order_register=lambda cancelled: register.order_register(*reader, cancelled),
    )
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: backend)
    caplog.set_level("INFO", logger="zakaz.one_c_worker")
    try:
        await worker.start()
        with pytest.raises(OneCReadError) as caught:
            await worker.order_register(probe=True)
    finally:
        await worker.close()

    assert register.register_failure_stage(caught.value) == "navigation"
    if error_type is OneCReadError:
        assert caught.value is error
    else:
        assert "test details" not in str(caught.value)
    assert "1C operation register failed" not in caplog.text
