import asyncio
import logging
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zakaz import one_c_list, one_c_pdf
from zakaz.one_c_search import OrderCandidate, OrderChoices
from zakaz.one_c_worker import (
    OneCReadError,
    OneCReadWorker,
    OneCUnavailableError,
    _BrowserSession,
    _OrderFormLoading,
)
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument

ORDER = OrderCandidate("TEST1234567", "21.12.2026 10:11:12", "Т321ТТ00")
ERROR_DETAIL = "private document details from the browser"


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    browser = _BrowserSession(tmp_path, tmp_path, "https://example.invalid")
    snapshot = OneCSnapshot(document=SnapshotDocument(number=ORDER.number, date=ORDER.date),
                            vehicle_display=ORDER.plate, plate=ORDER.plate)
    actions = SimpleNamespace(
        prepare=Mock(side_effect=lambda *_, **_options: nullcontext()),
        search=Mock(return_value=OrderChoices((ORDER,), True)),
        open=Mock(),
        read=Mock(return_value=snapshot),
        print=Mock(return_value=b"confirmed fixture"),
    )
    monkeypatch.setattr(browser, "_background_order_tab", actions.prepare)
    monkeypatch.setattr(browser, "_page", lambda: object())
    monkeypatch.setattr(browser, "launcher", object(), raising=False)
    monkeypatch.setattr(one_c_list, "find_orders", actions.search)
    monkeypatch.setattr(one_c_list, "open_order", actions.open)
    monkeypatch.setattr(browser, "read_current", actions.read)
    monkeypatch.setattr(one_c_pdf, "export_history_pdf", actions.print)
    return browser, actions


@pytest.mark.parametrize(("action", "stage", "error_class"), [
    ("prepare", "tab_prepare", OneCReadError),
    ("search", "order_search", TimeoutError),
    ("search", "order_search", OneCReadError),
    ("open", "order_open", TimeoutError),
    ("read", "order_read", OneCReadError),
])
def test_prefetch_logs_only_stage_and_type_then_propagates_original_error(
    workflow, caplog, action, stage, error_class,
):
    browser, actions = workflow
    error = error_class(ERROR_DETAIL)
    failing = getattr(actions, action)
    failing.side_effect = error

    with caplog.at_level(logging.INFO), pytest.raises(error_class) as caught:
        browser.prefetch_history_order(ORDER.plate, ORDER, Event())

    assert caught.value is error
    assert f"1C prefetch PDF failed at {stage} ({error_class.__name__})" in caplog.messages
    assert all(value not in caplog.text for value in (ORDER.number, ORDER.plate, ORDER.date, ERROR_DETAIL))
    failing.assert_called_once()
    actions.print.assert_not_called()


def test_incomplete_list_logs_check_without_opening_order(workflow, caplog):
    browser, actions = workflow
    actions.search.return_value = OrderChoices((), False)

    with caplog.at_level(logging.INFO), pytest.raises(OneCReadError, match="полный список"):
        browser.prefetch_history_order(ORDER.plate, ORDER, Event())

    assert "1C prefetch PDF failed at order_list_check (OneCReadError)" in caplog.messages
    assert "полный список" not in caplog.text
    actions.open.assert_not_called()


@pytest.mark.parametrize("after_open", [False, True])
def test_prefetch_only_looks_for_a_card_after_an_open_was_attempted(tmp_path, monkeypatch, caplog, after_open):
    browser = _BrowserSession(tmp_path, tmp_path, "https://example.invalid")
    monkeypatch.setattr(browser, "_page", lambda: SimpleNamespace(frames=[]))
    monkeypatch.setattr(browser, "launcher", object(), raising=False)
    find_form = Mock(side_effect=_OrderFormLoading(ERROR_DETAIL))
    monkeypatch.setattr(browser, "_page_and_form", find_form)
    error = OneCReadError(ERROR_DETAIL)
    monkeypatch.setattr(one_c_list, "find_orders", Mock(return_value=OrderChoices((ORDER,), after_open)))
    open_order = Mock(side_effect=error)
    monkeypatch.setattr(one_c_list, "open_order", open_order)

    with caplog.at_level(logging.INFO), pytest.raises(OneCReadError) as caught:
        browser.prefetch_history_order(ORDER.plate, ORDER, Event())

    if after_open:
        assert caught.value is error
        find_form.assert_called_once()
        open_order.assert_called_once()
        assert "1C prefetch tab cleanup unavailable (_OrderFormLoading)" in caplog.messages
    else:
        find_form.assert_not_called()
        open_order.assert_not_called()
        assert caplog.messages == ["1C prefetch PDF failed at order_list_check (OneCReadError)"]


