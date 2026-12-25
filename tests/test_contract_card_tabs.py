"""Exercise the real tab guard on synthetic 1C forms with a separate tab per document."""

import pytest
import test_contract_check_edge as edge

from zakaz.contract_check_source import ContractSourceError

pytestmark = edge.pytestmark
native_status_page = edge.native_status_page


def _manual_card(page, *, modified=False):
    page.evaluate("""modified => {
        openCard(null);
        window.manual = opened.querySelector('[data-card]');
        if (modified) manual.classList.add('modified');
        showHome();
    }""", modified)


def test_reused_manual_card_stays_open(native_status_page):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(page, "#native-contract", before_lease=_manual_card)
    cards = edge._drain_contract_steps(lease, source.collect_cards([row]))
    assert [card['number'] for card in cards] == [row['number']]
    lease.restore()
    lease.verify_origin()
    assert page.evaluate("manual.isConnected && active === 'home' && !cardCloses.length && !counters.saved")
    assert page.evaluate("closedTools") == ["contracts"]
    assert page.evaluate("opened.children.length") == 1


def test_manual_card_arriving_during_collection_blocks_list_cleanup(native_status_page):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(page, "#native-contract")
    page.evaluate("""() => {
        openCard(null);
        window.manual = opened.querySelector('[data-card]');
        openList('contracts');
    }""")
    cards = edge._drain_contract_steps(lease, source.collect_cards([row]))
    assert [card['number'] for card in cards] == [row['number']]
    assert page.evaluate("manual.isConnected && !cardCloses.length && !counters.saved")
    with pytest.raises(ContractSourceError, match="закрытие служебной вкладки"):
        lease.restore()
    assert page.evaluate("manual.isConnected && !closedTools.length && active === 'contracts'")


def test_reused_unsaved_card_cannot_supply_extensions(native_status_page):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(
        page, "#native-contract", before_lease=lambda p: _manual_card(p, modified=True),
    )
    with pytest.raises(ContractSourceError):
        edge._drain_contract_steps(lease, source.collect_cards([row]))
    assert page.evaluate("manual.isConnected && !cardCloses.length && !counters.saved")


@pytest.mark.parametrize("valid", [True, False])
def test_header_close_requires_exact_current_card_page(native_status_page, monkeypatch, valid):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(page, "#native-contract")
    finish = lease.close_card

    def use_header(prefix):
        page.evaluate("""valid => {
            const cross = opened.querySelector('[data-card] .openedClose');
            const close = document.createElement('button');
            close.id = 'VW_page12headerTopLine_cmd_CloseButton';
            close.title = 'Закрыть';
            close.onclick = cross.onclick;
            cross.hidden = true;
            cross.style.display = 'none';
            (valid ? document.getElementById('page12') : document.body).append(close);
        }""", valid)
        return finish(prefix)

    monkeypatch.setattr(lease, "close_card", use_header)
    if valid:
        assert len(edge._drain_contract_steps(lease, source.collect_cards([row]))) == 1
        lease.restore()
        lease.verify_origin()
    else:
        with pytest.raises(ContractSourceError):
            edge._drain_contract_steps(lease, source.collect_cards([row]))
    assert page.evaluate("cardCloses.length") == int(valid)
    assert not page.evaluate("counters.saved")


