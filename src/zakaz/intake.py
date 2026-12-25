"""Process uploads and associate repeated photos with their existing order."""
import asyncio
import logging
from collections import defaultdict
from dataclasses import replace
from functools import cached_property
from pathlib import Path

from zakaz.catalog import CatalogSnapshot, enrich_draft
from zakaz.catalog_store import read_material_source
from zakaz.config import Settings
from zakaz.material_aliases import draft_articles
from zakaz.ocr import OCRResult
from zakaz.oil_store import photo_header_needs_reread, reconcile_photo_header
from zakaz.openai_ocr import OpenAIOCR, OpenAIOCRError, check_photo_customer
from zakaz.pdf_batch import parse_uploaded_native_pdf
from zakaz.photo_reading import PhotoTableReading
from zakaz.photo_table_ocr import (
    TableArticleIndex,
    apply_repeat_photo_reading,
    reconcile_table,
    rows_needing_reread,
)
from zakaz.recognition import create_recognizer, draft_from_ocr
from zakaz.service import ReviewError
from zakaz.supplier_pdf import SupplierPDFError, parse_supplier_pdf
from zakaz.vision_http import VisionAPIError

logger = logging.getLogger(__name__)


class IntakeProcessor:
    def __init__(self, service, settings: Settings):
        self.service = service
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.ocr_concurrency)
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._active_photo_rereads: set[str] = set()

    @cached_property
    def ocr(self):
        return create_recognizer(self.settings)

    async def _refine_openai_photo(self, path: Path, result: OCRResult, catalog: CatalogSnapshot | None) -> OCRResult:
        draft = result.draft
        if not isinstance(self.ocr, OpenAIOCR) or draft is None or draft.photo_header_first is None:
            return result
        async with self.service.sessions() as session:
            reread_header = await photo_header_needs_reread(session, draft)
        if reread_header:
            try:
                header = await asyncio.to_thread(self.ocr.read_header, path)
            except OpenAIOCRError as exc:
                logger.warning("Photo header reread failed: reason=%s http_status=%s", exc.code, exc.http_status)
            else:
                async with self.service.sessions() as session:
                    draft = await reconcile_photo_header(session, draft, header)
                check_photo_customer(draft)
        articles = [code for work in draft.works if work.photo_reading
                    for code in (*work.photo_reading.first_bracket_articles, *work.part_codes)]
        aliases = await self.service.material_aliases(articles) if articles and catalog else {}
        article_index = TableArticleIndex(catalog, aliases)
        rows = await asyncio.to_thread(rows_needing_reread, draft, article_index)
        if rows:
            try:
                table = await asyncio.to_thread(self.ocr.read_work_table, path, len(draft.works))
            except OpenAIOCRError as exc:
                logger.warning("Photo table reread failed: reason=%s http_status=%s", exc.code, exc.http_status)
                mismatched = rows_needing_reread(draft, TableArticleIndex(None))
                draft = reconcile_table(draft, PhotoTableReading(rows=[], unreadable_notes=[]),
                                        article_index, mismatched)
            else:
                draft = await asyncio.to_thread(reconcile_table, draft, table, article_index, rows)
        return replace(result, draft=draft)

    async def reread_draft_photo(self, user_id: int, draft_id: str, version: int) -> bool:
        if draft_id in self._active_photo_rereads:
            raise ReviewError("Фото уже обрабатывается.")
        self._active_photo_rereads.add(draft_id)
        try:
            record, page = await self.service.photo_reread_source(user_id, draft_id, version)
            async with self.service.sessions() as session:
                stored = await read_material_source(session, self.settings.catalog_path, strict=True)
                protected_lines = await self.service.chosen_work_lines(session, draft_id, version)
            catalogue = stored.snapshot if stored else None
            async with self._semaphore:
                result = await asyncio.to_thread(self.ocr.recognize, page.path)
                result = await self._refine_openai_photo(page.path, result, catalogue)
            fresh = draft_from_ocr(result, page_id=page.id)
            aliases = await self.service.material_aliases(draft_articles(fresh))
            revised = apply_repeat_photo_reading(record.content, fresh, TableArticleIndex(catalogue, aliases),
                                                 protected_lines=protected_lines)
            if revised is record.content:
                return False
            await self.service.replace_draft(user_id, draft_id, version, revised, photo_reread=True)
            return True
        finally:
            self._active_photo_rereads.discard(draft_id)

    async def process(self, user_id: int, batch_id: str, *, on_draft=None, parallel_notifications=False) -> list:
        async with self._locks[batch_id]:
            await self.service.get_batch(user_id, batch_id)
            existing = await self.service.list_drafts(user_id, batch_id)
            existing_by_id = {record.id: record for record in existing}
            notified: set[str] = set()
            pages = await self.service.list_pages(user_id, batch_id)
            if not pages:
                raise ValueError("В пачке нет файлов")
            await self.service.set_batch_state(user_id, batch_id, "processing")
            failed = False
            notifications = asyncio.Queue() if parallel_notifications and on_draft is not None else None

            async def deliver(record):
                try:
                    await on_draft(record)
                except Exception as exc:
                    logger.warning("Draft notification failed (%s)", type(exc).__name__)
                else:
                    notified.add(record.id)

            async def deliver_in_order(queue):
                while (record := await queue.get()) is not None:
                    if record.id not in notified:
                        await deliver(record)

            notifier = asyncio.create_task(deliver_in_order(notifications)) if notifications is not None else None
            try:
                async def notify(record):
                    if on_draft is None or record.id in notified:
                        return
                    if notifications is None:
                        await deliver(record)
                    else:
                        notifications.put_nowait(record)

                catalog = catalog_error = None
                catalog_blocked = False
                if any(not page.draft_id and page.state != "drafted" and page.media_type != "application/pdf"
                       for page in pages):
                    try:
                        async with self.service.sessions() as session:
                            source = await read_material_source(session, self.settings.catalog_path, strict=True)
                        catalog = source.snapshot if source else None
                    except ValueError as exc:
                        # A broken stock catalogue must not prevent reading a supplier's invoice.
                        catalog_error = exc
                for page in pages:
                    # Recheck authorization for every page, not only when the task starts.
                    await self.service.get_batch(user_id, batch_id)
                    if page.draft_id or page.state == "drafted":
                        # A restart may fall between persisting an order and classifying it.
                        # Revisit that order in upload order, including photos attached to
                        # a draft from another batch, without reading the document again.
                        if record := existing_by_id.get(page.draft_id):
                            await notify(record)
                        continue
                    if page.path is None or not page.path.is_file():
                        logger.warning("Page processing failed: stage=read_image reason=file_missing")
                        failed = True
                        continue
                    photo = page.media_type.startswith("image/")
                    stage = "reuse"
                    try:
                        record = await self.service.reuse_photo_draft(user_id, batch_id, page.id) if photo else None
                        if record is None:
                            if catalog_error is not None and photo:
                                await self.service.set_page_state(user_id, page.id, "error", preserve_drafted=True)
                                failed = catalog_blocked = True
                                continue
                            await self.service.set_page_state(user_id, page.id, "processing", preserve_drafted=True)
                            async with self._semaphore:
                                if photo:
                                    stage = "recognize"
                                    result = await asyncio.to_thread(self.ocr.recognize, page.path)
                                    stage = "reread_photo"
                                    result = await self._refine_openai_photo(page.path, result, catalog)
                                    stage = "build_draft"
                                    draft = draft_from_ocr(result, page_id=page.id)
                                else:
                                    stage = "read_pdf"
                                    draft = await asyncio.to_thread(parse_uploaded_native_pdf, page.path, page_id=page.id)
                                    if draft is None:
                                        draft = await asyncio.to_thread(parse_supplier_pdf, page.path, page_id=page.id)
                            photo_source = draft if photo else None
                            if photo:
                                aliases = await self.service.material_aliases(draft_articles(draft))
                                draft = await asyncio.to_thread(enrich_draft, draft, catalog, aliases=aliases)
                            stage = "persist"
                            if photo_source is None:
                                record = await self.service.save_draft(user_id, batch_id, draft, [page.id])
                            else:
                                record = await self.service.save_draft(user_id, batch_id, draft, [page.id], photo_source=photo_source)
                    except (PermissionError, asyncio.CancelledError):
                        raise
                    except Exception as exc:
                        # Exception text and tracebacks may contain the document or credentials.
                        if isinstance(exc, VisionAPIError):
                            logger.warning(
                                "Page processing failed: stage=%s provider=%s reason=%s http_status=%s",
                                stage, exc.provider, exc.code, exc.http_status,
                            )
                        else:
                            logger.warning("Page processing failed: stage=%s reason=%s", stage, type(exc).__name__)
                        failed = True
                        await self.service.set_page_state(
                            user_id, page.id, "error",
                            pdf_error=str(exc) if isinstance(exc, SupplierPDFError) else None,
                            preserve_drafted=True,
                        )
                    else:
                        await notify(record)
                if notifier is not None:
                    notifications.put_nowait(None)
                    await notifier
                if catalog_blocked and all(page.media_type != "application/pdf" for page in pages):
                    raise catalog_error
                await self.service.set_batch_state(user_id, batch_id, "error" if failed else "drafts_available")
            except BaseException as exc:
                if notifier is not None and not notifier.done():
                    notifier.cancel()
                    await asyncio.gather(notifier, return_exceptions=True)
                # Access revocation is handled by service; never override that state.
                if await self.service.get_role(user_id) == "worker":
                    state = "interrupted" if isinstance(exc, asyncio.CancelledError) else "error"
                    await self.service.set_batch_state(user_id, batch_id, state)
                raise
            return await self.service.list_drafts(user_id, batch_id)
