@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
title ZAKAZ - local bot and 1C

rem Everything stays inside this kit. Preserve HOME and the existing .private profile.
set "ZAKAZ_LOCAL_ROOT=%~dp0"
set "ZAKAZ_PUSHED=0"
set "ZAKAZ_ERROR=Не удалось открыть папку набора. Распакуйте архив в доступную для записи папку."
pushd "%ZAKAZ_LOCAL_ROOT%"
if not "%ERRORLEVEL%"=="0" goto fail
set "ZAKAZ_PUSHED=1"

if /I "%PROCESSOR_ARCHITECTURE%"=="ARM64" goto unsupported_arch
if /I "%PROCESSOR_ARCHITEW6432%"=="ARM64" goto unsupported_arch
if /I "%PROCESSOR_ARCHITECTURE%"=="AMD64" goto supported_arch
if /I "%PROCESSOR_ARCHITEW6432%"=="AMD64" goto supported_arch
goto unsupported_arch

:supported_arch
set "ZAKAZ_ERROR=Комплект неполный. Полностью распакуйте новый архив, включая папку .bot-source."
if not exist "setup_local_bot.py" goto fail
if not exist "secret_input.py" goto fail
if not exist "run_local_bot.py" goto fail
if not exist "launch_1c.py" goto fail
if not exist ".bot-source\pyproject.toml" goto fail
if not exist ".bot-source\uv.lock" goto fail
if not exist ".bot-source\alembic.ini" goto fail
if not exist ".bot-source\migrations\env.py" goto fail
if not exist ".bot-source\src\zakaz\bot.py" goto fail

set "UV_CACHE_DIR=%ZAKAZ_LOCAL_ROOT%.cache\uv"
set "UV_PYTHON_INSTALL_DIR=%ZAKAZ_LOCAL_ROOT%.tools\python"
set "UV_PROJECT_ENVIRONMENT=%ZAKAZ_LOCAL_ROOT%.bot-venv"
set "UV_NO_CONFIG=true"
set "UV_SYSTEM_CERTS=true"
set "PLAYWRIGHT_BROWSERS_PATH=%ZAKAZ_LOCAL_ROOT%.cache\browsers"
set "PYTHONUTF8=1"

echo Локальный тест бота и чтения 1С. Первый запуск требует интернет и несколько минут.
echo Сначала закройте браузер старого Start_1C.cmd и остановите другие копии этого бота.
echo Ключи вводятся только один раз скрыто в этом окне. Логин и SMS 1С - в браузере.
echo.
echo [1/6] Проверка загрузчика uv 0.13.6...
set "ZAKAZ_ERROR=Не удалось подготовить uv. Проверьте интернет и доступ к github.com. Изменять защиту Windows не требуется."
rem Official release SHA256; inline PowerShell needs no execution-policy changes.
powershell.exe -NoLogo -NoProfile -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "try {" ^
  "  if ([Environment]::OSVersion.Version.Major -lt 10) { throw 'Windows 10 or 11 is required.' };" ^
  "  [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12;" ^
  "  $tools = Join-Path $env:ZAKAZ_LOCAL_ROOT '.tools';" ^
  "  $archive = Join-Path $tools 'uv-0.13.6-windows-x64.zip';" ^
  "  $target = Join-Path $tools 'uv-0.13.6';" ^
  "  $expected = 'a2a8820d5eea32f08ef467ef3b7f66883a9b076d5737a2fc2fbb5f458d1bb50f';" ^
  "  New-Item -ItemType Directory -Path $tools -Force | Out-Null;" ^
  "  if (!(Test-Path -LiteralPath $archive) -or (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {" ^
  "    $download = $archive + '.download';" ^
  "    try {" ^
  "      Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/astral-sh/uv/releases/download/0.13.6/uv-x86_64-pc-windows-msvc.zip' -OutFile $download;" ^
  "      if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $expected) { throw 'uv archive SHA256 mismatch. The download was not used.' };" ^
  "      Move-Item -LiteralPath $download -Destination $archive -Force;" ^
  "    } finally { Remove-Item -LiteralPath $download -Force -ErrorAction SilentlyContinue };" ^
  "  };" ^
  "  Expand-Archive -LiteralPath $archive -DestinationPath $target -Force;" ^
  "  if (!(Test-Path -LiteralPath (Join-Path $target 'uv.exe'))) { throw 'uv.exe was not found in the verified archive.' };" ^
  "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
if not "%ERRORLEVEL%"=="0" goto fail

echo [2/6] Подготовка Python 3.12 и библиотек по uv.lock...
set "ZAKAZ_ERROR=Не удалось установить Python или библиотеки. Проверьте доступ к github.com, pypi.org и files.pythonhosted.org."
".tools\uv-0.13.6\uv.exe" sync --frozen --no-dev --extra browser --managed-python --python 3.12 --default-index https://pypi.org/simple --project ".bot-source"
if not "%ERRORLEVEL%"=="0" goto fail

echo [3/6] Проверка отдельного Python...
set "ZAKAZ_ERROR=Локальный Python повреждён или имеет другую версию. Распакуйте набор заново в новую папку."
".bot-venv\Scripts\python.exe" -I -c "import struct, sys; sys.exit(0 if sys.version_info[:2] == (3, 12) and struct.calcsize('P') == 8 else 1)"
if not "%ERRORLEVEL%"=="0" goto fail

echo [4/6] Выбор браузера...
set "ZAKAZ_ERROR=Не удалось проверить установленный Chrome. Детали указаны выше."
".bot-venv\Scripts\python.exe" -I "launch_1c.py" --check-browser
if "%ERRORLEVEL%"=="0" goto chrome_ready
if not "%ERRORLEVEL%"=="1" goto fail

echo Google Chrome не найден. Подготовка отдельного Chromium...
set "ZAKAZ_ERROR=Не удалось установить Chromium. Проверьте интернет. Детали загрузки указаны выше."
".bot-venv\Scripts\python.exe" -I -m playwright install chromium
if not "%ERRORLEVEL%"=="0" goto fail
goto browser_ready

:chrome_ready
echo Найден Google Chrome. Будет использован отдельный профиль комплекта.

:browser_ready
echo [5/6] Локальная конфигурация...
set "ZAKAZ_ERROR=Локальная конфигурация не подготовлена. Сообщение указано выше; ключи в чат не отправляйте."
".bot-venv\Scripts\python.exe" -I "setup_local_bot.py"
if not "%ERRORLEVEL%"=="0" goto fail

echo [6/6] Запуск бота и браузера 1С...
set "ZAKAZ_ERROR=Локальный бот завершился с ошибкой. Передайте код ошибки из этого окна. Ключи не отправляйте."
".bot-venv\Scripts\python.exe" -I "run_local_bot.py"
if not "%ERRORLEVEL%"=="0" goto fail
echo.
echo Работа завершена. Окно можно закрыть.
pause
popd
exit /b 0

:unsupported_arch
set "ZAKAZ_ERROR=Этот набор рассчитан на Windows 10/11 x64 с процессором Intel или AMD. ARM64 и 32-битная Windows не поддерживаются."

:fail
echo.
echo ОШИБКА: %ZAKAZ_ERROR%
echo Скопируйте текст ошибки из этого окна для диагностики, без ключей и файла .env.bot-local.
echo.
pause
if "%ZAKAZ_PUSHED%"=="1" popd
exit /b 1
