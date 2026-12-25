"""Album receipt behaviour through Telegram updates, without real network calls."""
import asyncio
import io
from datetime import datetime, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import Chat, InlineKeyboardMarkup, Message, PhotoSize, Update, User
from PIL import Image

from zakaz.bot import BotController
from zakaz.config import Settings
from zakaz.service import DraftService


class AlbumBot(Bot):
    def __init__(self):
        super().__init__("123456:" + "A" * 35)
        self.calls = []
        self.images = {}
        self.failures = set()
        self.download_started = {}
        self.download_release = {}
        self.message_ids = count(1000)
        self.send_started = None
        self.send_release = None

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage) and self.send_started is not None:
            self.send_started.set()
            await self.send_release.wait()
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=next(self.message_ids) if isinstance(method, SendMessage) else method.message_id,
                date=datetime.now(timezone.utc), chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=self.id, is_bot=True, first_name="Test bot"), text=method.text,
                reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
            ).as_(self)
        return True

    async def download(self, file, destination=None, **kwargs):
        if file in self.download_started:
            self.download_started[file].set()
            await self.download_release[file].wait()
        if file in self.failures:
            raise OSError("Controlled download failure")
        destination.write(self.images[file])
        return destination


def png_bytes(index):
    stream = io.BytesIO()
    Image.new("RGB", (60, 60), (index * 23 % 256, index * 31 % 256, 120)).save(stream, "PNG")
    return stream.getvalue()


@pytest.fixture
async def albums(tmp_path, monkeypatch):
    monkeypatch.setattr(BotController, "ALBUM_RECEIPT_DELAY", 0.02, raising=False)
    settings = Settings(
        _env_file=None, bot_token=None, ocr_provider="local", test_mode=False,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json",
        admin_id=1, initial_worker_ids="42,43", auto_start_seconds=0,
    )
    service = DraftService(settings)
    await service.initialize()
    controller = BotController(service, settings)
    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    dispatcher.include_router(controller.router)
    bot = AlbumBot()
    ids = count(1)

    def update(*, user=42, group="album-1", image=None):
        index = next(ids)
        file_id = f"file-{index}"
        bot.images[file_id] = png_bytes(index) if image is None else image
        event = Update(update_id=index, message=Message(
            message_id=index, date=datetime.now(timezone.utc),
            chat=Chat(id=user, type="private"),
            from_user=User(id=user, is_bot=False, first_name="Manager"),
            media_group_id=group,
            photo=[PhotoSize(file_id=file_id, file_unique_id=f"unique-{index}", width=60, height=60,
                             file_size=len(bot.images[file_id]))],
        ))
        return event, file_id

    async def upload(**kwargs):
        event, _ = update(**kwargs)
        await dispatcher.feed_update(bot, event)

    async def settle():
        # A real debounce is kept, with a short test delay. Waiting also gives the
        # async SQLite permission check and fake Telegram send a chance to complete.
        await asyncio.sleep(0.12)

    yield SimpleNamespace(service=service, controller=controller, bot=bot,
                          dispatcher=dispatcher, update=update, upload=upload, settle=settle)
    await controller.close()
    await dispatcher.storage.close()
    await bot.session.close()
    await service.close()


def receipts(bot):
    return [call for call in bot.calls if isinstance(call, SendMessage)
            and "Принято" in call.text]


def processing_buttons(call):
    return [button for row in call.reply_markup.inline_keyboard for button in row
            if (button.callback_data or "").startswith("process:")]


async def test_four_photos_in_one_album_get_one_receipt_and_button(albums):
    for _ in range(4):
        await albums.upload()
    await albums.settle()
    sent = receipts(albums.bot)
    assert len(sent) == 1
    assert "Принято фото: 4" in sent[0].text
    assert len(processing_buttons(sent[0])) == 1
    batches = await albums.service.list_batches(42)
    assert len(batches) == 1
    assert len(await albums.service.list_pages(42, batches[0].id)) == 4
    assert processing_buttons(sent[0])[0].callback_data == f"process:{batches[0].id}"


