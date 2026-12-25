"""Table of shop wordings that always mean one 1C work (user's rules of 2026-12-04).

The rules live in a CSV file next to this module (``work_rules.csv``); the setting
``ZAKAZ_WORK_RULES_PATH`` points the bot to another copy, so the table can be corrected
without a new release. Columns: wording; 1C work; condition; mode; question text.

A rule applies only when the whole line, after the bracketed part codes and the trailing
shop note (5050, 7777, LAR, TNT, 7P.M) are removed, equals the wording.  Mode "авто" is
chosen by the bot without a question, "подтвердить" is a question with the rule's work as
the first button.  The rules stand above the bot's memory of earlier answers.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from zakaz.article_match import normalize_article
from zakaz.domain import Draft
from zakaz.repair_reason import (
    without_engine_service_article_separators,
    without_engine_service_note,
)

log = logging.getLogger(__name__)

DEFAULT_RULES_PATH = Path(__file__).with_name("work_rules.csv")
COLUMNS = ("формулировка", "работа 1С", "условие", "режим", "текст вопроса")
AUTO, CONFIRM = "авто", "подтвердить"
_ANY, _NO_CODES, _WITH_FILTERS = "нет", "без кодов", "с фильтрами"

_LOOKALIKES = str.maketrans("аеёкмнорстух", "aeekmhopctyx")
_CODE_GROUP = re.compile(r"\s*\+?\s*\(([^()]*)\)")
_WORD = re.compile(r"\w+")
_PUNCTUATION = ".,;:"


class WorkRulesError(ValueError):
    """The rules file cannot be used."""


def _word(text: str) -> str:
    """One word of a wording; a model mark such as "х50" may be typed with Cyrillic letters."""
    text = text.casefold().replace("ё", "е")
    return text.translate(_LOOKALIKES) if any(ch.isdigit() for ch in text) else text


@dataclass(frozen=True)
class _Slot:
    words: frozenset[str]
    optional: bool = False


def _parse_wording(text: str, where: str) -> tuple[_Slot, ...]:
    slots = []
    for token in text.split():
        optional = token.startswith("[") and token.endswith("]")
        alternatives = [_word(part) for part in (token[1:-1] if optional else token).split("/")]
        if not all(_WORD.fullmatch(part) for part in alternatives):
            raise WorkRulesError(f"{where}: в формулировке допустимы только слова, «/» и «[ ]»: {token!r}")
        slots.append(_Slot(frozenset(alternatives), optional))
    if not slots or all(slot.optional for slot in slots):
        raise WorkRulesError(f"{where}: пустая формулировка")
    return tuple(slots)


def _fits(slots: tuple[_Slot, ...], words: tuple[str, ...]) -> bool:
    if not slots:
        return not words
    slot, rest = slots[0], slots[1:]
    if words and words[0] in slot.words and _fits(rest, words[1:]):
        return True
    return slot.optional and _fits(rest, words)


@dataclass(frozen=True)
class WorkRule:
    wording: str
    slots: tuple[_Slot, ...]
    works: tuple[str, ...]
    condition: str
    filter_words: str
    mode: str
    question: str

    def fits(self, words: tuple[str, ...]) -> bool:
        return _fits(self.slots, words)


@dataclass(frozen=True)
class RuleMatch:
    rule: WorkRule

    @property
    def works(self) -> tuple[str, ...]:
        return self.rule.works

    @property
    def auto(self) -> bool:
        return self.rule.mode == AUTO

    @property
    def question(self) -> str:
        return self.rule.question


def _parse_condition(text: str, where: str) -> tuple[str, str]:
    value = " ".join(text.casefold().split())
    if value == _ANY or value == _NO_CODES:
        return value, ""
    if value.startswith(_WITH_FILTERS + " ") and value[len(_WITH_FILTERS):].strip():
        return _WITH_FILTERS, value[len(_WITH_FILTERS):].strip()
    raise WorkRulesError(f"{where}: условие должно быть «нет», «без кодов» или «с фильтрами <слово>», а не {text!r}")


def _split_works(text: str) -> tuple[str, ...]:
    return tuple(name for part in text.split("|") if (name := " ".join(part.split())))


def parse_work_rules(text: str) -> tuple[WorkRule, ...]:
    lines = [line for line in text.lstrip("﻿").splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        raise WorkRulesError("В файле правил нет строк.")
    delimiter = ";" if ";" in lines[0] else "\t"
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
    header = tuple(" ".join(cell.casefold().split()) for cell in rows[0])
    if header != tuple(column.casefold() for column in COLUMNS):
        raise WorkRulesError("Первая строка файла правил должна быть: " + ";".join(COLUMNS))
    rules = []
    for number, row in enumerate(rows[1:], 2):
        where = f"правило {number - 1}"
        cells = [*row, *[""] * (len(COLUMNS) - len(row))]
        if len(row) > len(COLUMNS) or not any(cell.strip() for cell in row):
            raise WorkRulesError(f"{where}: ожидается {len(COLUMNS)} колонок через «{delimiter}»")
        wording, work, condition, mode, question = (" ".join(cell.split()) for cell in cells[:5])
        mode = mode.casefold()
        works = _split_works(work)
        if mode not in {AUTO, CONFIRM}:
            raise WorkRulesError(f"{where}: режим должен быть «авто» или «подтвердить», а не {mode!r}")
        if not works or (mode == AUTO and len(works) != 1):
            raise WorkRulesError(f"{where}: для режима «авто» нужна ровно одна работа 1С")
        if mode == CONFIRM and not question:
            raise WorkRulesError(f"{where}: для режима «подтвердить» нужен текст вопроса")
        kind, filter_words = _parse_condition(condition, where)
        rules.append(WorkRule(wording, _parse_wording(wording, where), works, kind, filter_words, mode, question))
    return tuple(rules)


def line_wording(name: str, part_codes=()) -> tuple[tuple[str, ...], bool] | None:
    """Words of a work line without bracketed part codes and the trailing shop note.

    The second value tells whether the line named part codes.  Anything that is not a
    plain word (a stray "+", a quantity in brackets that is not a code) leaves no wording.
    """
    keys = {normalize_article(code) for code in part_codes} - {""}
    had_codes = False

    def drop(match: re.Match[str]) -> str:
        nonlocal had_codes
        content = match[1].strip()
        # A bracket is a code when it is a known one or looks like one: it has a digit and no long Russian word.
        if normalize_article(content) in keys or (
                re.search(r"\d", content) and not re.search(r"[а-яё]{4,}", content.casefold())):
            had_codes = True
            return " "
        return match[0]

    text = without_engine_service_article_separators(name)
    text = _CODE_GROUP.sub(drop, without_engine_service_note(" ".join(text.split())))
    words = [token.strip(_PUNCTUATION) for token in text.split()]
    words = [word for word in words if word]
    if not words or not all(_WORD.fullmatch(word) for word in words):
        return None
    return tuple(_word(word) for word in words), had_codes


FilterCheck = Callable[[str], bool]


class WorkRules:
    def __init__(self, rules: tuple[WorkRule, ...], source: str = ""):
        self.rules = rules
        self.source = source

    def match(self, draft: Draft, index: int, has_filter: FilterCheck) -> RuleMatch | None:
        """The first rule that fits the line.  ``has_filter(words)`` tells whether a part of
        this line is confirmed in the materials list as a filter with those words in its name."""
        line = draft.works[index]
        if draft.is_supplier_pdf or not line.performed or line.one_c_ref:
            return None
        wording = line_wording(line.name, [*line.part_codes, *line.column_part_codes])
        if wording is None:
            return None
        words, bracket_codes = wording
        has_codes = bracket_codes or bool(line.part_codes or line.column_part_codes)
        for rule in self.rules:
            if not rule.fits(words):
                continue
            if rule.condition == _NO_CODES and has_codes:
                continue
            if rule.condition == _WITH_FILTERS and not (has_codes and has_filter(rule.filter_words)):
                continue
            return RuleMatch(rule)
        return None


def load_work_rules(path: Path | None = None) -> WorkRules:
    path = Path(path) if path else DEFAULT_RULES_PATH
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise WorkRulesError(f"Не удалось прочитать файл правил {path}: {exc.strerror or exc}") from exc
    except UnicodeDecodeError as exc:
        raise WorkRulesError(f"Файл правил {path} должен быть в кодировке UTF-8.") from exc
    return WorkRules(parse_work_rules(text), str(path))


_lock = threading.RLock()
_loaded: dict[Path, tuple[tuple[int, int], WorkRules]] = {}


def work_rules_for(path: Path | None = None) -> WorkRules:
    """The rules of this file, re-read when the file changes.  A file that was broken by an
    edit does not stop orders: the last readable version (or the packaged one) stays in force."""
    path = Path(path) if path else DEFAULT_RULES_PATH
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = (0, 0)
    with _lock:
        cached = _loaded.get(path)
        if cached and cached[0] == stamp:
            return cached[1]
        try:
            rules = load_work_rules(path)
        except WorkRulesError:
            log.exception("Файл правил работ не прочитан, действует предыдущая версия: %s", path)
            if cached:
                fallback = cached[1]
            elif path != DEFAULT_RULES_PATH:
                fallback = work_rules_for(DEFAULT_RULES_PATH)
            else:
                raise
            _loaded[path] = (stamp, fallback)  # report a broken file once per edit, not on every order
            return fallback
        _loaded[path] = (stamp, rules)
        return rules
