"""Interactive, current-Windows-user settings for the contract pilot. Never sends."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import SecretStr

from zakaz import contract_check_delivery as channel
from zakaz.contract_check_preflight import require_pilot_channel
from zakaz.maintenance import _publication_owner

if TYPE_CHECKING:
    from zakaz.contract_check_delivery import ContractDeliverySettings

_PROFILE = "pilot-channel.dpapi"
_LIMIT = 64 * 1024
_CRYPTPROTECT_UI_FORBIDDEN = 1
_INVALID = "Закрытые настройки сверки недоступны или повреждены. Проверьте пользователя Windows и папку."
_SOURCE = "Укажите ту же существующую папку сверки, что использует рабочий бот."


class _SetupError(ValueError):
    """Only fixed messages may cross the command boundary."""


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(raw: bytes, *, protect: bool) -> bytes:
    """Use the Windows user's keys, not CRYPTPROTECT_LOCAL_MACHINE or a command-line utility."""
    if sys.platform != "win32" or not 0 < len(raw) <= _LIMIT:
        raise _SetupError(_INVALID)
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
    operation = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    pointer = ctypes.POINTER(_Blob)
    # Neither a description nor a prompt is requested. Both APIs accept NULL here.
    operation.argtypes = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p, ctypes.c_void_p,
                          wintypes.DWORD, pointer]
    operation.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(raw, len(raw))
    source, result = _Blob(len(raw), ctypes.addressof(buffer)), _Blob()
    try:
        if not operation(ctypes.byref(source), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN,
                         ctypes.byref(result)):
            raise _SetupError(_INVALID)
        if not result.data or not 0 < result.size <= _LIMIT:
            raise _SetupError(_INVALID)
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(source.data, 0, source.size)
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            free(result.data)


def _interactive() -> bool:
    return sys.platform == "win32" and sys.stdin.isatty() and sys.stdout.isatty()


def _read_hidden(prompt: str) -> str:
    # Load only the trusted sibling from the source checkout or built Windows kit.
    # Never search the caller's working directory or fall back to echoed input.
    source = Path(__file__).resolve().parents[2]
    folder = source.parent if source.name == ".bot-source" else source / "tools" / "windows_1c"
    spec = importlib.util.spec_from_file_location("_pilot_secret_input", folder / "secret_input.py")
    if not spec or not spec.loader:
        raise _SetupError("Скрытый ввод Windows недоступен.")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper.read_windows_secret(prompt)


def _root() -> Path:
    return Path.cwd() / ".private" / "contract-check-pilot"


