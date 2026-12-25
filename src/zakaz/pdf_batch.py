"""Separate complete native repair orders before putting them in the intake queue."""

from io import BytesIO
from pathlib import Path

from pypdf import PdfWriter

from zakaz.domain import Draft
from zakaz.native_order_pdf import is_native_order_page, parse_native_order_pdf
from zakaz.supplier_pdf import SupplierPDFError, checked_pdf, pdf_layout

_LIMIT = "В одном PDF допускается до 40 отдельных печатных заказов."


def _native_file(source):
    reader = checked_pdf(source, max_pages=40, page_limit_error=_LIMIT)
    return reader if is_native_order_page(pdf_layout(reader.pages[0])) else None


def split_native_pdf(data: bytes) -> tuple[bytes, ...]:
    """Leave other PDFs to the original parser, but never mix their pages with native forms."""
    try:
        reader = _native_file(BytesIO(data))
    except Exception:
        # Keep the existing intake and its safe diagnostics for unknown or unreadable PDFs.
        return (data,)
    if reader is None:
        return (data,)

    documents = []
    size = 0
    try:
        for index, page in enumerate(reader.pages, 1):
            if not is_native_order_page(pdf_layout(page)):
                raise SupplierPDFError(f"На странице {index} нет отдельного заказ-наряда. Проверьте комплект PDF.")
            writer = PdfWriter()
            writer.add_page(page, excluded_keys=("/Annots", "/AA"))
            output = BytesIO()
            writer.write(output)
            size += output.tell()
            if size > 24 * 1024 * 1024:
                raise SupplierPDFError("После разделения PDF слишком большой. Отправьте его несколькими файлами.")
            documents.append(output.getvalue())
    except SupplierPDFError:
        raise
    except Exception as exc:
        raise SupplierPDFError("Не удалось разделить печатные заказы в PDF.") from exc
    return tuple(documents)


def parse_uploaded_native_pdf(path: Path, *, page_id: str) -> Draft | None:
    with path.open("rb") as source:
        try:
            reader = _native_file(source)
        except Exception:
            return None
        if reader is None:
            return None
        if len(reader.pages) != 1:
            raise SupplierPDFError("Отправьте PDF заново, чтобы разделить печатные заказы.")
        source.seek(0)
        return parse_native_order_pdf(source.read(), page_id=page_id)
