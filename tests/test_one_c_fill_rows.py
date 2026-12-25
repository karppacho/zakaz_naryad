"""Fill the new order's visible grids in Chrome using an isolated, synthetic form."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_one_c_list import chromium  # noqa: F401

from zakaz.catalog import CatalogItem, CatalogSnapshot, save_snapshot
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.one_c_fill import FillMaterial, FillWork, prepare_fill
from zakaz.one_c_fill_rows import (
    AmbiguousMaterialReference,
    _matching_presentation,
    fill_rows,
    remove_automatic_maintenance_rows,
)
from zakaz.one_c_worker import OneCReadError


def material(article, index=0):
    return FillMaterial(index, "Деталь", article, None, "шт", Decimal(3))


@pytest.mark.parametrize(("article", "name", "matches"), [
    ("S.G.41", "Деталь SG41", True),
    ("9.7.38.", "Фильтр TSN 9738", True),
    ("A-128", "Деталь XA128", False),
    ("A-128", "Деталь A1280", False),
    ("FA258", "Фильтр FA2518", False),
    ("N21-1311120", "Крышка T21-1311120", False),
    ("EL117", "Клапан EL117-2", False),
    ("EL117", "Клапан EL117/3", False),
    ("EL117", "Клапан EL117.1", False),
    ("EL117", "Клапан AMD.EL117", False),
    ("CT 1221 K1", "Комплект ГРМ - CONTINENTAL CT1221K1", True),
    ("CT 1221 K1", "Комплект ГРМ XCT1221K1", False),
    ("CT 1221 K1", "Комплект ГРМ CT1221K1-2", False),
    ("FC2853", "Фильтр - ASINFC2853", False),
])
def test_article_matches_complete_token(article, name, matches):
    assert _matching_presentation(material(article), name) is matches


HTML = """<!doctype html><meta charset="utf-8"><style>
.gridLine {display:flex}.gridBox,.tabsItem {min-width:85px; min-height:22px;display:inline-block}
</style>
<div id="form3_container"><div id="form3_Страницы">
<div id="tabHeader_form3_Страницы"></div><main></main></div>
<button onclick="writes++">Записать</button><button onclick="writes++">Провести</button></div>
<script>
window.writes = 0; window.opened = []; window.formIsNew = true;
const tabbar = document.querySelector('#tabHeader_form3_Страницы'), main=document.querySelector('main');
const works = 'НеисправностиИРаботы', mats='ЗапчастиИМатериалыСобственные', other='ЗапчастиИМатериалы';
const general = document.createElement('div'); general.className='tabsItem';
general.id='thpage_form3_ОбщиеДанные'; general.textContent='Общие данные'; tabbar.append(general);
general.onclick=()=>{for(const p of main.children) p.hidden=true; window.opened.push('Общие данные')};
const sections = [
  ['Автоработы','Автоработы',works,[[0,'N'],[2,'Работа'],[3,'Количество план'],[4,'Количество факт']]],
  ['МатериалыСТО','Материалы заказчика',mats,[[0,'N'],[2,'Номенклатура'],[5,'Артикул'],[7,'Единица измерения'],[8,'Количество план'],[9,'Количество факт']]],
  ['МатериалыЗаказчика','Материалы СТО',other,[[0,'N'],[2,'Номенклатура']]]
];
for (const [page, label, key, columns] of sections) {
  const tab = document.createElement('div'), panel=document.createElement('section');
  tab.id='thpage_form3_'+page;tab.className='tabsItem';tab.textContent=label;tabbar.append(tab);
  tab.onclick=()=>{for(const p of main.children) p.hidden = p!==panel;window.opened.push(label)};
  panel.hidden=true;main.append(panel);
  panel.innerHTML='<button id="form3_'+key+'Добавить">Добавить</button><div class="grid" id="form3_'+key+'"><div class="gridContent"><div class="gridHead"><div class="gridLine"></div></div><div class="gridBody" tabindex="-1"></div></div></div>';
  const body=panel.querySelector('.gridBody'), head=panel.querySelector('.gridHead .gridLine');
  function box(index,text){
    const cell=document.createElement('div'); cell.className='gridBox';cell.setAttribute('colindex',index);
    cell.innerHTML='<span class="gridBoxText"></span>';cell.firstChild.textContent=text;return cell;
  }
  for(const [index,title] of columns)head.append(box(index,title));
  panel.querySelector('button').onclick=()=>{
    const row=document.createElement('div');row.className='gridLine';
    for (const [index,title] of columns)row.append(box(index,index===0?String(body.children.length+1):''));
    body.append(row);
  };
  body.onclick=e=>{
    const cell=e.target.closest('.gridBox'); if(!cell)return;
    for(const el of body.querySelectorAll('.select'))el.classList.remove('select');
    cell.classList.add('select');cell.parentElement.classList.add('select');
    if(cell.getAttribute('colindex')==='0') {
      panel.querySelector('input')?.remove();body.focus();
    }
  };
  body.ondblclick=e=>{
    const cell=e.target.closest('.gridBox');
    panel.querySelector('input')?.remove();
    const col=cell.getAttribute('colindex'), input=document.createElement('input');
    const suffix=col==='2'?(key===works?'Работа':'Номенклатура'):'Редактор'+col;
    input.id='form3_'+key+suffix+'_i0';
    if(window.overlayMode){
      cell.classList.remove('select');
      const label=document.createElement('label'), rect=cell.getBoundingClientRect();label.className='field';
      Object.assign(label.style,{position:'fixed',left:(rect.left+(window.badOffset&&col!=='2'?100:0))+'px',
        top:rect.top+'px',width:rect.width+'px',height:rect.height+'px',pointerEvents:'none'});
      body.parentElement.append(label);label.append(input);
    }else body.parentElement.append(input);
    input.focus();
    input.onchange=()=>{cell.firstChild.textContent=input.value;
      if(key===mats&&col==='2'){
        const data=window.catalog[input.value]; const row=cell.parentElement;
        row.querySelector('[colindex="5"] span').textContent=data.article;
        row.querySelector('[colindex="7"] span').textContent=data.unit;
      }
    };
  };
  body.onkeydown=e=>{
    if(e.key==='Delete' && e.target===body && !window.switched)body.querySelector('.gridLine.select')?.remove()
  };
}
window.catalog={'Работа А':{},'Фильтр SG41':{article:'SG.41',unit:'штука'},
 'Крышка FAILED1':{article:'FAILED2',unit:'шт'},'Жидкость UNIT1':{article:'UNIT1',unit:'л'},
 'Фильтр A100':{article:'A100',unit:'шт'},'Фильтр B A100':{article:'A100',unit:'шт'}};
