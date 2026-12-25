"""Build the exact form the owner will approve, before taking a 1C browser slot."""

import asyncio
import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from zakaz.article_match import normalize_article
from zakaz.catalog import confirmed_material_defaults
from zakaz.catalog_store import read_catalog, read_material_source
from zakaz.domain import validate_draft
from zakaz.draft_card import summary_pages as summary_pages
from zakaz.material_aliases import draft_articles
from zakaz.material_clarification import _next_question
from zakaz.oil_store import refresh_pdf_mileage, requires_catalog_oil
from zakaz.one_c_fill import PLAN, FillPlan, prepare_fill, validate_pdf_payload
from zakaz.one_c_worker import OneCReadError
from zakaz.order_preflight import WorkResolution, resolve_works
from zakaz.service_oils import apply_service_oils, pending_oils, service_oil_kinds

_OIL_CHANGED = "Данные о масле изменились. Откройте черновик и проверьте товар и объём."


async def require_current_oils(session, draft, catalog, *, plan: FillPlan | None = None) -> None:
    if not requires_catalog_oil(draft) or not service_oil_kinds(draft):
        return
    checked = draft.model_copy(deep=True)
    await apply_service_oils(session, checked, catalog=catalog)
    if pending_oils(checked) or checked.materials != draft.materials:
        raise OneCReadError(_OIL_CHANGED)
    if plan is not None:
        expected = {
            index: (row.name, row.article, row.one_c_ref, row.unit, row.quantity)
            for index, row in enumerate(checked.stock_materials)
            if row.source.startswith(("service_oil:", "service_oil_answer:"))
        }
        frozen = [row for row in plan.materials if row.index in expected]
        if (len(frozen) != len(expected) or {
            row.index: (row.name, row.article, row.one_c_ref, row.unit, row.quantity) for row in frozen
        } != expected or any(
            row.catalog_article and normalize_article(row.catalog_article) != normalize_article(row.article or "")
            for row in frozen
        )):
            raise OneCReadError(_OIL_CHANGED)


async def require_current_job_oils(session, draft, job, catalog_path: Path | None) -> None:
    if not requires_catalog_oil(draft) or not service_oil_kinds(draft):
        return
    stored = (await read_material_source(session, catalog_path)
              if catalog_path is not None else await read_catalog(session, "materials"))
    plan = (validate_pdf_payload(draft, job.prepared_plan, job.mode)
            if job.prepared_plan is not None else None)
    await require_current_oils(session, draft, stored.snapshot if stored else None, plan=plan)


def saved_plan(record, job) -> FillPlan | None:
    issues = [issue.message for issue in validate_draft(record.content)
              if issue.code in {"material_quantity_review", "service_oil_missing", "service_oil_model_conflict"}
              or (record.content.is_supplier_pdf and issue.field == "mileage")]
    if issues:
        raise OneCReadError("\n".join(issues))
    if job.prepared_plan is None:
        if record.content.is_supplier_pdf and job.mode == "test_save":
            raise OneCReadError("Для записи PDF нужно подтвердить карточку с итогом 0 ₽ в 1С.")
        return None
    return validate_pdf_payload(record.content, job.prepared_plan, job.mode)


def encode_card(draft_id: str, version: int, plan: FillPlan, test_save: bool, *,
                resume_cancelled_attempt: int | None = None) -> str:
    # Telegram limits callback_data to 64 bytes. Never use a displayed row index as an ID.
    exclude = {} if plan.supplier_pdf else {
        "supplier_pdf": True, "supplier_materials": True,
        "header": {"station"},
        "works": {"__all__": {"list_price", "discount"}},
    }
    if plan.header.material_vehicle_model is None:
        exclude.setdefault("header", set()).add("material_vehicle_model")
    if plan.header.recovered_plate_certificate is None:
        exclude.setdefault("header", set()).add("recovered_plate_certificate")
    if plan.pdf_mileage_adjustment is None:
        exclude["pdf_mileage_adjustment"] = True
    if plan.route is None and plan.target_base == "Alpha":
        exclude.update(route=True, target_base=True)
    body = PLAN.dump_json(plan, exclude=exclude)
    if resume_cancelled_attempt is not None:
        body = b"resume\x00" + resume_cancelled_attempt.to_bytes(4, "big") + body
    digest = hashlib.sha256(body).digest()[:16]
    raw = UUID(draft_id).bytes + version.to_bytes(4, "big") + digest
    return ("ps:" if test_save else "pp:") + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_card(data: str) -> tuple[str, int]:
    raw = base64.b64decode(data[3:], altchars=b"-_", validate=True)
    if len(raw) != 36 or data[:3] not in {"ps:", "pp:"}:
        raise ValueError("Кнопка недоступна")
    return str(UUID(bytes=raw[:16])), int.from_bytes(raw[16:20], "big")


@dataclass
class Preparation:
    works: WorkResolution
    material_question: object | None
    problems: list[str]
    plan: FillPlan


async def prepare_order(service, record, owner: int, *, test_save: bool) -> Preparation:
    oil_problem = None
    async with service.sessions() as session:
        draft = await refresh_pdf_mileage(session, record.content)
        check_oils = requires_catalog_oil(record.content) and service_oil_kinds(record.content)
        materials = (await read_material_source(session, service.settings.catalog_path)
                     if record.content.stock_materials or check_oils else None)
        catalog = materials.snapshot if materials else None
        if check_oils and not pending_oils(record.content):
            try:
                await require_current_oils(session, record.content, catalog)
            except OneCReadError as error:
                oil_problem = str(error)
        aliases = (await service._material_aliases(session, draft_articles(record.content))
                   if record.content.stock_materials else {})
        measured = await asyncio.to_thread(confirmed_material_defaults, draft, catalog, aliases)
        works = await resolve_works(session, measured, record.id, record.version, material_catalog=catalog,
                                    aliases=aliases, material_catalog_complete=bool(materials and materials.complete),
                                    work_rules_path=service.settings.work_rules_path,
                                    suggester=service.work_suggester)
    draft = works.draft
    full = bool(materials and materials.complete)
    question = (await asyncio.to_thread(_next_question, owner, record, catalog, aliases, require_confirmation=not full,
                                        preferred_work=works.pending.index if works.pending else None)
                if catalog else None)
    problems = [issue.message for issue in validate_draft(measured)]
    if oil_problem:
        problems.append(oil_problem)
    for index, material in enumerate(draft.stock_materials):
        if material.source_work is not None and 0 <= material.source_work < len(draft.works):
            if not draft.works[material.source_work].performed:
                continue
        if material.one_c_ref or material.source.startswith("history_required:"):
            continue
        if not catalog:
            problems.append("Загрузите справочник материалов 1С.")
            break
        key = normalize_article(material.article or "")
        if not key:
            name = " ".join(material.name.casefold().split())
            matches = [item for item in catalog.items if " ".join(item.name.casefold().split()) == name]
            if full and name and len(matches) == 1:
                material.name = matches[0].name
                material.article = None
            else:
                problems.append(f"Материал №{index + 1}: укажите артикул в редакторе.")
        elif len(key) > 80:
            problems.append(f"Материал №{index + 1}: проверьте артикул в редакторе.")
    plan = await asyncio.to_thread(prepare_fill, draft, catalog=catalog, aliases=aliases,
                                   exact_work_names=True, test_save=test_save)
    ignored = {"vehicle_unmapped", "work_unmapped", "material_unmapped", "review_required"}
    problems.extend(issue.message for issue in plan.issues if issue.code not in ignored)
    return Preparation(works, question, list(dict.fromkeys(problems)), plan)
