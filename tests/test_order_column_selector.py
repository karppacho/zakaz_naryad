"""The selector may page through field names, never through orders."""

from types import SimpleNamespace

import pytest

from zakaz import one_c_export_columns as columns
from zakaz.contract_check_source import ContractSourceError
from zakaz.one_c_export_columns import select_order_columns

HEADERS = tuple(f"column {i}" for i in range(45))
WANTED = tuple(HEADERS[i] for i in (0, 1, 8, 12, 13, 22, 35))


class Selector:
    def __init__(self, fault=None):
        self.offset = 32
        self.selected = set(HEADERS)
        self.actions = []
        self.fault = fault

    def __call__(self, action, expected=None, field=None):
        names = HEADERS[self.offset:self.offset + 11]
        view = {"names": list(names), "marked": [n for n in names if n in self.selected]}
        if action == "read":
            return view
        assert expected == view
        self.actions.append(action)
        if action == "clear":
            self.selected.clear()
        elif action == "mark":
            assert field in WANTED and field in names
            self.selected.add(field)
        elif action == "next":
            self.offset = min(34, self.offset + (12 if self.fault == "skip" else 10))
            if self.offset == 34 and self.fault == "lost":
                self.selected.discard(HEADERS[0])
        elif action == "back":
            self.offset = max(0, self.offset - 10)
        else:
            assert action == "seal" and self.selected == set(WANTED)
        return True


def test_virtual_selector_starts_in_middle_and_rechecks_selected_set():
    ui = Selector()
    list(select_order_columns(ui, HEADERS, WANTED))
    assert ui.actions.count("mark") == 7
    assert ui.actions.count("clear") == 1
    assert ui.actions[-1] == "seal"


@pytest.mark.parametrize("fault", [None, "other", "lost", "extra", "jump", "wrong_geometry", "revisit",
                                    "scroll_only", "two_rows"])
def test_five_visible_rows_can_scroll_on_mark_without_replaying_clicks(monkeypatch, fault, caplog):
    ticks = iter(i / 10 for i in range(1000))
    monkeypatch.setattr(columns, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    selected, clicks = set(HEADERS), []
    wanted = (*WANTED[:3], HEADERS[9], *WANTED[4:])
    start = 0
    sealed = False

    def step(action, expected=None, field=None):
        nonlocal start, sealed
        names = list(HEADERS[start:start + 5])
        if fault == "wrong_geometry" and start == 5:
            names[-1] = HEADERS[10]
        view = {"names": names, "marked": [n for n in names if n in selected]}
        if action == "read":
            return view
        assert view == expected
        if action == "clear":
            selected.clear()
        elif action == "mark":
            assert field in names and field not in clicks
            clicks.append(field)
            selected.add(field)
            if field == WANTED[2]:
                assert start == 4  # Last visible field, number 9.
                start = 10 if fault == "jump" else 5
                if fault == "two_rows":
                    start = 6
                if fault == "scroll_only":
                    selected.remove(field)
                if fault == "other":
                    selected.remove(field)
                    selected.add(HEADERS[9])
                if fault == "lost":
                    selected.remove(HEADERS[0])
                if fault == "extra":
                    selected.add(HEADERS[9])
        elif action == "next":
            start = min(len(HEADERS) - 5, start + 4)
            if fault == "revisit" and start == 4:
                selected.add(WANTED[2])
        elif action == "back":
            start = max(0, start - 4)
        else:
            assert action == "seal" and selected == set(wanted)
            sealed = True
        return True

    if fault:
        with pytest.raises(ContractSourceError):
            list(select_order_columns(step, HEADERS, wanted))
        assert not sealed and "column " not in caplog.text
        if fault == "scroll_only":
            assert "окно_сдвинуто=1 цель_видна=1 цель_отмечена=0" in caplog.text
    else:
        list(select_order_columns(step, HEADERS, wanted))
        assert sealed and clicks == list(wanted)


@pytest.mark.parametrize("fault", ["skip", "lost"])
def test_virtual_selector_refuses_skips_and_lost_selection(fault):
    ui = Selector(fault)
    with pytest.raises(ContractSourceError):
        list(select_order_columns(ui, HEADERS, WANTED))
    assert "seal" not in ui.actions


@pytest.mark.parametrize("wanted", [WANTED[:-1], (*WANTED, "extra"), (*WANTED[:-1], WANTED[0])])
def test_ambiguous_request_never_reaches_dialog(wanted):
    ui = Selector()
    with pytest.raises(ContractSourceError):
        list(select_order_columns(ui, HEADERS, wanted))
    assert not ui.actions


@pytest.mark.parametrize(("stuck", "phase"), [
    ("read", "чтение списка"),
    ("back", "переход назад"),
    ("clear", "снятие отметок"),
    ("mark", "отметка поля 1"),
    ("next", "переход вперёд"),
])
def test_stalled_selector_logs_only_the_phase_and_geometry(monkeypatch, caplog, stuck, phase):
    ui = Selector()
    ticks = iter(i / 10 for i in range(500))
    monkeypatch.setattr(columns, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    def step(action, expected=None, field=None):
        if action != stuck:
            return ui(action, expected, field)
        if action == "read":
            return {"reason": "unexpected private content"}
        ui.actions.append(action)
        return True

    with pytest.raises(ContractSourceError, match=phase) as exc:
        list(select_order_columns(step, HEADERS, WANTED))
    assert phase in caplog.text
    assert "unexpected private content" not in str(exc.value) + caplog.text
    assert "column 0" not in str(exc.value) + caplog.text
    assert "seal" not in ui.actions
    assert ui.actions.count(stuck) <= 1


def test_structural_read_error_does_not_log_untrusted_details(monkeypatch, caplog):
    ticks = iter(range(10))
    monkeypatch.setattr(columns, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    def step(action):
        assert action == "read"
        return {"reason": "label", "row": 4, "cells": 1, "labels": "private text", "checks": 1234567}

    with pytest.raises(ContractSourceError, match="label row=4 cells=1") as exc:
        list(select_order_columns(step, HEADERS, WANTED))
    assert "private text" not in str(exc.value) + caplog.text
    assert "1234567" not in str(exc.value) + caplog.text


@pytest.mark.parametrize("reason", ["covered", "after-press", "private detail"])
def test_refused_last_step_never_falls_through_to_another_click(reason, caplog):
    ui = Selector()
    ui.offset = 1

    def step(action, expected=None, field=None):
        if action == "read":
            return ui(action)
        ui.actions.append(action)
        return {"control": "up", "reason": reason}

    with pytest.raises(ContractSourceError, match="control-unavailable"):
        list(select_order_columns(step, HEADERS, WANTED))
    assert ui.actions == ["back_one"]
    assert "control=up" in caplog.text and "private detail" not in caplog.text