</script>"""


@pytest.fixture
def form(request):
    browser, _ = request.getfixturevalue("chromium")
    with browser.new_context() as context:
        page = context.new_page()
        page.set_content(HTML)

        def check():
            if not page.evaluate("formIsNew"):
                raise OneCReadError("Форма изменилась.")

        def set_value(suffix, value):
            check()
            editor = page.locator(f"#form3_{suffix}_i0")
            editor.fill(str(value))
            editor.dispatch_event("change")
            return True

        def select_reference(suffix, query, matches):
            check()
            candidates = [s for s in page.evaluate("Object.keys(catalog)") if query.casefold() in s.casefold() and matches(s)]
            if len(candidates) == 1 and set_value(suffix, candidates[0]):
                return candidates[0]
            return False

        yield SimpleNamespace(page=page, frame=page, prefix="form3", check=check, number=set_value,
                              select_reference=select_reference)


@pytest.mark.parametrize("stale_amount", [False, True])
def test_corrected_free_work_requires_zero_tariff_and_computed_amount(form, stale_amount):
    form.page.evaluate("""stale => {
        catalog['ЗАМЕНА КРЫШКИ ТЕРМОСТАТА'] = {};
        catalog['ЗАМЕНА ТЕРМОСТАТА'] = {};
        const root = document.querySelector('#form3_НеисправностиИРаботы');
        const heads = root.querySelector('.gridHead .gridLine');
        for (const [i, title] of [[5,'Цена'],[6,'Сумма']]) {
            sections[0][3].push([i, title]);
            const cell = heads.firstChild.cloneNode(true);
            cell.setAttribute('colindex', i);
            cell.firstChild.textContent = title;
            heads.append(cell);
        }
        root.addEventListener('change', e => {
            const row = root.querySelector('.gridBody .gridLine:last-child');
            const cell = i => row.querySelector('[colindex="'+i+'"] span');
            if (e.target.id.endsWith('Работа_i0')) {
                cell(5).textContent = cell(6).textContent = '6 000,00';
            } else if (e.target.id.endsWith('Редактор5_i0') && !stale) {
                cell(6).textContent = cell(5).textContent;
            }
        });
    }""", stale_amount)
    work = FillWork(0, "замена термостат крышка", None, Decimal(1), Decimal(0), Decimal(0))
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(work,), materials=()), filled, pending)
    rows = form.page.locator("#form3_НеисправностиИРаботы .gridBody > .gridLine")
    if stale_amount:
        assert not rows.count()
        assert any("нулевая стоимость не подтверждена" in warning for warning in pending)
    else:
        assert rows.count() == 1
        assert rows.locator(".gridBoxText").all_text_contents() == ["1", "ЗАМЕНА КРЫШКИ ТЕРМОСТАТА", "1", "1", "0", "0"]
        assert "Сумма подтверждённых авторабот" in filled and not pending
    assert form.page.evaluate("writes") == 0


def test_equivalent_but_different_committed_work_is_discarded(form):
    form.page.evaluate("catalog['ЗАМЕНА ВАНУСА'] = {}")
    choose = form.select_reference

    def replaced(suffix, query, matches):
        selected = choose(suffix, query, matches)
        if selected:
            editor = form.page.locator(f"#form3_{suffix}_i0")
            editor.fill("ЗАМЕНА ВАНОСА")
            editor.dispatch_event("change")
        return selected

    form.select_reference = replaced
    work = FillWork(0, "замена ванс", None, Decimal(1), Decimal(500), Decimal(500))
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(work,), materials=()), filled, pending)
    assert not form.page.locator("#form3_НеисправностиИРаботы .gridBody > .gridLine").count()
    assert not filled and any("позиция справочника не подтверждена" in warning for warning in pending)
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("note", ["", "5050", "7777"])
def test_work_lookup_uses_the_service_name_when_the_photo_also_lists_parts(form, tmp_path, note):
    form.page.evaluate("""() => {
        for (const name of ['ЗАМЕНА ГРМ', 'ТО ДВС', 'ТО ДВС+', 'ЗАМЕНА ЦЕПИ ГРМ']) {
            catalog[name] = {};
        }
    }""")
    draft = Draft(works=[
        WorkLine(name="замена грм (CT 1221 K1)", part_codes=["CT 1221 K1"],
                 quantity=1, price=7000, amount=7000),
        WorkLine(name="то двс (FA2966) (FC2853)(BR.F.2.56)" + note,
                 part_codes=["FA2966", "FC2853", "BR.F.2.56"], quantity=1, price=800, amount=800),
    ], materials=[
        MaterialProposal(name="Комплект ГРМ", article="CT 1221 K1", source_work=0, catalog_id="kit", candidates=["kit"]),
        MaterialProposal(name="Фильтр воздушный", article="FA2966", source_work=1, catalog_id="air", candidates=["air"]),
        MaterialProposal(name="Материал (FC2853)", article="FC2853", source_work=1),
        MaterialProposal(name="Фильтр масляный", article="BR.F.2.56", source_work=1, catalog_id="oil", candidates=["oil"]),
    ])
    catalog_path = tmp_path / "catalog.json"
    save_snapshot(CatalogSnapshot(source_sha256="test", items=[
        CatalogItem(id="kit", name="Комплект ГРМ - CONTINENTAL CT1221K1"),
        CatalogItem(id="air", name="Фильтр воздушный", article="FA2966"),
        CatalogItem(id="oil", name="Фильтр масляный - BRAVE BRF256"),
        CatalogItem(id="cabin", name="Фильтр салонный - ASINFC2853"),
    ]), catalog_path)
    original = draft.model_dump()
    plan = prepare_fill(draft, catalog_path=catalog_path)
    filled, pending = [], []
    fill_rows(form, replace(plan, materials=()), filled, pending)

    names = form.page.locator('#form3_НеисправностиИРаботы .gridBody [colindex="2"] span')
    assert names.all_text_contents() == ["ЗАМЕНА ГРМ", "ТО ДВС"]
    assert [line.amount for line in plan.works] == [7000, 800]
    assert draft.model_dump() == original
    assert draft.materials[2].catalog_id is None
    assert form.page.evaluate("writes") == 0


def test_only_verified_positions_and_customer_table_are_filled(form):
    work = FillWork(3, "Работа А", None, Decimal(2), Decimal(50), Decimal(100))
    plan = SimpleNamespace(works=(work,), materials=tuple(material(a, i) for i, a in
                                                         enumerate(["S.G.41", "FAILED1", "UNIT1", "A100"])))
    filled, pending = [], []
    fill_rows(form, plan, filled, pending)
    assert form.page.evaluate("opened") == ["Автоработы", "Материалы заказчика"] * 2
    assert form.page.evaluate("writes") == 0
    works = form.page.locator("#form3_НеисправностиИРаботы .gridBody > .gridLine")
    mats = form.page.locator("#form3_ЗапчастиИМатериалыСобственные .gridBody > .gridLine")
    assert works.count() == mats.count() == 1
    assert works.locator(".gridBoxText").all_text_contents() == ["1", "Работа А", "2", "2"]
    assert mats.locator(".gridBoxText").all_text_contents() == ["1", "Фильтр SG41", "SG.41", "штука", "3", "3"]
    assert "Работа 4 — требуется проверить поле «цена»" in pending
    assert "Работа 4 — требуется проверить поле «сумма»" in pending
    assert any("Итог авторабот" in p for p in pending)
    assert any("единица" in p for p in pending)
    assert "Материал 1 — количество факт" in filled


@pytest.mark.parametrize("stock_unit", ["шт", "", "л"])
def test_five_litres_of_oil_require_confirmed_litre_unit(form, stock_unit):
    line = FillMaterial(3, "Масло 731OIL", "731OIL", None, "л", Decimal(5))
    form.page.evaluate("""unit => { catalog['Масло 731OIL'] = {article:'731OIL', unit}; }""", stock_unit)
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(line,)), filled, pending)
    rows = form.page.locator("#form3_ЗапчастиИМатериалыСобственные .gridBody .gridLine")
    assert form.page.evaluate("writes") == 0
    if stock_unit == "л":
        assert rows.count() == 1
        assert rows.locator('[colindex="8"],[colindex="9"]').all_text_contents() == ["5", "5"]
        assert not pending
    else:
        assert rows.count() == 0 and not filled
        assert pending == [
            f"Материал 4 — единица измерения не подтверждена: «{line.name}» "
            f"(ожидалось «л», в 1С «{stock_unit or 'не указана'}»)"
        ]


@pytest.mark.parametrize(("base", "grade", "accepted"), [
    ("Alpha", "5W-30", True), ("Beta", "5W-30", False), ("Alpha", "5W-40", False),
])
def test_sintec_stock_unit_is_specific_to_the_approved_alpha_card(form, base, grade, accepted):
    line = FillMaterial(3, f"Масло моторное Sintec Platinum 7000 SAE {grade}", None, None, "л", Decimal(5))
    form.page.evaluate("name => { catalog[name] = {article:'', unit:'шт'}; }", line.name)
    plan = SimpleNamespace(works=(), materials=(line,), target_base=base, supplier_pdf=False)
    filled, pending = [], []
    fill_rows(form, plan, filled, pending)
    grid = form.page.locator("#form3_ЗапчастиИМатериалыСобственные .gridBody .gridLine")
    assert form.page.evaluate("writes") == 0
    assert plan.materials[0].unit == "л"
    if accepted:
        assert not pending and grid.count() == 1
        assert grid.locator('[colindex="7"],[colindex="8"],[colindex="9"]').all_text_contents() == ["шт", "5", "5"]
    else:
        assert grid.count() == 0 and not filled
        assert len(pending) == 1 and "единица измерения не подтверждена" in pending[0]


def test_missing_work_editor_keeps_the_unverified_work_out_of_the_order(form):
    work = FillWork(0, "Работа А", None, Decimal(1), Decimal(5000), Decimal(5000))
    form.page.evaluate("""() => {
        document.querySelector('#form3_НеисправностиИРаботы .gridBody').ondblclick = null;
    }""")
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(work,), materials=()), filled, pending)
    assert not filled
    assert any("Работа 1" in item and "редактор" in item for item in pending)
    assert any("Итог авторабот" in item for item in pending)
    assert form.page.locator("#form3_НеисправностиИРаботы .gridBody .gridLine").count() == 0
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("live_article", ["", "T21-1311120"])
def test_catalog_choice_selects_exact_full_name_among_similar_materials(form, live_article):
    name = "Крышка бачка T211311120"
    line = replace(material("N21-1311120"), name=name, catalog_article="T211311120")
    form.page.evaluate("""([name, article]) => {
        catalog['Бачок T211311120'] = {article, unit:'шт'};
        catalog[name] = {article, unit:'шт'};
    }""", [name, live_article])
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(line,)), filled, pending)
    assert "Материал 1 — количество факт" in filled and not pending
    assert form.page.locator(".gridBody .gridLine [colindex='2'] span").all_text_contents() == [name]
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("cabin_article", ["", "ASINFC2853", "FC2853", "ASINFC28530"])
def test_confirmed_materials_select_the_card_and_verify_its_article_when_visible(form, tmp_path, cabin_article):
    items = [
        ("CT 1221 K1", "Комплект ГРМ - CONTINENTAL CT1221K1", "CT 1221 K1"),
        ("FA2966", "Фильтр воздушный FA2966", "FA2966"),
        ("FC2853", "Фильтр салонный - ASINFC2853", cabin_article),
        ("BR.F.2.56", "Фильтр масляный - BRAVE BRF256", "BR.F.2.56"),
    ]
    catalog_path = tmp_path / "catalog.json"
    save_snapshot(CatalogSnapshot(source_sha256="test", items=[
        CatalogItem(id=str(i), name=name) for i, (_, name, _) in enumerate(items)
    ]), catalog_path)
    draft = Draft(materials=[MaterialProposal(name=f"Материал ({code})", article=code, quantity=1, unit="шт")
                             for code, _, _ in items])
    plan = prepare_fill(draft, catalog_path=catalog_path)
    form.page.evaluate("""items => {
        for (const [code, name, article] of items) catalog[name] = {article, unit:'шт'};
        catalog['Фильтр салонный - ASINFC28530'] = {article:'ASINFC28530', unit:'шт'};
    }""", items)
    filled, pending = [], []
    fill_rows(form, plan, filled, pending)
    if cabin_article == "ASINFC28530":
        assert pending == ["Материал 3 — позиция справочника не подтверждена"]
        assert "Материал 3 — количество факт" not in filled
        verified = [1, 2, 4]
    else:
        assert not pending
        verified = [1, 2, 3, 4]
    assert all(f"Материал {i} — количество факт" in filled for i in verified)
    assert form.page.locator(".gridBody .gridLine [colindex='2'] span").all_text_contents() == [
        items[i - 1][1] for i in verified
    ]
    assert form.page.evaluate("writes") == 0


def test_ambiguous_material_stops_lookup_before_a_narrower_query(form):
    queries = []

    def ambiguous(suffix, query, matches):
        queries.append(query)
        raise AmbiguousMaterialReference()

    form.select_reference = ambiguous
    line = replace(material("FC2853"), name="Фильтр - ASINFC2853", catalog_article="ASINFC2853")
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(line,)), filled, pending)
    assert queries == ["ASINFC2853"]
    assert not filled and any("несколько позиций материала" in warning for warning in pending)
    assert form.page.locator(".gridBody .gridLine").count() == 0


@pytest.mark.parametrize("live_article", ["FC2853", "ASINFC28530"])
def test_branded_material_rejects_conflicting_visible_article_even_when_name_matches(form, live_article):
    name = "Фильтр - ASINFC2853"
    line = replace(material("FC2853"), name=name, catalog_article="ASINFC2853")
    form.page.evaluate("([name, article])=>catalog[name]={article,unit:'шт'}", [name, live_article])
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(line,)), filled, pending)
    assert not filled and any("позиция справочника не подтверждена" in warning for warning in pending)
    assert form.page.locator(".gridBody .gridLine").count() == 0


def test_material_replaced_with_another_card_having_the_same_article_is_discarded(form):
    choose = form.select_reference
    form.page.evaluate("catalog['Другой SG41'] = {article:'SG41', unit:'шт'}")

    def replaced(suffix, query, matches):
        selected = choose(suffix, query, lambda text: text == "Фильтр SG41" and matches(text))
        if selected:
            editor = form.page.locator(f"#form3_{suffix}_i0")
            editor.fill("Другой SG41")
            editor.dispatch_event("change")
        return selected

    form.select_reference = replaced
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(material("SG41"),)), filled, pending)
    assert not filled and any("позиция справочника не подтверждена" in warning for warning in pending)
    assert form.page.locator(".gridBody .gridLine").count() == 0


@pytest.mark.parametrize("live_article", ["ASIN.FA2518", "FA2518"])
def test_catalog_choice_by_full_name_verifies_complete_manufacturer_article(form, live_article):
    name = "Фильтр воздушный Chery"
    line = replace(material("ASIN.FA2519"), name=name, catalog_article="ASIN.FA2518")
    form.page.evaluate("([name, article])=>catalog[name]={article,unit:'шт'}", [name, live_article])
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(line,)), filled, pending)
    if live_article == "ASIN.FA2518":
        assert "Материал 1 — количество факт" in filled and not pending
    else:
        assert not filled and any("не подтверждена" in p for p in pending)
        assert form.page.locator(".gridBody .gridLine").count() == 0
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize(("column", "changed"), [("2", "Бачок T211311120"), ("5", "N21-1311120")])
def test_catalog_choice_rechecks_full_identity_after_tab_switch(form, column, changed):
    name = "Крышка T211311120"
    line = replace(material("N21-1311120"), name=name, catalog_article="T211311120")
    form.page.evaluate("""([name, col, value]) => {
        catalog[name] = {article:'T21-1311120', unit:'шт'};
        let visits = 0;
        thpage_form3_МатериалыСТО.addEventListener('click', () => {
            if (++visits===2) {
                form3_ЗапчастиИМатериалыСобственные.querySelector('.gridBody [colindex="'+col+'"] span').textContent=value;
            }
        });
    }""", [name, column, changed])
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(line,)), filled, pending)
    assert not filled and any("позиция не подтверждена при повторном чтении" in p for p in pending)
    assert form.page.evaluate("writes") == 0


def test_catalog_choice_with_only_a_neighbor_card_leaves_no_material(form):
    line = replace(material("N21-1311120"), name="Крышка T211311120", catalog_article="T211311120")
    form.page.evaluate("catalog['Крышка T211311120 усиленная']={article:'T211311120',unit:'шт'}")
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(line,)), filled, pending)
    assert not filled and any("позиция справочника не подтверждена" in p for p in pending)
    assert form.page.locator(".gridBody .gridLine").count() == 0
    assert form.page.evaluate("writes") == 0


def test_identity_loss_does_not_touch_another_form(form):
    def change_form(*args):
        form.page.evaluate("formIsNew=false")
        return False

    form.select_reference = change_form
    with pytest.raises(OneCReadError, match="изменилась"):
        fill_rows(form, SimpleNamespace(works=(), materials=(material("SG41"),)), [], [])
    assert form.page.locator(".gridBody .gridLine").count() == 1
    assert form.page.evaluate("writes") == 0


def test_ocr_variant_of_prepopulated_work_is_not_added_twice(form):
    form.page.evaluate("""() => {
        catalog['ЗАМЕНА ВАНУСА'] = {};
        form3_НеисправностиИРаботыДобавить.click();
        form3_НеисправностиИРаботы.querySelector('.gridBody [colindex="2"] span').textContent = 'ЗАМЕНА ВАНУСА';
    }""")
    work = FillWork(0, "замена ванс", None, Decimal(1), Decimal(500), Decimal(500))
    pending = []
    fill_rows(form, SimpleNamespace(works=(work,), materials=()), [], pending)
    assert form.page.locator("#form3_НеисправностиИРаботы .gridBody > .gridLine").count() == 1
    assert any("работа уже есть в новой форме" in warning for warning in pending)


@pytest.mark.parametrize("paid", [True, False])
def test_maintenance_template_is_reported_once_even_without_source_works(form, paid):
    form.page.evaluate("""() => {
        form3_НеисправностиИРаботыДобавить.click();
        form3_НеисправностиИРаботы.querySelector('.gridBody [colindex="2"] span').textContent='Работы по ТО';
    }""")
    work = FillWork(0, "Работы по ТО", None, Decimal(1), Decimal(500), Decimal(500))
    plan = SimpleNamespace(works=(work,) if paid else (), materials=(), header=SimpleNamespace(maintenance=True))
    filled, pending = [], []
    fill_rows(form, plan, filled, pending)
    assert form.page.locator("#form3_НеисправностиИРаботы .gridBody > .gridLine").count() == 1
    assert "Автоработы — дополнительных строк в форме: 1, в том числе «Работы по ТО»" in pending
    assert any("Итог авторабот" in p for p in pending)
    assert not filled
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("column,new_value", [("8", "99"), ("5", "SG410")])
def test_committed_material_is_rechecked_after_returning_to_its_tab(form, column, new_value):
    form.page.evaluate("""([col, value]) => {
        const tab=document.querySelector('#thpage_form3_МатериалыСТО');
        let visits=0;
        tab.addEventListener('click', () => {
            if (++visits===2) {
                form3_ЗапчастиИМатериалыСобственные.querySelector('.gridBody [colindex="'+col+'"] span').textContent=value;
            }
        });
    }""", [column, new_value])
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(material("SG41"),)), filled, pending)
    if column == "8":
        assert "Материал 1 — количество план" not in filled
        assert "Материал 1 — количество факт" in filled
        assert any("количество план" in message for message in pending)
    else:
        assert not filled
        assert any("позиция не подтверждена" in message for message in pending)
    assert form.page.evaluate("writes") == 0


def test_unverified_quantity_does_not_leave_a_misleading_row(form):
    form.number = lambda suffix, value: False
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=(material("SG41"),)), filled, pending)
    assert form.page.locator(".gridBody .gridLine").count() == 0
    assert not filled and any("количество план" in message for message in pending)
    assert form.page.evaluate("writes") == 0


def test_failed_cleanup_keeps_replaced_row_and_reports_the_original_field(form):
    form.page.evaluate("""() => {
        form3_ЗапчастиИМатериалыСобственныеДобавить.click();
        const body = form3_ЗапчастиИМатериалыСобственные.querySelector('.gridBody');
        body.firstElementChild.querySelector('[colindex="2"] span').textContent = 'Прежний материал';
        window.deleteKeys = 0;
        body.addEventListener('keydown', event => { if (event.key === 'Delete') deleteKeys++; });
    }""")

    def reject_number(*_):
        form.page.evaluate("""() => {
            const body = form3_ЗапчастиИМатериалыСобственные.querySelector('.gridBody');
            body.blur();
            body.addEventListener('click', event => {
                if (event.target.closest('.gridBox[colindex="0"]')?.parentElement === body.lastElementChild) {
                    body.lastElementChild.querySelector('[colindex="2"] span').textContent = 'Другой материал';
                }
            });
        }""")
        return False

    form.number = reject_number
    with pytest.raises(OneCReadError, match="Материал 1 «Деталь».*количество план.*отмена добавленной строки"):
        fill_rows(form, SimpleNamespace(works=(), materials=(material("SG41"),)), [], [])
    assert form.page.locator(".gridBody .gridLine [colindex='2'] span").all_text_contents() == [
        "Прежний материал", "Другой материал"
    ]
    assert form.page.evaluate("[deleteKeys, writes]") == [0, 0]


@pytest.mark.parametrize("lookup_reopens", [False, True])
def test_three_customer_materials_keep_selected_lamp_when_native_focus_changes(form, lookup_reopens):
    from zakaz.one_c_fill_form import _NewForm

    form.page.evaluate("""() => {
        window.overlayMode = true;
        Object.assign(catalog, {
            'Колодки SP1239': {article: 'SP1239', unit: 'шт'},
            'Колодки SP2279': {article: 'SP2279', unit: 'шт'},
            'Лампа HB3': {article: 'HELLA 8GH178555081', unit: 'шт'},
            'Лампа HB3 другая': {article: 'N9005', unit: 'шт'},
        });
        window.deletes = 0;
        window.escapes = 0;
        document.addEventListener('keydown', event => {
            if (event.key === 'Delete') deletes++;
            if (event.key === 'Escape') escapes++;
        });
    }""")
    form._leave_reference_editor = lambda field: _NewForm._leave_reference_editor(form, field)
    choose = form.select_reference

    def select_reference(suffix, query, matches):
        chosen = choose(suffix, query, matches)
        if chosen == "Лампа HB3":
            form.page.evaluate("""reopens => {
                const grid = form3_ЗапчастиИМатериалыСобственные;
                const body = grid.querySelector('.gridBody');
                const input = grid.querySelector('input');
                // 1C can close the editor and keep focus on a cell of the grid.
                const selectCell = (row, column) => {
                    const target = row.querySelector('[colindex="' + column + '"]');
                    target.tabIndex = -1;
                    target.focus();
                };
                body.addEventListener('click', event => {
                    const cell = event.target.closest('.gridBox[colindex="0"]');
                    if (cell?.parentElement === body.lastElementChild) selectCell(cell.parentElement, '0');
                });
                if (!reopens) {
                    input.closest('label').remove();
                    selectCell(body.lastElementChild, '2');
                    return;
                }
                const menu = document.createElement('div');
                menu.id = 'editDropDown';
                menu.textContent = 'Показать все';
                document.body.append(menu);
                input.onblur = () => {
                    menu.remove();
                    input.closest('label')?.remove();
                };
                input.addEventListener('keydown', event => {
                    if (event.key === 'Escape') {
                        body.lastElementChild.querySelector('[colindex="2"] span').textContent = '';
                        menu.remove();
                    }
                });
            }""", lookup_reopens)
        return chosen

    form.select_reference = select_reference
    expected = [
        ("Колодки SP1239", "SP1239", "1"),
        ("Колодки SP2279", "SP2279", "1"),
        ("Лампа HB3", "HELLA 8GH178555081", "2"),
    ]
    lines = tuple(
        FillMaterial(index, name, article if index < 2 else "N9005", None, "шт", Decimal(quantity),
                     catalog_article=article)
        for index, (name, article, quantity) in enumerate(expected)
    )
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(), materials=lines), filled, pending)

    rows = form.page.locator("#form3_ЗапчастиИМатериалыСобственные .gridBody > .gridLine")
    assert rows.evaluate_all("""rows => rows.map(row => ['2','5','8','9'].map(column =>
        row.querySelector('[colindex="' + column + '"] span').textContent))""") == [
        [name, article, quantity, quantity] for name, article, quantity in expected
    ]
    assert filled == [f"Материал {index} — {field}" for index in range(1, 4)
                      for field in ("позиция", "количество план", "количество факт")]
    assert not pending
    assert form.page.evaluate("[escapes,deletes,writes]") == [0, 0, 0]


@pytest.mark.parametrize("outcome", ["selected", "retry", "wrong_article", "foreign_row", "foreign_editor", "foreign_form"])
def test_native_material_choice_leaves_hidden_lookup_backdrop_only_for_its_row(form, outcome):
    from zakaz.one_c_fill_form import _NewForm
    from zakaz.one_c_fill_rows import _open_grid

    grid = _open_grid(form, True)
    existing_row = outcome in {"wrong_article", "foreign_row"}
    if existing_row:
        grid.add()
    form.field = lambda suffix: _NewForm.field(form, suffix)
    form.select_reference = lambda *args: _NewForm.select_reference(form, *args)
    form._leave_reference_editor = lambda field: _NewForm._leave_reference_editor(form, field)
    form.page.evaluate("""outcome => {
        window.overlayMode = true;
        window.backdropClicks = 0;
        window.escapes = 0;
        window.deletes = 0;
        window.foreignBlurs = 0;
        window.queries = [];
        const grid = form3_ЗапчастиИМатериалыСобственные;
        const body = grid.querySelector('.gridBody');
        if (body.firstElementChild) {
            body.firstElementChild.querySelector('[colindex="2"] span').textContent = 'Прежний материал';
        }
        const host = document.createElement('div');
        host.id = 'mainSurface';
        host.innerHTML = '<div class="surface" tabindex="0" style="position:fixed;inset:0;z-index:5" hidden></div>';
        const backdrop = host.firstElementChild;
        document.body.append(host);
        const menu = document.createElement('div');
        menu.id = 'editDropDown';
        menu.style.cssText = 'position:fixed;top:40px;left:40px;z-index:6;background:white';
        menu.hidden = true;
        menu.innerHTML = '<ol class="eddList"><li listindex="0"><span class="eddText">Лампа HB3</span></li></ol>';
        document.body.append(menu);
        const foreign = document.createElement('input');
        foreign.onblur = () => foreignBlurs++;
        document.body.append(foreign);
        let input;
        body.addEventListener('dblclick', event => {
            if (!event.target.closest('.gridBox[colindex="2"]')) return;
            input = grid.querySelector('input:focus');
            input.onchange = null;
            input.addEventListener('input', () => {
                if (input.value && !queries.includes(input.value.trim())) queries.push(input.value.trim());
                backdrop.hidden = false;
                menu.hidden = outcome === 'retry' && input.value.trim() !== 'HELLA8GH178555081';
            });
        });
        menu.querySelector('.eddText').onmousedown = event => event.preventDefault();
        menu.querySelector('.eddText').onclick = () => {
            menu.hidden = true;
            const row = body.lastElementChild;
            row.querySelector('[colindex="2"] span').textContent = 'Лампа HB3';
            row.querySelector('[colindex="5"] span').textContent =
                outcome === 'wrong_article' ? 'OTHER' : 'HELLA 8GH178555081';
            row.querySelector('[colindex="7"] span').textContent = 'шт';
            if (outcome === 'foreign_row') {
                row.classList.remove('select');
                body.firstElementChild.classList.add('select');
            }
            if (outcome === 'foreign_editor') foreign.focus();
            if (outcome === 'foreign_form') formIsNew = false;
        };
        backdrop.onclick = () => { backdropClicks++; backdrop.hidden = true; input.closest('label').remove(); };
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape') escapes++;
            if (event.key === 'Delete' && event.target === body) deletes++;
        });
    }""", outcome)
    line = FillMaterial(0, "Лампа HB3", "N9005", None, "шт", Decimal(2), catalog_article="HELLA 8GH178555081")
    plan = SimpleNamespace(works=(), materials=(line,))
    filled, pending = [], []
    rows = grid.rows
    if outcome.startswith("foreign"):
        with pytest.raises(OneCReadError, match="выбор позиции"):
            fill_rows(form, plan, filled, pending)
        assert form.page.evaluate("[backdropClicks, escapes, deletes, foreignBlurs, writes]") == [0, 0, 0, 0, 0]
        assert rows.count() == (2 if existing_row else 1) and not filled
        assert rows.last.locator('[colindex="8"],[colindex="9"]').all_text_contents() == ["", ""]
    else:
        fill_rows(form, plan, filled, pending)
        if outcome == "wrong_article":
            assert rows.count() == 1 and not filled
            assert "Материал 1 — позиция справочника не подтверждена" in pending
        else:
            assert rows.count() == 1 and len(filled) == 3 and not pending
            assert rows.last.locator('[colindex="8"],[colindex="9"]').all_text_contents() == ["2", "2"]
        assert form.page.evaluate("[backdropClicks, escapes, deletes, foreignBlurs, writes]") == [
            2 if outcome == "retry" else 1, 0, int(outcome == "wrong_article"), 0, 0,
        ]
    if outcome == "retry":
        assert form.page.evaluate("queries") == ["HELLA 8GH178555081", "HELLA8GH178555081"]
    if existing_row:
        assert rows.first.locator('[colindex="2"]').inner_text() == "Прежний материал"


@pytest.mark.parametrize("after_miss", [
    "own_editor", "blurred_own_editor", "closed_editor", "foreign_row", "foreign_editor",
    "foreign_during_focus", "foreign_layer", "foreign_form",
])
def test_catalogue_retry_does_not_need_the_number_cell_and_cannot_take_foreign_focus(form, after_miss, caplog):
    from zakaz.one_c_fill_rows import _open_grid

    grid = _open_grid(form, True)
    grid.add()
    form.page.evaluate("""() => {
        window.overlayMode = true;
        window.nameEditorOpens = 0;
        window.forbiddenActions = 0;
        window.foreignBlurs = 0;
        const grid = form3_ЗапчастиИМатериалыСобственные, body = grid.querySelector('.gridBody');
        body.firstElementChild.querySelector('[colindex="2"] span').textContent = 'Прежний материал';
        body.addEventListener('dblclick', event => {
            if (event.target.closest('.gridBox[colindex="2"]')) nameEditorOpens++;
        });
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape' || event.key === 'Delete') forbiddenActions++;
        });
        const foreign = document.createElement('input');
        foreign.id = 'foreignFocus';
        foreign.onblur = () => foreignBlurs++;
        document.body.append(foreign);
    }""")
    choose = form.select_reference
    queries = []

    def select_reference(suffix, query, matches):
        queries.append(query)
        if len(queries) != 1:
            assert form.page.locator(f"#form3_{suffix}_i0:focus").count() == 1
            form.page.evaluate("""() => {
                const grid = form3_ЗапчастиИМатериалыСобственные;
                grid.querySelector('.gridBody > :last-child [colindex="0"]').style.display = '';
                grid.querySelector('input:focus').style.pointerEvents = '';
            }""")
            return choose(suffix, query, matches)
        form.page.evaluate("""state => {
            const grid = form3_ЗапчастиИМатериалыСобственные, body = grid.querySelector('.gridBody');
            const row = body.lastElementChild, editor = grid.querySelector('input:focus');
            row.querySelector('[colindex="0"]').style.display = 'none';
            if (['blurred_own_editor', 'foreign_editor', 'foreign_during_focus', 'foreign_layer'].includes(state)) {
                const name = row.querySelector('[colindex="2"]').getBoundingClientRect();
                const label = editor.closest('label');
                label.style.left = name.left + 'px';
                editor.style.pointerEvents = 'auto';
                editor.blur();
                if (state === 'foreign_during_focus') {
                    editor.addEventListener('focus', () => foreignFocus.focus(), {once: true});
                }
                if (state === 'foreign_layer') {
                    const blocker = document.createElement('div');
                    blocker.id = 'foreignLayer';
                    Object.assign(blocker.style, {position: 'fixed', left: name.left + 'px', top: name.top + 'px',
                        width: name.width + 'px', height: name.height + 'px', zIndex: '1'});
                    document.body.append(blocker);
                }
            }
            if (state === 'closed_editor') editor.closest('label').remove();
            if (state === 'foreign_row') {
                row.classList.remove('select');
                body.firstElementChild.classList.add('select');
            }
            if (state === 'foreign_editor') foreignFocus.focus();
            if (state === 'foreign_form') formIsNew = false;
        }""", after_miss)
        if after_miss in {"blurred_own_editor", "foreign_editor", "foreign_during_focus", "foreign_layer"}:
            hit_id = "foreignLayer" if after_miss == "foreign_layer" else f"form3_{suffix}_i0"
            assert form.page.evaluate("""id => {
                const name = form3_ЗапчастиИМатериалыСобственные
                    .querySelector('.gridBody > :last-child [colindex="2"]').getBoundingClientRect();
                return document.elementFromPoint(name.x + name.width / 2, name.y + name.height / 2)?.id === id;
            }""", hit_id)
        return False

    form.select_reference = select_reference
    plan = SimpleNamespace(works=(), materials=(material("S.G.41"),))
    filled, pending = [], []
    if after_miss.startswith("foreign"):
        with caplog.at_level("INFO", logger="zakaz.one_c_fill_rows"), pytest.raises(OneCReadError, match="выбор позиции"):
            fill_rows(form, plan, filled, pending)
        assert queries == ["S.G.41"]
        assert not filled
        assert grid.rows.last.locator('[colindex="2"] span').inner_text() == ""
        diagnostic = next(record.getMessage() for record in caplog.records
                          if record.getMessage().startswith("1C lookup retry stopped"))
        assert "attempt=2" in diagnostic
        assert {
            "foreign_row": "row_selected=False, foreign_row=True",
            "foreign_editor": "safe_focus=False, stage=check, cell_hit=own_editor",
            "foreign_during_focus": "safe_focus=False, stage=focus_editor, cell_hit=own_editor",
            "foreign_layer": "safe_focus=True, stage=open_cell, cell_hit=other",
            "foreign_form": "cell=False, menu=None, backdrops=None",
        }[after_miss] in diagnostic
        assert all(value not in diagnostic for value in ("S.G.41", "form3_", "foreignFocus", "foreignLayer"))
    else:
        fill_rows(form, plan, filled, pending)
        assert queries == ["S.G.41", "SG41"]
        assert len(filled) == 3 and pending == ["Материалы заказчика — дополнительных строк в форме: 1"]
        assert grid.rows.last.locator('[colindex="2"] span').inner_text() == "Фильтр SG41"
        assert grid.rows.last.locator('[colindex="5"] span').inner_text() == "SG.41"
    assert grid.rows.count() == 2
    assert grid.rows.first.locator('[colindex="2"] span').inner_text() == "Прежний материал"
    assert form.page.evaluate("[nameEditorOpens, forbiddenActions, foreignBlurs, writes]") == [
        2 if after_miss == "closed_editor" else 1, 0, 0, 0,
    ]


@pytest.mark.parametrize("index_available", [True, False])
def test_row_focus_timeout_logs_only_dom_flags_in_pilot_output(form, caplog, index_available):
    from test_local_bot_launch import KIT, import_helper

    from zakaz.one_c_fill_rows import _open_grid

    grid = _open_grid(form, True)
    before = grid.add()
    grid.editor(before, "name")
    form.page.evaluate("""indexAvailable => {
        const grid = form3_ЗапчастиИМатериалыСобственные;
        grid.querySelector('input').value = 'PRIVATE-MATERIAL';
        grid.querySelector('.gridBody [colindex="0"]').hidden = !indexAvailable;
        if (!indexAvailable) grid.querySelector('.gridBody [colindex="0"]').style.display = 'none';
        const foreign = document.createElement('div');
        foreign.id = 'PRIVATE-OVERLAY';
        foreign.style.cssText = 'position:fixed;inset:0;z-index:5';
        document.body.append(foreign);
    }""", index_available)
    with caplog.at_level("INFO", logger="zakaz.one_c_fill_rows"):
        with pytest.raises(OneCReadError, match="Не удалось вернуть фокус"):
            grid.focus_row(before, commit=True)

    records = [record for record in caplog.records if record.name == "zakaz.one_c_fill_rows"]
    assert len(records) == 1
    launcher = import_helper("focus_timeout_pilot_launcher", KIT / "run_local_bot.py")
    assert launcher.SafeConsoleFormatter(()).format(records[0]) == (
        "INFO: 1C row focus timeout (commit=True, menu=False, backdrop=False, editor=True, "
        f"editor_focused=True, row_selected=True, index_cell={index_available}, "
        f"center_intercepted={True if index_available else None})"
    )


def test_committing_grid_editor_does_not_blur_a_foreign_input(form):
    from zakaz.one_c_fill_rows import _open_grid

    grid = _open_grid(form, True)
    before = grid.add()
    grid.editor(before, "name")
    form.page.evaluate("""() => {
        window.foreignBlurs = 0;
        const foreign = document.createElement('input');
        foreign.id = 'foreign';
        foreign.onblur = () => foreignBlurs++;
        document.body.append(foreign);
        foreign.focus();
    }""")

    with pytest.raises(OneCReadError, match="Фокус находится вне добавленной строки"):
        grid.focus_row(before, commit=True)
    assert form.page.evaluate("[document.activeElement.id, foreignBlurs, writes]") == ["foreign", 0, 0]


@pytest.mark.parametrize("foreign_editor", [False, True])
def test_discard_handles_late_native_lookup_only_for_its_own_editor(form, foreign_editor):
    form.page.evaluate("""()=>{
        window.overlayMode=true; window.escapes=0; window.deletes=0;
        document.addEventListener('keydown',e=>{if(e.key==='Delete')deletes++});
        const body=form3_НеисправностиИРаботы.querySelector('.gridBody');
        body.addEventListener('click',e=>{e.target.closest('.gridBox')?.classList.remove('select')});
    }""")

    def unresolved(*_):
        form.page.evaluate("""foreign=>{
            const overlay=document.createElement('div');
            overlay.className='surface'; Object.assign(overlay.style,{position:'fixed',inset:0,zIndex:80});
            document.body.append(overlay);
            const popup=document.createElement('div'); popup.id='editDropDown'; popup.textContent='Показать все';
            setTimeout(()=>{overlay.append(popup)},220);
            if(foreign){const field=document.createElement('input');overlay.append(field);field.focus()}
            document.addEventListener('keydown',e=>{
                if(e.key==='Escape'){escapes++;overlay.remove()}
            });
        }""", foreign_editor)
        return False

    form.select_reference = unresolved
    work = FillWork(0, "Работа А", None, Decimal(2), Decimal(50), Decimal(100))
    plan = SimpleNamespace(works=(work,), materials=())
    if foreign_editor:
        with pytest.raises(OneCReadError, match="вне редактора"):
            fill_rows(form, plan, [], [])
    else:
        filled, pending = [], []
        fill_rows(form, plan, filled, pending)
        assert not filled and any("позиция справочника" in p for p in pending)
    assert form.page.evaluate("[escapes,deletes,writes]") == ([0, 0, 0] if foreign_editor else [1, 1, 0])


@pytest.mark.parametrize(("changed", "more_rows"), [(False, False), (True, False), (False, True)])
def test_confirmed_work_totals_require_matching_prices_and_amounts_after_reopen(form, changed, more_rows):
    form.page.evaluate("""([changed,moreRows])=>{
        const grid=form3_НеисправностиИРаботы, headers=grid.querySelector('.gridHead .gridLine');
        for (const [index,title] of [[5,'Цена'],[6,'Сумма']]) {
            sections[0][3].push([index,title]);
            const cell=headers.firstChild.cloneNode(true);cell.setAttribute('colindex',index);
            cell.firstChild.textContent=title;headers.append(cell);
        }
        const tab=document.querySelector('#thpage_form3_Автоработы');
        let visits=0;
        tab.addEventListener('click',()=>{
            if(++visits===2){
                grid.querySelector('.gridBody [colindex="6"] span').textContent=changed?'80':'100,00';
                if(changed)grid.querySelector('.gridBody [colindex="5"] span').textContent='40';
                if(moreRows)grid.insertAdjacentHTML('beforeend','<div class="scrollV"><button class="scrollArrow">Вниз</button></div>');
            }
        });
    }""", [changed, more_rows])
    work = FillWork(2, "Работа А", None, Decimal(2), Decimal(50), Decimal(100))
    filled, pending = [], []
    fill_rows(form, SimpleNamespace(works=(work,), materials=()), filled, pending)
    assert ("Сумма подтверждённых авторабот" in filled) == (not changed and not more_rows)
    assert ("Работа 3 — цена" in filled) == (not changed)
    assert ("Работа 3 — сумма" in filled) == (not changed)
    assert bool(pending) == (changed or more_rows)
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("bad_offset", [False, True])
def test_overlay_editor_is_bound_to_its_cell_and_keeps_template_row(form, bad_offset):
    form.page.evaluate("""wrong => {
        window.overlayMode=true;window.badOffset=wrong;
        form3_НеисправностиИРаботыДобавить.click();
        form3_НеисправностиИРаботы.querySelector('.gridBody [colindex="2"] span').textContent='Работы по ТО';
    }""", bad_offset)
    plan = SimpleNamespace(works=(FillWork(0, "Работа А", None, Decimal(2), Decimal(5), Decimal(10)),), materials=())
    if bad_offset:
        with pytest.raises(OneCReadError, match="активную ячейку"):
            fill_rows(form, plan, [], [])
    else:
        fill_rows(form, plan, [], [])
    rows = form.page.locator("#form3_НеисправностиИРаботы .gridBody > .gridLine")
    assert rows.count() == 2 and rows.first.locator('[colindex="2"]').inner_text() == "Работы по ТО"
    assert rows.last.locator('[colindex="3"]').inner_text() == ("" if bad_offset else "2")
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("focus_stays_in_other_field", [False, True])
def test_return_focus_after_index_click_closes_row_editor(form, focus_stays_in_other_field):
    from zakaz.one_c_fill_rows import _open_grid

    grid = _open_grid(form, False)
    before = grid.add()
    grid.editor(before, "name")
    form.page.evaluate("""foreign => {
        const body = document.querySelector('#form3_НеисправностиИРаботы .gridBody');
        const other = document.createElement('input');
        document.body.append(other);
        body.addEventListener('click', e => {
            if(e.target.closest('.gridBox')?.getAttribute('colindex') !== '0') return;
            body.blur();
            if(foreign) other.focus();
        });
    }""", focus_stays_in_other_field)
    if focus_stays_in_other_field:
        with pytest.raises(OneCReadError, match="вернуть фокус на строку 1 вкладки «Автоработы»"):
            grid.discard(before)
        assert len(grid.snapshot()) == 1
    else:
        grid.discard(before)
        assert grid.snapshot() == before
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("popup_visibility", ["hidden", "visible"])
def test_material_row_focus_distinguishes_hidden_lookup_from_open_menu(form, popup_visibility):
    from zakaz.one_c_fill_rows import _open_grid

    grid = _open_grid(form, True)
    before = grid.add()
    grid.editor(before, "name")
    form.page.evaluate("""visibility => {
        const body = document.querySelector('#form3_ЗапчастиИМатериалыСобственные .gridBody');
        body.addEventListener('click', e => {
            if (e.target.closest('.gridBox')?.getAttribute('colindex') !== '0') return;
            if (!document.getElementById('editDropDown')) {
                const menu = document.createElement('div');
                menu.id = 'editDropDown';
                menu.style.visibility = visibility;
                menu.textContent = 'Показать все';
                document.body.append(menu);
            }
            body.blur();
        });
    }""", popup_visibility)

    if popup_visibility == "hidden":
        grid.discard(before)
        assert grid.snapshot() == before
    else:
        with pytest.raises(OneCReadError, match="Окно выбора открыто вне редактора добавленной строки"):
            grid.discard(before)
        assert len(grid.snapshot()) == len(before) + 1
    menu = form.page.locator("#editDropDown")
    assert menu.evaluate("el => el.getClientRects().length") > 0
    assert menu.is_visible() is (popup_visibility == "visible")
    assert form.page.evaluate("writes") == 0


@pytest.mark.parametrize("conventional_tabs", [False, True])
def test_maintenance_cleanup_removes_only_rows_added_by_mark_choice(form, conventional_tabs):
    form.page.evaluate("""conventional => {
        window.addNamed = (key, name) => {
            document.querySelector('#form3_'+key+'Добавить').click();
            document.querySelector('#form3_'+key+' .gridBody .gridLine:last-child [colindex="2"] span').textContent=name;
        };
        window.markChoices=0; window.deletedFrom=[];
        document.addEventListener('keydown', e => {
            if(e.key==='Delete') deletedFrom.push(e.target.closest('.grid')?.id);
        });
        if(conventional) {
            document.getElementById('thpage_form3_МатериалыСТО').textContent='Материалы СТО';
            document.getElementById('thpage_form3_МатериалыЗаказчика').textContent='Материалы заказчика';
        }
        window.stoKey=conventional ? mats : other;
        window.customerKey=conventional ? other : mats;
        addNamed(customerKey,'Масло моторное заказчика');
    }""", conventional_tabs)

    def select_marks():
        return form.page.evaluate("""()=> {
            if (opened.at(-1)!=='Общие данные') return false;
            markChoices++;
            addNamed(works,'Работы по ТО');
            addNamed(stoKey,'Масло моторное G-Energy');
            return true;
        }""")

    pending = []
    assert remove_automatic_maintenance_rows(form, select_marks, pending)
    assert pending == []
    assert form.page.evaluate("""()=>[
        markChoices, deletedFrom, opened.at(-1), writes,
        document.querySelector('#form3_'+customerKey+' .gridBody [colindex="2"]').textContent
    ]""") == [
        1,
        ["form3_НеисправностиИРаботы",
         "form3_ЗапчастиИМатериалыСобственные" if conventional_tabs else "form3_ЗапчастиИМатериалы"],
        "Общие данные",
        0,
        "Масло моторное заказчика",
    ]
    for key in ("works", "stoKey"):
        assert form.page.evaluate(f"document.querySelector('#form3_'+{key}+' .gridBody').children.length") == 0


@pytest.mark.parametrize("precondition", ["existing", "multiple", "unknown", "no_sto", "marks_not_confirmed"])
def test_maintenance_cleanup_does_not_delete_unconfirmed_rows(form, precondition):
    form.page.evaluate("""precondition => {
        window.addNamed = (key, name) => {
            document.querySelector('#form3_'+key+'Добавить').click();
            document.querySelector('#form3_'+key+' .gridBody .gridLine:last-child [colindex="2"] span').textContent=name;
        };
        window.markChoices=0; window.deletes=0;
        document.addEventListener('keydown', e => { if(e.key==='Delete') deletes++; });
        if(precondition==='existing'){
            addNamed(works,'Работы по ТО');
            addNamed(other,'Масло моторное G-Energy');
        }
        if(precondition==='no_sto') document.getElementById('thpage_form3_МатериалыЗаказчика').remove();
    }""", precondition)

    def select_marks():
        return form.page.evaluate("""precondition => {
            if (opened.at(-1)!=='Общие данные') return false;
            markChoices++;
            addNamed(works,precondition==='unknown' || precondition==='no_sto' ? 'Чужая работа' : 'Работы по ТО');
            addNamed(other,precondition==='unknown' ? 'Жидкость трансмиссионная' : 'Масло моторное G-Energy');
            if(precondition==='multiple'){
                addNamed(works,'Чужая работа');
                addNamed(other,'Жидкость трансмиссионная');
            }
            return precondition!=='marks_not_confirmed';
        }""", precondition)

    pending = []
    result = remove_automatic_maintenance_rows(form, select_marks, pending)
    assert result is (precondition != "marks_not_confirmed")
    if result:
        assert len(pending) == 2
    assert form.page.evaluate("[markChoices,deletes,writes,opened.at(-1)]") == [1, 0, 0, "Общие данные"]


def test_maintenance_cleanup_rechecks_row_after_focusing_it(form):
    def select_marks():
        return form.page.evaluate("""() => {
            form3_НеисправностиИРаботыДобавить.click();
            const body = form3_НеисправностиИРаботы.querySelector('.gridBody');
            const name = body.querySelector('[colindex="2"] span');
            name.textContent = 'Работы по ТО';
            body.addEventListener('click', () => { name.textContent = 'Другая работа'; }, {once:true});
            return true;
        }""")

    with pytest.raises(OneCReadError, match="строка изменилась"):
        remove_automatic_maintenance_rows(form, select_marks, [])

    assert form.page.evaluate("""[
        form3_НеисправностиИРаботы.querySelector('.gridBody [colindex="2"]').textContent,
        opened.at(-1), writes
    ]""") == ["Другая работа", "Общие данные", 0]


def test_verified_current_row_does_not_need_a_second_native_click(form):
    from zakaz.one_c_fill_rows import _open_grid

    grid = _open_grid(form, False)
    previous = grid.add()
    index = grid.focus_row(previous)
    assert grid.row_focused(index)
    index.evaluate("cell=>cell.addEventListener('click', () => { window.unneededClicks++; })")
    form.page.evaluate("window.unneededClicks = 0")
    assert grid.row_focused(grid.focus_row(previous))
    assert form.page.evaluate("window.unneededClicks") == 0