@pytest.mark.parametrize("problem", [
    "dirty", "replaced-tab", "replaced-form", "new-editor", "modal", "extra-tab", "fake-close",
    "wrong-caption", "operator", "ignored-close", "discard-prompt", "journal-replaced",
    "updated-extension", "updated-driver", "wrong-aria", "disabled-parent",
])
def test_never_close_a_foreign_card_or_repeat_an_uncertain_close(
    native_status_page, monkeypatch, problem,
):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(page, "#native-contract")
    finish = lease.close_card
    original = source._await

    def short_wait(probe, message, **kwargs):
        if "возврат к журналу после чтения" in message:
            kwargs["seconds"] = 0.45
        return original(probe, message, **kwargs)

    def interfere(prefix):
        page.evaluate("""problem => {
            const tab = opened.querySelector('[data-card]');
            const form = document.getElementById('form60_container');
            const cross = tab.querySelector('.openedClose');
            const modal = () => {
                const prompt = document.createElement('div');
                prompt.id = 'modalSurface';
                prompt.innerHTML = '<button onclick="counters.saved++">Сохранить</button>' +
                    '<button onclick="counters.saved++">Нет</button>';
                view.append(prompt);
            };
            if (problem === 'dirty') tab.querySelector('.openedItemTitle').textContent += ' *';
            if (problem === 'updated-extension') form.querySelector('.gridBody [colindex="1"]').textContent = '01.02.2041';
            if (problem === 'updated-driver') form.querySelector('#form60_Водитель_i0').value = 'Другой водитель';
            if (problem === 'wrong-caption') tab.title = 'Договор другого водителя';
            if (problem === 'wrong-aria') tab.setAttribute('aria-label', 'Договор с правками *');
            if (problem === 'disabled-parent') tab.setAttribute('aria-disabled', 'true');
            if (problem === 'replaced-tab') {
                const copy = tab.cloneNode(true);
                copy.querySelector('.openedClose').onclick = () => counters.saved++;
                tab.replaceWith(copy);
            }
            if (problem === 'replaced-form') form.replaceWith(form.cloneNode(true));
            if (problem === 'new-editor') form.querySelector('input').focus();
            if (problem === 'modal') modal();
            if (problem === 'extra-tab') {
                const foreign = tab.cloneNode(true);
                foreign.id += 'other';
                foreign.classList.remove('select');
                opened.append(foreign);
            }
            if (problem === 'fake-close') cross.title = 'Записать и закрыть';
            if (problem === 'ignored-close') window.refuseCardClose = true;
            if (problem === 'discard-prompt') window.onCardClose = modal;
            if (problem === 'journal-replaced') {
                const journal = opened.querySelector('[title="Договоры"]');
                journal.replaceWith(journal.cloneNode(true));
            }
        }""", problem)
        if problem == "operator":
            page.locator('#form60_Водитель_i0').fill("Ввод оператора")
        return finish(prefix)

    monkeypatch.setattr(lease, "close_card", interfere)
    monkeypatch.setattr(source, "_await", short_wait)
    with pytest.raises(ContractSourceError):
        edge._drain_contract_steps(lease, source.collect_cards([row]))
    assert page.evaluate("counters.saved") == 0
    assert page.evaluate("window.cardCloses.length") == int(problem in ("ignored-close", "discard-prompt"))
    if problem == "discard-prompt":
        assert page.locator("#modalSurface").is_visible()
    if problem == "operator":
        assert page.locator("#form60_Водитель_i0").input_value() == "Ввод оператора"


@pytest.mark.parametrize("problem", ["other-plate", "detached", "filter"])
def test_direct_search_cannot_open_a_replaced_row(native_status_page, problem):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(page, "#native-contract")
    page.evaluate("""problem => {
        window.changedAtMouseUp = false;
        document.addEventListener('mouseup', event => {
            const line = event.target.closest('.gridBody .gridLine');
            if (!line || active !== 'contracts') return;
            window.changedAtMouseUp = true;
            if (problem === 'detached') line.remove();
            if (problem === 'other-plate') line.children[3].textContent = 'В222АА799';
            if (problem === 'filter') document.querySelector('[id*="СтрокаПоиска"]').value = '';
        }, true);
    }""", problem)
    with pytest.raises(ContractSourceError, match="строка договора"):
        edge._drain_contract_steps(lease, source.collect_cards([row]))
    assert page.evaluate("window.changedAtMouseUp && !counters.cards && !cardCloses.length && !counters.saved")


