"""Find close material articles in a 1C nomenclature snapshot."""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from zakaz.catalog import CatalogItem


_PUNCTUATION = re.compile(r"[^A-ZА-ЯЁ0-9]")
_ARTICLE_TEXT = re.compile(r"[A-ZА-ЯЁ0-9.\-_/\s]{1,80}", re.I)
_TOKEN = re.compile(r"[A-ZА-ЯЁ0-9]+(?:[.\-_/]+[A-ZА-ЯЁ0-9]+)*", re.I)
_FINAL_STOCK_LABEL = re.compile(r"(?:[A-Z][A-Z .&-]*\s+)?([A-Za-z0-9./_-]+)")
# In free-text names a slash often separates vehicle models or engine sizes.
# Actual codes there include e.g. OX823/6D, LX3188/11 and 10216170/240817/0076927.
_SLASH_ARTICLE = re.compile(
    r"[A-ZА-ЯЁ]{0,4}[.\-]?\d{3,}[A-ZА-ЯЁ0-9.\-_]*(?:/(?:\d+[A-ZА-ЯЁ0-9.\-_]*|[A-ZА-ЯЁ]{1,2}))+",
    re.I,
)
_VISCOSITY = re.compile(r"(?:SAE)?\d{1,2}W\d{2}", re.I)
# Brands which prefix their articles with a dot in the imported nomenclature.
_BRAND_PREFIXES = {"ASIN", "AMD"}
_CATALOGUE_LABEL_BRANDS = _BRAND_PREFIXES | {"BRAVE", "CONTINENTAL"}
_VISUAL_ARTICLE_LETTERS = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")


def normalize_article(value: str) -> str:
    return _PUNCTUATION.sub("", value.upper())


def visual_article(value: str) -> str:
    """Compare visually identical letters across scripts, without substituting digits."""
    return normalize_article(value).translate(_VISUAL_ARTICLE_LETTERS)


def visual_article_matches(items: Iterable[CatalogItem], article: str) -> list[tuple[CatalogItem, str]]:
    key = visual_article(article)
    if not _ARTICLE_TEXT.fullmatch(article.strip()) or len(key) < 4 or not any(ch.isdigit() for ch in key):
        return []
    return [(item, spelling) for item in items if (spelling := _stock_article(item))
            and visual_article(spelling) == key]


@lru_cache(maxsize=256)
def _literal_pattern(article: str) -> re.Pattern | None:
    code = normalize_article(article)
    if not code or not _ARTICLE_TEXT.fullmatch(article):
        return None
    body = r"[\s./_-]*".join(map(re.escape, code))
    return re.compile(rf"(?<![\w./-]){body}(?![\w/-]|\.\w)", re.I)


def literal_article_in_name(name: str, article: str) -> str | None:
    """Return the printed spelling of a whole article, preserving its boundaries."""
    pattern = _literal_pattern(article.strip())
    match = pattern.search(name) if pattern else None
    return match[0] if match else None


def _brand_prefix(article: str) -> str:
    if any(ch.isdigit() for ch in article):
        return next((brand for brand in _BRAND_PREFIXES if article.upper().startswith(brand)), "")
    return ""


def _stock_label(name: str) -> tuple[str, str]:
    # This export also prints stock designations after a manufacturer label.
    # A vehicle model elsewhere in the description is not a stock designation.
    _, separator, designation = name.rpartition(" - ")
    tokens = designation.split() if separator else []
    if len(tokens) == 2 and tokens[0].upper() in _CATALOGUE_LABEL_BRANDS:
        return tokens[0].upper(), tokens[1]
    if len(tokens) == 1 and (brand := _brand_prefix(tokens[0])):
        return brand, tokens[0]
    return "", ""


def _stock_article(item: CatalogItem) -> str:
    return item.article.strip() or _stock_label(item.name)[1]


def _brand_conflicts(item: CatalogItem, source_brand: str) -> bool:
    if not source_brand:
        return False
    return any(brand and brand != source_brand for brand in (_stock_label(item.name)[0], _brand_prefix(item.article)))


def catalog_article_agrees(item: CatalogItem, spelling: str) -> bool:
    """A mention in the description cannot overrule an explicit stock field."""
    return not item.article.strip() or normalize_article(item.article) == normalize_article(spelling)


def exact_article_matches(items: Iterable[CatalogItem], article: str) -> list[tuple[CatalogItem, str]]:
    """Return every matching card with its observed stock spelling, without editing digits or letters."""
    pattern = _literal_pattern(article.strip())
    query = normalize_article(article)
    if pattern is None or len(query) < 4:
        return []
    source_brand = _brand_prefix(query)
    stock_keys = {query}
    if any(ch.isdigit() for ch in query):
        stock_keys.update(brand + query for brand in _BRAND_PREFIXES)
    result = []
    for item in items:
        if _brand_conflicts(item, source_brand):
            continue
        stock = _stock_article(item)
        if stock and _ARTICLE_TEXT.fullmatch(stock) and normalize_article(stock) in stock_keys:
            result.append((item, stock))
        elif match := pattern.search(item.name):
            result.append((item, match[0]))
    return result


