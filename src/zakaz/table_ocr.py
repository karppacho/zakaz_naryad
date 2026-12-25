"""Read ruled work tables locally, keeping columns separate from page layout.

Grid detection is geometric; document numbers, row contents and camera coordinates are
never used to locate a table. A candidate is accepted only after its column labels and
numbered work rows have been read. Unreadable numeric cells remain empty rather than
being reconstructed from totals or neighbouring cells.
"""
import re
from dataclasses import dataclass
from time import monotonic

import cv2
import numpy as np
import pytesseract
from PIL import Image


@dataclass(frozen=True)
class TableOCR:
    top: Image.Image
    bottom: Image.Image
    text: str


def _centres(values: np.ndarray, gap: int) -> list[int]:
    groups: list[list[int]] = []
    for value in values.tolist():
        if groups and value - groups[-1][-1] <= gap:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [round(sum(group) / len(group)) for group in groups]


def _with_edges(values: list[int], maximum: int, gap: int) -> list[int]:
    result = [0]
    for value in values:
        if value - result[-1] > gap and maximum - value > gap:
            result.append(value)
    return result + [maximum]


def extract_work_table(
    image: Image.Image, languages: str, timeout_seconds: float,
) -> TableOCR | None:
    """Return separately read work rows for a clearly identified six-column table.

    The deadline covers every Tesseract call in this operation, including rejected
    candidates. Geometry is detected on a bounded copy, while crops retain source pixels.
    """
    deadline = monotonic() + timeout_seconds
    if min(image.size) < 200:
        return None
    source = np.asarray(image.convert("L"))
    height, width = source.shape
    factor = min(1.0, 1280 / max(height, width))
    small = cv2.resize(source, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
    sh, sw = small.shape
    binary = cv2.adaptiveThreshold(
        small, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 15,
    )
    # A narrow vertical dilation joins mildly sloping horizontal borders without joining
    # the individual letters into long line segments.
    expanded = cv2.dilate(binary, np.ones((3, 1), dtype=np.uint8))
    horizontal = cv2.morphologyEx(
        expanded, cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, sw // 3), 1)),
    )
    contours, _ = cv2.findContours(horizontal, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    lines = sorted(
        (cv2.boundingRect(contour) for contour in contours
         if cv2.boundingRect(contour)[2] > sw * 0.5),
        key=lambda box: box[1],
    )
    groups: list[list[tuple[int, int, int, int]]] = []
    for line in lines:
        if groups and line[1] - groups[-1][-1][1] < sh * 0.035:
            groups[-1].append(line)
        else:
            groups.append([line])
    # Large documents can contain other ruled tables. Inspect a bounded number and require
    # the work-table headers rather than selecting a table solely because it is largest.
    candidates = sorted((group for group in groups if 5 <= len(group) <= 34),
                        key=len, reverse=True)[:4]

    def read(cell: np.ndarray, *, numeric: bool = False, divider: int | None = None) -> str:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RuntimeError("Tesseract process timeout")
        if not cell.size:
            return ""
        # Stable character height helps small photographs without expanding whole pages.
        scale = min(5.0, max(1.0, 64 / cell.shape[0]))
        cell = cv2.resize(cell, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        cell = cv2.threshold(cell, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
        if divider is not None:
            # The total label spans the first two columns. A vertical rule across
            # the lettering can turn «Итого» into «Ито[о». Remove only near-full
            # height ink at the detected divider, never strokes in numeric cells.
            near_rule = np.abs(np.arange(cell.shape[1]) - divider * scale) <= 3 * scale
            cell[:, near_rule & ((cell == 0).mean(axis=0) >= 0.95)] = 255
        cell = cv2.copyMakeBorder(cell, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)
        config = "--psm 7"
        if numeric:
            config += " -c tessedit_char_whitelist=0123456789.,-"
        text = pytesseract.image_to_string(
            cell, lang="eng" if numeric and "eng" in languages.split("+") else languages,
            config=config, timeout=max(0.01, deadline - monotonic()),
        )
        return " ".join(text.replace("|", " ").split())

    for group in candidates:
        first, last = group[0], group[-1]
        tx, ty, tw, _ = first
        bx, by, bw, _ = last
        if by - ty < 30 or abs(tw - bw) > max(tw, bw) * 0.3:
            continue
        points = np.float32([[tx, ty], [tx + tw, ty], [bx + bw, by], [bx, by]]) / factor
        table_width = round(max(tw, bw) / factor)
        table_height = round((by - ty) / factor)
        matrix = cv2.getPerspectiveTransform(points, np.float32([
            [0, 0], [table_width, 0], [table_width, table_height], [0, table_height],
        ]))
        table = cv2.warpPerspective(
            source, matrix, (table_width + 1, table_height + 1), borderValue=255,
        )
        threshold = cv2.adaptiveThreshold(
            table, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY_INV, 31, 15,
        )
        gap = max(3, round(3 / factor))
        xs = _with_edges(_centres(np.flatnonzero((threshold > 0).mean(axis=0) > 0.5), gap),
                         table_width, gap)
        ys = _with_edges(_centres(np.flatnonzero((threshold > 0).mean(axis=1) > 0.55), gap),
                         table_height, gap)
        if len(xs) != 7 or not 5 <= len(ys) <= 34:
            continue
        # A work-name column must actually be the dominant column; arbitrary six-column
        # grids (including materials) cannot be interpreted as repair operations.
        widths = np.diff(xs)
        if widths[2] < table_width * 0.35 or any(value < table_width * 0.012 for value in widths):
            continue
        margin = max(2, round(2 / factor))

        def cell(row: int, left: int, right: int | None = None) -> np.ndarray:
            right = left + 1 if right is None else right
            return table[ys[row] + margin:ys[row + 1] - margin,
                         xs[left] + margin:xs[right] - margin]

        # Read the names/quantity/price/amount header with column borders replaced by gaps.
        header_cells = [cell(0, column) for column in range(2, 6)]
        header = np.full((max(item.shape[0] for item in header_cells),
                          sum(item.shape[1] for item in header_cells) + 60), 255, np.uint8)
        offset = 0
        for item in header_cells:
            header[:item.shape[0], offset:offset + item.shape[1]] = item
            offset += item.shape[1] + 20
        labels = read(header).lower()
        if not all(label in labels for label in ("наименован", "цена", "всего")):
            continue
        rows: list[str] = []
        numbered: list[tuple[int, int]] = []
        found_total = False
        unreadable_row = False
        for row in range(1, len(ys) - 1):
            prefix = read(cell(row, 0, 2), divider=xs[1] - xs[0] - margin)
            if re.search(r"итого\s+рабо(?:т|\b)", prefix, re.IGNORECASE):
                # An intermediate subtotal is not proof that all works were read.
                found_total = row == len(ys) - 2
                break
            name = read(cell(row, 2))
            if not name or not re.search(r"[А-Яа-яA-Za-z]", name):
                # Skip a column-number header only when its other cells agree. An
                # unreadable data row must not quietly remove a performed operation.
                numbers = [read(cell(row, column), numeric=True) for column in range(3, 6)]
                if row == 1 and name == "3" and numbers == ["4", "5", "6"]:
                    continue
                unreadable_row = True
                break
            values = []
            for column in range(3, 6):
                value = read(cell(row, column), numeric=True)
                # Splus's visible numeric cells use two decimal places. Losing the
                # separator is not evidence that 1.00 became 100 or 0.00 became 000.
                values.append(value if re.fullmatch(r"-?\d+[.,]\d{2}", value) else "")
            index = re.fullmatch(r"\s*(\d{1,3})\s*", read(cell(row, 0), numeric=True))
            if index:
                numbered.append((len(rows), int(index.group(1))))
            rows.append(" | ".join([name, *values]))
        if unreadable_row or not rows or not numbered or not found_total:
            continue
        # Even when some individual row numbers are unreadable, their visible sequence
        # must agree with the geometrically observed row positions.
        start = numbered[0][1] - numbered[0][0]
        if start != 1 or any(number != position + start for position, number in numbered):
            continue
        top = image.crop((0, 0, width, max(1, round(ty / factor))))
        bottom = image.crop((0, min(height - 1, round((by + last[3]) / factor)), width, height))
        return TableOCR(top=top, bottom=bottom, text="\n".join(rows))
    return None
