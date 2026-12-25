"""Only close internal 1C tabs opened by the running collection."""
from contextlib import closing

import pytest
import test_contract_check_edge as edge
import test_contract_output_regression as output

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

pytestmark = edge.pytestmark
gamma_page = output.gamma_page


def start(page):
    lease = browser.preserve_contract_form(page, base=output._BASE, url=output._URL)
    source = browser._ContractPage(page, output._BASE, output._URL)
    return lease, source


def restore(lease):
    lease.restore()
    lease.verify_origin()


def test_only_new_tools_are_closed_across_two_runs(gamma_page):
    page = gamma_page
    page.evaluate("""() => {
        openList('statuses');
        window.manualList = opened.querySelector('.select');
        selectScreen('report', 'Текстовый документ', () => counters.saved++);
        window.manualReport = opened.querySelector('.select');
        showHome();
    }""")
    for run in (1, 2):
        lease, source = start(page)
        lists = edge._drain_contract_steps(lease, source.collect_lists(diagnostic_grid=True))
        assert lists.contracts.witness.row_count == 1
        restore(lease)
        assert page.evaluate("window.closedTools") == ["report", "report", "contracts"] * run
        assert page.evaluate("""manualList.isConnected && manualReport.isConnected &&
            opened.children.length === 2 && active === 'home' && !counters.saved""")


def test_reused_text_document_stays_open_while_its_new_list_closes(gamma_page):
    page = gamma_page
    page.evaluate("""() => {
        selectScreen('report', 'Текстовый документ', () => counters.saved++);
        window.manualReport = opened.querySelector('.select');
        showHome();
        const fresh = report;
        report = async name => {
            screens.report = 4;
            await fresh(name);
            const body = view.querySelector('textarea');
            const value = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').get;
            Object.defineProperty(body, 'value', {get() {
                counters.documentReads++;
                return value.call(this);
            }});
        };
    }""")
    lease, source = start(page)
    with pytest.raises(ContractSourceError, match="Новый текстовый документ текущего списка"):
        edge._drain_contract_steps(lease, source.collect_lists(diagnostic_grid=True))
    restore(lease)
    assert page.evaluate("manualReport.isConnected && opened.children.length === 1 && active === 'home'")
    assert page.evaluate("closedTools") == ["statuses"]
    assert page.evaluate("counters.exports") == ["statuses"]
    assert not page.evaluate("counters.saved || counters.documentReads")


def test_cancel_after_submit_waits_for_late_owned_report(gamma_page):
    page = gamma_page
    page.evaluate("""() => {
        const render = report;
        report = name => {
            window.submitted = true;
            const modal = document.getElementById('modalSurface');
            modal.remove();
            setTimeout(() => {view.append(modal);render(name);}, 3700);
        };
    }""")
    lease, source = start(page)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        for _ in range(500):
            edge._leased_step(lease, steps)
            if page.evaluate("!!window.submitted"):
                break
            page.wait_for_timeout(35)
        else:
            pytest.fail("No export submitted")
    restore(lease)
    assert page.evaluate("closedTools") == ["report", "statuses"]
    assert page.evaluate("active === 'home' && !opened.children.length && !counters.saved")


@pytest.mark.parametrize("stage", ["statuses", "report", "contracts"])
def test_cancel_removes_temporary_forms_in_reverse_order(gamma_page, stage):
    page = gamma_page
    lease, source = start(page)
    with closing(source.collect_lists(diagnostic_grid=True)) as steps:
        for _ in range(500):
            edge._leased_step(lease, steps)
            if page.evaluate("active") == stage:
                break
            page.wait_for_timeout(35)
        else:
            pytest.fail("No cancellation point")
    restore(lease)
    assert page.evaluate("active === 'home' && !opened.children.length && !counters.saved")
    assert page.evaluate("window.closedTools") == {
        "statuses": ["statuses"], "report": ["report", "statuses"],
        "contracts": ["report", "statuses", "contracts"],
    }[stage]


