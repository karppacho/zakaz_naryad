from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zakaz.bot import edit_draft
from zakaz.domain import Draft, validate_draft
from zakaz.fill_status_messages import FillStatusMessages
from zakaz.one_c_worker import OneCReadError
from zakaz.order_route_history import check_history
from zakaz.photo_reading import PhotoHeaderReading, PhotoMileageBasis, PhotoMileageConfirmation


@pytest.fixture
def photo_draft():
    return Draft(
        source_date=date(2026, 12, 25),
        plate="А123ВС797",
        mileage=78,
        photo_header_first=PhotoHeaderReading(
            vehicle_line_as_printed=None, plate=None, vin=None, mileage=None, uncertain_positions=[],
        ),
        photo_mileage_basis=PhotoMileageBasis(date=date(2026, 12, 24), mileage=80_000, order_number="previous"),
    )


@pytest.fixture
def mileage_answer():
    resume = AsyncMock(return_value=None)
    controller = SimpleNamespace(
        _role=AsyncMock(return_value="worker"),
        test_save_available=True,
        _fill_store=Mock(return_value=SimpleNamespace(resume_with_mileage=resume)),
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=1),
        reply_to_message=SimpleNamespace(message_id=2),
        text=None,
        bot=SimpleNamespace(send_message=AsyncMock()),
    )
    return FillStatusMessages(controller), message, resume


@pytest.mark.parametrize("separator", [" ", "\u00a0", "\u202f"])
def test_grouped_mileage_is_not_an_explanation(photo_draft, separator):
    edited = edit_draft(photo_draft, "mileage", f"78{separator}469")

    assert edited.mileage == 78_469
    assert edited.photo_mileage_confirmation.reason is None
    assert "mileage_decreased" in {issue.code for issue in validate_draft(edited)}


@pytest.mark.parametrize("value", ["78 469", "78\u00a0469", "78\u202f469", "78469"])
def test_mileage_and_textual_explanation_remain_separate(photo_draft, value):
    edited = edit_draft(photo_draft, "mileage", f"{value} Замена одометра № 01")

    assert edited.mileage == 78_469
    assert edited.photo_mileage_confirmation.reason == "Замена одометра № 01"
    assert "mileage_decreased" not in {issue.code for issue in validate_draft(edited)}


def test_mileage_without_photo_supports_multiple_thousands_groups():
    edited = edit_draft(Draft(), "mileage", " 1 078\u202f469 ")

    assert edited.mileage == 1_078_469
    assert edited.photo_mileage_confirmation is None


@pytest.mark.parametrize("value", ["78 0469", "78\u00a046", "78 46 Замена одометра", "78469 123", "78 469 0042"])
def test_ambiguous_mileage_groups_are_rejected(photo_draft, value):
    with pytest.raises(ValueError):
        edit_draft(photo_draft, "mileage", value)


@pytest.mark.parametrize("reason", ["469", "46 900", "46\u202f900", "+469", "469.0"])
def test_legacy_numeric_explanation_does_not_confirm_a_decrease(photo_draft, reason):
    photo_draft.photo_mileage_confirmation = PhotoMileageConfirmation(
        source_date=photo_draft.source_date,
        plate=photo_draft.plate,
        vin=photo_draft.vin,
        mileage=photo_draft.mileage,
        reason=reason,
        basis=photo_draft.photo_mileage_basis,
    )
    reloaded = Draft.model_validate_json(photo_draft.model_dump_json())

    assert "mileage_decreased" in {issue.code for issue in validate_draft(reloaded, for_write=True)}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["78 469", "78\u00a0469", "78\u202f469"])
async def test_mileage_answer_resumes_job_with_entire_number(mileage_answer, value):
    handler, message, resume = mileage_answer
    message.text = value

    await handler.answer_mileage(message)

    resume.assert_awaited_once_with(1, 2, 78_469)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["78 46", "78 469 Замена одометра"])
async def test_mileage_answer_does_not_resume_for_ambiguous_groups_or_text(mileage_answer, value):
    handler, message, resume = mileage_answer
    message.text = value

    await handler.answer_mileage(message)

    resume.assert_not_awaited()
    message.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_beta_history_rejects_legacy_numeric_explanation(photo_draft, monkeypatch):
    draft = edit_draft(photo_draft, "mileage", "78 Замена одометра")
    draft.order_history_base = "Beta"
    draft.photo_mileage_confirmation.reason = "469"
    plan = SimpleNamespace(
        target_base="Beta", route=None, pdf_mileage_adjustment=None, supplier_pdf=False,
        header=SimpleNamespace(mileage=draft.mileage),
    )
    monkeypatch.setattr("zakaz.order_route_history.beta_basis", AsyncMock(return_value=draft.photo_mileage_basis))

    with pytest.raises(OneCReadError, match="Уточните пробег"):
        await check_history(None, None, plan, draft)
