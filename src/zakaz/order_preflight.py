"""Resolve payable work against the local copy before handing an order to 1C."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from zakaz.catalog import CatalogItem, CatalogSnapshot, work_part_annotations
from zakaz.catalog_store import read_catalog, read_material_source
from zakaz.domain import Draft, WorkLine
from zakaz.material_aliases import draft_articles
from zakaz.onec_snapshot import _item_key
from zakaz.order_preflight_models import DraftWorkChoice, WorkNameSuggestion
from zakaz.repair_reason import (
    engine_service_note,
    without_engine_service_article_separators,
    without_lar_engine_service_note,
)
from zakaz.service import ConflictError, DraftService
from zakaz.storage import AuditEvent, Batch, DraftRow
from zakaz.work_choices import (
    build_choices,
    content_words,
    is_part_substitution,
    rank_by_fit,
    side_conflict,
    work_score,
)
from zakaz.work_match import work_names_match
from zakaz.work_material_match import (
    AMBIGUOUS_REASON,
    WorkMaterialMatch,
    line_has_filter,
    line_part_names,
    match_material_work,
)
from zakaz.work_memory import (
    LEGACY_ENGINE_NOTE_MEANINGS,
    LineMemory,
    OwnerChoice,
    line_meaning,
    position_words,
    recall,
)
from zakaz.work_rules import RuleMatch, WorkRules, work_rules_for
from zakaz.work_suggest import (
    Suggestion,
    SuggestPlan,
    SuggestSources,
    WorkSuggester,
    line_query,
    rule_lines,
)

if TYPE_CHECKING:
    from zakaz.one_c_fill import FillPlan


def _text(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


def _hash(*values) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


async def require_confirmed_substitutions(session, draft: Draft, draft_id: str, version: int,
                                         plan: FillPlan | None) -> None:
    """Recheck a prepared but not yet written order, including a plan made by an older release."""
    if plan is None or draft.is_supplier_pdf:
        return
    needed = [line for line in plan.works
              if 0 <= line.index < len(draft.works) and is_part_substitution(draft.works[line.index].name, line.name)]
    if not needed:
        return
    rows = await session.scalars(select(DraftWorkChoice).where(
        DraftWorkChoice.draft_id == draft_id, DraftWorkChoice.version == version,
        DraftWorkChoice.line_index.in_({line.index for line in needed}),
    ))
    # This table records the operator's concrete choice, unlike the automatic
    # candidates and suggestions that only exist in the resolved plan.
    choices = {row.line_index: row.name for row in rows}
    if any(choices.get(line.index) != line.name for line in needed):
        raise ConflictError("Уточните работу в черновике перед заполнением в 1С.")


def context_key(draft: Draft, work: WorkLine) -> str:
    """The key of a remembered choice is the meaning of the line (see work_memory).

    The car model, the supplier, part codes, notes and spelling are not part of it. The part codes
    are compared separately, when a remembered choice is applied.
    """
    return line_meaning(work.name, work.part_codes).key


def legacy_context_key(draft: Draft, work: WorkLine) -> str:
    """The key of releases before the meaning key: supplier, model, exact text and part codes."""
    return _hash(_text(draft.source_contractor or ""), _text(draft.model or ""), _text(work.name),
                 sorted(_text(code) for code in work.part_codes))


def _legacy_keys(draft: Draft, work: WorkLine) -> list[str]:
    keys = [legacy_context_key(draft, work)]
    note = engine_service_note(work.name)
    known_codes = {code.strip().upper() for code in (*work.part_codes, *work.column_part_codes)}
    if note and not work.part_codes_reviewed and note not in known_codes:
        # Older photo readers sometimes included the shop note in the material list.
        keys.append(legacy_context_key(draft, work.model_copy(update={"part_codes": [*work.part_codes, note]})))
    return keys


async def carry_work_choices(session, draft_id: str, version: int, before: Draft, after: Draft) -> None:
    previous = (await session.scalars(select(DraftWorkChoice).where(
        DraftWorkChoice.draft_id == draft_id, DraftWorkChoice.version == version))).all()
    if not previous:
        return

    # A choice follows the line while its meaning is the same, whatever happened to its part codes,
    # materials, price or the car model. Several lines of one meaning are told apart by their part codes.
    def identities(draft, *, with_codes):
        result = []
        for work in draft.works:
            meaning = line_meaning(work.name, work.part_codes)
            result.append((meaning.key, meaning.detail if with_codes else None,
                           work.one_c_name, work.performed, work.included_in_other_work))
        return result

    levels = []
    for with_codes in (False, True):
        old, new = identities(before, with_codes=with_codes), identities(after, with_codes=with_codes)
        levels.append((old, Counter(old), new, Counter(new)))
    for choice in previous:
        if not 0 <= choice.line_index < len(before.works):
            continue
        index = None
        for old, old_counts, new, new_counts in levels:
            key = old[choice.line_index]
            if old_counts[key] == new_counts[key] == 1:
                index = new.index(key)
                break
        if index is None and before.works == after.works:
            # Header-only edits also preserve identical lines in their original order.
            index = choice.line_index
        if index is None:
            continue
        original, edited = before.works[choice.line_index], after.works[index]
        if (is_part_substitution(original.name, choice.name) or is_part_substitution(edited.name, choice.name)) and (
            original.name != edited.name or sorted(original.part_codes) != sorted(edited.part_codes)
        ):
            continue
        session.add(DraftWorkChoice(
            draft_id=draft_id, version=version + 1, line_index=index, catalog_sha=choice.catalog_sha,
            catalog_id=choice.catalog_id, name=choice.name, code=choice.code,
        ))


def catalog_tag(item: CatalogItem) -> bytes:
    return hashlib.sha256(item.id.encode()).digest()[:8]


def _eligible(work: WorkLine) -> bool:
    return bool(work.performed and work.price is not None and work.price > 0)


@dataclass
class WorkQuestion:
    index: int
    source: str
    catalog: CatalogSnapshot | None
    complete: bool
    choices: list[CatalogItem]
    suggested_ids: set[str]
    reason: str = ""
    from_history: bool = False
    model_id: str | None = None  # the work the bot's model suggests (the first button)
    strong: int = 0  # how many leading choices have a reason (rule, model, parts, earlier answers); the rest only look alike

    @property
    def stamp(self) -> bytes:
        return bytes.fromhex(self.catalog.source_sha256)[:8] if self.catalog else bytes(8)

    def select(self, tag: bytes) -> CatalogItem:
        items = self.catalog.items if self.catalog else []
        matched = [item for item in items if catalog_tag(item) == tag]
        if len(matched) != 1:
            raise ConflictError("Список работ изменился")
        selected = matched[0]
        if sum(_item_key(selected.name) == _item_key(item.name) for item in items) != 1:
            raise ValueError("В 1С есть несколько неразличимых позиций с таким названием.")
        return selected


@dataclass
class WorkResolution:
    draft: Draft
    pending: WorkQuestion | None
    catalog_missing: bool = False
    material_match_used: bool = False
    inferred_indices: tuple[int, ...] = ()


def search_works(items: list[CatalogItem], text: str) -> list[CatalogItem]:
    query = _text(text)
    words = query.split()
    if not words:
        return []
    return [item for item in items if all(word in _text(item.name + " " + item.code) for word in words)]


def _rule_targets(rule: RuleMatch | None, items: list[CatalogItem], complete: bool) -> tuple[list[CatalogItem], str]:
    """Catalogue cards of the rule's works and what is wrong with them (nothing, absent, duplicated)."""
    if rule is None:
        return [], ""
    found, problems = [], []
    for name in rule.works:
        cards = [item for item in items if _item_key(item.name) == _item_key(name)]
        found.extend(cards)
        if not cards and complete:
            problems.append(f"В справочнике работ бота нет «{name}». Обновите справочник работ.")
        elif len(cards) > 1:
            problems.append(f"В справочнике работ несколько одинаковых позиций «{name}». Выберите нужную.")
    # An automatic rule has no question text of its own: it is asked only for these problems.
    return found, " ".join([*([] if rule.auto else [rule.question]), *problems])


