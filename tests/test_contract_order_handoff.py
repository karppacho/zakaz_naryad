"""Exercise an interrupted export and a later foreground job on one real worker thread."""

import asyncio
import threading
from contextlib import closing

import pytest
import test_contract_check_edge as edge

from zakaz import contract_check_browser as browser
from zakaz.one_c_worker import OneCReadWorker, OneCUnavailableError

pytestmark = edge.pytestmark


class _InterruptedSession(edge._EdgeSession):
    def __init__(self, directory):
        super().__init__(directory, include_gamma=True)
        self.operator_return = threading.Event()
        self.intervened = False

    def collect_contract_base(self, base):
        with closing(super().collect_contract_base(base)) as steps:
            while True:
                try:
                    next(steps)
                except StopIteration as done:
                    return done.value
                # Interrupt only after the collector has remembered the first sample.
                owned = browser._OWNED_UI.get(self.manual)
                if not self.intervened and owned and owned.report:
                    self.intervened = True
                    self.manual.locator('textarea[id$="_TextDocument"]').click()
                yield

    def read_current(self, plate, cancelled):
        if self.operator_return.is_set():
            # Simulate the operator, not the bot, closing the two fixture tabs.
            # All browser calls must remain on the worker's Playwright thread.
            self.operator_return.clear()
            for title in (self.report_title, "Статусы ТС: Автомобили"):
                self.manual.locator(f'#openedCell_cont .select[title="{title}"] .openedClose').click()
        return super().read_current(plate, cancelled)


async def test_manual_order_and_fresh_export_after_interrupted_first_sample(tmp_path):
    if not edge.EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")
    backend = _InterruptedSession(tmp_path)
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, edge.ALPHA, _backend_factory=lambda: backend)
    try:
        await worker.start()
        original_thread = backend.owner_thread
        with pytest.raises(OneCUnavailableError, match="Верните исходную форму Alpha"):
            await asyncio.wait_for(worker.collect_contract_base("Alpha"), 60)
        assert backend.intervened
        outcome = backend.contract_outcomes["Alpha"]
        assert outcome["exports"] == ["statuses"] and not outcome["closed"]
        with pytest.raises(OneCUnavailableError, match="Верните исходную форму Alpha"):
            await worker.read_current("А123ВС000")
        assert not backend.manual_states

        backend.operator_return.set()
        order = await worker.read_current("А123ВС000")
        assert order.document.number == "TEST-001" and order.mileage == 123456
        assert backend.manual_states == [(backend.original_order, backend.original_order)]

        # A stale report identity would reject the next export, whose textarea ID is different.
        capture = await asyncio.wait_for(worker.collect_contract_base("Alpha"), 90)
        assert capture.lists.contracts.witness.row_count == 32 and not capture.cards
        outcome = backend.contract_outcomes["Alpha"]
        assert outcome["exports"] == ["statuses", "statuses", "contracts"]
        assert outcome["active"] == "order" and not outcome["saved"]
        assert backend.owner_thread == original_thread and not backend.page_errors
    finally:
        await worker.close()
