import asyncio
from decimal import Decimal

import pytest
from test_service import image_bytes, service  # noqa: F401

from zakaz.bot import edit_draft
from zakaz.domain import Draft, WorkLine
from zakaz.one_c_fill import prepare_fill
from zakaz.service import ConflictError, PermissionDenied


def source():
    return Draft(source_number="test", plate="А123ВС001", mileage=1000, total=700,
                 works=[WorkLine(name="Работа правая", quantity=1, price=500, amount=500),
                        WorkLine(name="Совмещённая работа", quantity=1, price=200, amount=200)])


async def upload(svc, *, doc=None, color="white", owner=200):
    batch = await svc.create_batch(owner)
    page = await svc.add_page(owner, batch.id, image_bytes(color))
    return await svc.save_draft(owner, batch.id, doc or source(), [page.id])


async def test_confirm_repeat_reorder_and_old_card(service):  # noqa: F811
    first = await upload(service)
    older_copy = await upload(service)
    reviewed = await service.confirm_work_decisions(200, first.id, 1, {
        0: ("ТОЧНАЯ РАБОТА", False), 1: ("ТОЧНАЯ БЕСПЛАТНАЯ РАБОТА", True)})
    assert reviewed.version == 2
    assert reviewed.content.works[0].name == source().works[0].name
    assert reviewed.content.total == 700 and reviewed.content.payable_total == 500
    plan = prepare_fill(reviewed.content)
    assert [(w.name, w.price, w.amount) for w in plan.works] == [
        ("ТОЧНАЯ РАБОТА", 500, 500), ("ТОЧНАЯ БЕСПЛАТНАЯ РАБОТА", 0, 0)]
    old = await service.get_draft(200, older_copy.id)
    assert old.content.payable_total == 500 and old.content.works[0].one_c_name == "ТОЧНАЯ РАБОТА"
    reordered = source()
    reordered.works.reverse()
    reordered.works[0].name = "  СОВМЕЩЕННАЯ  работа "
    repeated = await upload(service, doc=reordered)
    assert repeated.content.works[0].included_in_other_work
    assert repeated.content.works[0].one_c_name == "ТОЧНАЯ БЕСПЛАТНАЯ РАБОТА"
    assert repeated.content.payable_total == 500


async def test_scope_duplicate_identity_and_changed_inputs(service):  # noqa: F811
    first = await upload(service)
    await service.confirm_work_decisions(200, first.id, 1, {0: ("ИМЯ", False), 1: (None, True)})
    changed = source()
    changed.works[0].name = "Работа левая"
    changed.works[1].price = changed.works[1].amount = Decimal(201)
    duplicate = source()
    duplicate.works.append(duplicate.works[0].model_copy())
    dup = await upload(service, doc=duplicate)
    assert not dup.content.works[0].one_c_name and not dup.content.works[2].one_c_name
    with pytest.raises(ValueError, match="однозначно"):
        await service.confirm_work_decisions(200, dup.id, 1, {2: ("ИМЯ", False)})
    for record in [await upload(service, color="black"), await upload(service, owner=300),
                   await upload(service, doc=changed)]:
        assert not any(w.one_c_name or w.included_in_other_work for w in record.content.works)
    with pytest.raises(PermissionDenied):
        await service.confirm_work_decisions(300, first.id, 2, {0: ("ДРУГАЯ", False)})
    pending = prepare_fill((await service.get_draft(200, first.id)).content)
    assert pending.payable_total == 500 and len(pending.works) == 1
    assert any("включённой работы" in text for text in pending.source_warnings)


async def test_financial_edit_stale_version_and_stale_decision(service):  # noqa: F811
    old = await upload(service)
    confirmed = await service.confirm_work_decisions(200, old.id, 1, {1: ("РАБОТА", True)})
    repeat = await upload(service)
    edited = edit_draft(repeat.content, "work.2.price", "отдельно")
    result = await service.replace_draft(200, repeat.id, 1, edited)
    assert result.content.payable_total == 700
    assert (await upload(service)).content.payable_total == 700
    with pytest.raises(ConflictError):
        await service.replace_draft(200, repeat.id, 1, edited)
    with pytest.raises(ConflictError):
        await service.replace_draft(200, old.id, confirmed.version, confirmed.content)
    reread = await service.get_draft(200, old.id)
    assert not reread.content.works[1].included_in_other_work


async def test_decisions_commit_atomically(service):  # noqa: F811
    old = await upload(service)
    with pytest.raises(ValueError):
        await service.confirm_work_decisions(200, old.id, 1, {0: ("РАБОТА", False), 1: ("", True)})
    assert not (await upload(service)).content.works[0].one_c_name
    results = await asyncio.gather(
        service.confirm_work_decisions(200, old.id, 1, {0: ("ПЕРВОЕ", False)}),
        service.confirm_work_decisions(200, old.id, 1, {0: ("ВТОРОЕ", False)}), return_exceptions=True)
    assert sum(isinstance(x, ConflictError) for x in results) == 1


async def test_changed_work_no_longer_inherits_confirmation(service):  # noqa: F811
    old = await upload(service)
    confirmed = await service.confirm_work_decisions(200, old.id, 1, {1: ("РАБОТА", True)})
    changed = confirmed.content.model_copy(deep=True)
    changed.works[1].name = "Другая операция"
    result = await service.replace_draft(200, old.id, 2, changed)
    assert result.content.payable_total == 700
    assert not result.content.works[1].one_c_name
    assert (await upload(service, doc=changed)).content.works[1].one_c_name is None


async def test_collaborator_can_override_one_draft_only(service):  # noqa: F811
    old = await upload(service)
    await service.confirm_work_decisions(200, old.id, 1, {1: ("РАБОТА", True)})
    repeat = await upload(service)
    edited = edit_draft(repeat.content, "work.2.price", "отдельно")
    await service.replace_draft(300, repeat.id, 1, edited)
    current = await service.get_draft(200, repeat.id)
    assert current.content.payable_total == 700
    edited = current.content.model_copy(update={"mileage": 1500})
    await service.replace_draft(200, repeat.id, 2, edited)
    assert (await service.get_draft(200, repeat.id)).content.payable_total == 700
    assert (await upload(service)).content.payable_total == 500


async def test_sibling_version_and_review_invalidated_atomically(service):  # noqa: F811
    a = await upload(service)
    b = await upload(service)
    other_image = await upload(service, color="black")
    other_owner = await upload(service, owner=300)
    await service.review_draft(200, b.id, 1)
    before = await service.get_draft(200, b.id)
    assert before.content.payable_total == 700 and before.reviewed_version == 1
    await service.confirm_work_decisions(200, a.id, 1, {1: (None, True)})
    for operation in (service.review_draft(200, b.id, 1),
                      service.confirm_work_decisions(200, b.id, 1, {1: (None, False)}),
                      service.replace_draft(200, b.id, 1, before.content)):
        with pytest.raises(ConflictError):
            await operation
    current = await service.get_draft(200, b.id)
    assert (current.content.payable_total, current.version, current.reviewed_version) == (500, 2, None)
    assert (await service.get_draft(200, other_image.id)).version == 1
    assert (await service.get_draft(300, other_owner.id)).version == 1
    approved = await service.review_draft(200, b.id, 2)
    assert approved.reviewed_version == 2
