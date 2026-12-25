"""Zero-price photo orders must still prove the source, stock rows and the actual save."""

import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from test_one_c_fill_form import completed_editor, editor  # noqa: F401
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.one_c_fill import PLAN, prepare_fill, validate_pdf_payload
from zakaz.one_c_test_save import save_new_test_order
from zakaz.photo_reading import PhotoWorkReading


def zero_draft():
    return Draft(
        plate="А123ВС799", model="Лада", mileage=7000, total=0,
        works=[
            WorkLine(name="Замена фильтра", quantity=1, price=0, amount=0, part_codes=["M123"]),
            WorkLine(name="Замена помпы", quantity=1, price=0, amount=0, part_codes=["P456"]),
        ],
        materials=[
            MaterialProposal(name="Фильтр M123", article="M123", unit="шт", quantity=1, source_work=0),
            MaterialProposal(name="Помпа P456", article="P456", unit="шт", quantity=1, source_work=1),
        ],
    )


def test_zero_photo_approval_survives_queue_without_changing_saved_payload():
    draft = zero_draft()
    plan = prepare_fill(draft, test_save=True)
    assert plan.works == () and plan.payable_total == 0 and not plan.source_warnings
    assert [row.article for row in plan.materials] == ["M123", "P456"]
    assert all(word in plan.header.reason.upper() for word in ("ФИЛЬТР", "ПОМП"))
    payload = PLAN.dump_python(plan, mode="json")
    assert "verified_zero_photo" not in payload
    assert plan.verified_zero_photo
    assert validate_pdf_payload(draft, payload, "test_save") == plan
    assert not prepare_fill(draft).verified_zero_photo
    assert not validate_pdf_payload(draft, payload, "preview").verified_zero_photo


@pytest.mark.parametrize("case", [
    "blank", "unknown", "paid", "adjusted", "unperformed", "no-price", "unresolved", "missing-stock",
    "lost-article", "partial-article", "stale-material", "stale-quantity", "stale-reason", "stale-total",
    "forged", "wrong-index", "wrong-name", "wrong-reference", "wrong-catalog-article", "wrong-fallback",
])
def test_empty_grid_or_zero_sum_alone_never_proves_free_work(case):
    draft = zero_draft()
    payload = PLAN.dump_python(prepare_fill(draft, test_save=True), mode="json")
    if case == "blank":
        draft.works.clear()
    elif case == "unknown":
        draft.total = None
    elif case == "paid":
        draft.works[0].price = draft.works[0].amount = 100
        draft.total = 100
    elif case == "adjusted":
        draft.total, draft.adjusted_total = 100, 0
    elif case == "unperformed":
        for line in draft.works:
            line.performed = False
    elif case == "no-price":
        draft.works[0].price = None
    elif case == "unresolved":
        draft.uncertainties.append("Проверить строку")
    elif case == "missing-stock":
        draft.materials.pop()
    elif case == "wrong-index":
        draft.materials[0].source_work = 10
    elif case == "partial-article":
        draft.works[0].photo_reading = PhotoWorkReading(
            first_name="(M123)(B777)", first_bracket_articles=["M123", "B777"],
            first_articles=["M123", "B777"], first_column_articles=[],
        )
    elif case == "lost-article":
        draft.works[0].photo_reading = PhotoWorkReading(
            first_name="(M123)", first_brackets=["M123"], first_bracket_articles=["M123"],
            first_articles=[], first_column_articles=[],
        )
        draft.works[0].part_codes.clear()
        draft.materials.pop(0)
        payload = PLAN.dump_python(prepare_fill(draft, test_save=True), mode="json")
    elif case == "stale-material":
        payload["materials"].pop()
    elif case == "stale-quantity":
        payload["materials"][0]["quantity"] = "2"
    elif case == "wrong-name":
        payload["materials"][0]["name"] = "Другая деталь"
    elif case == "wrong-reference":
        payload["materials"][0]["one_c_ref"] = "different"
    elif case == "wrong-catalog-article":
        payload["materials"][0]["catalog_article"] = "OTHER"
    elif case == "wrong-fallback":
        payload["materials"][0]["allow_source_article"] = True
    elif case == "stale-reason":
        payload["header"]["reason"] = "Другая работа"
    elif case == "stale-total":
        payload["payable_total"] = "1"
    elif case == "forged":
        payload["verified_zero_photo"] = True
        draft.works.clear()
    plan = validate_pdf_payload(draft, payload, "test_save")
    assert not plan.verified_zero_photo
    result = save_new_test_order(object(), plan, authorize_save=lambda: pytest.fail("unexpected save"))
    assert result.pending and not result.saved_number


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in isolated Chrome")
@pytest.mark.parametrize("case", ["ok", "extra-work", "wrong-total", "denied", "changed-material"])
def test_zero_order_checks_empty_work_grid_and_stock_before_only_save(completed_editor, monkeypatch, case):  # noqa: F811
    from zakaz import one_c_fill_form, one_c_fill_rows
    from zakaz.article_match import normalize_article
    from zakaz.one_c_fill_rows import _AddedRow, _item_key

    page, browser, _ = completed_editor
    draft = zero_draft()
    plan = prepare_fill(draft, test_save=True, now=datetime(2026, 11, 20, tzinfo=ZoneInfo("Europe/Moscow")))
    plan = validate_pdf_payload(draft, PLAN.dump_python(plan, mode="json"), "test_save")
    page.evaluate("""([reason, mode]) => { window.onNewOrder = section => {
        section.querySelector('#form5_ПричинаОбращения_i0').value = reason;
        section.querySelector('#form5_СуммаИтого_i0').value = mode === 'wrong-total' ? '1,00' : '0,00';
        if (mode !== 'extra-work') section.querySelector('#form5_НеисправностиИРаботы .gridBody').replaceChildren();
        const body = section.querySelector('#form5_ЗапчастиИМатериалыСобственные .gridBody');
        body.append(body.firstElementChild.cloneNode(true));
        [['1','Фильтр M123','M123','шт','1'],['2','Помпа P456','P456','шт','1']].forEach((row,i) =>
            row.forEach((value,j) => body.children[i].children[j].firstElementChild.textContent = value));
    }}""", [plan.header.reason, case])

    def selected_material(grid, line, label, pending, *, plan):
        # Only the native catalogue picker is stubbed. Both tables, values, live row proofs,
        # the final click and readback use the real adapter on the isolated HTML fixture.
        return _AddedRow(line, line.index, str(line.index + 1), _item_key(line.name), normalize_article(line.article))

    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", one_c_fill_form._fill_fields)
    monkeypatch.setattr(one_c_fill_rows, "_fill_line", selected_material)
    permits = []

    def approve():
        permits.append(True)
        if case == "changed-material":
            page.locator("#form5_ЗапчастиИМатериалыСобственные .gridBody .gridBoxText").last.evaluate(
                "el => el.textContent = '9'")
        return case != "denied"

    result = save_new_test_order(browser, plan, authorize_save=approve)
    assert bool(result.saved_number) == (case == "ok"), result.pending
    assert len(permits) == int(case not in {"extra-work", "wrong-total"})
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [
        int(case == "ok"), 0, 0,
    ]