def _memory_target(work: WorkLine, memory: LineMemory, items: list[CatalogItem], exact: list[CatalogItem],
                   match: WorkMaterialMatch, reason: str, rule) -> CatalogItem | None:
    """The catalogue card the worker's earlier answer points at, if it may be used for this line.

    Memory never overrides: the 1C wording of an earlier choice that is gone or ambiguous, a
    different exact match of the source text, a part that contradicts the answer, or a rule of the works table.
    A reason to ask (for example the material and the line disagreeing on the side) blocks memory
    too, unless the same line with the same part codes was answered before: then the worker has
    already settled this very question.
    """
    targets = [item for item in items if (item.name, item.code) == memory.target]
    if rule or memory.target is None or len(targets) != 1 or (reason and not memory.specific):
        return None
    target = targets[0]
    if sum(_item_key(item.name) == _item_key(target.name) for item in items) != 1:
        return None
    if work.one_c_name and _item_key(work.one_c_name) != _item_key(target.name):
        return None
    if any(item.id != target.id for item in exact):
        return None
    confirmed_by_part = match.auto == target or any(item.id == target.id for item in match.candidates)
    if match.candidates and not confirmed_by_part and not reason:
        return None
    if not memory.specific and not (memory.corroborated or confirmed_by_part):
        # Another part than the one answered for, and the answers do not show that the part is
        # irrelevant to this wording (an answer for one part list only), nor does the warehouse vouch for it.
        return None
    meaning = line_meaning(work.name, work.part_codes)
    if not memory.specific and meaning.codes and not confirmed_by_part:
        # An answer that names a side the line does not mention ("колодки" -> "задние") may belong
        # to the old part only.
        if position_words(line_meaning(target.name).text) - position_words(meaning.text):
            return None
    return target


