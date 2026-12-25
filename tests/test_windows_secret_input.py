"""Reproduce Windows hidden-paste failures without touching a real clipboard."""

import ctypes
import getpass
import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HELPER = Path(__file__).resolve().parents[1] / "tools/windows_1c/secret_input.py"
SYNTHETIC_KEY = "SyntheticOnly_GeminiKey123456789ABCDEFG"


@pytest.fixture
def helper():
    spec = importlib.util.spec_from_file_location("test_windows_secret_helper", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_console(monkeypatch, characters):
    events = iter(characters)
    written = []
    console = SimpleNamespace(getwch=lambda: next(events), putwch=written.append)
    monkeypatch.setitem(sys.modules, "msvcrt", console)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("echoed input was used"))
    return console, written


def test_stdlib_windows_getpass_treats_ctrl_v_as_invalid_key_data(monkeypatch):
    console, written = install_console(monkeypatch, ["\x16", "\r"])
    sentinel = object()
    monkeypatch.setitem(getpass.win_getpass.__globals__, "msvcrt", console)
    monkeypatch.setitem(
        getpass.win_getpass.__globals__, "sys",
        SimpleNamespace(stdin=sentinel, __stdin__=sentinel),
    )
    value = getpass.win_getpass("Hidden: ")
    assert value == "\x16"
    assert re.fullmatch(r"[A-Za-z0-9_-]{20,200}", value) is None
    assert re.fullmatch(r"[A-Za-z0-9_-]{20,200}", SYNTHETIC_KEY)
    assert "".join(written) == "Hidden: \r\n"


def test_ctrl_v_reads_clipboard_only_after_explicit_keypress(helper, monkeypatch):
    _console, written = install_console(monkeypatch, ["\x16", "\r"])
    reads = []

    def clipboard_text():
        reads.append(True)
        return SYNTHETIC_KEY

    monkeypatch.setattr(helper, "_read_clipboard_text", clipboard_text)
    assert helper.read_windows_secret("Hidden: ") == SYNTHETIC_KEY
    assert reads == [True]
    assert "".join(written) == "Hidden: \r\n"
    assert SYNTHETIC_KEY not in "".join(written)


@pytest.mark.parametrize("ending", ["\r", "\n"])
def test_typing_and_console_paste_work_without_reading_clipboard(helper, monkeypatch, ending):
    _console, written = install_console(monkeypatch, [*SYNTHETIC_KEY, ending])
    monkeypatch.setattr(
        helper, "_read_clipboard_text", lambda: pytest.fail("clipboard read without Ctrl+V"),
    )
    assert helper.read_windows_secret("Hidden: ") == SYNTHETIC_KEY
    assert "".join(written) == "Hidden: \r\n"


def test_backspace_clear_and_extended_keys_do_not_corrupt_hidden_value(helper, monkeypatch):
    events = ["x", "y", "\b", "z", "\x15", "a", "b", "\x7f", "\x00", "H", "\xe0", "K", "c", "\r"]
    _console, written = install_console(monkeypatch, events)
    monkeypatch.setattr(
        helper, "_read_clipboard_text", lambda: pytest.fail("clipboard read without Ctrl+V"),
    )
    assert helper.read_windows_secret("Hidden: ") == "ac"
    assert "".join(written) == "Hidden: \r\n"


def test_clipboard_paste_appends_without_echo_and_backspace_can_edit(helper, monkeypatch):
    _console, written = install_console(monkeypatch, ["a", "\x16", "\b", "z", "\r"])
    monkeypatch.setattr(helper, "_read_clipboard_text", lambda: "bc")
    assert helper.read_windows_secret("Hidden: ") == "abz"
    assert "".join(written) == "Hidden: \r\n"


def test_ctrl_c_cancels_without_echoing_partial_input(helper, monkeypatch):
    _console, written = install_console(monkeypatch, [*SYNTHETIC_KEY, "\x03"])
    with pytest.raises(KeyboardInterrupt):
        helper.read_windows_secret("Hidden: ")
    assert "".join(written) == "Hidden: \r\n"


@pytest.mark.parametrize("paste", [False, True])
def test_hidden_input_length_is_bounded(helper, monkeypatch, paste):
    monkeypatch.setattr(helper, "MAX_SECRET_LENGTH", 8)
    events = ["\x16"] if paste else ["x"] * 9
    _console, written = install_console(monkeypatch, events)
    monkeypatch.setattr(helper, "_read_clipboard_text", lambda: SYNTHETIC_KEY)
    with pytest.raises(helper.SecretInputError, match="слишком длинное") as error:
        helper.read_windows_secret("Hidden: ")
    assert SYNTHETIC_KEY not in str(error.value)
    assert "".join(written) == "Hidden: \r\n"


def test_event_loop_is_bounded_even_when_no_characters_accumulate(helper, monkeypatch):
    monkeypatch.setattr(helper, "MAX_INPUT_EVENTS", 8)
    _console, written = install_console(monkeypatch, ["\b"] * 9)
    with pytest.raises(helper.SecretInputError, match="предел ввода"):
        helper.read_windows_secret("Hidden: ")
    assert "".join(written) == "Hidden: \r\n"


