import pytest
from test_order_preflight import choose, install, resolve, source
from test_service import service, stored_draft  # noqa: F401


async def test_rack_typo_offers_a_real_card_and_does_not_repeat_a_conflicting_choice(service):  # noqa: F811
    names = ["ЗАМЕНА РАДИАТОРА", "ЗАМЕНА РУЛЕВОЙ РЕЙКИ"]
    snapshot = await install(service, names)
    _, _, first = await stored_draft(service, content=source("замена река"))
    assert [card.name for card in (await resolve(service, first)).pending.choices][0] == names[1]
    await choose(service, first, (await resolve(service, first)).pending, snapshot.items[0])
    assert (await resolve(service, first)).draft.works[0].one_c_name == names[0]
    _, _, second = await stored_draft(service, content=source("замена река"))
    review = await resolve(service, second)
    assert review.draft.works[0].one_c_name is None
    assert [card.name for card in review.pending.choices][0] == names[1]


@pytest.mark.parametrize(("printed", "target"), [
    ("закинило супрт", "ОБСЛУЖИВАНИЕ СУПОРТОВ"),
    ("промивка матор", "ПРОМЫВКА ДВИГАТЕЛЯ"),
    ("замена масла дачик", "РЕМОНТ ДВС"),
    ("замена трубка шайба", "Слесарные работы"),
])
async def test_shop_shorthand_of_the_rules_table_picks_its_work_without_a_question(service, printed, target):  # noqa: F811
    # The neighbours are what the old hints offered: none of them may be taken instead.
    await install(service, ["ЗАМЕНА ПАТРУБКА", "ЗАМЕНА ДАТЧИКА ДАВЛЕНИЯ МАСЛА", "ПРОМЫВКА РАДИАТОРА", target])
    _, _, record = await stored_draft(service, content=source(printed))
    result = await resolve(service, record)
    assert result.pending is None
    assert result.draft.works[0].one_c_name == target
