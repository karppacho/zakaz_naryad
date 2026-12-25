import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from openpyxl import Workbook

from zakaz.drivematics_browser import CARS_URL, DrivematicsExportError, export_cars_xlsx
from zakaz.drivematics_xlsx import _MAX_FILE_BYTES

FILENAME = "cars_1796123333914.xlsx"
NATIVE_URL = "https://drivematics.yandex.ru/download"
BLOB_URL = "blob:https://drivematics.yandex.ru/71d3b86e-1010-4846-8a4c-ae74836fdd7b"
VIN = "JH4KA8260MC000001"


def _report():
    workbook = Workbook()
    workbook.active.append(["VIN", "Пробег"])
    workbook.active.append([VIN, 12345])
    with BytesIO() as output:
        workbook.save(output)
        return output.getvalue()


def _setup_download(path=None, *, url=NATIVE_URL, filename=FILENAME):
    download = SimpleNamespace(url=url, suggested_filename=filename, path=Mock(return_value=path))
    page = MagicMock(url=CARS_URL)
    page.is_closed.return_value = False
    button = MagicMock()
    button.count.return_value = 1
    button.is_visible.return_value = True
    headers = MagicMock()
    headers.all_inner_texts.return_value = ["VIN", "Пробег"]

    def get_by_role(role, **options):
        if role == "columnheader" and not options:
            return headers
        assert role == "button" and options == {"name": "Скачать XLSX", "exact": True}
        return button

    page.get_by_role.side_effect = get_by_role
    page.expect_download.return_value.__enter__.return_value.value = download
    context = SimpleNamespace(pages=[page])
    return context, page, button, headers, download


def test_uses_the_native_download_on_the_unique_open_cars_page(tmp_path):
    content = _report()
    path = tmp_path / "playwright.tmp"
    path.write_bytes(content)
    context, page, button, _, download = _setup_download(path)
    unrelated = MagicMock(url="https://1c.test.invalid/orders")
    context.pages.insert(0, unrelated)
    actions = []
    page.reload.side_effect = lambda **options: actions.append("reload")
    button.first.wait_for.side_effect = lambda **options: actions.append("wait")
    button.element_handle.return_value.click.side_effect = lambda **options: actions.append("click")

    assert export_cars_xlsx(context) == (FILENAME, content)

    assert actions == ["reload", "wait", "click"]
    page.reload.assert_called_once_with(wait_until="domcontentloaded", timeout=15_000)
    button.first.wait_for.assert_called_once_with(state="visible", timeout=5_000)
    unrelated.reload.assert_not_called()
    unrelated.get_by_role.assert_not_called()
    button.element_handle.return_value.click.assert_called_once()
    download.path.assert_called_once()
    page.evaluate.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        CARS_URL + "/",
        CARS_URL + "?x=1",
        "https://drivematics.yandex.ru:443/cars",
        "http://drivematics.yandex.ru/cars",
        "https://login@drivematics.yandex.ru/cars",
    ],
)
def test_ignores_tabs_whose_url_does_not_match_exactly(url):
    page = MagicMock(url=url)

    with pytest.raises(DrivematicsExportError, match="страницу «Машины»"):
        export_cars_xlsx(SimpleNamespace(pages=[page]))

    page.reload.assert_not_called()
    page.get_by_role.assert_not_called()
    page.expect_download.assert_not_called()


def test_refuses_ambiguous_open_tabs_and_buttons():
    context, page, button, _, _ = _setup_download()
    duplicate = MagicMock(url=CARS_URL)
    duplicate.is_closed.return_value = False
    context.pages.append(duplicate)

    with pytest.raises(DrivematicsExportError, match="несколько вкладок"):
        export_cars_xlsx(context)

    page.reload.assert_not_called()
    duplicate.reload.assert_not_called()
    context.pages.pop()
    button.count.return_value = 2
    with pytest.raises(DrivematicsExportError, match="Скачать XLSX"):
        export_cars_xlsx(context)

    page.expect_download.assert_not_called()


@pytest.mark.parametrize("during", ["reload", "button wait", "button timeout"])
def test_stops_on_login_redirect_before_click(during):
    context, page, button, _, _ = _setup_download()
    trigger = page.reload if during == "reload" else button.first.wait_for

    def redirect(**options):
        page.url = "https://passport.yandex.ru/auth?private=secret"
        if during == "button timeout":
            raise RuntimeError("private navigation detail")

    trigger.side_effect = redirect
    with pytest.raises(DrivematicsExportError, match="Вкладка «Машины» изменилась") as error:
        export_cars_xlsx(context)

    assert "secret" not in str(error.value)
    page.expect_download.assert_not_called()
    button.element_handle.assert_not_called()