@pytest.mark.parametrize("failure", ["console", "clipboard"])
def test_unexpected_errors_have_static_messages_without_secret_content(helper, monkeypatch, failure):
    console, written = install_console(monkeypatch, ["\x16", "\r"])

    def unavailable(*_args):
        raise OSError(SYNTHETIC_KEY)

    if failure == "console":
        console.getwch = unavailable
    else:
        monkeypatch.setattr(helper, "_read_clipboard_text", unavailable)
    with pytest.raises(helper.SecretInputError) as error:
        helper.read_windows_secret("Hidden: ")
    assert SYNTHETIC_KEY not in str(error.value)
    assert SYNTHETIC_KEY not in "".join(written)


def test_no_plaintext_fallback_when_windows_console_is_unavailable(helper, monkeypatch):
    monkeypatch.setitem(sys.modules, "msvcrt", None)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("echoed input was used"))
    with pytest.raises(helper.SecretInputError, match="Скрытый ввод Windows недоступен"):
        helper.read_windows_secret("Hidden: ")


@pytest.fixture
def clipboard_api(monkeypatch):
    calls = []
    buffer = ctypes.create_unicode_buffer(SYNTHETIC_KEY)
    handle = 0x1_0000_0001

    def operation(name, value):
        def call(*args):
            calls.append((name, args))
            return value
        return call

    user32 = SimpleNamespace(
        OpenClipboard=operation("open", True),
        CloseClipboard=operation("close", True),
        IsClipboardFormatAvailable=operation("format", True),
        GetClipboardData=operation("data", handle),
    )
    kernel32 = SimpleNamespace(
        GlobalSize=operation("size", ctypes.sizeof(buffer)),
        GlobalLock=operation("lock", ctypes.addressof(buffer)),
        GlobalUnlock=operation("unlock", True),
    )

    def load_dll(name, *, use_last_error):
        assert use_last_error is True
        return {"user32": user32, "kernel32": kernel32}[name]

    monkeypatch.setattr(ctypes, "WinDLL", load_dll, raising=False)
    return SimpleNamespace(
        calls=calls, buffer=buffer, handle=handle, user32=user32, kernel32=kernel32,
        operation=operation,
    )


def test_clipboard_unicode_read_uses_pointer_sized_handles_and_releases_resources(
    helper, clipboard_api,
):
    assert helper._read_clipboard_text() == SYNTHETIC_KEY
    assert [name for name, _args in clipboard_api.calls] == [
        "open", "format", "data", "size", "lock", "unlock", "close",
    ]
    assert clipboard_api.user32.GetClipboardData.restype is ctypes.c_void_p
    assert clipboard_api.kernel32.GlobalLock.restype is ctypes.c_void_p
    assert clipboard_api.kernel32.GlobalSize.restype is ctypes.c_size_t
    assert ("unlock", (clipboard_api.handle,)) in clipboard_api.calls


@pytest.mark.parametrize(
    ("stage", "value", "expected_tail"),
    [
        ("OpenClipboard", False, ["open"]),
        ("IsClipboardFormatAvailable", False, ["format", "close"]),
        ("GetClipboardData", 0, ["data", "close"]),
        ("GlobalSize", 0, ["size", "close"]),
        ("GlobalSize", 65537, ["size", "close"]),
        ("GlobalLock", 0, ["lock", "close"]),
    ],
)
def test_clipboard_failure_always_closes_opened_resources(
    helper, clipboard_api, stage, value, expected_tail,
):
    owner = clipboard_api.kernel32 if stage.startswith("Global") else clipboard_api.user32
    old_name = {"OpenClipboard": "open", "IsClipboardFormatAvailable": "format", "GetClipboardData": "data", "GlobalSize": "size", "GlobalLock": "lock"}[stage]
    setattr(owner, stage, clipboard_api.operation(old_name, value))
    with pytest.raises(helper.SecretInputError) as error:
        helper._read_clipboard_text()
    names = [name for name, _args in clipboard_api.calls]
    assert names[-len(expected_tail):] == expected_tail
    assert SYNTHETIC_KEY not in str(error.value)
    assert "unlock" not in names


def test_clipboard_decode_failure_unlocks_and_closes_without_exposing_input(
    helper, clipboard_api, monkeypatch,
):
    def failed_decode(*_args):
        raise ValueError(SYNTHETIC_KEY)

    monkeypatch.setattr(ctypes, "wstring_at", failed_decode)
    with pytest.raises(helper.SecretInputError) as error:
        helper._read_clipboard_text()
    assert [name for name, _args in clipboard_api.calls][-2:] == ["unlock", "close"]
    assert SYNTHETIC_KEY not in str(error.value)


@pytest.mark.parametrize("kind", ["empty", "unterminated", "long"])
def test_clipboard_empty_unterminated_or_long_values_are_rejected_and_released(
    helper, clipboard_api, kind,
):
    if kind == "empty":
        buffer = ctypes.create_unicode_buffer("")
    elif kind == "unterminated":
        buffer = ctypes.create_unicode_buffer("xx", 2)
    else:
        buffer = ctypes.create_unicode_buffer("x" * (helper.MAX_SECRET_LENGTH + 1))
    clipboard_api.kernel32.GlobalSize = clipboard_api.operation("size", ctypes.sizeof(buffer))
    clipboard_api.kernel32.GlobalLock = clipboard_api.operation("lock", ctypes.addressof(buffer))
    with pytest.raises(helper.SecretInputError):
        helper._read_clipboard_text()
    assert [name for name, _args in clipboard_api.calls][-2:] == ["unlock", "close"]