def _model_card(suggestion: Suggestion | None, items: list[CatalogItem], line_words: frozenset[str],
                part_words: frozenset[str]) -> CatalogItem | None:
    """The work of the model's answer, if it can be offered: a work of the current list that does not
    name the other side than the line (or its part) does."""
    if suggestion is None or not suggestion.usable:
        return None
    card = suggestion.card(items)
    if card is None or side_conflict(content_words(card.name), line_words, part_words):
        return None
    return card


def _model_may_choose(card: CatalogItem, suggestion: Suggestion, work: WorkLine, memory: LineMemory | None,
                      match: WorkMaterialMatch, exact: list[CatalogItem], reason: str, line: str,
                      part_names: list[str]) -> bool:
    """A line goes without a question only if the model is sure and a second signal agrees with it: the
    part confirmed by the materials list (or the worker's earlier answer for this wording), with nothing
    pointing elsewhere (a reason to ask, another exact match, a part of another work).  Rules are checked
    by the caller: the model is not asked for a line with a rule.

    One reason to ask is let through: the parts fit several works and nothing contradicts any of them
    (AMBIGUOUS_REASON).  Then the model must name the work that also fits the line and the part names best,
    clearly better than the other works of the parts."""
    if not suggestion.certain or work.one_c_name or (reason and reason != AMBIGUOUS_REASON):
        return False
    if any(item.id != card.id for item in exact):
        return False
    by_part = match.auto == card or any(item.id == card.id for item in match.candidates)
    if match.candidates and not by_part:
        return False
    if reason:
        scores = sorted((work_score(item.name, line, part_names), item.id == card.id) for item in match.candidates)
        if not (by_part and len(scores) >= 2 and scores[-1][1] and scores[-1][0] - scores[-2][0] >= 0.1):
            return False
    by_memory = bool(memory and (memory.target == (card.name, card.code)
                                 or memory.targets == frozenset({(card.name, card.code)})))
    if not (by_part or by_memory):
        return False
    if not by_part and position_words(line_meaning(card.name).text) - position_words(
            line_meaning(work.name, work.part_codes).text):
        return False  # the work names a side the line does not (an answer for an older part may be wrong now)
    return True


