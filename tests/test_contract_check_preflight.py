import hashlib
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from pydantic import SecretStr
from test_contract_check_package import DEBT, PLATE, _save
from test_driver_pilot import NAME, NOW

from zakaz import contract_check_delivery as channel
from zakaz import contract_check_dispatch as dispatch
from zakaz import contract_check_preflight as preflight
from zakaz.contract_check_preflight import check_pilot_readiness, require_pilot_channel
from zakaz.contract_check_receipts import DeliveryLog

_MAIN = "123456:" + "A" * 35
_PILOT = "234567:" + "B" * 35
_CHAT = 987654321
_VERSION = "PRIVATE-approval"
_DAY = NOW.date()


@pytest.fixture(autouse=True)
def no_telegram(monkeypatch):
    client = Mock(side_effect=AssertionError("unexpected network client"))
    monkeypatch.setattr(channel, "Bot", client)
    yield
    client.assert_not_called()


@pytest.fixture
def settings(tmp_path):
    return channel.ContractDeliverySettings(
        _env_file=None, contract_check_pilot_dir=tmp_path, bot_token=SecretStr(_MAIN),
        bot_username="@OrderTestBot", contract_pilot_bot_token=SecretStr(_PILOT),
        contract_pilot_bot_username="ContractTestBot", contract_pilot_chat_id=_CHAT,
        contract_pilot_all_bases_version=_VERSION,
    )


def _safe(result):
    rendered = repr(result) + "\n".join(result.lines)
    for private in (_MAIN, _PILOT, "123456", "234567", str(_CHAT), _VERSION, NAME, PLATE, DEBT,
                    "ContractTestBot", "OrderTestBot", "PRIVATE"):
        assert private not in rendered
    assert "Telegram" in rendered and "соглас" in rendered.lower()


def _files(directory):
    return {p.relative_to(directory): hashlib.sha256(p.read_bytes()).digest()
            for p in directory.rglob("*") if p.is_file()}


@pytest.mark.parametrize(("field", "bad"), [
    ("contract_pilot_chat_id", None), ("contract_pilot_chat_id", False),
    ("contract_pilot_chat_id", -1), ("contract_pilot_chat_id", 0),
    ("contract_pilot_chat_id", 2**63), ("contract_pilot_chat_id", "PRIVATE"),
    ("contract_pilot_bot_token", None), ("contract_pilot_bot_token", SecretStr("fake")),
    ("contract_pilot_bot_token", SecretStr(_PILOT + "\n")),
    ("contract_pilot_bot_token", SecretStr("00000:" + "f" * 32)),
    ("contract_pilot_bot_token", SecretStr("123456:" + "X" * 35)),
    ("contract_pilot_bot_token", SecretStr("0123456:" + "Y" * 35)),
    ("contract_pilot_bot_token", SecretStr(_MAIN)), ("bot_token", None),
    ("bot_token", SecretStr("PRIVATE")), ("contract_pilot_bot_username", ""),
    ("contract_pilot_bot_username", "@@TestBot"), ("contract_pilot_bot_username", "бот"),
    ("contract_pilot_bot_username", "@ORDertestBOT"), ("contract_pilot_bot_username", "PRIVATE"),
    ("contract_pilot_bot_username", "Z" * 30 + "bot"), ("contract_check_pilot_dir", None),
    ("contract_pilot_all_bases_version", None), ("contract_pilot_all_bases_version", "  "),
])
def test_invalid_channel_does_not_read_packages_or_expose_configuration(
    tmp_path, settings, field, bad, monkeypatch,
):
    cfg = settings.model_copy(update={field: bad})
    prepare = Mock(side_effect=AssertionError("unapproved access"))
    monkeypatch.setattr(dispatch, "prepare", prepare)
    with pytest.raises(ValueError) as error:
        require_pilot_channel(tmp_path, cfg)
    assert "PRIVATE" not in str(error.value) and str(_CHAT) not in str(error.value)
    result = check_pilot_readiness(tmp_path, settings=cfg, now=NOW)
    assert not result.local_ready and result.issues
    _safe(result)
    prepare.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_different_or_missing_storage_fails_without_creating_directories(tmp_path, settings):
    different = tmp_path / "PRIVATE"
    with pytest.raises(ValueError):
        require_pilot_channel(different, settings)
    result = check_pilot_readiness(
        different, settings=settings.model_copy(update={"contract_check_pilot_dir": different}), now=NOW,
    )
    assert not result.local_ready and not different.exists()
    _safe(result)


def test_loading_invalid_settings_never_echoes_the_validation_error(tmp_path, monkeypatch):
    monkeypatch.setattr(channel, "ContractDeliverySettings", Mock(side_effect=ValueError("PRIVATE " + _PILOT)))
    result = check_pilot_readiness(tmp_path, now=NOW)
    assert not result.local_ready
    _safe(result)


