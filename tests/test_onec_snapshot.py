"""Synthetic checks for untrusted, advisory 1C document snapshots."""

import copy
import hashlib
import json
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.cli import app
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.onec_snapshot import (
    SnapshotError,
    SnapshotLine,
    compare_one_c_snapshot,
    load_one_c_snapshot,
    parse_one_c_snapshot,
    snapshot_summary,
)


def grid(kind, headings, cells):
    return {
        "kind": kind,
        "technical_root": "form7_НеисправностиИРаботы" if kind == "works"
        else "form7_ЗапчастиИМатериалыСобственные",
        "frame": 0,
        "scope": "rendered_rows",
        "complete": False,
        "document_identity_verified": False,
        "material_ownership_verified": False,
        "columns": [
            {"index": index, "text": text, "visible": True, "truncated": False}
            for index, text in enumerate(headings)
        ],
        "rows": [
            {"index": index, "cells": row, "mapped": {}, "truncated": False}
            for index, row in enumerate(cells)
        ],
        "column_mapping": {},
        "warnings": {"missing_fields": [], "ambiguous_fields": [], "unknown_columns": []},
        "rendered_row_count": len(cells),
        "truncated": False,
        "counter": {"source": kind, "expected": None, "read": len(cells), "matched": None},
    }


@pytest.fixture
def raw_snapshot():
    return {
        "schema": "zakaz.local-document.v1",
        "created_at": "2026-02-01T09:00:00+00:00",
        "updated_at": "2026-02-01T09:01:00+00:00",
        "document": {
            "number": "SYNTHETIC-0001", "date": "01.02.2026 12:00:00",
            "form_prefix": "form7", "identity_method": "largest_visible_caption",
            "identity_verified": False,
        },
        "sections": {
            "general": {"fields": {
                "vehicle": "a123bc000 - 9000000505", "model": "Test Car",
                "mileage": "79\u00a0516", "counterparty": "private-counterparty-sentinel",
                "reason": "private-reason-sentinel", "warehouse": "Test warehouse",
                "date": "01.02.2026 12:00:00",
            }},
            "works": grid("works", [
                "Работа", "Количество план", "Количество факт", "Сумма скидки/наценки руб.",
            ], [["Тестовая работа", "7,00", "0,00", "1 000,00"]]),
            "materials": grid("materials_observed", [
                "Номенклатура", "Артикул", "Единица измерения", "Количество план", "Количество факт",
            ], [["Тестовый фильтр TEST123", "", "шт", "7,00", "0,00"]]),
        },
        "status": {
            "captured_sections": ["general", "works", "materials"],
            "missing_sections": [], "sections_complete": True,
            "row_counts_verified": False, "complete": False,
        },
        "complete": False,
        "read_only": True,
    }


def draft(**overrides):
    values = {
        "plate": "А123ВС000", "mileage": 79516,
        "works": [WorkLine(name="Тестовая работа", quantity=1, price=100, amount=100)],
        "materials": [MaterialProposal(name="Тестовый фильтр TEST123", quantity=1, unit="шт")],
        "total": Decimal("100"),
    }
    values.update(overrides)
    return Draft(**values)


def check_for(checks, field):
    return next(item for item in checks if item["field"] == field)


def test_prefix_plate_and_unicode_mileage_do_not_absorb_vehicle_suffix(raw_snapshot):
    snapshot = parse_one_c_snapshot(raw_snapshot)
    assert snapshot.plate == "А123ВС000"
    assert snapshot.mileage == 79516
    assert snapshot.model == "Test Car"
    assert snapshot.document.number == "SYNTHETIC-0001"
    assert snapshot.vehicle_display == "a123bc000 - 9000000505"
    assert snapshot.advisory_only is True
    assert snapshot.source_identity_verified is False
    assert snapshot.source_row_counts_verified is False
    assert snapshot.source_complete is False


@pytest.mark.parametrize("vehicle", [
    "9000000505 А123ВС000", "А123ВС799123456", "ВОО123799", "unknown vehicle",
])
def test_unrecognized_vehicle_is_not_guessed_as_plate(raw_snapshot, vehicle):
    raw_snapshot["sections"]["general"]["fields"]["vehicle"] = vehicle
    assert parse_one_c_snapshot(raw_snapshot).plate is None


@pytest.mark.parametrize(("value", "expected"), [
    ("wvwzzz1jzxw000001", "WVWZZZ1JZXW000001"),
    ("WVWZZZ1JZXW00000O", None),
    (12345678901234567, None),
])
def test_snapshot_reads_only_explicit_vehicle_vin(raw_snapshot, value, expected):
    fields = raw_snapshot["sections"]["general"]["fields"]
    fields["vehicle"] = "А123ВС000 - WVWZZZ1JZXW000099"
    assert parse_one_c_snapshot(raw_snapshot).vin is None
    fields["vin"] = value
    assert parse_one_c_snapshot(raw_snapshot).vin == expected