@pytest.mark.parametrize("error", [None, TimeoutError(ERROR_DETAIL)])
def test_missing_print_is_logged_without_changing_result(workflow, caplog, error):
    browser, actions = workflow
    actions.print.return_value = None
    actions.print.side_effect = error

    with caplog.at_level(logging.INFO):
        result = browser.prefetch_history_order(ORDER.plate, ORDER, Event())

    reason = type(error).__name__ if error is not None else "no_pdf"
    assert f"1C prefetch PDF failed at print ({reason})" in caplog.messages
    assert all(value not in caplog.text for value in (ORDER.number, ORDER.plate, ORDER.date, ERROR_DETAIL))
    assert result.snapshot is actions.read.return_value
    assert result.pdf is None
    actions.open.assert_called_once()
    actions.print.assert_called_once()


@pytest.mark.parametrize("saved_order", [False, True])
def test_manual_and_saved_pdf_keep_existing_print_diagnostics(workflow, monkeypatch, caplog, saved_order):
    browser, actions = workflow
    monkeypatch.setattr(browser, "_close_reactivated_saved_order", lambda *_: False)
    actions.print.side_effect = TimeoutError(ERROR_DETAIL)

    with caplog.at_level(logging.INFO):
        result = browser.read_history_order_with_pdf(ORDER.plate, ORDER, Event(), saved_order=saved_order)

    assert result.pdf is None
    assert caplog.messages == ["1C history PDF export failed (TimeoutError)"]


def test_successful_prefetch_does_not_log_a_failure(workflow, caplog):
    browser, actions = workflow

    with caplog.at_level(logging.INFO):
        result = browser.prefetch_history_order(ORDER.plate, ORDER, Event())

    assert result.pdf == actions.print.return_value
    assert not caplog.messages


@pytest.mark.asyncio
@pytest.mark.parametrize(("prefetch", "already_cancelled", "logs_timeout"), [
    (True, False, True),
    (False, False, False),
    (True, True, False),
])
async def test_worker_deadline_logs_only_active_prefetch(
    tmp_path, monkeypatch, caplog, prefetch, already_cancelled, logs_timeout,
):
    worker = OneCReadWorker(tmp_path, tmp_path, "https://example.invalid", _history_timeout=0)
    monkeypatch.setattr(worker, "start", AsyncMock())
    enqueue = worker._jobs.put_nowait

    def enqueue_job(job):
        if already_cancelled:
            job.cancelled.set()
        enqueue(job)

    monkeypatch.setattr(worker._jobs, "put_nowait", enqueue_job)
    request = worker.prefetch_history_order if prefetch else worker.history_order_with_pdf
    with caplog.at_level(logging.INFO), pytest.raises(OneCUnavailableError, match="не ответила вовремя"):
        await request(ORDER)

    expected = ["1C prefetch PDF failed at worker_wait (TimeoutError)"] if logs_timeout else []
    assert caplog.messages == expected
    job = worker._jobs.get_nowait()
    assert job.cancelled.is_set() and job.result.cancelled()


@pytest.mark.asyncio
async def test_cancelled_prefetch_wait_is_not_logged_as_timeout(tmp_path, monkeypatch, caplog):
    worker = OneCReadWorker(tmp_path, tmp_path, "https://example.invalid")
    monkeypatch.setattr(worker, "start", AsyncMock())

    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(worker.prefetch_history_order(ORDER))
        await asyncio.sleep(0)
        job = worker._jobs.get_nowait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert not caplog.messages
    assert job.cancelled.is_set() and job.result.cancelled()