def catalogued_article_codes(items: Iterable[CatalogItem], wanted: set[str]) -> set[str]:
    """Identify stock codes without selecting a material or changing its article."""
    if not wanted:
        return set()
    branded = {brand + code: code for code in wanted for brand in _BRAND_PREFIXES}
    found = set()
    for item in items:
        code = normalize_article(_stock_article(item))
        if code in wanted:
            found.add(code)
        if code in branded:
            found.add(branded[code])
    return found


def article_completions(items: Iterable[CatalogItem], article: str) -> list[tuple[CatalogItem, str]]:
    """Suggest a complete stock designation when the paper omits its short suffix."""
    query = normalize_article(article)
    if (not _ARTICLE_TEXT.fullmatch(article.strip()) or not re.fullmatch(r"[A-Z]{2,}\d[A-Z0-9]*", query)
            or sum(ch.isdigit() for ch in query) < 3 or _VISCOSITY.fullmatch(query)):
        return []
    brand = _brand_prefix(query)
    result = []
    for card in items:
        if _brand_conflicts(card, brand):
            continue
        spelling = card.article.strip()
        if not spelling:
            # The export sometimes puts just a code, or manufacturer + code,
            # in a final stock label, for example " - DOUBLE FORCE\tDFT425CF".
            _, separator, label = card.name.rpartition(" - ")
            match = _FINAL_STOCK_LABEL.fullmatch(label.strip()) if separator else None
            if match is None:
                continue
            spelling = match.group(1)
        full = normalize_article(spelling)
        if _ARTICLE_TEXT.fullmatch(spelling) and full.startswith(query) and 1 <= len(full) - len(query) <= 3:
            result.append((card, spelling))
    return result


def _within_threshold(query: str, candidate: str, minimum: int = 90) -> bool:
    """Normalized Levenshtein similarity, with inclusive integer bounds."""
    budget = max(len(query), len(candidate)) * (100 - minimum) // 100
    if abs(len(query) - len(candidate)) > budget:
        return False
    if not budget or query == candidate:
        return query == candidate

    # Only cells within the allowed number of insertions/deletions can qualify.
    previous = list(range(len(candidate) + 1))
    for i, left in enumerate(query, 1):
        row = [budget + 1] * (len(candidate) + 1)
        row[0] = i
        for j in range(max(1, i - budget), min(len(candidate), i + budget) + 1):
            row[j] = min(previous[j] + 1, row[j - 1] + 1,
                         previous[j - 1] + (left != candidate[j - 1]))
        if min(row) > budget:
            return False
        previous = row
    return previous[-1] <= budget


def _article_parts(token: str) -> tuple[str, str]:
    brand, dot, suffix = token.partition(".")
    if dot and brand.upper() in _BRAND_PREFIXES and any(ch.isdigit() for ch in suffix):
        return brand.upper(), normalize_article(suffix)
    return "", normalize_article(token)


def _catalog_articles(item: CatalogItem) -> Iterable[str]:
    # 1C's dedicated field holds a complete designation and can include spaces.
    if item.article.strip():
        yield item.article.strip()
    for token in _TOKEN.findall(item.name):
        if "/" not in token or _SLASH_ARTICLE.fullmatch(token):
            yield token


def close_article_matches(items: Iterable[CatalogItem], article: str, *, minimum: int = 90) -> list[tuple[CatalogItem, str]]:
    """Return every qualifying card and its actual lookup article, once per card."""
    source_brand, query = _article_parts(article.strip())
    whole_query = normalize_article(article)
    requested_brand = _brand_prefix(whole_query)
    if (not _ARTICLE_TEXT.fullmatch(article.strip()) or not 4 <= len(query) <= 80 or not any(ch.isdigit() for ch in query)
            or _VISCOSITY.fullmatch(query)):
        return []

    result = []
    for item in items:
        if _brand_conflicts(item, requested_brand):
            continue
        for token in _catalog_articles(item):
            if not any(ch.isdigit() for ch in token):
                continue
            brand, key = _article_parts(token)
            if source_brand and brand and source_brand != brand:
                continue
            matches = _within_threshold(query, key, minimum)
            if not matches and bool(source_brand) != bool(brand):
                # The other spelling may include the same brand without a dot.
                matches = _within_threshold(whole_query, normalize_article(token), minimum)
            if matches:
                result.append((item, item.article.strip() or token))
                break
    return result