@pytest.mark.parametrize("mileage", ["", "0", "-1", "79,516", "private-invalid-mileage"])
def test_missing_or_invalid_mileage_does_not_become_zero(raw_snapshot, mileage):
    raw_snapshot["sections"]["general"]["fields"]["mileage"] = mileage
    snapshot = parse_one_c_snapshot(raw_snapshot)
    assert snapshot.mileage is None
    assert snapshot.issues


def test_zero_fact_and_missing_prices_remain_distinct_from_plan_and_discount(raw_snapshot):
    snapshot = parse_one_c_snapshot(raw_snapshot)
    for row in (snapshot.works[0], snapshot.materials[0]):
        assert row.quantity_planned == Decimal("7")
        assert row.quantity_actual == Decimal("0")
        assert row.quantity is None
        assert row.price is None
        assert row.amount is None
    assert snapshot.works[0].discount_surcharge_amount == Decimal("1000")
    assert snapshot.materials[0].article is None
    assert "TEST123" in snapshot.materials[0].name


def test_column_cells_override_forged_mapped_values_and_indices(raw_snapshot):
    table = raw_snapshot["sections"]["materials"]
    table["column_mapping"] = {"article": 0, "quantity_actual": 3}
    table["rows"][0]["mapped"] = {
        "article": "FORGED-ARTICLE", "quantity_actual": "999", "price": "999",
    }
    row = parse_one_c_snapshot(raw_snapshot).materials[0]
    assert row.article is None
    assert row.quantity_actual == Decimal("0")
    assert row.price is None


def test_reordered_headers_keep_semantic_quantities_without_fixed_indices(raw_snapshot):
    raw_snapshot["sections"]["works"] = grid("works", [
        "Количество факт", "Цена", "Работа", "Количество план", "Сумма",
    ], [["2,50", "1 000,00", "Тестовая работа", "7,00", "2 500,00"]])
    row = parse_one_c_snapshot(raw_snapshot).works[0]
    assert row.name == "Тестовая работа"
    assert row.quantity_actual == Decimal("2.5")
    assert row.quantity_planned == Decimal("7")
    assert row.price == Decimal("1000")
    assert row.amount == Decimal("2500")


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "1.000,00"])
def test_invalid_numeric_cell_is_unknown_without_echoing_it(raw_snapshot, bad):
    raw_snapshot["sections"]["materials"]["rows"][0]["cells"][4] = bad
    snapshot = parse_one_c_snapshot(raw_snapshot)
    assert snapshot.materials[0].quantity_actual is None
    assert snapshot.issues


@pytest.mark.parametrize("bad", [True, 7, {"private-key": "private-numeric-sentinel"}])
def test_non_string_numeric_json_is_rejected_safely(raw_snapshot, bad):
    raw_snapshot["sections"]["materials"]["rows"][0]["cells"][4] = bad
    with pytest.raises(SnapshotError) as error:
        parse_one_c_snapshot(raw_snapshot)
    assert "private-numeric-sentinel" not in str(error.value)


def test_summary_is_json_safe_and_omits_private_display_fields(raw_snapshot):
    summary = snapshot_summary(parse_one_c_snapshot(raw_snapshot))
    serialized = json.dumps(summary, ensure_ascii=False)
    for private in ("9000000505", "private-counterparty-sentinel", "private-reason-sentinel"):
        assert private not in serialized
    assert summary["plate"] == "А123ВС000"
    assert summary["mileage"] == 79516
    assert summary["counts"] == {"works": 1, "materials": 1}
    assert summary["advisory_only"] is True
    assert "source_identity_unverified" in summary["warnings"]
    assert "source_incomplete" in summary["warnings"]


def test_file_hash_and_observation_metadata_are_retained(raw_snapshot, tmp_path):
    path = tmp_path / "snapshot.json"
    data = json.dumps(raw_snapshot, ensure_ascii=False).encode("utf-8")
    path.write_bytes(data)
    snapshot = load_one_c_snapshot(path)
    assert snapshot.source_sha256 == hashlib.sha256(data).hexdigest()
    assert snapshot.created_at == raw_snapshot["created_at"]
    assert snapshot_summary(snapshot)["source_sha256"] == snapshot.source_sha256


def test_wrong_schema_error_does_not_expose_untrusted_input(raw_snapshot):
    raw_snapshot["schema"] = "private-schema-sentinel"
    with pytest.raises(SnapshotError) as error:
        parse_one_c_snapshot(raw_snapshot)
    assert "private-schema-sentinel" not in str(error.value)


@pytest.mark.parametrize("section", ["general", "works", "materials"])
def test_missing_required_section_is_rejected(raw_snapshot, section):
    del raw_snapshot["sections"][section]
    with pytest.raises(SnapshotError):
        parse_one_c_snapshot(raw_snapshot)


def test_misaligned_cells_are_rejected(raw_snapshot):
    raw_snapshot["sections"]["works"]["rows"][0]["cells"] = ["misaligned-private-sentinel"]
    with pytest.raises(SnapshotError) as error:
        parse_one_c_snapshot(raw_snapshot)
    assert "misaligned-private-sentinel" not in str(error.value)


