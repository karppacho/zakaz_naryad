"""Commit a reply to the exact version of a photographed maintenance order."""

from dataclasses import dataclass, replace
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import delete, or_, select

from zakaz.catalog_store import read_material_source
from zakaz.oil_stock import OIL_CHOICES, oil_kind_conflicts, resolve_oil_product
from zakaz.oil_store import (
    OilSpec,
    PhotoVehicleRequired,
    lookup_oil,
    model_key,
    normalize_fleet_vehicle,
    oil_confirmation_scope,
    order_oil_options,
    order_oil_scope,
    photo_vehicle_needs_confirmation,
    remember_model_oil,
    remember_oil,
    remember_stock_oil,
    requires_catalog_oil,
)
from zakaz.service import ConflictError
from zakaz.service_oils import (
    apply_oil_answer,
    apply_service_oils,
    multiple_service_operations,
    pending_oils,
)
from zakaz.storage import FillJobRow, OilPromptRow


@dataclass(frozen=True)
class OilReply:
    message_id: int
    spec: OilSpec | None
    litres: Decimal | None = None


class OilVehicleRequired(ValueError):
    pass


class OilConfirmationError(ValueError):
    pass


def oil_signature(spec: OilSpec | None, scope: str | None = None):
    if spec is None and scope is None:
        return None
    value = f"{spec.name.strip().casefold()}\n{spec.litres.normalize():f}" if spec else ""
    if spec and spec.catalog_id:
        value += f"\n{spec.catalog_id}\n{spec.article or ''}"
    if spec and spec.evidence_date:
        value += f"\n{spec.evidence_date.isoformat()}"
    if scope:
        value += f"\n{scope}"
    return sha256(value.encode()).hexdigest()


async def oil_prompt_for_reply(session, owner, message_id, *, locked=False):
    query = select(OilPromptRow).where(OilPromptRow.owner_id == owner, or_(
        OilPromptRow.volume_message_id == message_id,
        OilPromptRow.oil_selection.is_(None) & (OilPromptRow.message_id == message_id),
    ))
    return await session.scalar(query.with_for_update() if locked else query)


async def prepare_oil_update(session, row, original, owner, reply: OilReply | None, catalog_path):
    if not (row.attachment_media_type or "").startswith("image/"):
        raise ConflictError("Этот вопрос относился к заказу с фотографии")
    submitted = await session.scalar(select(FillJobRow.id).where(
        FillJobRow.draft_id == row.id, FillJobRow.version == row.version).limit(1))
    if row.reviewed_version == row.version or submitted:
        raise ConflictError("Эта версия заказа уже подтверждена")
    content = await normalize_fleet_vehicle(session, original.model_copy(deep=True), photo=True)
    catalog = None
    if requires_catalog_oil(content):
        stored = await read_material_source(session, catalog_path)
        catalog = stored.snapshot if stored else None
    if reply is not None:
        prompt = await oil_prompt_for_reply(session, owner, reply.message_id, locked=True)
        if (prompt is None or prompt.draft_id != row.id or prompt.version != row.version
                or prompt.kind not in pending_oils(original)):
            raise ConflictError("Вопрос об этом масле уже закрыт")
        if photo_vehicle_needs_confirmation(content):
            raise PhotoVehicleRequired()
        kind = prompt.kind
        # A question asked with a different model needs to be issued again for the actual vehicle.
        if model_key(content.model) == model_key(original.model):
            # A different draft for this vehicle may have supplied the norm since we asked.
            _, current = await order_oil_options(session, content, kind, catalog)
            scope = await oil_confirmation_scope(session, content, kind)
            if oil_signature(current, scope) == prompt.expected_oil:
                spec = reply.spec
                if prompt.oil_selection is not None:
                    choice = OIL_CHOICES[kind].get(prompt.oil_selection)
                    if not choice or not requires_catalog_oil(content) or reply.litres is None or spec is not None:
                        raise OilConfirmationError("Ответьте объёмом на вопрос о выбранном масле.")
                    spec = OilSpec(choice.name, reply.litres)
                if spec is None:
                    if not current or not current.catalog_id or multiple_service_operations(content, kind):
                        raise OilConfirmationError("Укажите конкретное масло со склада и фактический объём в литрах.")
                    spec = current
                if not requires_catalog_oil(content):
                    confirmed = await _apply_reply(session, content, kind, current, spec)
                else:
                    confirmed = await _apply_stock_reply(session, row.id, owner, content, kind, spec, catalog,
                                                         from_choice=prompt.oil_selection is not None)
                if confirmed and not multiple_service_operations(content, kind):
                    await remember_model_oil(session, content, kind, confirmed, owner=owner, draft_id=row.id)
        await session.execute(delete(OilPromptRow).where(
            OilPromptRow.draft_id == row.id, OilPromptRow.owner_id == owner,
            OilPromptRow.version == row.version))
    await apply_service_oils(session, content, catalog=catalog)
    return content


async def _apply_reply(session, content, kind, current, spec):
    if oil_kind_conflicts(kind, spec.name):
        raise OilConfirmationError("Укажите масло для КПП" if kind == "gearbox" else "Укажите моторное масло для ДВС")
    confirming_discrepancy = current is not None
    if current is None and not await remember_oil(session, content, kind, spec):
        current = await lookup_oil(session, content, kind)
        if current is None:
            raise OilVehicleRequired("Не удалось однозначно определить машину. Уточните госномер или VIN "
                                     "в редакторе заказа, затем ответьте на вопрос о масле.")
    # A reply to an explicitly displayed discrepancy preserves the old per-vehicle answer.
    if current is None or confirming_discrepancy or current == spec:
        try:
            apply_oil_answer(content, kind, spec)
        except ValueError as exc:
            raise OilConfirmationError(str(exc)) from exc
        return spec
    return None


async def _apply_stock_reply(session, draft_id, owner, content, kind, spec, catalog, *, from_choice=False):
    scope = await order_oil_scope(session, content, kind)
    if scope is None:
        raise OilVehicleRequired("Сверьте карточку машины или VIN в черновике, затем ответьте на вопрос о масле.")
    product = resolve_oil_product(catalog, kind, spec)
    if product is None:
        if from_choice:
            raise OilConfirmationError("Выбранная позиция больше не найдена однозначно. Нажмите «Отмена» "
                                       "и откройте заказ снова.")
        raise OilConfirmationError("Укажите полное название складского масла или его артикул и объём в литрах.")
    product = replace(product, vehicle_scope=scope)
    try:
        apply_oil_answer(content, kind, product)
    except ValueError as exc:
        raise OilConfirmationError(str(exc)) from exc
    if not multiple_service_operations(content, kind):
        await remember_stock_oil(session, content, kind, product, owner=owner, draft_id=draft_id)
    return product
