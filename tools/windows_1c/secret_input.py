"""Hidden Windows console input with explicit, private Ctrl+V support."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

MAX_SECRET_LENGTH = 4096
MAX_CLIPBOARD_BYTES = 65536
MAX_INPUT_EVENTS = 32768
CF_UNICODETEXT = 13


class SecretInputError(RuntimeError):
    """A static message safe to show without exposing console or clipboard data."""


def _read_clipboard_text() -> str:
    """Read Unicode text only after the user explicitly presses Ctrl+V."""
    opened = False
    locked = False
    handle = None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
        kernel32.GlobalSize.restype = ctypes.c_size_t
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = wintypes.BOOL

        if not user32.OpenClipboard(None):
            raise SecretInputError("Не удалось открыть буфер обмена. Скопируйте ключ ещё раз.")
        opened = True
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            raise SecretInputError("В буфере обмена нет текста. Скопируйте ключ целиком.")
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            raise SecretInputError("Не удалось прочитать текст из буфера обмена.")
        size = kernel32.GlobalSize(handle)
        if not size or size > MAX_CLIPBOARD_BYTES:
            raise SecretInputError("Скопированное значение слишком длинное или недоступно.")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise SecretInputError("Не удалось прочитать текст из буфера обмена.")
        locked = True
        length = min(size // ctypes.sizeof(ctypes.c_wchar), MAX_SECRET_LENGTH + 1)
        text = ctypes.wstring_at(pointer, length)
        value, terminator, _tail = text.partition("\0")
        if not terminator or len(value) > MAX_SECRET_LENGTH:
            raise SecretInputError("Скопированное значение слишком длинное или недоступно.")
        if not value:
            raise SecretInputError("Буфер обмена пуст. Скопируйте ключ целиком.")
        return value
    except SecretInputError:
        raise
    except Exception:
        raise SecretInputError("Не удалось прочитать текст из буфера обмена.") from None
    finally:
        if locked:
            try:
                kernel32.GlobalUnlock(handle)
            except Exception:
                pass
        if opened:
            try:
                user32.CloseClipboard()
            except Exception:
                pass


def read_windows_secret(prompt: str) -> str:
    """Read without echo; handle Ctrl+V instead of storing its control character."""
    try:
        import msvcrt
    except ImportError:
        raise SecretInputError("Скрытый ввод Windows недоступен. Откройте Start_Bot.cmd.") from None

    characters: list[str] = []
    events = 0

    def next_character() -> str:
        nonlocal events
        events += 1
        if events > MAX_INPUT_EVENTS:
            raise SecretInputError("Превышен предел ввода. Повторите ввод ключа.")
        character = msvcrt.getwch()
        if not isinstance(character, str) or len(character) != 1:
            raise SecretInputError("Скрытый ввод Windows недоступен. Откройте Start_Bot.cmd.")
        return character

    try:
        for character in prompt:
            msvcrt.putwch(character)
        while True:
            character = next_character()
            if character in ("\r", "\n"):
                return "".join(characters)
            if character == "\x03":
                raise KeyboardInterrupt
            if character in ("\x00", "\xe0"):
                # Arrow/function keys arrive as a prefix and one scan code.
                next_character()
                continue
            if character in ("\b", "\x7f"):
                if characters:
                    characters.pop()
                continue
            if character == "\x15":  # Ctrl+U clears this hidden entry.
                characters.clear()
                continue
            if character == "\x16":
                text = _read_clipboard_text()
            elif ord(character) < 32:
                continue
            else:
                text = character
            if len(characters) + len(text) > MAX_SECRET_LENGTH:
                raise SecretInputError("Введённое значение слишком длинное. Скопируйте только ключ.")
            characters.extend(text)
    except (KeyboardInterrupt, SecretInputError):
        raise
    except Exception:
        raise SecretInputError("Скрытый ввод Windows недоступен. Откройте Start_Bot.cmd.") from None
    finally:
        try:
            msvcrt.putwch("\r")
            msvcrt.putwch("\n")
        except Exception:
            pass