def test_large_and_invalid_json_inputs_fail_with_sanitized_errors(tmp_path):
    path = tmp_path / "snapshot.json"
    path.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(SnapshotError):
        load_one_c_snapshot(path)
    path.write_text("private-invalid-json-sentinel", encoding="utf-8")
    with pytest.raises(SnapshotError) as error:
        load_one_c_snapshot(path)
    assert "private-invalid-json-sentinel" not in str(error.value)


def test_matching_plate_is_advisory_and_never_mutates_draft_or_refs(raw_snapshot):
    snapshot = parse_one_c_snapshot(raw_snapshot)
    candidate = draft()
    before = candidate.model_dump(mode="json")
    result = compare_one_c_snapshot(snapshot, candidate)
    assert candidate.model_dump(mode="json") == before
    assert candidate.vehicle_ref is None
    assert all(row.one_c_ref is None for row in candidate.works + candidate.materials)
    assert result["advisory_only"] is True
    assert result["write_authorized"] is False
    assert result["same_document_verified"] is False
    assert "manual_source_link_required" in result["warnings"]
    assert check_for(result["checks"], "plate")["status"] == "match"
    json.dumps(result, ensure_ascii=False)


def test_mismatched_plate_is_detected_without_assigning_identity(raw_snapshot):
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), draft(plate="М456ОР000"))
    assert check_for(result["checks"], "plate")["status"] == "mismatch"
    assert result["same_document_verified"] is False


def test_comparison_preserves_zero_actual_and_unknown_price(raw_snapshot):
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), draft())
    matched = result["works"]["matched"]
    assert len(matched) == 1
    checks = matched[0]["checks"]
    assert check_for(checks, "quantity")["status"] == "mismatch"
    assert Decimal(check_for(checks, "quantity")["snapshot"]) == Decimal("0")
    assert check_for(checks, "price")["status"] == "unknown"
    assert check_for(checks, "amount")["status"] == "unknown"


def test_planned_quantity_is_not_used_for_factual_comparison(raw_snapshot):
    raw_snapshot["sections"]["works"]["rows"][0]["cells"][2] = ""
    candidate = draft(works=[WorkLine(name="Тестовая работа", quantity=7, price=100, amount=700)])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    check = check_for(result["works"]["matched"][0]["checks"], "quantity")
    assert check["status"] == "unknown"
    assert check["snapshot"] is None


@pytest.mark.parametrize(("article", "bucket"), [(None, "matched"), ("TEST123", "suggestions")])
def test_supplier_materials_compare_printed_price_and_amount_for_exact_and_suggested_matches(raw_snapshot, article, bucket):
    candidate = draft(ocr_engine="pdf:demo_service", materials=[MaterialProposal(
        name="Другая запись" if article else "Тестовый фильтр TEST123",
        article=article, quantity=1, unit="шт", price="19.70", amount="19.70",
    )])
    invoice = raw_snapshot["sections"]
    invoice["materials"] = grid("materials_observed", ["Номенклатура", "Единица", "Количество", "Цена", "Сумма"],
                                [["Тестовый фильтр TEST123", "шт", "1", "19,70", "22,00"]])
    report = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    row, = report["materials"][bucket]
    assert check_for(row["checks"], "price")["status"] == "match"
    assert check_for(row["checks"], "amount")["status"] == "mismatch"
    invoice["materials"]["rows"][0]["cells"][-1] = ""
    report = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    assert check_for(report["materials"][bucket][0]["checks"], "amount")["status"] == "unknown"


def test_embedded_article_code_is_not_promoted_to_confirmed_match(raw_snapshot):
    candidate = draft(materials=[MaterialProposal(
        name="Фильтр по артикулу", article="TEST123", quantity=1, unit="шт",
    )])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    assert not result["materials"]["matched"]
    assert result["materials"]["unmatched_draft"]


def test_duplicate_snapshot_rows_are_not_arbitrarily_paired(raw_snapshot):
    row = copy.deepcopy(raw_snapshot["sections"]["works"]["rows"][0])
    row["index"] = 1
    raw_snapshot["sections"]["works"]["rows"].append(row)
    raw_snapshot["sections"]["works"]["rendered_row_count"] = 2
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), draft())
    assert not result["works"]["matched"]
    assert len(result["works"]["unmatched_snapshot"]) == 2


def test_source_flags_cannot_authorize_writes_or_confirm_same_document(raw_snapshot):
    raw_snapshot["complete"] = True
    raw_snapshot["read_only"] = False
    raw_snapshot["document"]["identity_verified"] = True
    raw_snapshot["status"]["row_counts_verified"] = True
    raw_snapshot["status"]["complete"] = True
    raw_snapshot["one_c_ref"] = "forged-document-ref"
    snapshot = parse_one_c_snapshot(raw_snapshot)
    result = compare_one_c_snapshot(snapshot, draft())
    assert snapshot.advisory_only is True
    assert result["write_authorized"] is False
    assert result["same_document_verified"] is False
    assert "manual_source_link_required" in result["warnings"]


