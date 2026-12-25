@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
title 1C - local browser

rem Keep all paths private to this extracted kit. Do not change HOME or Windows settings.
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
set "ZAKAZ_ERROR=В наборе отсутствует launch_1c.py или requirements.lock. Сначала полностью распакуйте архив."
if not exist "launch_1c.py" goto fail
if not exist "requirements.lock" goto fail

set "UV_CACHE_DIR=%ZAKAZ_LOCAL_ROOT%.cache\uv"
set "UV_PYTHON_INSTALL_DIR=%ZAKAZ_LOCAL_ROOT%.tools\python"
set "UV_NO_CONFIG=true"
set "UV_SYSTEM_CERTS=true"
set "PLAYWRIGHT_BROWSERS_PATH=%ZAKAZ_LOCAL_ROOT%.cache\browsers"
set "PYTHONUTF8=1"

echo Подготовка браузера 1С. Первый запуск потребует интернет и несколько минут.
echo Логин, пароль и SMS вводятся только в открывшемся окне 1С.
echo.
echo [1/4] Проверка загрузчика uv 0.13.6...
set "ZAKAZ_ERROR=Не удалось подготовить uv. Проверьте интернет и доступ к github.com. Изменять защиту Windows не требуется."
rem Official release SHA256 was independently checked when this kit was prepared.
rem Inline -Command requires no .ps1 execution-policy changes; TLS validation stays enabled.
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

echo [2/4] Подготовка локального Python 3.12...
set "ZAKAZ_ERROR=Не удалось подготовить Python. Проверьте интернет и доступ к github.com."
if exist ".venv\Scripts\python.exe" goto check_python
".tools\uv-0.13.6\uv.exe" venv --no-project --managed-python --python 3.12 ".venv"
if not "%ERRORLEVEL%"=="0" goto fail

:check_python
set "ZAKAZ_ERROR=Локальный Python повреждён или имеет другую версию. Распакуйте набор заново в новую папку."
".venv\Scripts\python.exe" -I -c "import struct, sys; sys.exit(0 if sys.version_info[:2] == (3, 12) and struct.calcsize('P') == 8 else 1)"
if not "%ERRORLEVEL%"=="0" goto fail

echo [3/4] Проверка библиотек по закреплённым SHA256...
set "ZAKAZ_ERROR=Не удалось установить библиотеки. Проверьте интернет и доступ к pypi.org и files.pythonhosted.org."
".tools\uv-0.13.6\uv.exe" pip sync --python ".venv\Scripts\python.exe" --default-index https://pypi.org/simple --only-binary :all: --require-hashes --strict "requirements.lock"
if not "%ERRORLEVEL%"=="0" goto fail

echo [4/4] Выбор браузера...
set "ZAKAZ_ERROR=Не удалось проверить установленный Chrome. Детали указаны выше."
".venv\Scripts\python.exe" -I "launch_1c.py" --check-browser
if "%ERRORLEVEL%"=="0" goto chrome_ready
if not "%ERRORLEVEL%"=="1" goto fail

echo Google Chrome не найден. Подготовка отдельного Chromium...
set "ZAKAZ_ERROR=Не удалось установить Chromium. Проверьте интернет. Детали загрузки указаны выше."
".venv\Scripts\python.exe" -I -m playwright install chromium
if not "%ERRORLEVEL%"=="0" goto fail
goto browser_ready

:chrome_ready
echo Найден Google Chrome. Будет использован отдельный профиль комплекта.

:browser_ready
echo.
set "ZAKAZ_ERROR=Браузер 1С завершился с ошибкой. Детали указаны выше."
".venv\Scripts\python.exe" -I "launch_1c.py"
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
echo Скопируйте текст ошибки из этого окна для диагностики.
echo.
pause
if "%ZAKAZ_PUSHED%"=="1" popd
exit /b 1
