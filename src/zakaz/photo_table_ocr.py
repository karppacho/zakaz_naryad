"""Reconcile table readings without replacing first-pass prices or quantities."""

import re
from collections import Counter
from difflib import SequenceMatcher

from zakaz.article_match import (
    exact_article_matches,
    literal_article_in_name,
    normalize_article,
    visual_article,
)
from zakaz.catalog import CatalogSnapshot, has_catalog_placeholder, lookup_materials
from zakaz.domain import Draft
from zakaz.material_aliases import MaterialAlias, resolve_alias
from zakaz.parser import normalize_bracket_codes, normalize_code_punctuation
from zakaz.photo_reading import PhotoTableReading, PhotoTableRow, PhotoWorkReading
from zakaz.repair_reason import engine_service_note

_GROUP = re.compile(r"\(([^()]*)\)")
_LATIN = re.compile(r"[A-Za-z]")
_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_ARTICLE_WARNING = re.compile(r"артикул\w*|скоб(?:к\w*|ок)|состав\w*", re.IGNORECASE)
_UNCERTAIN = re.compile(r"неувер\w*|неразбор\w*|возможн\w*|сомнен\w*|неяс\w*|unclear|ambiguous|might", re.I)
_TAIL_ONLY = re.compile(r"suffix|пометк\w*|приписк\w*|после (?:(?:последн|закрывающ)\w+ )?скоб(?:к|ок)", re.I)
_TITLE_ONLY = re.compile(r"^(?:текст|название) перед скобк|^начало строки", re.I)
_TABLE_FOOTER = re.compile(r"^(?:итого|всего)(?:\s+работ(?:ы)?)?\s*[:.]?\s*$", re.I)
_OTHER_FIELDS = re.compile(
    r"\b(?:цен[аыуеой]|стоимост\w*|сумм\w*|количеств\w*|vin|модел\w*|госномер\w*|пробег\w*|дат[ауыеой])\b",
    re.IGNORECASE,
)


def _article(value: str) -> bool:
    key = normalize_article(value)
    return bool(4 <= len(key) <= 80 and any(char.isdigit() for char in key)
                and re.fullmatch(r"[a-zа-яё0-9., /_-]+", value, re.IGNORECASE))


def literal_brackets(name: str) -> list[str]:
    return [part.strip() for part in _GROUP.findall(name)]


def bracket_articles(name: str) -> list[str]:
    return [value for value in literal_brackets(name) if _article(value)]


class TableArticleIndex:
    def __init__(self, snapshot: CatalogSnapshot | None, aliases: dict[str, MaterialAlias] | None = None):
        self.snapshot = snapshot
        self.aliases = aliases or {}
        self.exact: dict[str, bool] = {}
        self.visual = {visual_article(item.article) for item in snapshot.items if item.article.strip()} if snapshot else set()

    def contains(self, code: str) -> bool:
        if self.snapshot is None:
            return False
        key = normalize_article(code)
        if key not in self.exact:
            alias = self.aliases.get(key)
            self.exact[key] = bool(
                alias and resolve_alias(self.snapshot, alias) or visual_article(code) in self.visual
                or exact_article_matches(self.snapshot.items, code.replace(",", "."))
            )
        return self.exact[key]

    def unique_stock_article(self, code: str) -> bool:
        return bool(self.snapshot and len(lookup_materials(
            self.snapshot, code, alias=self.aliases.get(normalize_article(code)), exact_photo=True,
        )) == 1)


def rows_needing_reread(draft: Draft, catalogue: TableArticleIndex) -> set[int]:
    rows = set()
    for index, work in enumerate(draft.works):
        proof = work.photo_reading
        if not proof:
            continue
        body = {normalize_article(code) for code in (*proof.first_bracket_articles, *proof.first_column_articles)}
        codes = {normalize_article(code) for code in work.part_codes}
        if (body != codes or any(_LATIN.search(code) and _CYRILLIC.search(code)
                                 or catalogue.snapshot and not catalogue.contains(code)
                                 for code in (*proof.first_bracket_articles, *work.part_codes))):
            rows.add(index)
    for warning in draft.uncertainties:
        if _ARTICLE_WARNING.search(warning) and not _OTHER_FIELDS.search(warning):
            numbered = _numbered_warning_row(warning)
            if numbered is not None:
                rows.add(numbered)
                continue
            related = {
                index for index, work in enumerate(draft.works)
                if work.photo_reading and any(literal_article_in_name(warning, code) for code in (
                    *work.photo_reading.first_bracket_articles, *work.part_codes,
                ))
            }
            if not related and re.search(r"строк\w*\s+то\s*двс", warning, re.I):
                related = {index for index, work in enumerate(draft.works) if _core(work.name) == "то двс"}
            rows.update(related or range(len(draft.works)))
    return {i for i in rows if 0 <= i < len(draft.works)}