def _resolve(draft, stored, choices, suggestions, memories, material_catalog, aliases=None,
             material_catalog_complete=True, rules: WorkRules | None = None, plan: SuggestPlan | None = None):
    result = draft.model_copy(deep=True)
    rules = rules or work_rules_for()
    snapshot = stored.snapshot if stored else None
    items = snapshot.items if snapshot else []
    annotations = work_part_annotations(draft, material_catalog)
    first_question = None
    used_material_match = False
    inferred = []
    linked_lines = {row.source_work for row in draft.stock_materials if row.article}
    for index, work in enumerate(result.works):
        if not _eligible(work):
            continue
        remembered = suggestions.get(index, set())
        memory = memories.get(index)
        previous = choices.get(index)
        if work.one_c_name and is_part_substitution(work.name, work.one_c_name):
            # Old original-wide decisions have no draft-local confirmation.
            work.one_c_name = None
        source_name = work.one_c_name or work.name
        # The rules table stands above the memory of earlier answers and the material hint.
        rule = rules.match(draft, index, lambda words, index=index: line_has_filter(
            draft, index, material_catalog, aliases, words))
        related, rule_reason = _rule_targets(rule, items, bool(stored and stored.complete))
        exact = [item for item in items if work_names_match(source_name, item.name, annotations.get(index, ()))]
        offered = [item for item in items if (item.name, item.code) in remembered]
        match = (match_material_work(draft, index, items, material_catalog, aliases)
                 if snapshot and index in linked_lines and not work.one_c_ref else WorkMaterialMatch())
        used_material_match |= bool(match.auto or match.candidates or match.reason)
        validated = None
        inferred_from_material = False
        reason = rule_reason if rule else match.reason
        if previous:
            # IDs in an XLS import are local to one revision. After refresh only
            # an unchanged and distinguishable representation retains the choice.
            candidates = [item for item in items if (item.name, item.code) == (previous.name, previous.code)
                          and (previous.catalog_sha != snapshot.source_sha256 or previous.catalog_id == item.id)]
            if len(candidates) == 1 and sum(_item_key(candidates[0].name) == _item_key(other.name) for other in items) == 1:
                validated = candidates[0]
            else:
                reason = "Ранее выбранная позиция изменилась. Проверьте выбор."
        elif rule and rule.auto and stored and stored.complete and len(related) == 1 and sum(
                _item_key(item.name) == _item_key(related[0].name) for item in items) == 1:
            validated = related[0]
        elif work.one_c_name and len(exact) == 1 and stored.complete and (not rule or exact[0] in related):
            validated = exact[0]
        elif not rule:  # a rule of the works table stands above the memory and the cold logic
            target = (_memory_target(work, memory, items, exact, match, reason, rule)
                      if memory and stored and stored.complete else None)
            if target:
                validated = target
            elif (not reason and stored and stored.complete
                  and (not remembered or (memory and not memory.specific))):
                # Without an answer to reuse, or when the part contradicts the general answer and
                # the line can be settled without memory: exactly as for a line never seen before.
                if len(exact) == 1 and (not match.auto or match.auto.id == exact[0].id):
                    validated = exact[0]
                elif (not exact and match.auto and material_catalog_complete and not work.one_c_name
                      and sum(_item_key(item.name) == _item_key(match.auto.name) for item in items) == 1):
                    validated = match.auto
                    inferred_from_material = True
        if validated and (previous or not is_part_substitution(work.name, validated.name)):
            work.one_c_name = validated.name
            if inferred_from_material:
                inferred.append(index)
            continue
        if rule and work.work_decision_revision:
            work.one_c_name = None
        if first_question:
            continue
        display_name = without_lar_engine_service_note(work.name)
        if not snapshot:
            return WorkResolution(result, WorkQuestion(index, display_name, None, False, [], set()), True)
        part_names = line_part_names(draft, index, material_catalog, aliases)
        line_words = content_words(source_name)
        part_words = frozenset(word for name in part_names for word in content_words(name))
        card = None
        if plan and not rule and stored.complete and not work.one_c_name:
            # The model is asked only for the line that really goes to a question, never for a rule's line.
            suggestion = plan.hint(index, line_query(source_name, work.part_codes, part_names))
            card = _model_card(suggestion, items, line_words, part_words)
            if (card and not is_part_substitution(work.name, card.name)
                    and _model_may_choose(card, suggestion, work, memory, match, exact, reason, source_name, part_names)):
                work.one_c_name = card.name
                inferred.append(index)
                continue
        if rule:
            offered = [item for item in offered if item in related]
            if work.work_decision_revision:
                exact = [item for item in exact if item in related]
        # What the materials list and the worker's own answers prove stands before the model's guess,
        # unless the guess is one of those works: then it leads.
        grounded = list({item.id: item for item in [*rank_by_fit(match.candidates, source_name, part_names),
                                                    *offered, *exact]}.values())
        if card and grounded and card.id not in {item.id for item in grounded}:
            strong = list({item.id: item for item in [*related, *grounded[:4], card]}.values())
        else:
            strong = list({item.id: item for item in [*related, *([card] if card else []), *grounded]}.values())
        choices_for_line = build_choices(items, strong, source_name, part_names)
        first_question = WorkQuestion(index, display_name, snapshot, stored.complete, choices_for_line,
                                      {item.id for item in offered}, reason, stored.origin == "history",
                                      card.id if card else None, min(len(strong), 5))
    return WorkResolution(result, first_question, material_match_used=used_material_match,
                          inferred_indices=tuple(inferred))