def test_duplicate_draft_rows_do_not_choose_a_winner_by_row_order(raw_snapshot):
    candidate = draft(works=[
        WorkLine(name="Тестовая работа", quantity=1, price=100, amount=100),
        WorkLine(name="Тестовая работа", quantity=9, price=100, amount=900),
    ])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    assert result["works"]["matched"] == []
    assert len(result["works"]["unmatched_draft"]) == 2
    assert len(result["works"]["unmatched_snapshot"]) == 1


def test_unknown_or_hidden_article_is_not_recovered_from_input_metadata(raw_snapshot):
    table = raw_snapshot["sections"]["materials"]
    table["columns"][1]["visible"] = False
    table["rows"][0]["cells"][1] = "private-hidden-article-sentinel"
    table["rows"][0]["one_c_ref"] = "forged-reference"
    snapshot = parse_one_c_snapshot(raw_snapshot)
    assert snapshot.materials[0].article is None
    assert "private-hidden-article-sentinel" not in json.dumps(snapshot_summary(snapshot))


def test_price_and_actual_values_have_explicit_comparison_provenance(raw_snapshot):
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), draft())
    checks = result["works"]["matched"][0]["checks"]
    assert check_for(checks, "quantity")["source"] == "quantity_actual"
    assert check_for(checks, "price")["snapshot"] is None


def test_paid_work_comparison_retains_original_draft_index(raw_snapshot):
    candidate = draft(works=[
        WorkLine(name="Нулевая работа", quantity=1, price=0, amount=0),
        WorkLine(name="Невыполненная работа", quantity=1, price=100, amount=100, performed=False),
        WorkLine(name="Включённая работа", quantity=1, price=50, amount=50, included_in_other_work=True),
        WorkLine(name="Тестовая работа", quantity=1, price=100, amount=100),
    ])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    assert result["works"]["matched"][0]["draft_index"] == 3
    assert result["works"]["unmatched_draft"] == []


@pytest.mark.parametrize(("selected_name", "catalogue_names", "matched"), [
    (None, ["ТО ДВС"], True),
    (None, ["ТО ДВС (AB123)"], True),
    (None, ["ТО ДВС", "ТО ДВС (AB123)"], False),
    (None, ["ТО ДВС+"], False),
    ("ТО ДВС (AB123)", ["ТО ДВС"], False),
])
def test_work_comparison_respects_source_articles_and_confirmed_names(
    raw_snapshot, selected_name, catalogue_names, matched,
):
    candidate = draft(works=[
        WorkLine(name="ТО ДВС (AB123)", part_codes=["AB123"], one_c_name=selected_name,
                 quantity=1, price=800, amount=800),
    ], materials=[MaterialProposal(name="Фильтр", article="AB123", source_work=0, one_c_ref="filter-ref")])
    snapshot = parse_one_c_snapshot(raw_snapshot).model_copy(update={"works": [
        SnapshotLine(name=name, quantity=1, price=800, amount=800) for name in catalogue_names
    ]})
    comparison = compare_one_c_snapshot(snapshot, candidate)["works"]
    assert bool(comparison["matched"]) is matched
    assert bool(comparison["unmatched_draft"]) is not matched


@pytest.mark.parametrize(("charged", "status"), [(0, "match"), (6000, "mismatch")])
def test_work_decision_compares_the_catalogue_entry_and_its_payable_price(raw_snapshot, charged, status):
    snapshot = parse_one_c_snapshot(raw_snapshot).model_copy(update={"works": [
        SnapshotLine(name="ЗАМЕНА ТЕРМОСТАТА", quantity=1, price=charged, amount=charged),
        SnapshotLine(name="РЕМОНТ ДВС", quantity=1, price=35000, amount=35000),
    ]})
    candidate = draft(works=[
        WorkLine(name="Замена крышки термостата", one_c_name="ЗАМЕНА ТЕРМОСТАТА",
                 included_in_other_work=True, price=6000, amount=6000, quantity=1),
        WorkLine(name="Ремонт ГБЦ", one_c_name="РЕМОНТ ДВС", price=35000, amount=35000, quantity=1),
    ])
    works = compare_one_c_snapshot(snapshot, candidate)["works"]
    assert not works["unmatched_snapshot"] and not works["unmatched_draft"]
    included, paid = works["matched"]
    assert check_for(included["checks"], "amount")["status"] == status
    assert check_for(included["checks"], "price")["status"] == status
    assert check_for(paid["checks"], "amount")["status"] == "match"
    assert candidate.works[0].amount == 6000


def test_explicit_article_punctuation_is_not_silently_removed(raw_snapshot):
    raw_snapshot["sections"]["materials"]["rows"][0]["cells"][1] = "AB-12"
    candidate = draft(materials=[MaterialProposal(
        name="Другая позиция", article="AB12", quantity=1, unit="шт",
    )])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    assert result["materials"]["matched"] == []
    assert result["materials"]["unmatched_draft"]