def test_missing_settings_list_independent_blockers_without_revealing_input(tmp_path):
    cfg = channel.ContractDeliverySettings(_env_file=None)
    result = check_pilot_readiness(tmp_path, settings=cfg, now=NOW)
    assert not result.local_ready
    issues = " ".join(result.issues).lower()
    for reason in ("личный чат", "имя бота", "токен", "основного бота", "папка", "права"):
        assert reason in issues
    _safe(result)


def test_day_change_during_rebuild_invalidates_readiness(tmp_path, settings, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return next(moments)

    moments = iter([Clock(2026, 12, 18, 23, 59, tzinfo=NOW.tzinfo),
                    Clock(2026, 12, 19, 0, 0, tzinfo=NOW.tzinfo)])
    monkeypatch.setattr(preflight, "datetime", Clock)
    _save(tmp_path)
    result = check_pilot_readiness(tmp_path, settings=settings)
    assert not result.local_ready and "сменился" in " ".join(result.issues)
    _safe(result)


def test_offline_success_does_not_claim_telegram_identity_consent_or_send(tmp_path, settings):
    _save(tmp_path)
    before = _files(tmp_path)
    cfg = settings.model_copy(update={"bot_username": None, "contract_pilot_bot_username": "@ContractTestBot"})
    # The UTC date is still yesterday; the package belongs to today in Moscow.
    now = NOW.replace(hour=0, minute=2).astimezone(UTC)
    result = check_pilot_readiness(tmp_path, settings=cfg, now=now)
    assert result.local_ready and not result.issues and result.day == _DAY
    assert "3/3" in " ".join(result.lines)
    _safe(result)
    assert before == _files(tmp_path)


@pytest.mark.parametrize("bad", ["old", "two", "damaged", "naive"])
def test_requires_three_verified_current_packages(tmp_path, settings, bad):
    ids = _save(tmp_path)
    now = NOW
    folder = tmp_path / _DAY.isoformat() / "Beta"
    if bad == "old":
        now += timedelta(days=1)
    elif bad == "naive":
        now = now.replace(tzinfo=None)
    elif bad == "two":
        (folder / "state.json").write_text('{"status":"retry"}', encoding="utf-8")
    else:
        (folder / f"run-{ids['Beta']}" / "drivers.tsv").write_text("PRIVATE", encoding="utf-8")
    before = _files(tmp_path)
    result = check_pilot_readiness(tmp_path, settings=settings, now=now)
    assert not result.local_ready and result.issues
    _safe(result)
    assert before == _files(tmp_path)


def _reserve(directory, cfg, now):
    log = DeliveryLog(directory)
    package = dispatch.prepare(directory, now.date(), dispatch.pilot_access(cfg))
    item = dispatch._delivery_item(package, cfg.contract_pilot_chat_id)
    assert log.reserve(item, now=now.timestamp()) is None
    return log, item, package.baseline


@pytest.mark.parametrize("state", ["sent", "pending", "retry", "retry_due", "conflict", "legacy", "broken"])
def test_preflight_observes_receipts_without_reserving_or_retrying(tmp_path, settings, state):
    _save(tmp_path)
    if state in ("legacy", "broken"):
        old = json.dumps({"chat_id": _CHAT, "status": "sent", "message_id": 88})
        (tmp_path / _DAY.isoformat() / "delivery.json").write_text(
            old if state == "legacy" else "PRIVATE", encoding="utf-8",
        )
    else:
        log, item, baseline = _reserve(tmp_path, settings, NOW)
        if state == "sent":
            log.finish(item, list(range(1, len(item.parts) + 1)), baseline)
        elif state in ("retry", "retry_due"):
            log.retry_after(item, until=NOW.timestamp() + (30 if state == "retry" else 0))
        elif state == "conflict":
            settings = settings.model_copy(update={"contract_pilot_all_bases_version": "new-version"})
    before = _files(tmp_path)
    result = check_pilot_readiness(tmp_path, settings=settings, now=NOW)
    assert result.local_ready is (state == "retry_due")
    if not result.local_ready:
        expected = {
            "sent": "подтверждена", "legacy": "подтверждена", "pending": "незавершённая",
            "retry": "пауза", "conflict": "составу", "broken": "не удалось проверить",
        }
        assert expected[state] in " ".join(result.issues).lower()
    _safe(result)
    assert before == _files(tmp_path)


@pytest.mark.parametrize("damaged", [False, True])
def test_previous_confirmed_delivery_is_used_not_overwritten(tmp_path, settings, damaged):
    yesterday = NOW - timedelta(days=1)
    _save(tmp_path, yesterday)
    log, item, baseline = _reserve(tmp_path, settings, yesterday)
    if damaged:
        baseline = "PRIVATE malformed comparison"
    log.finish(item, list(range(1, len(item.parts) + 1)), baseline)
    _save(tmp_path)
    before = _files(tmp_path)
    result = check_pilot_readiness(tmp_path, settings=settings, now=NOW)
    assert result.local_ready is not damaged
    _safe(result)
    assert log.previous(_CHAT, _DAY) == baseline and _files(tmp_path) == before