def _numbered_warning_row(warning: str) -> int | None:
    match = re.search(r"\b(\d+)(?:-й|\.)?\s+строк\w*|\bстрок\w*\s+(\d+)", warning, re.IGNORECASE)
    return int(match[1] or match[2]) - 1 if match else None


def _core(name: str) -> str:
    return " ".join(name.partition("(")[0].casefold().split())


def _repeat_line_key(work):
    codes = set(bracket_articles(work.name))
    name = _GROUP.sub(lambda match: " " if match[1].strip() in codes else match[0], work.name)
    return (" ".join(name.casefold().replace("ё", "е").split()), work.quantity, work.price, work.amount)


def apply_repeat_photo_reading(draft: Draft, fresh: Draft, catalogue: TableArticleIndex, *,
                               protected_lines: set[int]) -> Draft:
    """Use a new reading to resolve article gaps, not to replace the employee's card."""
    if len(draft.works) != len(fresh.works):
        return draft
    stored_materials = {row.source_work for row in draft.materials if not (
        has_catalog_placeholder(row) and row.quantity_confirmed_for_work is None
        and row.quantity is None and row.unit is None and row.price is None and row.amount is None
    )}
    old_keys = [_repeat_line_key(work) for work in draft.works]
    new_keys = [_repeat_line_key(work) for work in fresh.works]
    old_counts, new_counts = Counter(old_keys), Counter(new_keys)
    works = list(draft.works)
    uncertainties = list(draft.uncertainties)
    for index, (work, observed) in enumerate(zip(draft.works, fresh.works, strict=True)):
        old_reading, new_reading = work.photo_reading, observed.photo_reading
        if (not old_reading or not new_reading or new_reading.article_issue or not observed.part_codes
                or not work.performed or work.part_codes_reviewed or work.one_c_name or work.one_c_ref
                or work.work_decision_revision or work.local_billing_override or work.included_in_other_work
                or index in protected_lines or index in stored_materials
                or (not old_reading.article_issue and work.part_codes and all(map(catalogue.contains, work.part_codes)))
                or work.name != old_reading.first_name):
            continue
        key = old_keys[index]
        if (key != new_keys[index] or old_counts[key] != 1 or new_counts[key] != 1
                or not all(catalogue.unique_stock_article(code) for code in observed.part_codes)):
            continue
        old_brackets, new_brackets = bracket_articles(work.name), bracket_articles(observed.name)
        if old_brackets and (len(old_brackets) != len(new_brackets) or len(set(old_brackets)) != len(old_brackets)
                             or not set(new_brackets) <= set(observed.part_codes)):
            continue
        substitutions = dict(zip(old_brackets, new_brackets))
        name = _GROUP.sub(lambda m: f"({substitutions[m[1].strip()]})" if m[1].strip() in substitutions else m[0],
                          work.name)
        works[index] = work.model_copy(update={
            "name": name, "part_codes": observed.part_codes, "column_part_codes": observed.column_part_codes,
            "photo_reading": new_reading, "reason_name": None,
        })
        checked = [*old_reading.first_bracket_articles, *work.part_codes, *observed.part_codes]
        uncertainties = [note for note in uncertainties if not _check_notice(note, index, checked, None)]
    return draft if works == draft.works else draft.model_copy(update={"works": works, "uncertainties": uncertainties})


def _check_notice(warning: str, index: int, codes: list[str], suffix: str | None) -> bool:
    if _OTHER_FIELDS.search(warning) or not _ARTICLE_WARNING.search(warning):
        return False
    numbered = _numbered_warning_row(warning)
    if numbered is not None and numbered != index:
        return False
    article_notice = any(literal_article_in_name(warning, code) for code in codes)
    tail_notice = suffix and _TAIL_ONLY.search(warning) and any(
        visual_article(token) == visual_article(suffix) for token in re.findall(r"[\w.-]+", warning)
    )
    return bool(article_notice or tail_notice)