@pytest.mark.parametrize("left,right", [("Фильтр AB12", "Фильтр AB-12"), ("Фильтр X", "ФильтрX")])
def test_item_names_preserve_punctuation_and_word_boundaries(raw_snapshot, left, right):
    raw_snapshot["sections"]["materials"]["rows"][0]["cells"][0] = right
    candidate = draft(materials=[MaterialProposal(name=left, quantity=1, unit="шт")])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    assert result["materials"]["matched"] == []


@pytest.mark.parametrize("draft_unit,snapshot_unit", [("л", "литр"), ("шт.", "штука")])
def test_explicit_unit_synonyms_match_without_quantity_conversion(raw_snapshot, draft_unit, snapshot_unit):
    raw_snapshot["sections"]["materials"]["rows"][0]["cells"][2] = snapshot_unit
    candidate = draft(materials=[MaterialProposal(
        name="Тестовый фильтр TEST123", quantity=1, unit=draft_unit,
    )])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    unit = check_for(result["materials"]["matched"][0]["checks"], "unit")
    assert unit["status"] == "match"


def test_different_unit_scales_are_not_implicitly_converted(raw_snapshot):
    cells = raw_snapshot["sections"]["materials"]["rows"][0]["cells"]
    cells[2], cells[4] = "мл", "1000"
    candidate = draft(materials=[MaterialProposal(
        name="Тестовый фильтр TEST123", quantity=1, unit="л",
    )])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), candidate)
    checks = result["materials"]["matched"][0]["checks"]
    assert check_for(checks, "unit")["status"] == "mismatch"
    assert check_for(checks, "quantity")["status"] == "mismatch"
    assert Decimal(check_for(checks, "quantity")["snapshot"]) == Decimal("1000")


def test_cli_inspect_prints_minimal_json_without_private_general_fields(raw_snapshot, tmp_path):
    source = tmp_path / "snapshot.json"
    source.write_text(json.dumps(raw_snapshot, ensure_ascii=False), encoding="utf-8")
    original = source.read_bytes()
    result = CliRunner().invoke(app, ["one-c", "inspect", str(source)])
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["plate"] == "А123ВС000"
    assert summary["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert summary["advisory_only"] is True
    assert source.read_bytes() == original
    for private in ("9000000505", "private-counterparty-sentinel", "private-reason-sentinel"):
        assert private not in result.output


def test_cli_compare_accepts_wrapped_draft_and_preserves_sources(raw_snapshot, tmp_path):
    source, candidate, output = (tmp_path / name for name in ("snapshot.json", "draft.json", "result.json"))
    source.write_text(json.dumps(raw_snapshot, ensure_ascii=False), encoding="utf-8")
    candidate.write_text(json.dumps({"draft": draft().model_dump(mode="json")}), encoding="utf-8")
    originals = source.read_bytes(), candidate.read_bytes()
    result = CliRunner().invoke(app, [
        "one-c", "compare", str(source), str(candidate), "--output", str(output),
    ])
    assert result.exit_code == 0, result.output
    comparison = json.loads(output.read_text(encoding="utf-8"))
    assert comparison["write_authorized"] is False
    assert comparison["same_document_verified"] is False
    assert check_for(comparison["works"]["matched"][0]["checks"], "price")["status"] == "unknown"
    assert (source.read_bytes(), candidate.read_bytes()) == originals


def test_cli_compares_annotated_work_with_the_supplied_material_catalogue(raw_snapshot, tmp_path):
    source, candidate, catalog = (tmp_path / name for name in ("snapshot.json", "draft.json", "catalog.json"))
    source.write_text(json.dumps(raw_snapshot), encoding="utf-8")
    candidate.write_text(draft(
        works=[WorkLine(name="Тестовая работа (AB123)", part_codes=["AB123"], quantity=1, price=100, amount=100)],
        materials=[MaterialProposal(name="Материал (AB123)", article="AB123", source_work=0)],
    ).model_dump_json(), encoding="utf-8")
    catalog.write_text(json.dumps({"source_sha256": "test", "items": [
        {"id": "filter", "name": "Фильтр", "article": "AB123"},
    ]}), encoding="utf-8")
    originals = [path.read_bytes() for path in (source, candidate, catalog)]
    args = ["one-c", "compare", str(source), str(candidate)]
    for options, matched in [([], False), (["--catalog", str(catalog)], True)]:
        result = CliRunner().invoke(app, args + options)
        assert result.exit_code == 0, result.output
        assert bool(json.loads(result.output)["works"]["matched"]) is matched
    refused = CliRunner().invoke(app, args + ["--catalog", str(catalog), "--output", str(catalog)])
    assert refused.exit_code == 1
    assert [path.read_bytes() for path in (source, candidate, catalog)] == originals


def test_cli_invalid_draft_does_not_print_private_validation_input(raw_snapshot, tmp_path):
    source, candidate = tmp_path / "snapshot.json", tmp_path / "draft.json"
    source.write_text(json.dumps(raw_snapshot), encoding="utf-8")
    candidate.write_text(json.dumps({"mileage": "private-invalid-draft-sentinel"}), encoding="utf-8")
    result = CliRunner().invoke(app, ["one-c", "compare", str(source), str(candidate)])
    assert result.exit_code == 1
    assert "private-invalid-draft-sentinel" not in result.output


@pytest.mark.parametrize("command,target", [("inspect", "snapshot"), ("compare", "snapshot"), ("compare", "draft")])
def test_cli_output_cannot_replace_an_input(raw_snapshot, tmp_path, command, target):
    source, candidate = tmp_path / "snapshot.json", tmp_path / "draft.json"
    source.write_text(json.dumps(raw_snapshot), encoding="utf-8")
    candidate.write_text(draft().model_dump_json(), encoding="utf-8")
    originals = source.read_bytes(), candidate.read_bytes()
    arguments = ["one-c", command, str(source)]
    if command == "compare":
        arguments.append(str(candidate))
    arguments += ["--output", str(source if target == "snapshot" else candidate)]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 1
    assert (source.read_bytes(), candidate.read_bytes()) == originals


def test_cli_temporary_output_name_cannot_consume_snapshot_source(raw_snapshot, tmp_path):
    source, output = tmp_path / "report.json.tmp", tmp_path / "report.json"
    source.write_text(json.dumps(raw_snapshot, ensure_ascii=False), encoding="utf-8")
    original = source.read_bytes()
    result = CliRunner().invoke(app, [
        "one-c", "inspect", str(source), "--output", str(output),
    ])
    assert result.exit_code == 0, result.output
    assert source.read_bytes() == original
    assert json.loads(output.read_text(encoding="utf-8"))["plate"] == "А123ВС000"


def name_candidate_snapshot(raw_snapshot, names, *, articles=None, actual="1,00"):
    raw_snapshot["sections"]["materials"] = grid("materials_observed", [
        "Номенклатура", "Артикул", "Единица измерения", "Количество план", "Количество факт",
    ], [[name, articles[index] if articles else "", "шт", "7,00", actual]
        for index, name in enumerate(names)])
    return parse_one_c_snapshot(raw_snapshot)


@pytest.mark.parametrize("archive_code", ["", "ASINFC2853", "FC2853"])
def test_old_material_placeholder_matches_exact_catalogue_card(raw_snapshot, archive_code):
    name = "Фильтр салонный - ASINFC2853"
    snapshot = name_candidate_snapshot(raw_snapshot, [name], articles=[archive_code], actual="0,00")
    source = draft(materials=[MaterialProposal(name="Материал (FC2853)", article="FC2853", quantity=1, unit="л")])
    catalog = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="cabin", name=name)])
    before = source.model_dump()

    result = compare_one_c_snapshot(snapshot, source, catalog=catalog)["materials"]
    row, = result["matched"]
    assert row["method"] == ("article" if archive_code == "FC2853" else "catalog_name")
    quantity = check_for(row["checks"], "quantity")
    assert quantity["status"] == "mismatch" and quantity["source"] == "quantity_actual"
    assert check_for(row["checks"], "unit")["status"] == "mismatch"
    assert not result["suggestions"] and not result["unmatched_draft"]
    assert bool(compare_one_c_snapshot(snapshot, source)["materials"]["matched"]) == (archive_code == "FC2853")
    assert source.model_dump() == before


