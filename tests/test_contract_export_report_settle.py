"""Read the same synthetic 1C report until its text can be verified."""

from types import SimpleNamespace

import pytest
from test_contract_check_browser_flow import BASE, URL, FixtureLocator, FixturePage, collect

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError


@pytest.fixture
def export(monkeypatch):
    clock = SimpleNamespace(now=0.0, step=0.1)
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(browser, "_REPORT_SECONDS", 12)
    page = FixturePage()
    page.form = "contracts"
    form = browser._ContractPage(page, BASE, URL)
    grid = browser.ContractGridCollector("contracts")
    grid.add_page(browser.CONTRACT_COLUMNS, page.list_rows["contracts"], at_start=True, at_end=True)
    steps = form._export("contracts", browser._CONTRACT_TITLE, "form2", grid.finish())

    def advance_clock():
        try:
            while True:
                try:
                    next(steps)
                except StopIteration as finished:
                    return finished.value
                yield
                clock.now = round(clock.now + clock.step, 6)
        finally:
            steps.close()

    return page, advance_clock(), clock


def set_report_samples(monkeypatch, transform):
    original = FixtureLocator.input_value

    def input_value(locator, *, timeout):
        value = original(locator, timeout=timeout)
        if locator.kind == "report":
            return transform(locator.page.exports[-1], locator.page.report_reads)
        return value

    monkeypatch.setattr(FixtureLocator, "input_value", input_value)


@pytest.mark.parametrize("cut_inside_row", [False, True])
def test_export_waits_for_same_report_to_finish_writing(export, monkeypatch, caplog, cut_inside_row):
    page, steps, _ = export

    def sample(full, read):
        if read <= 3:
            partial = full.rstrip("\n").rsplit("\n", 1)[0]
            return partial + "\npartial" if cut_inside_row else partial
        return full

    set_report_samples(monkeypatch, sample)
    with caplog.at_level("INFO", logger=browser.__name__):
        captured = collect(steps)

    assert captured.raw == page.exports[0].encode("utf-8")
    assert len(page.exports) == 1
    assert page.report_reads >= 5
    assert "export does not match grid" not in caplog.text


@pytest.mark.parametrize("growth_seconds", [2.8, 3.1])
def test_export_accepts_text_finishing_near_former_deadline(export, monkeypatch, growth_seconds):
    page, steps, clock = export
    first_text_at = None
    full_reads = []

    def sample(full, read):
        nonlocal first_text_at
        if first_text_at is None:
            first_text_at = clock.now
        if round(clock.now - first_text_at, 6) < growth_seconds:
            return full.rstrip("\n").rsplit("\n", 1)[0]
        full_reads.append(clock.now)
        return full

    set_report_samples(monkeypatch, sample)
    assert collect(steps).raw == page.exports[0].encode("utf-8")
    assert len(page.exports) == 1 and len(full_reads) >= 2
    assert round(full_reads[-1] - full_reads[-2], 6) >= 0.15


def test_export_waits_for_text_that_keeps_growing(export, monkeypatch):
    page, steps, clock = export
    clock.step = 0.5
    monkeypatch.setattr(browser, "_REPORT_SECONDS", 95)
    first_read_at = None
    full_reads = []

    def sample(full, read):
        nonlocal first_read_at
        if first_read_at is None:
            first_read_at = clock.now
        elapsed = clock.now - first_read_at
        if elapsed < 35:
            return full[:round(len(full) * elapsed / 35)]
        full_reads.append(clock.now)
        return full

    set_report_samples(monkeypatch, sample)
    assert collect(steps).raw == page.exports[0].encode("utf-8")
    assert len(page.exports) == 1 and len(full_reads) >= 2
    assert full_reads[-1] - full_reads[-2] >= 0.15


def test_deadline_includes_wait_for_first_text(export, monkeypatch, caplog):
    page, steps, clock = export
    clock.step = 0.5
    monkeypatch.setattr(browser, "_REPORT_SECONDS", 5)
    first_read_at = None
    sample_times = []
    full_reads = []

    def sample(full, read):
        nonlocal first_read_at
        if first_read_at is None:
            first_read_at = clock.now
        elapsed = clock.now - first_read_at
        sample_times.append(elapsed)
        if elapsed < 4:
            return ""
        if elapsed >= 4.5:
            full_reads.append(elapsed)
            return full
        return "Содержимое не для журнала"[:read]

    set_report_samples(monkeypatch, sample)
    with caplog.at_level("INFO", logger=browser.__name__):
        with pytest.raises(ContractSourceError, match="стабильный текст"):
            collect(steps)
    assert len(page.exports) == 1 and max(sample_times) <= 5
    assert full_reads == [4.5]
    assert "Содержимое" not in caplog.text
    assert "text-report reason=unstable" in caplog.text


