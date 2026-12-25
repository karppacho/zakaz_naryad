"""An operator's work choices apply only to unique lines of the same original image."""
import hashlib
import json
from collections import Counter

from sqlalchemy import select

from zakaz.domain import Draft, WorkLine
from zakaz.repair_reason import format_source_reason
from zakaz.storage import DraftPage, Page, WorkDecisionRow


def work_key(work: WorkLine) -> str | None:
    numbers = (work.quantity, work.price, work.amount)
    if (not work.name.strip() or not work.performed or any(n is None or not n.is_finite() for n in numbers)
            or work.quantity <= 0 or work.price <= 0 or work.amount < 0):
        return None
    # Only the deterministic spelling corrections apply. Exclude AI-suggested
    # text, catalogue choices, and row position from the source identity.
    name = format_source_reason(work.name).replace("Ё", "Е")
    parts = sorted(code.strip().upper() for code in work.part_codes)
    identity = [name, *[format(n.normalize(), "f") for n in numbers], parts]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def unique_works(draft: Draft) -> dict[str, WorkLine]:
    pairs = [(work_key(work), work) for work in draft.works]
    counts = Counter(key for key, _ in pairs)
    return {key: work for key, work in pairs if key and counts[key] == 1}


async def source_hash(session, draft_id: str) -> str | None:
    pages = (await session.execute(
        select(Page.sha256, Page.media_type).join(DraftPage, DraftPage.page_id == Page.id)
        .where(DraftPage.draft_id == draft_id)
    )).all()
    return pages[0].sha256 if len(pages) == 1 and pages[0].media_type.startswith("image/") else None


async def apply_decisions(session, draft: Draft, owner_id: int, sha: str | None,
                          *, keep_billing: set[str] | None = None) -> None:
    if not sha or draft.is_supplier_pdf:
        return
    works = unique_works(draft)
    if not works:
        return
    rules = await session.scalars(select(WorkDecisionRow).where(
        WorkDecisionRow.owner_id == owner_id, WorkDecisionRow.page_sha256 == sha,
        WorkDecisionRow.work_sha256.in_(works),
    ))
    for rule in rules:
        work = works[rule.work_sha256]
        work.one_c_name = rule.canonical_name
        if keep_billing and rule.work_sha256 in keep_billing:
            work.local_billing_override = True
        if not work.local_billing_override:
            work.included_in_other_work = rule.included
        work.work_decision_revision = rule.revision