@pytest.mark.parametrize("case", [
    "conflicting_article", "different_name", "near_code", "ambiguous_catalogue", "duplicate_archive",
    "duplicate_draft", "selected_other_card", "conflicting_catalogue_article",
    "shared_catalogue_name",
])
def test_catalogue_name_cannot_override_conflicting_or_ambiguous_material(raw_snapshot, case):
    name = "Фильтр салонный - ASINFC2853"
    card = CatalogItem(id="cabin", name=name)
    material = MaterialProposal(name="Материал (FC2853)", article="FC2853", quantity=1, unit="шт")
    cards, names, articles, materials = [card], [name], [""], [material]
    if case == "conflicting_article":
        articles = ["ASINFC2854"]
    elif case == "different_name":
        names = [name + " усиленный"]
    elif case == "near_code":
        material.article = "FC2854"
    elif case == "ambiguous_catalogue":
        cards.append(CatalogItem(id="another", name="Угольный фильтр - ASINFC2853"))
    elif case == "duplicate_archive":
        names, articles = [name, name], ["", ""]
    elif case == "duplicate_draft":
        materials.append(material.model_copy())
    elif case == "selected_other_card":
        material.catalog_id = "previous-choice"
    elif case == "conflicting_catalogue_article":
        names = ["Фильтр салонный для FC2853"]
        cards = [CatalogItem(id="wrong", name=names[0], article="OTHER42")]
    elif case == "shared_catalogue_name":
        cards.append(CatalogItem(id="other", name=name, article="OTHER42"))
    snapshot = name_candidate_snapshot(raw_snapshot, names, articles=articles)
    result = compare_one_c_snapshot(snapshot, draft(materials=materials),
                                    catalog=CatalogSnapshot(source_sha256="test", items=cards))["materials"]
    assert not result["matched"]
    assert len(result["unmatched_draft"]) == len(materials)