def test_stops_when_reload_reports_unauthorized():
    context, page, button, _, _ = _setup_download()
    page.reload.return_value = SimpleNamespace(status=401)

    with pytest.raises(DrivematicsExportError, match="Войдите в кабинет"):
        export_cars_xlsx(context)

    button.first.wait_for.assert_not_called()
    page.expect_download.assert_not_called()


def test_reports_when_the_export_button_does_not_appear_after_reload():
    context, page, button, _, _ = _setup_download()
    button.first.wait_for.side_effect = RuntimeError("private document detail")

    with pytest.raises(DrivematicsExportError, match="Скачать XLSX") as error:
        export_cars_xlsx(context)

    assert "private" not in str(error.value)
    page.expect_download.assert_not_called()


def test_refuses_hidden_button():
    context, page, button, _, _ = _setup_download()
    button.is_visible.return_value = False

    with pytest.raises(DrivematicsExportError, match="Скачать XLSX"):
        export_cars_xlsx(context)

    page.expect_download.assert_not_called()


def test_refuses_visible_cars_table_without_vin():
    context, page, _, headers, _ = _setup_download()
    headers.all_inner_texts.return_value = []
    table = page.locator.return_value
    table.count.return_value = 1
    first_row = table.locator.return_value.first
    first_row.locator.return_value.all_inner_texts.return_value = ["", "Модель", "Пробег"]

    with pytest.raises(DrivematicsExportError, match="VIN"):
        export_cars_xlsx(context)

    page.expect_download.assert_not_called()


def test_keeps_malformed_download_for_validation_and_quarantine(tmp_path):
    path = tmp_path / "bad.xlsx"
    path.write_bytes(b"not an xlsx")
    context, page, _, headers, _ = _setup_download(path)
    headers.all_inner_texts.return_value = []
    page.locator.return_value.count.return_value = 0

    assert export_cars_xlsx(context) == (FILENAME, b"not an xlsx")


def test_reads_only_the_same_origin_blob_when_native_save_is_blocked():
    content = _report()
    context, page, button, _, download = _setup_download(url=BLOB_URL)
    download.path.side_effect = RuntimeError("Browser denied access to private profile")
    page.evaluate.return_value = base64.b64encode(content).decode("ascii")

    assert export_cars_xlsx(context) == (FILENAME, content)

    script, arguments = page.evaluate.call_args.args
    assert 'target.protocol !== "blob:"' in script
    assert "location.href !== pageUrl" in script
    assert arguments == {
        "url": BLOB_URL,
        "pageUrl": CARS_URL,
        "limit": _MAX_FILE_BYTES,
    }
    button.element_handle.return_value.click.assert_called_once()


def test_never_fetches_a_native_https_download_when_no_path_is_available():
    context, page, _, _, download = _setup_download()
    download.path.side_effect = RuntimeError("private profile data")

    with pytest.raises(DrivematicsExportError, match="файл XLSX") as error:
        export_cars_xlsx(context)

    assert "private" not in str(error.value)
    page.evaluate.assert_not_called()


@pytest.mark.parametrize(
    "url,filename",
    [
        ("blob:https://other.test.invalid/id", FILENAME),
        ("https://drivematics.yandex.ru@other.test.invalid/file", FILENAME),
        ("https://drivematics.yandex.ru:443/file", FILENAME),
        (NATIVE_URL, "../" + FILENAME),
        (NATIVE_URL, "cars_１７９６１２３３３３９１４.xlsx"),
    ],
)
def test_refuses_unexpected_downloads_before_reading_any_file(url, filename):
    context, page, _, _, download = _setup_download(url=url, filename=filename)

    with pytest.raises(DrivematicsExportError):
        export_cars_xlsx(context)

    download.path.assert_not_called()
    page.evaluate.assert_not_called()


def test_refuses_blob_when_page_navigated_while_getting_native_path():
    context, page, _, _, download = _setup_download(url=BLOB_URL)

    def change_page():
        page.url = CARS_URL + "?private=secret"
        raise RuntimeError("Could not save")

    download.path.side_effect = change_page
    with pytest.raises(DrivematicsExportError, match="Вкладка «Машины» изменилась") as error:
        export_cars_xlsx(context)

    assert "secret" not in str(error.value)
    page.evaluate.assert_not_called()
