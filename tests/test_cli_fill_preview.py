import asyncio
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_service import stored_draft
from test_supplier_pdf import ORDER, supplier_order_bytes
from typer.testing import CliRunner

from zakaz import cli, one_c_worker
from zakaz.config import Settings
from zakaz.service import DraftService
from zakaz.supplier_pdf import _parse_pages


@pytest.fixture
def preview(tmp_path, monkeypatch):
    db = tmp_path / "drafts.db"
    settings = Settings(
        _env_file=None, database_url=f"sqlite+aiosqlite:///{db}", storage_dir=tmp_path / "files",
        admin_id=100, initial_worker_ids="200", one_c_profile_dir=tmp_path / "pilot-profile",
        one_c_helpers_dir=tmp_path / "helpers", one_c_url="https://example.invalid/test",
    )

    async def seed():
        service = DraftService(settings)
        try:
            await service.initialize()
            _, _, record = await stored_draft(service)
            return record
        finally:
            await service.close()

    record = asyncio.run(seed())
    browser = Mock(spec=one_c_worker._BrowserSession)
    factory = Mock(return_value=browser)
    monkeypatch.setattr(one_c_worker, "_BrowserSession", factory)
    monkeypatch.setattr(cli, "Settings", lambda: settings)
    return SimpleNamespace(settings=settings, record=record, browser=browser, factory=factory, db=db)


def invoke(preview, *, user=200, version=1, answers="\n"):
    return CliRunner().invoke(cli.app, [
        "one-c", "fill-preview", str(user), preview.record.id, str(version),
    ], input=answers)


def test_supplier_pdf_never_opens_or_closes_1c_before_supplier_setup(preview):
    async def seed_pdf():
        service = DraftService(preview.settings)
        try:
            batch = await service.create_batch(200)
            page = await service.add_page(200, batch.id, supplier_order_bytes())
            return await service.save_draft(200, batch.id, preview.record.content, [page.id])
        finally:
            await service.close()

    preview.record = asyncio.run(seed_pdf())
    with sqlite3.connect(preview.db) as db:
        db.execute("UPDATE drafts SET content=json_remove(content, '$.ocr_engine') WHERE id=?",
                   (preview.record.id,))
    result = invoke(preview)
    assert result.exit_code == 1 and "нужно настроить контрагента" in result.output
    preview.factory.assert_not_called()


def test_fill_preview_uses_configured_profile_and_keeps_form_for_inspection(preview, monkeypatch):
    from zakaz import one_c_fill_form

    threads = []
    preview.browser.start.side_effect = lambda: threads.append(threading.get_ident())
    preview.browser.close.side_effect = lambda: threads.append(threading.get_ident())

    def fill(browser, plan):
        assert browser is preview.browser
        threads.append(threading.get_ident())
        return SimpleNamespace(filled=("Пробег",), pending=("Работа 1",))

    monkeypatch.setattr(one_c_fill_form, "fill_new_form", fill)
    result = invoke(preview)
    assert result.exit_code == 0, result.output
    preview.factory.assert_called_once_with(preview.settings.one_c_profile_dir,
                                            preview.settings.one_c_helpers_dir,
                                            preview.settings.one_c_url)
    assert len(threads) == 3 and len(set(threads)) == 1
    assert "Осмотрите новую форму" in result.output and "Требует проверки: Работа 1" in result.output
    assert preview.record.content.plate not in result.output


def test_demo_service_cli_sends_zero_form_and_reports_expected_total(preview, monkeypatch):
    from zakaz import one_c_fill_form

    async def seed_pdf():
        service = DraftService(preview.settings)
        try:
            batch = await service.create_batch(200)
            page = await service.add_page(200, batch.id, supplier_order_bytes())
            return await service.save_draft(200, batch.id, _parse_pages([ORDER], page.id), [page.id])
        finally:
            await service.close()

    preview.record = asyncio.run(seed_pdf())
    fill = Mock(return_value=SimpleNamespace(filled=(), pending=()))
    monkeypatch.setattr(one_c_fill_form, "fill_new_form", fill)
    result = invoke(preview)
    assert result.exit_code == 0, result.output
    _, plan = fill.call_args.args
    assert plan.works == plan.materials == plan.supplier_materials == ()
    assert plan.payable_total == 0 and preview.record.content.total == 235
    assert "СТО «ДЕМОСЕРВИС», ожидаемый итог в 1С — 0 ₽" in result.output


@pytest.mark.parametrize(("user", "version", "error"), [(100, 1, "Нет доступа"), (200, 2, "Версия"),
                                                         (999, 1, "Нет доступа")])
def test_fill_preview_refuses_unauthorized_or_stale_before_start(preview, user, version, error):
    result = invoke(preview, user=user, version=version)
    assert result.exit_code == 1 and error.casefold() in result.output.casefold()
    preview.factory.assert_not_called()


def test_fill_preview_checks_version_again_after_login(preview, monkeypatch):
    from zakaz import one_c_fill_form

    def sign_in_needed():
        with sqlite3.connect(preview.db) as connection:
            connection.execute("UPDATE drafts SET version=2 WHERE id=?", (preview.record.id,))
        raise one_c_worker.OneCUnavailableError("Войдите в 1С")

    preview.browser._page.side_effect = sign_in_needed
    fill = Mock()
    monkeypatch.setattr(one_c_fill_form, "fill_new_form", fill)
    result = invoke(preview)
    assert result.exit_code == 1 and "Актуальная версия: 2" in result.output
    assert "Войдите в 1С" in result.output
    fill.assert_not_called()
    preview.browser.close.assert_called_once()


def test_fill_preview_closes_window_if_access_revoked_during_fill(preview, monkeypatch):
    from zakaz import one_c_fill_form

    def fill(browser, plan):
        with sqlite3.connect(preview.db) as connection:
            connection.execute("UPDATE users SET active=0 WHERE telegram_id=200")
        return SimpleNamespace(filled=("Пробег",), pending=())

    monkeypatch.setattr(one_c_fill_form, "fill_new_form", fill)
    result = invoke(preview)
    assert result.exit_code == 1 and "Нет доступа" in result.output
    assert "Заполнено" not in result.output and "Осмотрите" not in result.output
    preview.browser.close.assert_called_once()