@pytest.mark.parametrize("explicit_code", ["FC2853", "ASINFC2853"])
def test_catalogue_name_and_article_in_different_archive_rows_stay_disputed(raw_snapshot, explicit_code):
    name = "Фильтр салонный - ASINFC2853"
    snapshot = name_candidate_snapshot(raw_snapshot, [name, "Другая позиция"], articles=["", explicit_code])
    source = draft(materials=[MaterialProposal(name="Материал (FC2853)", article="FC2853")])
    catalog = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="cabin", name=name)])
    report = compare_one_c_snapshot(snapshot, source, catalog=catalog)["materials"]
    assert report["matched"] == []
    assert report["disputed_drafts"] == [0] and report["disputed_rows"] == [0, 1]


def test_catalogue_article_alone_does_not_confirm_another_archive_name(raw_snapshot):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Другая позиция"], articles=["ASINFC2853"])
    source = draft(materials=[MaterialProposal(name="Материал (FC2853)", article="FC2853")])
    catalog = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="cabin", name="Фильтр - ASINFC2853")])
    report = compare_one_c_snapshot(snapshot, source, catalog=catalog)["materials"]
    assert report["matched"] == []
    assert report["unmatched_draft"] and report["unmatched_snapshot"]


@pytest.mark.parametrize("article,name", [
    ("EL117", "Тестовый клапан EL117"),
    ("ldk7raiu", "Тестовая свеча (LDK7RAIU)"),
    ("BR.F.2.13", "Тестовый фильтр BRF213"),
    ("AB_123", "Тестовый фильтр AB-123"),
])
def test_name_code_is_only_an_unconfirmed_candidate(raw_snapshot, article, name):
    snapshot = name_candidate_snapshot(raw_snapshot, [name])
    candidate = draft(materials=[MaterialProposal(
        name="Неразобранная деталь", article=article, quantity=1, unit="шт",
    )])
    before_snapshot, before_draft = snapshot.model_dump(), candidate.model_dump()
    result = compare_one_c_snapshot(snapshot, candidate)
    assert result["materials"]["matched"] == []
    suggestions = result["materials"]["suggestions"]
    assert len(suggestions) == 1
    assert suggestions[0]["article"] == article
    assert suggestions[0]["method"] == "code_in_name_candidate"
    assert suggestions[0]["confirmed"] is False
    assert suggestions[0]["draft_index"] == suggestions[0]["snapshot_index"] == 0
    assert check_for(suggestions[0]["checks"], "quantity")["status"] == "match"
    assert snapshot.materials[0].article is None
    assert result["write_authorized"] is result["same_document_verified"] is False
    assert snapshot.model_dump() == before_snapshot
    assert candidate.model_dump() == before_draft
    serialized = json.dumps(result)
    assert "private-counterparty-sentinel" not in serialized
    assert "9000000505" not in serialized


@pytest.mark.parametrize("article,name", [
    ("EL117", "Тестовый клапан EL1170"),
    ("EL117", "Тестовый клапан XEL117"),
    ("EL117", "Тестовый клапан EL117X"),
    ("FA258", "Тестовый фильтр FA2518"),
    ("N21-1311120", "Тестовая крышка T211311120"),
    ("9.7.38.", "Тестовая деталь 9.7.38."),
    ("OIL", "Тестовая деталь OIL"),
    ("A1", "Тестовая деталь A1"),
    ("A" * 81 + "1", "Тестовая деталь " + "A" * 81 + "1"),
    ("EL[117]", "Тестовая деталь EL117"),
])
def test_name_code_candidates_do_not_repair_or_overmatch(raw_snapshot, article, name):
    snapshot = name_candidate_snapshot(raw_snapshot, [name])
    result = compare_one_c_snapshot(snapshot, draft(materials=[MaterialProposal(
        name="Неразобранная деталь", article=article, quantity=1, unit="шт",
    )]))
    assert result["materials"]["matched"] == []
    assert result["materials"]["suggestions"] == []


def test_multiple_name_candidates_remain_unconfirmed_and_unmatched(raw_snapshot):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Марка один EL117", "Марка два EL117"])
    candidate = draft(materials=[
        MaterialProposal(name="Неизвестная деталь один", article="EL117", quantity=1, unit="шт"),
        MaterialProposal(name="Неизвестная деталь два", article="EL117", quantity=1, unit="шт"),
    ])
    result = compare_one_c_snapshot(snapshot, candidate)["materials"]
    assert result["matched"] == []
    assert len(result["unmatched_draft"]) == len(result["unmatched_snapshot"]) == 2
    assert {(item["draft_index"], item["snapshot_index"]) for item in result["suggestions"]} == {
        (0, 0), (0, 1), (1, 0), (1, 1),
    }
    assert all(item["confirmed"] is False for item in result["suggestions"])
    assert not any(item["unique"] for item in result["suggestions"])