async def _owner_choices(session, draft_id) -> list[OwnerChoice]:
    """What the order's owner confirmed earlier to remember (the shared suggestion list alone is not
    evidence of this owner's choice). Each answer carries the time of confirmation, so the last one wins."""
    owner = select(Batch.owner_id).join(DraftRow, DraftRow.batch_id == Batch.id).where(
        DraftRow.id == draft_id).scalar_subquery()
    events = (await session.scalars(select(AuditEvent).where(
        AuditEvent.actor_id == owner, AuditEvent.action == "work_catalog_selected",
        AuditEvent.details["suggest"].as_boolean().is_(True)))).all()
    def needs_source(meaning: str | None) -> bool:
        return not meaning or meaning in LEGACY_ENGINE_NOTE_MEANINGS

    # Older answers may have no meaning key or retain a shop note when slashes separated the part codes.
    old_ids = {event.object_id for event in events if needs_source(event.details.get("meaning"))}
    sources = {}
    if old_ids:
        for row in await session.scalars(select(DraftRow).where(DraftRow.id.in_(old_ids))):
            sources[row.id, row.version] = row.content
        for source_id, change in await session.execute(select(AuditEvent.object_id, AuditEvent.details).where(
                AuditEvent.action == "draft_changed", AuditEvent.object_id.in_(old_ids))):
            before = change.get("before", {})
            sources[source_id, before.get("version")] = before
    result = []
    for event in events:
        details = event.details
        name, code = details.get("name"), details.get("code")
        if not isinstance(name, str) or not isinstance(code, str):
            continue
        meaning = details.get("meaning")
        detail = details.get("detail")
        legacy_key = None if meaning else details.get("context_key")
        if needs_source(meaning):
            source = sources.get((event.object_id, details.get("version")))
            index = details.get("line")
            if source is not None and isinstance(index, int):
                draft = Draft.model_validate(source)
                if 0 <= index < len(draft.works):
                    work = draft.works[index]
                    if not meaning or without_engine_service_article_separators(work.name) != work.name:
                        recovered = line_meaning(work.name, work.part_codes)
                        meaning, detail = recovered.text, recovered.detail
                        legacy_key = legacy_key or legacy_context_key(draft, work)
            if not meaning and not legacy_key:
                continue
        result.append(OwnerChoice(meaning or None, detail, legacy_key, name, code, event.created_at, event.id))
    return result