def test_export_diagnoses_absent_text_at_the_deadline(export, monkeypatch, caplog):
    page, steps, _ = export
    set_report_samples(monkeypatch, lambda full, read: "")
    with caplog.at_level("INFO", logger=browser.__name__):
        with pytest.raises(ContractSourceError, match="не сформировала текстовую выгрузку"):
            collect(steps)
    assert len(page.exports) == 1
    assert "text-report reason=no-text" in caplog.text
    assert "first_text_s=none last_text_chars=0 grid_rows=3" in caplog.text


def test_export_diagnoses_malformed_text_at_the_deadline(export, monkeypatch, caplog):
    page, steps, _ = export
    set_report_samples(monkeypatch, lambda full, read: full.splitlines()[0] + "\nзакрытое значение")
    with caplog.at_level("INFO", logger=browser.__name__):
        with pytest.raises(ContractSourceError, match="повреждена строка выгрузки"):
            collect(steps)
    assert len(page.exports) == 1
    assert "text-report reason=comparison-failed" in caplog.text
    assert "закрытое значение" not in caplog.text


def test_stable_mismatch_is_rejected_with_one_diagnostic(export, monkeypatch, caplog):
    page, steps, _ = export
    set_report_samples(monkeypatch, lambda full, read: full.rstrip("\n").rsplit("\n", 1)[0])
    hashes = []
    witness = browser.contract_export_witness

    def count_witness(kind, raw):
        hashes.append(None)
        return witness(kind, raw)

    monkeypatch.setattr(browser, "contract_export_witness", count_witness)
    with caplog.at_level("INFO", logger=browser.__name__):
        with pytest.raises(ContractSourceError, match="расходится с полным списком"):
            collect(steps)

    assert len(page.exports) == 1 and page.report_reads > 3
    assert 1 <= len(hashes) <= 2
    diagnostic = [record.message for record in caplog.records if "export does not match grid" in record.message]
    assert len(diagnostic) == 1
    assert "text_rows=2, grid_rows=3, first_match=True, last_match=False" in diagnostic[0]
    assert "ordered_match=False, same_rows=False" in diagnostic[0]


def test_a_matching_first_sample_is_not_enough_when_the_text_changes(export, monkeypatch):
    page, steps, _ = export

    def sample(full, read):
        return full if read == 1 else full.rstrip("\n").rsplit("\n", 1)[0]

    set_report_samples(monkeypatch, sample)
    with pytest.raises(ContractSourceError, match="расходится с полным списком"):
        collect(steps)

    assert len(page.exports) == 1 and page.report_reads > 3


@pytest.mark.parametrize("interruption", ["replaced", "closed", "replaced-during-read"])
def test_export_aborts_if_observed_report_changes(export, monkeypatch, caplog, interruption):
    page, steps, _ = export
    set_report_samples(monkeypatch, lambda full, read: full.rstrip("\n").rsplit("\n", 1)[0])
    original = FixtureLocator.evaluate_all
    replace_report = False

    def evaluate_all(locator, script):
        replaced_during_read = page.report_reads and interruption == "replaced-during-read"
        if locator.kind == "report" and (replace_report or replaced_during_read):
            return ["form7_TextDocument"]
        return original(locator, script)

    monkeypatch.setattr(FixtureLocator, "evaluate_all", evaluate_all)
    with caplog.at_level("INFO", logger=browser.__name__):
        with pytest.raises(ContractSourceError, match="Текстовая форма вывода списка 1С изменилась"):
            for _ in range(40):
                next(steps)
                if page.report_reads:
                    break
            else:
                pytest.fail("The synthetic report was never read")
            if interruption == "closed":
                page.form = "contracts"
            else:
                replace_report = True
            collect(steps)

    assert len(page.exports) == 1
    assert "export does not match grid" not in caplog.text