def test_different_code_question_does_not_pick_from_ambiguous_articles(raw_snapshot):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Фильтр FA2518", "Фильтр FA259"])
    proposals = [MaterialProposal(name="Фильтр", article="FA258", quantity=1, unit="шт")]
    result = compare_one_c_snapshot(snapshot, draft(materials=proposals))["materials"]
    assert not (result["matched"] or result["suggestions"] or result["different_codes"])
    assert len(result["unmatched_snapshot"]) == 2


def test_different_code_question_does_not_reuse_a_code_match(raw_snapshot):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Фильтр FA2518"])
    proposals = [MaterialProposal(name="Фильтр", article=article) for article in ("FA258", "FA2518")]
    result = compare_one_c_snapshot(snapshot, draft(materials=proposals))["materials"]
    assert result["different_codes"] == []
    assert result["suggestions"][0]["draft_index"] == 1


def test_unique_code_in_name_does_not_override_duplicate_name_claims(raw_snapshot):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Фильтр FA2518"])
    proposals = [MaterialProposal(name="Фильтр FA2518"), MaterialProposal(name="Фильтр FA2518"),
                 MaterialProposal(name="Деталь", article="FA2518")]
    result = compare_one_c_snapshot(snapshot, draft(materials=proposals))["materials"]
    item, = result["suggestions"]
    assert item["unique"] is False and result["matched"] == []


def test_explicit_article_spelling_is_visible_without_rewriting_source(raw_snapshot):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Фильтр"], articles=["BRF213"])
    proposals = [MaterialProposal(name="Неразобранная деталь", article="BR.F.2.13")]
    result = compare_one_c_snapshot(snapshot, draft(materials=proposals))["materials"]
    assert result["matched"] == []
    item, = result["suggestions"]
    assert item["method"] == "display_article" and item["unique"] is True and item["confirmed"] is False
    assert item["article"] == "BR.F.2.13" and item["observed_code"] == "BRF213"


@pytest.mark.parametrize("explicit_article", ["OTHER999", "EL117"])
def test_name_suggestions_do_not_override_explicit_articles(raw_snapshot, explicit_article):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Тестовый клапан EL117"], articles=[explicit_article])
    result = compare_one_c_snapshot(snapshot, draft(materials=[MaterialProposal(
        name="Неразобранная деталь", article="EL117", quantity=1, unit="шт",
    )]))["materials"]
    assert result["suggestions"] == []
    assert len(result["matched"]) == (1 if explicit_article == "EL117" else 0)


def test_name_candidate_does_not_reuse_an_exactly_matched_snapshot_row(raw_snapshot):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Тестовый клапан EL117"])
    result = compare_one_c_snapshot(snapshot, draft(materials=[
        MaterialProposal(name="Тестовый клапан EL117", quantity=1, unit="шт"),
        MaterialProposal(name="Неразобранная деталь", article="EL117", quantity=1, unit="шт"),
    ]))["materials"]
    assert len(result["matched"]) == 1
    assert result["matched"][0]["draft_index"] == 0
    assert result["suggestions"] == []
    assert result["unmatched_draft"][0]["index"] == 1


@pytest.mark.parametrize("actual,expected_source,expected_status", [
    ("0,00", "quantity_actual", "match"),
    ("", None, "unknown"),
])
def test_candidate_quantity_preserves_zero_fact_and_never_uses_plan(
    raw_snapshot, actual, expected_source, expected_status,
):
    snapshot = name_candidate_snapshot(raw_snapshot, ["Тестовый клапан EL117"], actual=actual)
    result = compare_one_c_snapshot(snapshot, draft(materials=[MaterialProposal(
        name="Неразобранная деталь", article="EL117", quantity=0, unit="шт",
    )]))
    check = check_for(result["materials"]["suggestions"][0]["checks"], "quantity")
    assert check["source"] == expected_source
    assert check["status"] == expected_status
    assert check["snapshot"] == ("0.00" if actual else None)


@pytest.mark.parametrize("actual,expected_source,expected_status", [
    ("", "quantity", "match"), ("0,00", "quantity_actual", "mismatch"),
])
def test_candidate_uses_generic_quantity_only_when_fact_is_unknown(
    raw_snapshot, actual, expected_source, expected_status,
):
    raw_snapshot["sections"]["materials"] = grid("materials_observed", [
        "Номенклатура", "Артикул", "Единица измерения", "Количество", "Количество план", "Количество факт",
    ], [["Тестовое масло EL117", "", "литр", "2,50", "7,00", actual]])
    result = compare_one_c_snapshot(parse_one_c_snapshot(raw_snapshot), draft(materials=[MaterialProposal(
        name="Неразобранная деталь", article="EL117", quantity=Decimal("2.5"), unit="л",
    )]))
    checks = result["materials"]["suggestions"][0]["checks"]
    quantity = check_for(checks, "quantity")
    assert quantity["source"] == expected_source
    assert quantity["status"] == expected_status
    assert Decimal(quantity["snapshot"]) == (Decimal("0") if actual else Decimal("2.5"))
    assert check_for(checks, "unit")["status"] == "match"