async def test_late_album_member_edits_the_receipt_instead_of_sending_another(albums):
    await albums.upload()
    await albums.settle()
    assert len(receipts(albums.bot)) == 1
    await albums.upload()
    await albums.settle()
    assert len(receipts(albums.bot)) == 1
    edits = [call for call in albums.bot.calls if isinstance(call, EditMessageText)]
    assert any("Принято фото: 2" in call.text for call in edits)
    assert len(processing_buttons(edits[-1])) == 1


async def test_slow_download_does_not_trigger_a_partial_receipt(albums):
    await albums.upload()
    event, file_id = albums.update()
    albums.bot.download_started[file_id] = asyncio.Event()
    albums.bot.download_release[file_id] = asyncio.Event()
    task = asyncio.create_task(albums.dispatcher.feed_update(albums.bot, event))
    await albums.bot.download_started[file_id].wait()
    await albums.settle()
    assert receipts(albums.bot) == []
    albums.bot.download_release[file_id].set()
    await task
    await albums.settle()
    assert len(receipts(albums.bot)) == 1
    assert "Принято фото: 2" in receipts(albums.bot)[0].text


async def test_member_arriving_during_receipt_send_updates_that_same_message(albums):
    albums.bot.send_started = asyncio.Event()
    albums.bot.send_release = asyncio.Event()
    await albums.upload()
    await albums.bot.send_started.wait()
    later = asyncio.create_task(albums.upload())
    try:
        await asyncio.sleep(0.02)
    finally:
        albums.bot.send_release.set()
        await later
    await albums.settle()
    assert len(receipts(albums.bot)) == 1
    assert any(isinstance(call, EditMessageText) and "Принято фото: 2" in call.text
               for call in albums.bot.calls)


async def test_same_album_identifier_is_isolated_between_users(albums):
    await albums.upload(user=42, group="shared-id")
    await albums.upload(user=43, group="shared-id")
    await albums.settle()
    sent = receipts(albums.bot)
    assert len(sent) == 2
    assert {int(call.chat_id) for call in sent} == {42, 43}
    batch42 = (await albums.service.list_batches(42))[0]
    batch43 = (await albums.service.list_batches(43))[0]
    assert batch42.id != batch43.id
    assert len(await albums.service.list_pages(42, batch42.id)) == 1
    assert len(await albums.service.list_pages(43, batch43.id)) == 1


async def test_different_albums_each_get_their_own_receipt(albums):
    await albums.upload(group="first")
    await albums.upload(group="second")
    await albums.settle()
    assert len(receipts(albums.bot)) == 2


async def test_duplicate_image_is_reported_but_not_added_twice(albums):
    image = png_bytes(9)
    await albums.upload(image=image)
    await albums.upload(image=image)
    await albums.settle()
    sent = receipts(albums.bot)
    assert len(sent) == 1 and "повтор" in sent[0].text.lower()
    batch = (await albums.service.list_batches(42))[0]
    assert len(await albums.service.list_pages(42, batch.id)) == 1


async def test_single_photo_keeps_immediate_receipt(albums):
    await albums.upload(group=None)
    assert len(receipts(albums.bot)) == 1
    assert len(processing_buttons(receipts(albums.bot)[0])) == 1
    await albums.upload(group=None)
    assert len(receipts(albums.bot)) == 1
    edits = [call for call in albums.bot.calls if isinstance(call, EditMessageText)]
    assert len(edits) == 1 and "Принято фото: 2" in edits[0].text
    assert len(processing_buttons(edits[0])) == 1


async def test_revoked_worker_does_not_receive_delayed_receipt(albums):
    await albums.upload()
    await albums.service.remove_worker(1, 42)
    await albums.settle()
    assert receipts(albums.bot) == []


async def test_closing_controller_cancels_pending_receipts(albums):
    await albums.upload()
    await albums.controller.close()
    await albums.settle()
    assert receipts(albums.bot) == []


async def test_failed_album_download_is_visible_and_keeps_other_pages(albums):
    await albums.upload()
    event, file_id = albums.update()
    albums.bot.failures.add(file_id)
    await albums.dispatcher.feed_update(albums.bot, event)
    await albums.settle()
    batch = (await albums.service.list_batches(42))[0]
    assert len(await albums.service.list_pages(42, batch.id)) == 1
    assert any(any(word in call.text.lower() for word in ("ошиб", "не удалось", "не завершена"))
               for call in albums.bot.calls if isinstance(call, (SendMessage, EditMessageText)))