def _minor_visual_edit(old: str, fresh: str) -> bool:
    """Spot a doubled glyph or stray leading letter on a targeted reread."""
    first, second = visual_article(old), visual_article(fresh)
    if len(first) == len(second) + 1 and first[0].isalpha() and first[1:] == second:
        return True
    short, long = sorted((first, second), key=len)
    return len(long) == len(short) + 1 and any(
        character == next_character and long[:i] + long[i + 1:] == short
        for i, (character, next_character) in enumerate(zip(long, long[1:]))
    )


def _merge_group_articles(
    first: list[str], second: list[str], catalogue: TableArticleIndex, warnings: list[str],
) -> list[str] | None:
    a, b = [visual_article(code) for code in first], [visual_article(code) for code in second]
    chosen = []
    for verb, left, end_left, right, end_right in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        old, fresh = first[left:end_left], second[right:end_right]
        if verb == "equal":
            # Keep the first literal letters when a camera cannot distinguish their
            # scripts. The stock lookup independently returns the catalogue spelling.
            chosen.extend(y if normalize_article(x) == normalize_article(y) else x
                          for x, y in zip(old, fresh, strict=True))
        elif verb == "replace" and len(old) == len(fresh) == 1 and (
            visual_article(old[0]) == visual_article(fresh[0])
            or not catalogue.contains(old[0]) and (
                catalogue.contains(fresh[0]) or _minor_visual_edit(old[0], fresh[0])
            )
        ):
            chosen.extend(fresh)
        elif verb == "insert" and all(catalogue.contains(code) or any(
            _ARTICLE_WARNING.search(note) and literal_article_in_name(note, code) for note in warnings
        ) for code in fresh):
            chosen.extend(fresh)
        else:
            return None
    return chosen


def _confirmed_comma_fragments(
    first: PhotoWorkReading, row: PhotoTableRow, fresh: list[str], described: list[str],
) -> set[str] | None:
    """Find corroborated splits, or require review when a piece may be an independent code."""
    crop_articles = {code.casefold() for code in fresh}
    if described:
        crop_articles.intersection_update(code.casefold() for code in described)
    first_articles = {code.strip().casefold() for code in first.first_articles}
    first_note = engine_service_note(first.first_name)
    crop_note = engine_service_note(row.description_as_printed)
    outside_brackets = (
        (_GROUP.sub(" ", first.first_name), first_note),
        (_GROUP.sub(" ", row.description_as_printed), crop_note),
        (row.literal_suffix_after_final_parenthesis or "", crop_note or first_note),
    )
    fragments = set()
    for literal in first.first_bracket_articles:
        dotted = normalize_code_punctuation(literal)
        if dotted == literal or dotted.casefold() not in crop_articles:
            continue
        parts = set(literal.casefold().split(","))
        if not parts <= first_articles:
            continue
        if any(part.upper() != note and literal_article_in_name(text, part)
               for part in parts for text, note in outside_brackets):
            return None
        fragments.update(parts)
    return fragments


def _article_rows(crop: PhotoTableReading) -> list[PhotoTableRow]:
    # A model occasionally includes the printed footer with the last work number.
    return [row for row in crop.rows if not (
        _TABLE_FOOTER.fullmatch(row.description_as_printed.strip()) and not row.dedicated_code_column
        and not row.literal_between_parentheses and not row.literal_suffix_after_final_parenthesis
    )]


