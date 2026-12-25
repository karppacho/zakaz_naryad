import pytest

from zakaz.article_match import close_article_matches, exact_article_matches
from zakaz.catalog import CatalogItem


def card(name, article="", *, code="", id="1"):
    return CatalogItem(id=id, name=name, article=article, code=code)


def test_exact_brand_designation_requires_a_whole_code_in_a_stock_field_or_label():
    cabin = card("Фильтр салонный - ASINFC2853")
    bare = card("Второй фильтр", "FC2853", id="2")
    branded = card("Третий фильтр", "AMD.FC2853", id="3")
    neighbors = [card(name) for name in (
        "Подходит для ASINFC2853", "Фильтр - OTHERFC2853", "Фильтр - ASINXFC2853",
        "Фильтр - ASINFC28530", "Фильтр - ASINFC2853-1", "Фильтр - ASINFC2853/1",
    )]
    assert exact_article_matches([bare, cabin, branded, *neighbors], "FC2853") == [
        (bare, "FC2853"), (cabin, "ASINFC2853"), (branded, "AMD.FC2853"),
    ]
    assert exact_article_matches([branded, cabin], "ASIN.FC2853") == [(cabin, "ASINFC2853")]
    assert exact_article_matches([cabin], "FC?2853") == []
    assert close_article_matches([bare], "FC?2853") == []


def test_one_substitution_out_of_ten_qualifies_and_returns_catalog_spelling():
    cap = card("Крышка расширительного бачка - T21-1311120 (оригинал)")
    assert close_article_matches([cap], "n21.1311120") == [(cap, "T21-1311120")]


@pytest.mark.parametrize("source", ["ASIN.FC2853", "ASINFC2853"])
def test_fallback_cannot_substitute_an_explicitly_different_manufacturer(source):
    other = [card("Фильтр - AMD FC2853"), card("Фильтр - AMD FC2853", "FC2853")]
    assert exact_article_matches(other, source) == []
    assert close_article_matches(other, source) == []


def test_one_deletion_in_six_is_below_threshold_even_with_brand_prefix():
    air_filter = card("Фильтр воздушный - ASIN.FA2518")
    assert close_article_matches([air_filter], "FA258") == []


@pytest.mark.parametrize("query", ["A12345678", "AB123405678", "AB12345670"])
def test_insertions_deletions_and_substitutions_qualify_at_threshold(query):
    item = card("Фильтр", "AB12345678")
    assert close_article_matches([item], query) == [(item, "AB12345678")]


def test_return_all_cards_including_ties_and_a_card_with_another_official_article():
    one = card("Деталь A", "AB-12345678")
    two = card("Деталь B · AC12345678", "OEM9876", id="2")
    three = card("Деталь C · AD12345678", id="3")
    assert close_article_matches([one, two, three], "AA12345678") == [
        (one, "AB-12345678"), (two, "OEM9876"), (three, "AD12345678"),
    ]


def test_brand_prefix_can_be_omitted_for_comparison_but_is_kept_for_lookup():
    prefixed = card("Фильтр", "ASIN.AB12345678")
    unknown = card("Фильтр - OEM.AB12345678")
    assert close_article_matches([prefixed, unknown], "AD12345678") == [
        (prefixed, "ASIN.AB12345678"),
    ]
    plain = card("Фильтр - AB12345678")
    other_brand = card("Фильтр - AMD.AB12345678")
    assert close_article_matches([prefixed, plain, other_brand], "ASIN.AD12345678") == [
        (prefixed, "ASIN.AB12345678"), (plain, "AB12345678"),
    ]
    assert close_article_matches([prefixed], "ASINAD12345678") == [
        (prefixed, "ASIN.AB12345678"),
    ]


def test_whole_tokens_only_and_internal_catalog_code_is_never_searched():
    items = [
        card("Насос", code="AB12345678"),
        card("Насос AB 12345678"),
        card("Насос AB12345678-XLR"),
        card("Насос AB1234567890"),
    ]
    assert close_article_matches(items, "AC12345678") == []


@pytest.mark.parametrize(("name", "query"), [
    ("Катушка зажигания Sonata/K5/Optima 2.0 - VALEO PHC IC010", "SONATA/K9/OPTIMA"),
    ("Фильтр масляный Solaris1.4/Rio1.4 TSN 9.2.33", "SOLARIS9.4/RIO1.4"),
    ("Масляный фильтр Optima/Sonata/i40/Solaris1.6/K5", "Optima/Sonata/i40/Solaris1.7/K5"),
])
def test_model_and_engine_lists_in_free_text_never_identify_a_material(name, query):
    assert close_article_matches([card(name)], query) == []


def test_search_actual_article_with_slash_in_name_or_dedicated_field():
    by_name = card("Фильтр воздушный Solaris1.4/Rio1.4 - MAHLE LX318801/110")
    by_field = card("Стекло заднее", "SPG-4168BGNSRW/H/X")
    assert close_article_matches([by_name], "LX318901/110") == [(by_name, "LX318801/110")]
    assert close_article_matches([by_field], "SPG-4168BGNSWW/H/X") == [
        (by_field, "SPG-4168BGNSRW/H/X"),
    ]


def test_field_with_spaces_matches_whole_designation_without_partial_articles():
    item = card("Кронштейн", "AB 12345 67890")
    assert close_article_matches([item], "AB-1234567891") == [(item, "AB 12345 67890")]
    item = card("Кронштейн", "Z9 AB12345678")
    assert close_article_matches([item], "AC12345678") == []


def test_numeric_article_and_two_edits_for_twenty_characters():
    item = card("Комплект 12345678901234567890")
    assert close_article_matches([item], "22345678901234567891") == [
        (item, "12345678901234567890"),
    ]
    assert close_article_matches([item], "22345678901234567811") == []


@pytest.mark.parametrize("query", ["", "?", "крышка", "масляныйфильтр", "SAE 5W-30", "0W20"])
def test_empty_descriptive_and_oil_viscosity_queries_do_not_bind(query):
    assert close_article_matches([card("Масло моторное", query)], query) == []