async def resolve_works(session, draft: Draft, draft_id: str, version: int,
                        material_catalog: CatalogSnapshot | None = None, *, aliases=None,
                        material_catalog_complete=True, material_path=None,
                        work_rules_path: Path | None = None,
                        suggester: WorkSuggester | None = None, ask_model: bool = True) -> WorkResolution:
    if draft.is_supplier_pdf:
        return WorkResolution(draft.model_copy(deep=True), None)
    lines = {}
    for index, work in enumerate(draft.works):
        if _eligible(work):
            meaning = line_meaning(work.name, work.part_codes)
            lines[index] = (meaning, [meaning.key, *_legacy_keys(draft, work)])
    if not lines:
        return WorkResolution(draft.model_copy(deep=True), None)
    stored = await read_catalog(session, "works")
    if stored and material_catalog is None and (draft.stock_materials or any(work.part_codes for work in draft.works)):
        materials = (await read_material_source(session, material_path) if material_path else
                     await read_catalog(session, "materials"))
        material_catalog = materials.snapshot if materials else None
        material_catalog_complete = bool(materials and materials.complete)
    if stored and aliases is None and draft.stock_materials:
        aliases = await DraftService._material_aliases(session, draft_articles(draft))
    local = await session.scalars(select(DraftWorkChoice).where(
        DraftWorkChoice.draft_id == draft_id, DraftWorkChoice.version == version))
    saved = {}
    for entry in await session.scalars(select(WorkNameSuggestion).where(
            WorkNameSuggestion.context_key.in_({key for _, keys in lines.values() for key in keys}))):
        saved.setdefault(entry.context_key, set()).add((entry.name, entry.code))
    owner_choices = await _owner_choices(session, draft_id)
    suggestions, memories = {}, {}
    for index, (meaning, keys) in lines.items():
        suggestions[index] = {target for key in keys for target in saved.get(key, ())}
        memory = recall(meaning, keys[1:], owner_choices)
        if memory:
            memories[index] = memory
            suggestions[index] |= memory.targets
    rules = work_rules_for(work_rules_path)
    plan = None
    if suggester and suggester.enabled and stored and stored.complete:
        sha = stored.snapshot.source_sha256
        plan = SuggestPlan(suggester, sha, {index: meaning.key for index, (meaning, _) in lines.items()},
                           items=stored.snapshot.items, cache_only=not ask_model)
        plan.known = await suggester.load(session, plan.meanings.values(), sha)

    local_choices = {row.line_index: row for row in local}

    def run():
        return asyncio.to_thread(_resolve, draft, stored, local_choices,
                                 suggestions, memories, material_catalog, aliases, material_catalog_complete,
                                 rules, plan)

    resolution = await run()
    if plan and plan.missing is not None:
        # A question needs the model and has no stored answer: gather what the request tells, ask, run again.
        plan.sources = SuggestSources(rule_lines(rules), owner_choices, await suggester.history_pairs(session))
        plan.missing = None
        resolution = await run()
        await suggester.store(plan.to_store())
    return resolution


async def confirm_work(service, owner: int, draft_id: str, version: int, index: int,
                       stamp: bytes, tag: bytes, *, remember: bool) -> None:
    async with service.sessions.begin() as session:
        row = await service._owned_alias_draft(session, owner, draft_id)
        if row.version != version:
            raise ConflictError("Версия черновика изменилась")
        draft = row.source_draft()
        if draft.is_supplier_pdf:
            raise ConflictError("Для PDF Демосервис выбор авторабот не требуется")
        resolution = await resolve_works(session, draft, draft_id, version, material_path=service.settings.catalog_path,
                                         work_rules_path=service.settings.work_rules_path,
                                         suggester=service.work_suggester, ask_model=False)
        question = resolution.pending
        if not question or question.index != index or not question.catalog or question.stamp != stamp:
            raise ConflictError("Вопрос изменился")
        card = await asyncio.to_thread(question.select, tag)
        work = draft.works[index]
        remember = remember and not is_part_substitution(work.name, card.name)
        await session.merge(DraftWorkChoice(
            draft_id=draft_id, version=version, line_index=index, catalog_sha=question.catalog.source_sha256,
            catalog_id=card.id, name=card.name, code=card.code))
        meaning = line_meaning(work.name, work.part_codes)
        if remember:
            insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
            await session.execute(insert(WorkNameSuggestion).values(
                context_key=meaning.key, target_key=_hash(card.name, card.code),
                name=card.name, code=card.code).on_conflict_do_nothing())
        service._audit(session, owner, "work_catalog_selected", "draft", draft_id,
                       {"version": version, "line": index, "name": card.name, "code": card.code,
                        "suggest": remember, "context_key": meaning.key, "meaning": meaning.text,
                        "detail": meaning.detail})