def reconcile_table(
    draft: Draft, crop: PhotoTableReading, catalogue: TableArticleIndex, requested: set[int],
) -> Draft:
    """Keep the original row order and numbers. Accept independently located literal article changes."""
    works = list(draft.works)
    resolved: set[str] = set()
    rows = _article_rows(crop)
    sequenced = [(row.printed_row_number or "").strip().lstrip("0") for row in rows] == [
        str(i + 1) for i in range(len(works))
    ]
    for index in requested:
        work = works[index]
        first = work.photo_reading
        if not first or work.part_codes_reviewed:
            continue
        row = rows[index] if sequenced else None
        issue = f"Сверьте артикулы в строке {index + 1} по фото и подтвердите их в поле «Артикулы»."
        updates = {"article_issue": issue, "crop": row}
        if row and SequenceMatcher(None, _core(first.first_name), _core(row.description_as_printed)).ratio() >= .78:
            fresh = [value for token in row.literal_between_parentheses if _article(value := token.strip())]
            described = bracket_articles(row.description_as_printed)
            # The repeat can split the name and bracket contents across separate fields.
            # When both are populated they must describe the same printed designations.
            verified_groups = not literal_brackets(row.description_as_printed) or [
                visual_article(code) for code in fresh
            ] == [visual_article(code) for code in described]
            scoped_notes = (*row.uncertain_positions, *(note for note in crop.unreadable_notes
                                                         if _numbered_warning_row(note) == index))
            uncertain_articles = any(
                _UNCERTAIN.search(note) and not _TAIL_ONLY.search(note) and not _TITLE_ONLY.search(note)
                and (_ARTICLE_WARNING.search(note) or any(literal_article_in_name(note, code) for code in fresh))
                for note in scoped_notes
            )
            chosen = _merge_group_articles(first.first_bracket_articles, fresh, catalogue, draft.uncertainties)
            columns = first.first_column_articles
            fresh_column = normalize_code_punctuation((row.dedicated_code_column or "").strip())
            if _article(fresh_column) and normalize_article(fresh_column) not in {
                normalize_article(code) for code in columns
            }:
                # The dedicated column is independent evidence; a competing first reading needs a review.
                if columns or not catalogue.contains(fresh_column):
                    chosen = None
                else:
                    columns = [fresh_column]
            independently_supported = (
                uncertain_articles
                and [visual_article(code) for code in fresh] == [visual_article(code) for code in first.first_bracket_articles]
                and bool(fresh) and all(catalogue.unique_stock_article(code) for code in fresh)
            )
            fragments = (_confirmed_comma_fragments(first, row, fresh, described)
                         if verified_groups and chosen is not None and not uncertain_articles else set())
            if (verified_groups and chosen is not None and fragments is not None
                    and (not uncertain_articles or independently_supported)):
                original_literals = {normalize_article(code) for code in (*first.first_bracket_articles,
                                                                          *first.first_column_articles)}
                extra = [code for code in work.part_codes if normalize_article(code) not in original_literals
                         and code.strip().casefold() not in fragments]
                codes = list(dict.fromkeys(normalize_code_punctuation(code) for code in [*chosen, *columns]))
                if extra:
                    # Preserve a first-pass article outside brackets unless both photos identify it as a suffix.
                    suffix = row.literal_suffix_after_final_parenthesis or ""
                    if not columns and suffix and all(visual_article(code) == visual_article(suffix) for code in extra):
                        extra = []
                if not extra:
                    name = work.name
                    if chosen != first.first_bracket_articles:
                        # The crop text can contain unrelated spelling changes. Only update the
                        # complete run of parenthesized articles, keeping the first wording/suffix.
                        old_groups = [m for m in _GROUP.finditer(name) if _article(m[1].strip())]
                        new_groups = [m for m in _GROUP.finditer(row.description_as_printed) if _article(m[1].strip())]
                        if (old_groups and len(old_groups) == len(_GROUP.findall(name))
                                and not re.sub(r"[()\s]", "", _GROUP.sub(
                                    "", name[old_groups[0].start():old_groups[-1].end()],
                                ))):
                            part = ("".join(f"({code})" for code in chosen)
                                    if not new_groups or chosen != fresh else
                                    row.description_as_printed[new_groups[0].start():new_groups[-1].end()])
                            name = name[:old_groups[0].start()] + part + name[old_groups[-1].end():]
                    work = work.model_copy(update={"name": normalize_bracket_codes(name), "part_codes": codes,
                                                   "column_part_codes": columns})
                    updates.update(article_issue=issue if uncertain_articles else None,
                                   article_source="table_crop" if codes != first.first_articles else "whole_photo")
                    if not uncertain_articles:
                        reading_codes = [*codes, *first.first_bracket_articles, *first.first_column_articles, *fragments]
                        resolved.update(note for note in draft.uncertainties if _check_notice(
                            note, index, reading_codes, row.literal_suffix_after_final_parenthesis,
                        ))
        works[index] = work.model_copy(update={"photo_reading": first.model_copy(update=updates)})
    return draft.model_copy(update={
        "works": works, "uncertainties": [note for note in draft.uncertainties if note not in resolved],
    })
