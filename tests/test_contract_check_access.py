from dataclasses import replace

import pytest

from zakaz.contract_check_access import ColumnGrant, ContractAccess
from zakaz.contract_check_source import BASES


def _access(**changes):
    return ContractAccess(**{
        "chat_id": 321, "version": "test-1", "bases": frozenset({"Beta"}), "confirmed": True,
        **changes,
    })


@pytest.mark.parametrize("changes", [
    {"chat_id": True}, {"chat_id": -123}, {"chat_id": 0}, {"version": ""},
    {"confirmed": False}, {"confirmed": 1}, {"include_debt_comment": "false"},
    {"include_work_conditions": 1}, {"bases": frozenset()},
    {"bases": frozenset({"Beta", "unknown"})},
])
def test_deny_unconfirmed_or_invalid_rights(changes):
    with pytest.raises(ValueError):
        _access(**changes)


def test_column_grants_require_a_confirmed_map_not_a_guessed_name():
    with pytest.raises(ValueError):
        ColumnGrant(base="Beta", column="Север", divisions=frozenset({"Север"}))
    with pytest.raises(ValueError):
        ColumnGrant(base="Beta", column="Север", divisions=frozenset({""}), confirmed=True)
    grant = ColumnGrant(
        base="Alpha", column="Север", divisions=frozenset({"Площадка №1"}), confirmed=True,
    )
    access = _access(columns=frozenset({grant}))
    assert access.allows("Beta", "")
    assert access.allows("Alpha", "Площадка №1")
    assert not access.allows("Alpha", "Север")
    assert not access.allows("Alpha", "площадка №1")
    assert not access.allows("Gamma", "Площадка №1")
    assert not access.full_scope
    assert replace(access, bases=frozenset(BASES)).full_scope


def test_recheck_detects_changed_identity_rights_map_and_version():
    access = _access()
    assert access.fingerprint == _access().fingerprint
    for changes in (
        {"version": "test-2"}, {"chat_id": 322}, {"bases": frozenset(BASES)},
        {"include_work_conditions": True}, {"include_debt_comment": True},
        {"columns": frozenset({ColumnGrant(
            base="Gamma", column="Север", divisions=frozenset({"Площадка №1"}), confirmed=True,
        )})},
    ):
        assert replace(access, **changes).fingerprint != access.fingerprint