@pytest.mark.parametrize("phase", ["open", "close", "detached"])
def test_tab_selection_precedes_body_without_replaying_action(native_status_page, phase):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(page, "#native-contract")
    page.evaluate("""phase => {
        if (phase === 'detached') {
            window.onCardClose = () => setTimeout(() => openList('contracts'), 400);
        } else if (phase === 'close') {
            window.onCardClose = () => {
                selectScreen('contracts', 'Договоры', () => openList('contracts'));
                setTimeout(() => openList('contracts'), 400);
            };
        } else {
            const original = openCard;
            openCard = el => {
                screens.card = 100;
                selectScreen('card', 'Договор ' + contracts[0][0], () => {});
                setTimeout(() => original(el), 400);
            };
        }
    }""", phase)
    assert len(edge._drain_contract_steps(lease, source.collect_cards([row]))) == 1
    assert page.evaluate("counters.cards === 1 && cardCloses.length === 1 && !counters.saved")
    lease.restore()
    lease.verify_origin()


@pytest.mark.parametrize("phase", ["open", "close"])
def test_redraw_between_screen_and_origin_checks_is_one_observation(native_status_page, monkeypatch, phase):
    page = native_status_page
    lease, source, row = edge._open_contract_fixture(page, "#native-contract")
    page.evaluate("""phase => {
        if (phase === 'close') {
            window.onCardClose = () => {
                selectScreen('contracts', 'Договоры', () => openList('contracts'));
                window.completeRedraw = () => openList('contracts');
            };
        } else {
            const original = openCard;
            openCard = el => {
                screens.card = 100;
                selectScreen('card', 'Договор ' + contracts[0][0], () => {});
                window.completeRedraw = () => original(el);
            };
        }
    }""", phase)
    original_run = lease._run
    redrawn = False

    def redraw(operation, **kwargs):
        nonlocal redrawn
        screen = original_run(operation, **kwargs)
        if not redrawn and operation == "state" and lease._expected == (
            ("card", row["number"]) if phase == "open" else ("tab", "Договоры")
        ):
            redrawn = page.evaluate("""() => {
                if (!window.completeRedraw) return false;
                window.completeRedraw();
                return true;
            }""")
        return screen

    monkeypatch.setattr(lease, "_run", redraw)
    assert len(edge._drain_contract_steps(lease, source.collect_cards([row]))) == 1
    assert redrawn and page.evaluate("counters.cards === 1 && cardCloses.length === 1 && !counters.saved")
    lease.restore()
    lease.verify_origin()


def test_long_journal_has_at_most_one_automatically_open_card(native_status_page, monkeypatch):
    page = native_status_page
    lease, source, _ = edge._open_contract_fixture(page, "#contract-journal-fallback")
    raw = page.evaluate("""() => {
        while (contracts.length < 291) {
            contracts.push(['Synthetic-' + contracts.length, ...contracts[0].slice(1)]);
        }
        openList('contracts');
        return contracts;
    }""")
    fields = ("number", "document_date", "status", "plate", "driver", "starts_on", "ends_on")
    targets = [dict(zip(fields, data, strict=True), base="Beta") for data in raw]
    journal = edge._collect_fallback_journal(lease, source)
    edge._shorten_unproven_search_timeout(source, monkeypatch)
    cards = edge._drain_contract_steps(lease, source.collect_cards(targets, journal=journal))
    assert [card['number'] for card in cards] == [target['number'] for target in targets]
    assert len(cards) == 291 and all(card['extension_table_complete'] for card in cards)
    assert page.evaluate("window.maxOpenCards") == 1
    assert page.evaluate("window.cardCloses") == page.evaluate("window.fixtureContractOpens")
    assert page.evaluate("window.cardCloses.length === 291 && !counters.saved && !counters.search")
    assert page.locator("#openedCell_cont [data-card]").count() == 0
    lease.restore()
    lease.verify_origin()
    assert page.evaluate("active === 'home' && !opened.children.length")
    assert page.evaluate("closedTools") == ["report", "contracts"]
