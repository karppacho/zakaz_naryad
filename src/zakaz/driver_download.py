"""Read only the file offered by the verified 1C directory in the same 1C session."""

import base64
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .contract_check_source import ContractSourceError

if TYPE_CHECKING:
    from playwright.sync_api import Download, Page

_LIMIT = 16 * 1024 * 1024

# The shared Chrome profile deliberately disables automatic downloads. As for
# 1C PDFs, reuse only the short-lived attachment URL from the download event.
_READ_FILE = r"""async ({url, limit, base}) => {
    const file = new URL(url);
    if (location.pathname.split('/')[1]?.toLowerCase() !== base.toLowerCase()
        || file.origin !== location.origin || file.username || file.password
        || (file.protocol !== 'blob:' && file.pathname.split('/')[1]?.toLowerCase() !== base.toLowerCase()))
        throw Error('origin');
    const response = await fetch(file, {credentials:'same-origin', mode:'same-origin',
        redirect:'error', signal:AbortSignal.timeout(20000), cache:'no-store'});
    const mime = (response.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
    if (!response.ok || response.status !== 200 || !response.body
        || (file.protocol !== 'blob:' &&
            !/^attachment\b/i.test(response.headers.get('Content-Disposition') || ''))
        || !['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'application/vnd.ms-excel', 'application/octet-stream', 'application/x-msexcel',
            'application/x-download', 'application/zip'].includes(mime)
        || Number(response.headers.get('Content-Length')) > limit) throw Error('attachment');
    const reader = response.body.getReader(), chunks = [];
    let size = 0;
    for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > limit) { await reader.cancel(); throw Error('limit'); }
        chunks.push(value);
    }
    return new Promise((resolve, reject) => {
        const file = new FileReader();
        file.onload = () => resolve(file.result.split(',')[1]);
        file.onerror = () => reject(Error('read'));
        file.readAsDataURL(new Blob(chunks));
    });
}"""


def read_directory_download(page: "Page", download: "Download", base: str) -> bytes:
    """Keep the workbook in memory. Never open a filename supplied by the page."""
    try:
        url = download.url
        origin = urlsplit(page.url)
        target = urlsplit(url)
        if (origin.scheme != "https" or not origin.path.casefold().startswith(f"/{base}/".casefold())
                or target.username is not None or target.password is not None):
            raise ContractSourceError("Источник файла не соответствует текущей базе 1С.")
        blob = url.startswith(f"blob:{origin.scheme}://{origin.netloc}/")
        if not blob and (
            target.scheme != "https" or target.netloc.lower() != origin.netloc.lower()
            or not target.path.casefold().startswith(f"/{base}/".casefold())
            or re.search(r"%(?:2f|5c)|\\|(?:^|/)\.\.(?:/|$)", target.path, re.I)
        ):
            raise ContractSourceError("Справочник 1С: файл предложен не из текущей базы 1С.")
        name = download.suggested_filename.casefold()
        if not name.endswith((".xlsx", ".xls")):
            raise ContractSourceError("Справочник 1С: 1С предложила файл без расширения Excel.")
        try:
            path = download.path()
        except Exception:
            path = None
        if path is None:
            encoded = page.evaluate(_READ_FILE, {"url": url, "limit": _LIMIT, "base": base})
            data = base64.b64decode(encoded, validate=True)
        else:
            with path.open("rb") as stream:
                data = stream.read(_LIMIT + 1)
        if not 0 < len(data) <= _LIMIT:
            raise ContractSourceError("Справочник 1С: недопустимый размер файла Excel.")
        return data
    except ContractSourceError:
        raise
    except Exception:
        raise ContractSourceError("Справочник 1С: не получено вложение Excel из текущей базы 1С.") from None