def _pilot_root(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if (candidate.name.casefold() == "contract-check-pilot"
                and candidate.parent.name.casefold() == ".private"):
            return candidate
    return None


def _source_profile(directory: Path) -> Path | None:
    """Resolve the real receipt root even through an alias or from a different cwd."""
    try:
        if str(directory).startswith(("\\\\", "//")):
            raise _SetupError(_SOURCE)
        source = directory.resolve(strict=True)
        if not source.is_dir() or str(source).startswith(("\\\\", "//")):
            raise _SetupError(_SOURCE)
        actual = _pilot_root(source)
        named = _pilot_root(directory.absolute())
        if named is not None and named.resolve(strict=True) != actual:
            raise _SetupError(_SOURCE)
        if actual is None:
            return None
        if actual not in (source, source.parent):
            raise _SetupError(_SOURCE)
        return actual / _PROFILE
    except (OSError, RuntimeError):
        raise _SetupError(_SOURCE) from None


@contextmanager
def pilot_channel_guard(directory: Path):
    """Pin the channel from the final settings read through the delivery receipt.

    Standalone legacy directories have no profile that setup can change. A standard
    root needs the lock even before the first profile is published.
    """
    path = _source_profile(directory)
    with ExitStack() as stack:
        if path is not None:
            try:
                acquired = stack.enter_context(_publication_owner(path))
            except OSError:
                raise _SetupError("Не удалось защитить настройки канала на время выдачи.") from None
            if not acquired:
                raise _SetupError("Настройка канала или выдача уже выполняется.")
        yield


def _source(directory: Path, configured: Path | None) -> Path:
    root = _root()
    if any(str(p).startswith(("\\\\", "//")) for p in (root, directory, configured) if p is not None):
        raise _SetupError(_SOURCE)
    source = directory.resolve(strict=True)
    if not source.is_dir() or root.resolve(strict=True) != root:
        raise _SetupError(_SOURCE)
    if source != root:
        history = source / "history.sqlite3"
        if source.parent != root or not history.is_file() or history.is_symlink():
            raise _SetupError(_SOURCE)
    if configured is not None and configured.resolve(strict=True) != source:
        raise _SetupError(_SOURCE)
    return source


def _read_profile(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _LIMIT:
        raise _SetupError(_INVALID)
    return path.read_bytes()


def _decode(raw: bytes, source: Path) -> dict:
    data = json.loads(_dpapi(raw, protect=False))
    if (not isinstance(data, dict)
            or set(data) != {"schema", "directory", "username", "token", "chat_id", "rights"}
            or type(data["schema"]) is not int or data["schema"] != 1
            or not isinstance(data["directory"], str) or Path(data["directory"]) != source
            or not isinstance(data["token"], str) or not isinstance(data["username"], str)
            or type(data["chat_id"]) is not int or not isinstance(data["rights"], str)
            or not re.fullmatch("[a-f0-9]{32}", data["rights"])):
        raise _SetupError(_INVALID)
    return data


def _settings(directory: Path, data: dict | None = None) -> ContractDeliverySettings:
    # Suppress stale per-recipient environment fields when using a protected profile.
    # The independently configured source path and main bot still constrain it.
    cfg = channel.ContractDeliverySettings(
        contract_pilot_bot_username=data["username"] if data else None,
        contract_pilot_bot_token=SecretStr(data["token"]) if data else None,
        contract_pilot_chat_id=data["chat_id"] if data else None,
        contract_pilot_all_bases_version=data["rights"] if data else None,
    )
    source = _source(directory, cfg.contract_check_pilot_dir)
    cfg = cfg.model_copy(update={"contract_check_pilot_dir": source})
    if data:
        require_pilot_channel(source, cfg)
    return cfg


def load_pilot_settings(directory: Path) -> ContractDeliverySettings:
    """Only a genuinely absent profile permits the previous environment-only mode."""
    try:
        path = _source_profile(directory)
        local = _root() / _PROFILE
        if path != local and _read_profile(local) is not None:
            raise _SetupError(_SOURCE)
        encrypted = _read_profile(path) if path is not None else None
        if encrypted is None:
            return channel.ContractDeliverySettings()
        if path != local:
            raise _SetupError("Запустите команду из папки проекта, в которой настроен канал сверки.")
        source = _source(directory, None)
        return _settings(source, _decode(encrypted, source))
    except _SetupError:
        raise
    except Exception:
        raise _SetupError(_INVALID) from None


def _publish(path: Path, encrypted: bytes, previous: bytes | None) -> None:
    with _publication_owner(path) as acquired:
        if not acquired or _read_profile(path) != previous:
            raise _SetupError("Настройки изменились во время ввода. Повторите проверку.")
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as out:
                pending = Path(out.name)
                out.write(encrypted)
                out.flush()
                os.fsync(out.fileno())
            if previous is None:
                os.link(pending, path)  # Never replace a concurrent first configuration.
            else:
                os.replace(pending, path)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)


def setup_pilot(directory: Path) -> None:
    """An explicit terminal command configures one private route, not a delivery."""
    try:
        if not _interactive():
            raise _SetupError("Для настройки нужен интерактивный терминал Windows со скрытым вводом.")
        source = _settings(directory).contract_check_pilot_dir
        path = _root() / _PROFILE
        previous = _read_profile(path)
        if previous is not None:
            _decode(previous, source)  # A replacement cannot select a new receipt directory.
            if _read_hidden("Для замены существующей настройки введите ЗАМЕНИТЬ: ") != "ЗАМЕНИТЬ":
                raise _SetupError("Замена не подтверждена.")
        username = _read_hidden("Имя отдельного бота сверки (ввод скрыт): ")
        token = _read_hidden("Токен отдельного бота из BotFather (ввод скрыт, Ctrl+V): ")
        number = _read_hidden("Номер подтверждённого личного чата Андрея (ввод скрыт): ")
        if not re.fullmatch("[1-9][0-9]{0,18}", number) or int(number) >= 2**63:
            raise _SetupError("Нужен положительный числовой номер личного чата.")
        data = {
            "schema": 1, "directory": str(source), "username": username, "token": token,
            "chat_id": int(number), "rights": uuid4().hex,
        }
        try:
            _settings(source, data)
        except ValueError:
            raise _SetupError("Проверьте реквизиты основного и отдельного ботов, личный чат и папку.") from None
        consent = _read_hidden(
            "Для подтверждения доступа к Alpha, Beta и Gamma введите ПОДТВЕРЖДАЮ "
            "и через пробел повторите номер личного чата. Это не разрешение на отправку: "
        )
        if consent != f"ПОДТВЕРЖДАЮ {number}":
            raise _SetupError("Права на все три базы не подтверждены.")
        encrypted = _dpapi(json.dumps(data).encode(), protect=True)
        if _decode(encrypted, source) != data:
            raise _SetupError(_INVALID)
        _publish(path, encrypted, previous)
    except _SetupError:
        raise
    except (KeyboardInterrupt, EOFError):
        raise _SetupError("Ввод отменён.") from None
    except Exception:
        raise _SetupError("Не удалось безопасно завершить настройку. Проверьте папку и скрытый ввод.") from None
