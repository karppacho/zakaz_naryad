"""Measure how the bot picks 1C works for work-order lines against the gold table.

    uv run python tools/eval_work_match.py [--db COPY.db] [--json]

The gold table is tests/fixtures/work_match_gold.json (plan section 4).  The tool
needs no network and no production database.  It runs the REAL bot code on a
temporary SQLite file built from the fixture; no matching logic is repeated here.

Seam with the bot (everything else is the fixture and bookkeeping), class BotSeam:
  * zakaz.service.DraftService          - temporary database, batches, drafts;
  * zakaz.catalog_store.CatalogStore    - installs the works / materials catalogues;
  * zakaz.order_preflight.resolve_works - the decision for an order (first question);
  * zakaz.order_preflight.confirm_work  - the human's answer, with or without memory;
  * zakaz.order_preflight.catalog_tag   - the button id of a catalogue item.
Packages that change the internals (memory key, rules, model hint) are seen by the
measurement without changes here, as long as these four calls keep their meaning.

Modes:
  cold - no memory: every order alone; every question is answered with the gold work
         as a local choice of that order (remember=False).
  warm - orders in sequence; the "human" answers every question with the gold work and
         the answer is remembered (remember=True), like a worker in the bot.  Counts
         how often one wording is asked again.

--db PATH: additionally the cold run with the works / materials catalogues and the
material aliases of a COPY of the database (the file is copied to a temporary folder
first and never written); the decisions are compared line by line with the fixture run.
--json prints the machine readable result of all runs (for before/after comparison).

--llm (PAID, only with the user's permission): the bot also asks the OpenAI model for the hint of
every line that goes to a question (zakaz.work_suggest).  The key is read from the environment
(ZAKAZ_OPENAI_API_KEY) or from the file given with --env-file.  The tool prints how many requests
were sent in each mode; a wording is asked once per mode (the answer is kept in the temporary
database of the mode).  Without --llm the model is never called.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image  # noqa: E402

from zakaz.catalog import CatalogItem, CatalogSnapshot  # noqa: E402
from zakaz.catalog_store import CatalogStore  # noqa: E402
from zakaz.config import Settings  # noqa: E402
from zakaz.domain import Draft  # noqa: E402
from zakaz.order_preflight import catalog_tag, confirm_work, resolve_works  # noqa: E402
from zakaz.service import DraftService  # noqa: E402
from zakaz.storage import MaterialAliasRow  # noqa: E402
from zakaz.work_suggest import Client, WorkSuggester  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "work_match_gold.json"
OWNER = 1  # synthetic worker; never a real Telegram id
ADMIN = 2
PLACEHOLDER = "Слесарные работы"  # answer for a wording whose gold work is not in the catalogue

AUTO, CONFIRM, CONFIRM_FIRST = "auto", "confirm", "confirm_first_time"
AUTO_IF_IN_CATALOG, AUTO_IF_PART = "auto_if_in_catalog", "auto_if_part_matched"


def load_fixture(path: Path = FIXTURE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class Catalogs:
    works: CatalogSnapshot
    materials: CatalogSnapshot
    aliases: list[dict]


def fixture_catalogs(fixture: dict) -> Catalogs:
    def snapshot(block):
        return CatalogSnapshot(source_sha256=block["source_sha256"],
                               items=[CatalogItem(**item) for item in block["items"]])
    return Catalogs(snapshot(fixture["works_catalog"]), snapshot(fixture["materials_catalog"]), fixture["aliases"])


def database_catalogs(db: Path) -> Catalogs:
    """Read the catalogues from a temporary COPY; the original is never opened for writing."""
    folder = Path(tempfile.mkdtemp(prefix="work-match-db-"))
    try:
        copy = folder / "copy.db"
        shutil.copy2(db, copy)
        connection = sqlite3.connect(f"file:{copy.as_posix()}?mode=ro", uri=True)
        try:
            def snapshot(kind):
                sha = connection.execute("select source_sha256 from one_c_catalogs where kind=?", (kind,)).fetchone()[0]
                rows = connection.execute("select local_id, name, code, article from one_c_catalog_items "
                                          "where kind=? order by ordinal", (kind,)).fetchall()
                return CatalogSnapshot(source_sha256=sha, items=[
                    CatalogItem(id=a, name=b, code=c or "", article=d or "") for a, b, c, d in rows])
            aliases = [{"source_article": a, "code": b, "name": c, "article": d, "revision": e}
                       for a, b, c, d, e in connection.execute(
                           "select source_article, catalog_code, catalog_name, catalog_article, revision "
                           "from material_aliases")]
            return Catalogs(snapshot("works"), snapshot("materials"), aliases)
        finally:
            connection.close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def build_draft(case: dict) -> Draft:
    return Draft.model_validate(case["draft"])


@dataclass
class LineResult:
    case: str
    order: str
    variant: bool
    line: int
    text: str
    expected: str
    mode: str
    formulation: str
    outcome: str = ""  # auto_correct | auto_wrong | asked | unresolved
    absent: bool = False  # the gold work is not in the catalogue: asking is the right outcome
    chosen: str | None = None  # auto choice (work name)
    list_names: list[str] = field(default_factory=list)  # the offered list of an asked question
    gold_in_list: bool = False
    gold_first: bool = False
    suggested: list[str] = field(default_factory=list)
    model_first: bool = False  # the first button is the model's hint
    reason: str = ""
    repeat: bool = False  # warm: the same wording was asked before


class BotSeam:
    """The only place that talks to the bot's decision code."""

    def __init__(self, service: DraftService, owner: int = OWNER):
        self.service, self.owner, self._pages = service, owner, 0

    @classmethod
    async def create(cls, folder: Path, catalogs: Catalogs, *, client: Client | None = None,
                     model: str = "gpt-5.4-mini") -> BotSeam:
        # Settings carry no OpenAI key: the model is asked only through ``client`` (a paid one with --llm).
        settings = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{folder / 'eval.db'}",
                            storage_dir=folder / "files", admin_id=ADMIN, initial_worker_ids=str(OWNER))
        service = DraftService(settings)
        service.work_suggester = WorkSuggester(client, service.sessions, model=model)
        await service.initialize()
        store = CatalogStore(service.sessions)
        await store.replace("works", catalogs.works, expected_count=len(catalogs.works.items))
        await store.replace("materials", catalogs.materials, expected_count=len(catalogs.materials.items))
        async with service.sessions.begin() as session:
            for alias in catalogs.aliases:
                session.add(MaterialAliasRow(
                    source_article=alias["source_article"], catalog_code=alias["code"], catalog_name=alias["name"],
                    catalog_article=alias["article"], revision=alias["revision"], confirmed_by=OWNER,
                    confirmed_at=datetime.now(UTC)))
        return cls(service)

    async def close(self) -> None:
        await self.service.close()

    async def save(self, draft: Draft):
        batch = await self.service.create_batch(self.owner)
        self._pages += 1
        image = io.BytesIO()
        Image.new("RGB", (100, 100), (self._pages % 256, self._pages // 256 % 256, 7)).save(image, "JPEG")
        page = await self.service.add_page(self.owner, batch.id, image.getvalue(), "eval.jpg")
        return await self.service.save_draft(self.owner, batch.id, draft, [page.id])

    async def resolve(self, record):
        async with self.service.sessions() as session:
            return await resolve_works(session, record.content, record.id, record.version,
                                       suggester=self.service.work_suggester)

    async def answer(self, record, question, item: CatalogItem, *, remember: bool) -> None:
        await confirm_work(self.service, self.owner, record.id, record.version, question.index,
                           question.stamp, catalog_tag(item), remember=remember)


def _identity(catalog: CatalogSnapshot, name: str, ident: str | None) -> CatalogItem | None:
    """Gold work in this catalogue: by local id (when the name agrees), else by exact name."""
    by_id = {item.id: item for item in catalog.items}
    if ident and ident in by_id and by_id[ident].name == name:
        return by_id[ident]
    named = [item for item in catalog.items if item.name == name]
    return named[0] if len(named) == 1 else None


async def run_case(seam: BotSeam, case: dict, catalogs: Catalogs, *, remember: bool, seen: set[str],
                   unpaid_questions: list[str]) -> list[LineResult]:
    draft = build_draft(case)
    record = await seam.save(draft)
    gold = {entry["line"]: entry for entry in case["gold"]}
    results: dict[int, LineResult] = {}
    for line, entry in gold.items():
        results[line] = LineResult(case["id"], case["order"], case["variant"], line, draft.works[line].name,
                                   entry["expected"], entry["mode"], entry["formulation"])
    final = None
    asked_lines: set[int] = set()
    for _ in range(len(draft.works) + 2):
        resolution = await seam.resolve(record)
        question = resolution.pending
        if question is None:
            final = resolution.draft
            break
        line = question.index
        if line in asked_lines or question.catalog is None:
            break  # the same question again: the bot cannot proceed
        asked_lines.add(line)
        result = results.get(line)
        if result is None:
            unpaid_questions.append(f"{case['id']}/{line}: {draft.works[line].name}")
            await seam.answer(record, question, _by_name(catalogs.works, PLACEHOLDER), remember=False)
            continue
        offered = [item.name for item in question.choices]
        target = _identity(catalogs.works, result.expected, gold[line].get("expected_id"))
        result.absent = target is None
        result.outcome = "asked"
        result.list_names = offered
        result.suggested = sorted(item.name for item in question.choices if item.id in question.suggested_ids)
        result.model_first = bool(question.choices) and question.choices[0].id == question.model_id
        result.reason = question.reason
        if target is not None:
            ids = [item.id for item in question.choices]
            result.gold_in_list = target.id in ids
            result.gold_first = bool(ids) and ids[0] == target.id
        result.repeat = result.formulation in seen and not result.absent
        seen.add(result.formulation)
        if target is None:
            # The human cannot pick what the catalogue lacks: a local, unremembered placeholder.
            await seam.answer(record, question, _by_name(catalogs.works, PLACEHOLDER), remember=False)
        else:
            await seam.answer(record, question, target, remember=remember)
    for line, result in results.items():
        if result.outcome == "asked":
            continue
        if final is None:
            result.outcome = "unresolved"
            continue
        chosen = final.works[line].one_c_name
        target = _identity(catalogs.works, result.expected, gold[line].get("expected_id"))
        result.absent = target is None
        result.chosen = chosen
        picked = [item for item in catalogs.works.items if item.name == chosen] if chosen else []
        result.outcome = ("auto_correct" if target is not None and len(picked) == 1 and picked[0].id == target.id
                          else "auto_wrong" if chosen else "unresolved")
    return [results[line] for line in sorted(results)]


def _by_name(catalog: CatalogSnapshot, name: str) -> CatalogItem:
    return next(item for item in catalog.items if item.name == name)


async def run_mode(fixture: dict, catalogs: Catalogs, *, warm: bool, client: Client | None = None,
                   requests: dict[str, int] | None = None, name: str = "",
                   model: str = "gpt-5.4-mini") -> tuple[list[LineResult], list[str]]:
    folder = Path(tempfile.mkdtemp(prefix="work-match-eval-"))
    seam = await BotSeam.create(folder, catalogs, client=client, model=model)
    try:
        results: list[LineResult] = []
        unpaid: list[str] = []
        seen: set[str] = set()
        for case in fixture["cases"]:
            if not warm:
                seen = set()  # cold: nothing is known from earlier orders
            results.extend(await run_case(seam, case, catalogs, remember=warm, seen=seen, unpaid_questions=unpaid))
        return results, unpaid
    finally:
        if requests is not None:
            requests[name] = seam.service.work_suggester.requests
        await seam.close()
        shutil.rmtree(folder, ignore_errors=True)


def summarize(results: list[LineResult], *, primary_only: bool = False) -> dict:
    rows = [row for row in results if not (primary_only and row.variant)]
    asked = [row for row in rows if row.outcome == "asked" and not row.absent]
    absent = [row for row in rows if row.absent]
    auto_target = [row for row in rows if row.mode == AUTO or (row.mode == AUTO_IF_IN_CATALOG and not row.absent)]
    by_mode = {}
    for mode in (AUTO, CONFIRM, CONFIRM_FIRST, AUTO_IF_IN_CATALOG, AUTO_IF_PART):
        group = [row for row in rows if row.mode == mode]
        by_mode[mode] = {"lines": len(group),
                         "auto_correct": sum(r.outcome == "auto_correct" for r in group),
                         "auto_wrong": sum(r.outcome == "auto_wrong" for r in group),
                         "asked": sum(r.outcome == "asked" for r in group)}
    return {
        "lines": len(rows),
        "auto_correct": sum(r.outcome == "auto_correct" for r in rows),
        "auto_wrong": sum(r.outcome == "auto_wrong" for r in rows),
        "asked": len(asked),
        "asked_gold_in_list": sum(r.gold_in_list for r in asked),
        "asked_gold_first": sum(r.gold_first for r in asked),
        "asked_not_first": sum(not r.gold_first for r in asked),
        "asked_model_first": sum(r.model_first for r in asked),
        "empty_or_wrong_list": sum(not r.gold_in_list for r in asked),
        "empty_list": sum(not r.list_names for r in asked),
        "absent_in_catalog": {"lines": len(absent), "asked": sum(r.outcome == "asked" for r in absent),
                              "auto": sum(r.outcome in ("auto_correct", "auto_wrong") for r in absent)},
        "unresolved": sum(r.outcome == "unresolved" for r in rows),
        "auto_mode_lines": len(auto_target),
        "auto_mode_auto_correct": sum(r.outcome == "auto_correct" for r in auto_target),
        "repeat_asks": sum(r.repeat for r in rows),
        "by_mode": by_mode,
    }


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "-"


@dataclass
class Report:
    cold: list[LineResult]
    warm: list[LineResult]
    cold_unpaid: list[str]
    warm_unpaid: list[str]
    unpaid_lines: int
    db_cold: list[LineResult] | None = None
    llm_requests: dict[str, int] | None = None  # requests to the model per mode (None: the model was off)

    def as_dict(self, fixture: dict) -> dict:
        data = {
            "fixture": {"cases": len(fixture["cases"]), "gold_lines": len(self.cold),
                        "primary_gold_lines": sum(not r.variant for r in self.cold),
                        "unpaid_or_skipped_lines": self.unpaid_lines,
                        "works_catalog": len(fixture["works_catalog"]["items"]),
                        "materials_catalog": len(fixture["materials_catalog"]["items"])},
            "ratchet": fixture.get("ratchet", {}),
            "cold": {"all": summarize(self.cold), "primary": summarize(self.cold, primary_only=True),
                     "questions_on_unpaid_lines": len(self.cold_unpaid)},
            "warm": {"all": summarize(self.warm), "primary": summarize(self.warm, primary_only=True),
                     "questions_on_unpaid_lines": len(self.warm_unpaid),
                     "repeated_formulations": sorted({r.formulation for r in self.warm if r.repeat})},
            "lines": {"cold": [asdict(r) for r in self.cold], "warm": [asdict(r) for r in self.warm]},
        }
        if self.llm_requests is not None:
            data["llm_requests"] = self.llm_requests
        if self.db_cold is not None:
            data["db_cold"] = {"all": summarize(self.db_cold),
                               "differences_from_fixture": compare(self.cold, self.db_cold)}
        return data


def compare(a: list[LineResult], b: list[LineResult]) -> list[dict]:
    keys = ("outcome", "chosen", "list_names")
    return [{"case": x.case, "line": x.line, "text": x.text,
             **{f"fixture_{k}": getattr(x, k) for k in keys}, **{f"db_{k}": getattr(y, k) for k in keys}}
            for x, y in zip(a, b, strict=True) if any(getattr(x, k) != getattr(y, k) for k in keys)]


def count_unpaid(fixture: dict) -> int:
    return sum(len(case["draft"]["works"]) - len(case["gold"]) for case in fixture["cases"])


async def evaluate(fixture: dict | None = None, *, db: Path | None = None, client: Client | None = None,
                   model: str = "gpt-5.4-mini") -> Report:
    """``client`` (a model client of zakaz.work_suggest) switches the hint of the model on; None: off."""
    fixture = fixture or load_fixture()
    catalogs = fixture_catalogs(fixture)
    requests: dict[str, int] = {}
    # Independent temporary databases: the modes run side by side to keep the run short.
    runs = [run_mode(fixture, catalogs, warm=False, client=client, requests=requests, name="cold", model=model),
            run_mode(fixture, catalogs, warm=True, client=client, requests=requests, name="warm", model=model)]
    if db is not None:
        runs.append(run_mode(fixture, database_catalogs(db), warm=False, client=client,
                             requests=requests, name="db_cold", model=model))
    (cold, cold_unpaid), (warm, warm_unpaid), *extra = await asyncio.gather(*runs)
    report = Report(cold, warm, cold_unpaid, warm_unpaid, count_unpaid(fixture))
    if client is not None:
        report.llm_requests = requests
    if extra:
        report.db_cold = extra[0][0]
    return report


def _print_summary(title: str, data: dict) -> None:
    print(f"\n== {title}")
    for scope, label in (("all", "все строки"), ("primary", "без вариантов прочтения")):
        s = data[scope]
        a = s["absent_in_catalog"]
        print(f"[{label}] строк эталона: {s['lines']}")
        print(f"  auto_correct={s['auto_correct']}  auto_wrong={s['auto_wrong']}  asked={s['asked']}  "
              f"unresolved={s['unresolved']}")
        print(f"  asked: верный в списке {s['asked_gold_in_list']}/{s['asked']} ({_pct(s['asked_gold_in_list'], s['asked'])}), "
              f"первым {s['asked_gold_first']}/{s['asked']} ({_pct(s['asked_gold_first'], s['asked'])}) "
              f"(из них первой кнопкой подсказка модели: {s['asked_model_first']}); "
              f"empty_or_wrong_list={s['empty_or_wrong_list']} (пустой список: {s['empty_list']})")
        print(f"  строки режима «авто»: выбрано само {s['auto_mode_auto_correct']}/{s['auto_mode_lines']} "
              f"({_pct(s['auto_mode_auto_correct'], s['auto_mode_lines'])})")
        print(f"  работы нет в справочнике: строк {a['lines']}, вопрос {a['asked']}, автовыбор {a['auto']} (должно быть 0)")
        if title.startswith("Тёплый"):
            print(f"  повторно спрошено формулировок: {s['repeat_asks']}")
    print(f"  вопросов по неоплачиваемым строкам: {data['questions_on_unpaid_lines']} (ожидается 0)")


def _print_modes(data: dict) -> None:
    print("\n== Разбивка по режимам эталона (холодный режим, все строки)")
    names = {AUTO: "авто", CONFIRM: "подтвердить", CONFIRM_FIRST: "подтвердить 1-й раз, дальше авто",
             AUTO_IF_IN_CATALOG: "авто, если работа есть в справочнике",
             AUTO_IF_PART: "авто, если деталь - подшипник ступицы"}
    for mode, stats in data["cold"]["all"]["by_mode"].items():
        print(f"  {names[mode]:<42} строк {stats['lines']:>3}: само верно {stats['auto_correct']:>3}, "
              f"само неверно {stats['auto_wrong']}, вопрос {stats['asked']:>3}")


def _print_table(title: str, rows: list[LineResult], *, warm: bool) -> None:
    bad = [r for r in rows if r.outcome in ("auto_wrong", "unresolved")
           or (r.outcome == "asked" and not r.absent
               and (not r.gold_first or (warm and r.repeat) or r.mode in (AUTO, AUTO_IF_IN_CATALOG)))]
    print(f"\n== {title}: {len(bad)} расхождений")
    if not bad:
        return
    print(f"{'заказ':<7}{'стр':<4}{'строка':<48}{'эталон':<38}{'режим':<20}{'итог':<12}решение бота / первый вариант [верный: позиция в списке из N]")
    for r in bad:
        if r.outcome == "asked":
            names = r.list_names
            position = (names.index(r.expected) + 1) if r.expected in names else None
            where = f"{names[0] if names else '(пусто)'} [верный: {position or 'нет'} из {len(names)}]"
            if warm and r.repeat:
                where += " ПОВТОР"
        else:
            where = r.chosen or "-"
        print(f"{r.case:<7}{r.line:<4}{r.text[:46]:<48}{r.expected[:36]:<38}{r.mode[:18]:<20}{r.outcome:<12}{where}")


def print_report(report: Report, fixture: dict) -> None:
    data = report.as_dict(fixture)
    f = data["fixture"]
    print(f"Эталон: {f['cases']} заказов (черновиков), {f['gold_lines']} платных строк эталона "
          f"({f['primary_gold_lines']} без вариантов прочтения), строк без выбора (цена 0 / не выполнены): "
          f"{f['unpaid_or_skipped_lines']}; справочник работ {f['works_catalog']}, материалов в фикстуре {f['materials_catalog']}")
    _print_summary("Холодный режим (без памяти, каждый заказ отдельно)", data["cold"])
    _print_summary("Тёплый режим (заказы по порядку, ответы запоминаются)", data["warm"])
    _print_modes(data)
    print("\n== Храповик (tests/fixtures/work_match_gold.json -> ratchet)")
    r = data["ratchet"]
    cold, warm = data["cold"]["all"], data["warm"]["all"]
    checks = [("cold auto_correct", cold["auto_correct"], f">= {r.get('cold_auto_correct')}",
               cold["auto_correct"] >= r.get("cold_auto_correct", 0)),
              ("cold auto_wrong", cold["auto_wrong"], f"== {r.get('cold_auto_wrong', 0)}", cold["auto_wrong"] == 0),
              ("warm auto_wrong", warm["auto_wrong"], f"== {r.get('warm_auto_wrong', 0)}", warm["auto_wrong"] == 0),
              ("cold empty/wrong list", cold["empty_or_wrong_list"], f"<= {r.get('cold_empty_or_wrong_list')}",
               cold["empty_or_wrong_list"] <= r.get("cold_empty_or_wrong_list", 10**9)),
              ("cold asked not first", cold["asked_not_first"], f"<= {r.get('cold_asked_not_first')}",
               cold["asked_not_first"] <= r.get("cold_asked_not_first", 10**9)),
              ("warm repeat_asks", warm["repeat_asks"], f"<= {r.get('warm_repeat_asks')}",
               warm["repeat_asks"] <= r.get("warm_repeat_asks", 10**9))]
    for name, value, need, ok in checks:
        print(f"  {name:<22}{value:>4}  нужно {need:<8} {'OK' if ok else 'НАРУШЕНО'}")
    _print_table("Расхождения, холодный режим", report.cold, warm=False)
    _print_table("Расхождения, тёплый режим", report.warm, warm=True)
    if report.cold_unpaid or report.warm_unpaid:
        print("\nВопросы по неоплачиваемым строкам:", *report.cold_unpaid, *report.warm_unpaid, sep="\n  ")
    if report.llm_requests is not None:
        print("\n== Запросы к модели (платные):", ", ".join(f"{k} {v}" for k, v in report.llm_requests.items()),
              f"; всего {sum(report.llm_requests.values())}")
    if report.db_cold is not None:
        diff = data["db_cold"]["differences_from_fixture"]
        s = data["db_cold"]["all"]
        print(f"\n== По копии базы (полные справочники), холодный режим: auto_correct={s['auto_correct']} "
              f"auto_wrong={s['auto_wrong']} asked={s['asked']}; расхождений с фикстурой: {len(diff)}")
        for d in diff:
            print("  ", d)


def llm_client(env_file: Path | None) -> tuple[Client, str]:
    """The paid client of the bot (the key from the environment or the file; the file is only read)."""
    from zakaz.work_suggest import openai_client

    settings = Settings(_env_file=env_file)
    key = settings.openai_api_key
    if key is None or not key.get_secret_value().strip():
        raise SystemExit("Для --llm задайте ZAKAZ_OPENAI_API_KEY в окружении или через --env-file")
    return openai_client(key, settings.work_suggest_timeout_seconds), settings.work_suggest_model or settings.openai_model


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, help="copy of zakaz.db: extra cold run with its full catalogues")
    parser.add_argument("--json", action="store_true", help="print the machine readable result only")
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--llm", action="store_true",
                        help="PAID: also ask the OpenAI model for the hint of every question (needs the user's permission)")
    parser.add_argument("--env-file", type=Path, help="file with ZAKAZ_OPENAI_API_KEY for --llm (default: the environment)")
    args = parser.parse_args(argv)
    fixture = load_fixture(args.fixture)
    client, model = llm_client(args.env_file) if args.llm else (None, "gpt-5.4-mini")
    report = asyncio.run(evaluate(fixture, db=args.db, client=client, model=model))
    if args.json:
        print(json.dumps(report.as_dict(fixture), ensure_ascii=False, indent=1))
    else:
        print_report(report, fixture)
    data = report.as_dict(fixture)
    return 1 if data["cold"]["all"]["auto_wrong"] or data["warm"]["all"]["auto_wrong"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
