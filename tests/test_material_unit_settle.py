"""Exercise material-unit readback with a deterministic, unsaved 1C grid."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from zakaz import one_c_fill_rows as rows
from zakaz import one_c_recheck as recheck
from zakaz.one_c_fill import FillMaterial
from zakaz.one_c_worker import OneCReadError

ENGINE = FillMaterial(3, "Масло моторное SAE 5W-30", None, None, "л", Decimal(5))
SINTEC = replace(ENGINE, name="Масло моторное Sintec Platinum 7000 SAE 5W-30")
GEARBOX = FillMaterial(4, "Масло АКПП", None, None, "л", Decimal(7))
FILTERS = tuple(FillMaterial(i, f"Фильтр {i + 1}", None, None, "шт", Decimal(1)) for i in range(3))


class Clock:
    elapsed = 0

    def monotonic(self):
        return self.elapsed / 1000

    perf_counter = monotonic

    def wait_for_timeout(self, ms):
        self.elapsed += ms


class MaterialGrid(rows._Grid):
    def __init__(self, clock, oil_changes, *, with_unit=True, unit_on_readback=None, oil=ENGINE):
        self.clock = clock
        self.oil = oil
        self.oil_changes = oil_changes
        self.unit_on_readback = unit_on_readback
        self.columns = {"name": "2", "article": "5", "planned": "8", "actual": "9"}
        if with_unit:
            self.columns["unit"] = "7"
        self.form = SimpleNamespace(page=clock, select_reference=self.select_reference, check=lambda: None,
                                    prefix="form", frame=SimpleNamespace(locator=lambda _: self))
        self.root = self
        self.lookups = []
        self.edits = []
        self.removed = []
        self.shown = []
        self.oil_selected_at = None
        self.readback = False

    def count(self):
        return 1

    def click(self, **kwargs):
        self.readback = True

    def wait_for(self, **kwargs):
        pass

    def snapshot(self):
        shown = [row.copy() for row in self.shown]
        if self.oil_selected_at is not None and len(shown) > self.oil.index and self.shown[3]["2"] == self.oil.name:
            oil_age = self.clock.elapsed - self.oil_selected_at
            oil = shown[self.oil.index]
            for at_ms, cells in self.oil_changes:
                if at_ms <= oil_age:
                    oil.update(cells)
            if self.readback and self.unit_on_readback is not None:
                oil["7"] = self.unit_on_readback
        return shown

    def add(self):
        before = self.snapshot()
        self.shown.append({"0": str(len(before) + 1), "2": "", "5": "", "7": "", "8": "", "9": ""})
        return before

    def editor(self, before, key):
        assert key == "name"
        self.require_row(before)
        return "material"

    def select_reference(self, suffix, query, matches):
        assert suffix == "material" and matches(query)
        self.lookups.append(query)
        row = self.shown[-1]
        row["2"] = query
        row["5"] = "OIL-530" if query == ENGINE.name else ""
        row["7"] = "л" if query == GEARBOX.name else "шт"
        if query == self.oil.name:
            self.oil_selected_at = self.clock.elapsed
        return query

    def focus_row(self, before, *, commit):
        assert commit
        self.require_row(before)

    def number(self, before, key, value):
        row = self.require_row(before)
        self.edits.append((row["2"], key, value, row["7"], self.clock.elapsed))
        self.shown[-1][self.columns[key]] = str(value)
        return True

    def discard(self, before, *, expected):
        assert self.require_row(before) == expected
        self.removed.append(expected)
        self.shown.pop()


def fill_materials(monkeypatch, grid, filled, pending):
    monkeypatch.setattr(rows, "time", grid.clock)
    monkeypatch.setattr(rows, "_open_grid", lambda form, materials: grid)
    rows.fill_rows(grid.form, SimpleNamespace(works=(), materials=(*FILTERS, ENGINE, GEARBOX)), filled, pending)


def test_delayed_litres_are_confirmed_on_the_selected_fourth_row(monkeypatch):
    grid = MaterialGrid(Clock(), [(150, {"7": "л"})])
    filled, pending = [], []
    fill_materials(monkeypatch, grid, filled, pending)
    assert grid.lookups == [line.name for line in (*FILTERS, ENGINE, GEARBOX)]
    assert not pending and not grid.removed
    assert "Материал 4 — количество факт" in filled
    assert "Материал 5 — количество факт" in filled
    assert [row["7"] for row in grid.snapshot()] == ["шт", "шт", "шт", "л", "л"]
    assert [row["9"] for row in grid.snapshot()] == ["1", "1", "1", "5", "7"]
    oil_edits = [edit for edit in grid.edits if edit[0] == ENGINE.name]
    assert [(key, amount, unit) for _, key, amount, unit, _ in oil_edits] == [
        ("planned", Decimal(5), "л"),
        ("actual", Decimal(5), "л"),
    ]
    assert all(at_ms >= 400 for _, _, _, _, at_ms in oil_edits)


@pytest.mark.parametrize(("changes", "with_unit", "observed"), [
    ([], True, "шт"),
    ([(0, {"7": ""})], True, "не указана"),
    ([(0, {"7": "л"})], False, "не указана"),
    ([(150, {"7": "л"}), (225, {"7": "шт"})], True, "шт"),
    ([(975, {"7": "л"})], True, "л"),
], ids=["pieces", "blank-unit", "missing-column", "transient-litres", "too-late-to-settle"])
def test_unconfirmed_oil_unit_is_reported_without_entering_quantity(monkeypatch, changes, with_unit, observed):
    grid = MaterialGrid(Clock(), changes, with_unit=with_unit)
    filled, pending = [], []
    if not with_unit:
        # Without a visible unit column, only try the material under test.
        monkeypatch.setattr(rows, "time", grid.clock)
        rows._fill_line(grid, ENGINE, "Материал 4", pending)
    else:
        fill_materials(monkeypatch, grid, filled, pending)
        assert "Материал 5 — количество факт" in filled
    assert grid.lookups.count(ENGINE.name) == 1
    assert all(edit[0] != ENGINE.name for edit in grid.edits)
    assert [row["2"] for row in grid.removed] == [ENGINE.name]
    reason, = pending
    assert reason.startswith("Материал 4 — единица измерения не подтверждена")
    assert ENGINE.name in reason and "ожидалось «л»" in reason and f"в 1С «{observed}»" in reason
    if observed == "л":
        assert "не подтверждено повторным чтением" in reason


@pytest.mark.parametrize(("column", "replacement"), [
    ("0", "44"), ("2", "Другое масло SAE 5W-30"), ("5", "ANOTHER-OIL"),
], ids=["row-number", "another-name", "another-article"])
def test_litres_on_changed_row_do_not_prove_the_selected_oil(monkeypatch, column, replacement):
    grid = MaterialGrid(Clock(), [(150, {"7": "л", column: replacement})])
    with pytest.raises(OneCReadError, match="строка изменилась во время проверки единицы измерения"):
        fill_materials(monkeypatch, grid, [], [])
    assert not grid.removed
    assert all(edit[0] != ENGINE.name for edit in grid.edits)


def test_oil_unit_is_not_accepted_if_a_preceding_row_changes(monkeypatch):
    grid = MaterialGrid(Clock(), [(150, {"7": "л"})])
    snapshot = grid.snapshot

    def redraw():
        shown = snapshot()
        if len(shown) > ENGINE.index and shown[ENGINE.index]["7"] == "л":
            shown[ENGINE.index - 1]["7"] = "л"
        return shown

    monkeypatch.setattr(grid, "snapshot", redraw)
    with pytest.raises(OneCReadError, match="Строки новой формы изменились"):
        fill_materials(monkeypatch, grid, [], [])
    assert not grid.removed
    assert all(edit[0] != ENGINE.name for edit in grid.edits)


def test_material_unit_is_still_checked_when_returning_to_the_grid(monkeypatch):
    grid = MaterialGrid(Clock(), [(150, {"7": "л"})], unit_on_readback="шт")
    filled, pending = [], []
    fill_materials(monkeypatch, grid, filled, pending)
    assert "Материал 4 — количество факт" not in filled
    assert "Материал 4 — позиция не подтверждена при повторном чтении" in pending


def sintec_plan(oil=SINTEC, *, base="Alpha", supplier=False):
    return SimpleNamespace(works=(), materials=(*FILTERS, oil, GEARBOX), target_base=base, supplier_pdf=supplier)


def run_oil_grid(monkeypatch, plan, changes=(), **kwargs):
    grid = MaterialGrid(Clock(), changes, oil=plan.materials[3], **kwargs)
    monkeypatch.setattr(rows, "time", grid.clock)
    monkeypatch.setattr(rows, "_open_grid", lambda form, materials: grid)
    filled, pending = [], []
    rows.fill_rows(grid.form, plan, filled, pending)
    return grid, filled, pending


@pytest.mark.parametrize(("quantity", "changes", "unit"), [
    ("5", [], "шт"), ("4.7", [(0, {"7": "шт."})], "шт."), ("5", [(150, {"7": "л"})], "л"),
    ("5", [(0, {"7": ""}), (150, {"7": "шт"})], "шт"),
    ("5", [(0, {"7": "л"}), (150, {"7": "шт"}), (375, {"7": "л"})], "л"),
])
def test_alpha_sintec_keeps_litres_in_the_plan_and_fills_same_quantity(monkeypatch, quantity, changes, unit):
    oil = replace(SINTEC, quantity=Decimal(quantity))
    plan = sintec_plan(oil)
    grid, filled, pending = run_oil_grid(monkeypatch, plan, changes)
    assert not pending and not grid.removed
    assert "Материал 4 — количество факт" in filled
    assert grid.lookups.count(oil.name) == 1
    assert [(k, v, u) for name, k, v, u, _ in grid.edits if name == oil.name] == [
        ("planned", oil.quantity, unit), ("actual", oil.quantity, unit),
    ]
    last_change = changes[-1][0] if changes else 0
    assert all(t >= last_change + 250 for name, _, _, _, t in grid.edits if name == oil.name)
    assert plan.materials[3] == oil and oil.unit == "л"
    assert grid.snapshot()[4]["7"] == "л" and grid.snapshot()[4]["9"] == "7"


@pytest.mark.parametrize(("plan", "changes"), [
    (sintec_plan(base="Beta"), []), (sintec_plan(base=None), []),
    (sintec_plan(replace(SINTEC, name=SINTEC.name.replace("5W-30", "5W-40"))), []),
    (sintec_plan(replace(SINTEC, name=SINTEC.name + " 4 л")), []),
    (sintec_plan(replace(SINTEC, name="Другое масло SAE 5W-30")), []),
    (sintec_plan(replace(SINTEC, unit="кг")), []),
    (sintec_plan(replace(SINTEC, one_c_ref="other-card")), []),
    (sintec_plan(), [(0, {"5": "OTHER"})]), (sintec_plan(), [(0, {"7": "канистра"})]),
    (sintec_plan(), [(0, {"7": ""})]),
])
def test_piece_litre_is_not_a_global_alias(monkeypatch, plan, changes):
    grid, _, pending = run_oil_grid(monkeypatch, plan, changes)
    assert len(pending) == 1 and "единица измерения не подтверждена" in pending[0]
    assert all(edit[0] != plan.materials[3].name for edit in grid.edits)


def test_alpha_oil_cannot_switch_units_after_quantity_entry(monkeypatch):
    grid, _, pending = run_oil_grid(monkeypatch, sintec_plan(), unit_on_readback="л")
    assert grid.shown[3]["9"] == "5"
    assert "Материал 4 — позиция не подтверждена при повторном чтении" in pending


@pytest.mark.parametrize(("base", "supplier", "column", "value", "ok"), [
    ("Alpha", False, "7", "шт", True), ("Alpha", False, "7", "л", True),
    ("Beta", False, "7", "шт", False), ("Alpha", True, "7", "шт", False),
    ("Alpha", False, "9", "4", False), ("Alpha", False, "8", "6", False),
    ("Alpha", False, "7", "кг", False), ("Alpha", False, "5", "OTHER", False),
    ("Alpha", False, "2", SINTEC.name + " 4 л", False),
])
def test_saved_oil_recheck_respects_base_card_and_both_quantities(monkeypatch, base, supplier, column, value, ok):
    grid = MaterialGrid(Clock(), [], oil=SINTEC)
    grid.name = "customer_materials"
    grid.label = "Материалы заказчика"
    grid.shown = [{"0": "1", "2": SINTEC.name, "5": "", "7": "шт", "8": "5", "9": "5"}]
    grid.shown[0][column] = value
    plan = SimpleNamespace(works=(), materials=(SINTEC,), target_base=base, supplier_pdf=supplier)
    monkeypatch.setattr(rows, "time", grid.clock)
    monkeypatch.setattr(recheck, "time", grid.clock)
    monkeypatch.setattr(recheck, "_record_grid", lambda _g, _k, data, proofs, _p: proofs.append(data))
    empty = MaterialGrid(grid.clock, [])
    monkeypatch.setattr(recheck, "_open_named_grid", lambda _, keys: grid if "materials" in keys else empty)
    monkeypatch.setattr(recheck, "same_rows", lambda _, proofs: proofs == [[], grid.snapshot(), []])
    form = SimpleNamespace(**vars(grid.form), page_id="page", field=lambda _: grid)
    if ok:
        proofs = recheck.verify_saved_grids(form, plan, form.check)
        assert proofs[1][0]["7"] == value
    else:
        with pytest.raises(OneCReadError, match="позиция|количество|поле"):
            recheck.verify_saved_grids(form, plan, form.check)
    assert not grid.edits and not grid.lookups