@pytest.mark.parametrize("stage", ["open", "reading", "close", "read-error", "operator"])
def test_cancel_card_session_closes_only_its_own_tabs(gamma_page, stage):
    page = gamma_page
    lease, source = start(page)
    edge._drain_contract_steps(lease, source._menu("Водители", "Договоры", "Договоры"))
    fields = ("number", "document_date", "status", "plate", "driver", "starts_on", "ends_on")
    row = dict(zip(fields, page.evaluate("contracts[0]"), strict=True), base=output._BASE)
    with closing(source.collect_cards([row])) as steps:
        for _ in range(150):
            edge._leased_step(lease, steps)
            if stage == "close" and page.evaluate("cardCloses.length"):
                break
            if page.evaluate("active === 'card'"):
                if stage == "open":
                    break
                if stage != "close" and source._own.card:
                    if stage == "operator":
                        page.locator('#form60_Водитель_i0').fill("Ввод оператора")
                    if stage == "read-error":
                        page.evaluate("document.getElementById('form60_Статус_i0').value = 'Подмена'")
                    break
            page.wait_for_timeout(35)
        else:
            pytest.fail("No cancellation point")
    if stage in ("operator", "read-error"):
        with pytest.raises(ContractSourceError):
            lease.restore()
        assert page.evaluate("active === 'card' && !cardCloses.length && !closedTools.length")
    else:
        restore(lease)
        assert page.evaluate("cardCloses.length === 1 && closedTools.length === 1")
        assert source._own.search is None and not source._own.search_needs_other_row
        assert page.evaluate("active === 'home' && !opened.children.length && !counters.saved")


@pytest.mark.parametrize("header", [True, False])
def test_close_once_when_cancelled_during_late_return(gamma_page, header):
    page = gamma_page
    lease, source = start(page)
    edge._drain_contract_steps(lease, source._menu("Водители", "Договоры", "Договоры"))
    page.evaluate("""header => {
        if (header) {
            const cross = opened.querySelector('.select .openedClose');
            const button = document.createElement('button');
            button.id = 'VW_page12headerTopLine_cmd_CloseButton';
            button.title = 'Закрыть';
            button.onclick = cross.onclick;
            cross.style.display = 'none';
            view.append(button);
        }
        window.onToolClose = caller => setTimeout(() => caller.click(), 400);
    }""", header)
    with closing(lease.close_tool()) as steps:
        next(steps)
    restore(lease)
    assert page.evaluate("closedTools") == ["contracts"]
    assert page.evaluate("active === 'home' && !opened.children.length && !counters.saved")


@pytest.mark.parametrize("problem", [
    "dirty", "replace", "foreign", "operator", "ignored", "prompt", "wrong-close", "body", "heading",
])
def test_unproven_tool_never_gets_a_second_action(gamma_page, problem, monkeypatch):
    page = gamma_page
    lease, source = start(page)
    edge._drain_contract_steps(lease, source._menu("Водители", "Договоры", "Договоры"))
    page.evaluate("""problem => {
        const tab = opened.querySelector('.select');
        if (problem === 'dirty') tab.classList.add('modified');
        if (problem === 'body' || problem === 'heading') {
            const node = view.querySelector(problem === 'body' ? '.grid' : '.toplineBoxTitle');
            node.replaceWith(node.cloneNode(true));
        }
        if (problem === 'replace') {
            const copy = tab.cloneNode(true);
            copy.querySelector('.openedClose').onclick = () => counters.saved++;
            tab.replaceWith(copy);
        }
        if (problem === 'foreign') {
            const copy = tab.cloneNode(true);
            copy.id += 'other';
            copy.classList.remove('select');
            opened.append(copy);
        }
        if (problem === 'ignored') window.refuseToolClose = true;
        if (problem === 'wrong-close') tab.querySelector('.openedClose').title = 'Записать и закрыть';
        if (problem === 'prompt') window.onToolClose = () => {
            view.insertAdjacentHTML('beforeend', '<div id="modalSurface"><button onclick="counters.saved++">Нет</button></div>');
        };
    }""", problem)
    if problem == "operator":
        page.locator('[id*="СтрокаПоиска"]').fill("Ручной поиск")
    monkeypatch.setattr(browser, "_FORM_SECONDS", 0.45)
    monkeypatch.setattr(browser, "_RESTORE_SECONDS", 0.45)
    with pytest.raises(ContractSourceError):
        lease.restore()
    assert page.evaluate("closedTools.length") == int(problem in ("ignored", "prompt"))
    assert not page.evaluate("counters.saved")
    if problem == "prompt":
        assert page.locator("#modalSurface").is_visible()
    if problem == "operator":
        assert page.locator('[id*="СтрокаПоиска"]').input_value() == "Ручной поиск"
