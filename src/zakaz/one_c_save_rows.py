"""Check the rendered native grid against its last verified business rows."""

_MATCH_GRID = r"""(root, proof) => {
    const bodies = root.querySelectorAll(':scope > .gridContent > .gridBody');
    const heads = root.querySelectorAll(':scope > .gridContent > .gridHead:not(.gridFoot)');
    if (bodies.length !== 1 || heads.length !== 1 || root.getAttribute('aria-busy') === 'true') return false;
    const clean = text => text.replace(/\s+/g, ' ').trim();
    const indices = proof.headers.map(([index]) => index);
    for (const [index, title] of proof.headers) {
        const cells = heads[0].querySelectorAll(':scope > .gridLine > .gridBox[colindex="' + index + '"]');
        if (cells.length !== 1 || clean(cells[0].textContent) !== clean(title)) return false;
    }
    const rows = bodies[0].querySelectorAll(':scope > .gridLine:not(.gridLineEmpty)');
    if (rows.length !== proof.rows.length) return false;
    return proof.rows.every((values, i) => indices.every((index, j) => {
        const cells = rows[i].querySelectorAll(':scope > .gridBox[colindex="' + index + '"]');
        if (cells.length !== 1) return false;
        const text = cells[0].querySelectorAll('.gridBoxText');
        return text.length === 1 && clean(text[0].textContent) === clean(values[j]);
    }));
}"""

# Each seal holds the actual verified grid node, even if the client detaches
# its tab panel. A second incarnation before Save requires a new verification.
# After Save, reopen each native tab and compare its current, visible grid.
SEALED_GRID = """(page, prefix, proof, action) => {
    const matches = """ + _MATCH_GRID + """;
    const id = prefix + '_' + proof.name, selector = '[id="' + id + '"]';
    const roots = page.querySelectorAll(selector);
    if (action === 'live') return roots.length === 1 && matches(roots[0], proof);
    const key = Symbol.for('zakaz.verifiedOrderTables');
    if (action === 'capture') {
        if (roots.length !== 1 || !matches(roots[0], proof)) return false;
        const grid = roots[0], control = new AbortController();
        const seal = {grid, changed:false, control};
        const hadInput = event => {
            if (event.target.closest(selector) || event.target.id?.startsWith(id)) seal.changed = true;
        };
        for (const event of ['beforeinput','input','change','keydown','pointerdown','paste','drop'])
            page.addEventListener(event, hadInput, {capture:true, signal:control.signal});
        const checkMutation = changes => {
            for (const change of changes) for (const node of [...change.addedNodes,...change.removedNodes]) {
                if (node.nodeType !== 1) continue;
                const candidates = [...node.querySelectorAll(selector)];
                if (node.id === id) candidates.push(node);
                if (candidates.some(item => item !== grid || !matches(item, proof))) seal.changed = true;
            }
        };
        const observer = new MutationObserver(checkMutation);
        observer.observe(page, {childList:true, subtree:true});
        seal.drain = () => checkMutation(observer.takeRecords());
        control.signal.addEventListener('abort', () => observer.disconnect(), {once:true});
        (page[key] ??= new Map()).set(id, seal);
        return true;
    }
    const seal = page[key]?.get(id);
    if (!seal || roots.length > 1) return false;
    seal.drain();
    return !seal.changed && (roots.length ? roots[0] === seal.grid : !seal.grid.isConnected)
        && matches(seal.grid, proof);
}"""


def capture_grid(form, proof):
    page = form.frame.locator(f'[id="{form.page_id}"]:visible')
    return page.count() == 1 and page.evaluate(
        "(page, [prefix, proof]) => (" + SEALED_GRID + ")(page, prefix, proof, 'capture')",
        [form.prefix, proof],
    )


def same_rows(form, proofs, *, live=False):
    page = form.frame.locator(f'[id="{form.page_id}"]:visible')
    return page.count() == 1 and page.evaluate(
        "(page, [prefix, proofs, mode]) => proofs.every(proof => (" + SEALED_GRID + ")(page, prefix, proof, mode))",
        [form.prefix, proofs, "live" if live else "check"],
    )


def release_grids(form):
    page = form.frame.locator(f'[id="{form.page_id}"]')
    if page.count() == 1:
        page.evaluate("""page => {
            const key = Symbol.for('zakaz.verifiedOrderTables');
            for (const seal of page[key]?.values() || []) seal.control.abort();
            delete page[key];
        }""")
