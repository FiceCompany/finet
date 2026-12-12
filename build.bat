@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ============================================================
echo   Fi.Net - сборка standalone .exe (Nuitka)
echo ============================================================
echo.

REM ---- Куда класть готовый релиз ----------------------------------------------
REM Имя папки = версия + канал: W/M/L (Windows/Mac/Linux),
REM S/B/A/NS (Stable/Beta/Alpha/NotStable), S/NS (Secured/NotSecured).
set "RELEASE_DIR=%~dp0..\Fi.Net Kennet (Module 3) 1.4.0 (FSS)"

REM ---- 1. Найти Python с зависимостями проекта --------------------------------
REM ``where`` не принимает абсолютный путь (invalid pattern), поэтому проверяем
REM существование файла напрямую, а ``where`` используем только для голого имени.
set "PYTHON=C:\Python314\python.exe"
if not exist "%PYTHON%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ОШИБКА] Python не найден. Установите Python 3.11+ и повторите.
        goto :fail
    )
    set "PYTHON=python"
)
echo Python: %PYTHON%

"%PYTHON%" -c "import PyQt6, aiortc, av, sounddevice, webrtcvad, numpy, cryptography, soundcard, cv2"
if errorlevel 1 (
    echo [ОШИБКА] Не хватает зависимостей. Выполните:
    echo     "%PYTHON%" -m pip install -r requirements.txt
    echo     "%PYTHON%" -m pip install sounddevice aiortc av webrtcvad-wheels soundcard
    goto :fail
)

REM ---- 2. Nuitka: нужна версия 4.2 или новее -----------------------------------
REM ВАЖНО: на Nuitka 4.0.x собранный exe падает с segfault на Python 3.14 —
REM сама Nuitka помечает 3.14 как "experimental". Проверяем и обновляем.
"%PYTHON%" -c "import sys; from importlib.metadata import version; v = tuple(int(x) for x in version('nuitka').split('.')[:2]); sys.exit(0 if v >= (4, 2) else 1)" 2>nul
if errorlevel 1 (
    echo Устанавливаю Nuitka 4.2 или новее...
    "%PYTHON%" -m pip install --upgrade nuitka
    if errorlevel 1 (
        echo [ПОДСКАЗКА] Если pip не смог удалить старую версию, выполните вручную:
        echo     "%PYTHON%" -m pip uninstall -y nuitka
        echo и запустите build.bat заново.
        goto :fail
    )
)
REM for /f здесь нельзя: дочерний cmd режет кавычки внутри команды
REM ("python.exe" -c "from" не является командой). Пишем во временный файл
REM и читаем через set /p — это не ломается никак.
"%PYTHON%" -c "from importlib.metadata import version;print(version('nuitka'))" 2>nul > _finet_nv.txt
set "NV="
set /p NV=<_finet_nv.txt
del _finet_nv.txt >nul 2>&1
echo Nuitka: %NV%

REM ---- 3. Режим сборки --------------------------------------------------------
REM   build.bat             -> папка dist (быстрый запуск)  [по умолчанию]
REM   build.bat --onefile   -> один самораспаковывающийся exe
REM   build.bat --debug     -> консоль видна, промежуточные файлы сохранены
REM   build.bat --zip       -> дополнительно упаковать релиз в zip
REM   build.bat --no-pause  -> не ждать нажатия клавиши (для скриптов)
set "MODE=--standalone"
set "CONSOLE=attach"
set "KEEPOUT=--remove-output"
set "NOPAUSE="
set "MAKEZIP="
for %%a in (%*) do (
    if /I "%%a"=="--onefile"  set "MODE=--onefile"
    if /I "%%a"=="--debug"    set "CONSOLE=force" & set "KEEPOUT="
    if /I "%%a"=="--zip"      set "MAKEZIP=1"
    if /I "%%a"=="--no-pause" set "NOPAUSE=1"
)

REM ---- 3b. Строгий режим подписи ----------------------------------------------
REM build.bat не применяет Authenticode; для релиза с проверкой подписи нужен
REM build_wss.bat.  Флаг FINET_REQUIRE_SIGNING=1 не должен молча пропускаться.
if /I "%FINET_REQUIRE_SIGNING%"=="1" (
    echo [ОШИБКА] build.bat не подписывает exe Authenticode.
    echo Для строгого релиза используйте build_wss.bat.
    goto :fail
)

REM ---- 4. Найти site-packages для DLL PortAudio -------------------------------
set "SP="
"%PYTHON%" -c "import os,_sounddevice_data;print(os.path.dirname(os.path.dirname(_sounddevice_data.__file__)))" 2>nul > _finet_sp.txt
set /p SP=<_finet_sp.txt
del _finet_sp.txt >nul 2>&1
if not defined SP (
    echo [ОШИБКА] Не удалось найти _sounddevice_data ^(DLL PortAudio^).
    goto :fail
)
echo site-packages: %SP%
echo.

REM ---- 5. Сборка ---------------------------------------------------------------
REM finet лежит в src/, статический анализ Nuitka этого не увидит без PYTHONPATH.
set "PYTHONPATH=%CD%\src"

REM Флаги, без которых сборка ломается (проверено на практике):
REM
REM   --no-prefer-source-code
REM     У пакета av рядом с бинарными .pyd лежат исходники Cython
REM     (av\frame.py, av\utils.py ... начинаются с "import cython").
REM     Без этого флага Nuitka компилирует их из исходников, они затеняют .pyd,
REM     и import av падает с "No module named 'cython'". Следом не грузится
REM     aiortc — то есть в exe не работает голос.
REM
REM   НЕ добавлять --include-package=av
REM     Он принудительно включает все файлы пакета, в том числе те самые
REM     исходники Cython. aiortc сам импортирует av, и Nuitka корректно
REM     подхватывает готовые .pyd.
REM
REM   --include-data-dir с portaudio-binaries
REM     Без DLL PortAudio в exe не будет микрофона.
REM
REM   Nuitka 4.2+ (см. шаг 2) — на 4.0.x exe падает с segfault на Python 3.14.
REM
REM Если сборка падает с "Отказано в доступе" в ...\Nuitka\...\clcache —
REM добавьте флаг --disable-ccache (медленнее, но надёжнее).

echo Режим: %MODE%  (консоль: %CONSOLE%)
echo Сборка может занять 10-40 минут. Не закрывайте окно.
echo.

"%PYTHON%" -m nuitka ^
  %MODE% ^
  %KEEPOUT% ^
  --assume-yes-for-downloads ^
  --enable-plugin=pyqt6 ^
  --no-prefer-source-code ^
  --include-package=finet ^
  --include-package=cv2 ^
  --include-package=aiortc ^
  --include-package=soundcard ^
  --include-package=pylibsrtp ^
  --include-package=cffi ^
  --include-package=_sounddevice_data ^
  --include-package=google_crc32c ^
  --include-package=pyee ^
  --include-package=aioice ^
  --include-module=webrtcvad ^
  --include-module=PyQt6.QtMultimedia ^
  --include-module=PyQt6.QtMultimediaWidgets ^
  --include-package-data=google_crc32c ^
  --include-data-dir=resources=resources ^
  --include-data-dir="%SP%\_sounddevice_data\portaudio-binaries=_sounddevice_data\portaudio-binaries" ^
  --python-flag=-OO ^
  --nofollow-import-to=tkinter ^
  --nofollow-import-to=matplotlib ^
  --nofollow-import-to=IPython ^
  --nofollow-import-to=pytest ^
  --windows-console-mode=%CONSOLE% ^
  --windows-icon-from-ico=resources\icons\logo-icon.ico ^
  --company-name="Fice Company" ^
  --product-name="Fi.Net Module 3" ^
  --file-description="Fi.Net - децентрализованный мессенджер" ^
  --file-version=1.4.0.0 ^
  --product-version=1.4.0.0 ^
  --copyright="(c) 2026 Fice Company" ^
  --output-dir=dist ^
  --output-filename=FiNet ^
  main.py

if errorlevel 1 goto :fail

REM ---- 6. Привести имя папки к FiNet.dist -------------------------------------
if exist "dist\main.dist" (
    if exist "dist\FiNet.dist" rmdir /S /Q "dist\FiNet.dist"
    ren "dist\main.dist" "FiNet.dist"
)
set "BUILT_EXE=dist\FiNet.dist\FiNet.exe"
if not exist "%BUILT_EXE%" (
    echo [ОШИБКА] Не найден %BUILT_EXE%
    goto :fail
)

REM ---- 5b. Встроить манифест приложения ---------------------------------------
REM DPI Per-Monitor V2, asInvoker, longPathAware и Common Controls v6.
REM Это ресурс Windows, а не подпись: SmartScreen проверяет Authenticode.
set "APP_MANIFEST=packaging\windows\FiNet.manifest"
if not exist "%APP_MANIFEST%" (
    echo [ОШИБКА] Не найден манифест приложения: %APP_MANIFEST%
    goto :fail
)
echo Встраиваю манифест приложения...
"%PYTHON%" tools\embed_windows_manifest.py "%BUILT_EXE%" "%APP_MANIFEST%"
if errorlevel 1 (
    echo [ОШИБКА] Не удалось встроить манифест приложения.
    goto :fail
)

REM ---- 6b. Подписать манифест ДО самопроверки ----------------------------------
REM Собранный exe на старте проверяет подпись манифеста, поэтому подпись должна
REM стоять раньше шага 7. Без этого шага smoke всегда получал
REM "missing FiNet.manifest" и сборка не могла завершиться успешно.
set "DIST_DIR=dist\FiNet.dist"
REM Порядок важен: сначала путь по умолчанию (дерево, затем профиль), и только
REM потом явная переменная — иначе опечатка в FINET_MANIFEST_KEY молча
REM подменялась бы ключом из профиля.
set "SIGN_KEY=keys\manifest_signing.key"
if not exist "%SIGN_KEY%" if exist "%USERPROFILE%\.finet\manifest_signing.key" set "SIGN_KEY=%USERPROFILE%\.finet\manifest_signing.key"
if defined FINET_MANIFEST_KEY set "SIGN_KEY=%FINET_MANIFEST_KEY%"
if not exist "%SIGN_KEY%" (
    echo [ОШИБКА] Не найден ключ подписи: %SIGN_KEY%
    echo Задайте FINET_MANIFEST_KEY с путём к ключу Ed25519.
    goto :fail
)
echo Подписываю манифест...
REM Инструкция и лицензия лежат рядом с exe и входят в подписанный payload.
if exist "RELEASE_README.txt" copy /Y "RELEASE_README.txt" "%DIST_DIR%\README-RU.txt" >nul
if exist "LICENSE.md" copy /Y "LICENSE.md" "%DIST_DIR%\LICENSE.md" >nul
if exist "LICENSE.en.md" copy /Y "LICENSE.en.md" "%DIST_DIR%\LICENSE.en.md" >nul
if exist "LICENSE.es.md" copy /Y "LICENSE.es.md" "%DIST_DIR%\LICENSE.es.md" >nul
if not exist "%DIST_DIR%\README-RU.txt" (
    echo [ОШИБКА] Не удалось положить инструкцию в сборку.
    goto :fail
)
if not exist "%DIST_DIR%\LICENSE.md" (
    echo [ОШИБКА] Не удалось положить LICENSE.md в сборку.
    goto :fail
)
if exist "%DIST_DIR%\FiNet.manifest" del /Q "%DIST_DIR%\FiNet.manifest"
if exist "%DIST_DIR%\FiNet.manifest.sig" del /Q "%DIST_DIR%\FiNet.manifest.sig"
"%PYTHON%" tools\sign_release.py "%DIST_DIR%" --key "%SIGN_KEY%"
if errorlevel 1 (
    echo [ОШИБКА] Не удалось подписать манифест.
    goto :fail
)
"%PYTHON%" tools\verify_release.py "%DIST_DIR%"
if errorlevel 1 (
    echo [ОШИБКА] Подпись манифеста не прошла проверку.
    goto :fail
)

REM ---- 7. Самопроверка собранного exe -----------------------------------------
echo.
echo Проверяю собранный exe (FINET_SMOKE=1)...
set "FINET_SMOKE=1"
"%BUILT_EXE%"
set "SMOKE_RC=%ERRORLEVEL%"
set "FINET_SMOKE="
if not "%SMOKE_RC%"=="0" (
    echo.
    echo [ОШИБКА] exe не прошёл самопроверку. Подробности: dist\FiNet.dist\finet.log
    goto :fail
)

REM ---- 7b. Убрать рабочие папки, созданные самопроверкой ----------------------
REM При первом запуске exe создаёт рядом с собой users\ files\ temp\ data\
REM sounds\ banwords\ и finet.log. В релизе они не нужны: папки появятся
REM у пользователя при первом запуске, а sounds\banwords пересеются из
REM встроенной папки resources\.
for %%d in (users files temp data sounds banwords) do (
    if exist "dist\FiNet.dist\%%d" rmdir /S /Q "dist\FiNet.dist\%%d"
)
if exist "dist\FiNet.dist\finet.log" del /Q "dist\FiNet.dist\finet.log"

REM ---- 8. Разложить релиз в папку канала --------------------------------------
echo.
echo Копирую релиз в:
echo   %RELEASE_DIR%
if not exist "%RELEASE_DIR%" mkdir "%RELEASE_DIR%"
if exist "%RELEASE_DIR%\FiNet.dist" rmdir /S /Q "%RELEASE_DIR%\FiNet.dist"
xcopy /E /I /Y /Q "dist\FiNet.dist" "%RELEASE_DIR%\FiNet.dist" >nul
if errorlevel 1 (
    echo [ОШИБКА] Не удалось скопировать релиз.
    goto :fail
)

REM Инструкция и лицензия уже лежат внутри FiNet.dist (рядом с exe), поэтому
REM отдельная копия в корне релиза не нужна.

if defined MAKEZIP (
    set "ZIP=%RELEASE_DIR%\FiNet-1.4.0-FSS-win64.zip"
    echo Упаковываю в zip...
    if exist "!ZIP!" del "!ZIP!"
    powershell -NoProfile -Command "Compress-Archive -Path '%RELEASE_DIR%\FiNet.dist' -DestinationPath '!ZIP!' -Force"
    if errorlevel 1 (
        echo [ПРЕДУПРЕЖДЕНИЕ] zip не создан, но релиз готов.
    ) else (
        echo   !ZIP!
    )
)

echo.
echo ============================================================
echo   ГОТОВО
echo ============================================================
echo   Запускайте:  %RELEASE_DIR%\FiNet.dist\FiNet.exe
echo.
echo   Папки users\ и files\ создадутся рядом с exe при первом запуске.
echo   Если папка только для чтения, данные уйдут в %%APPDATA%%\Fi.Net
echo   (это будет видно в finet.log рядом с exe).
echo.
if not defined NOPAUSE pause
exit /b 0

:fail
echo.
echo [СБОЙ] Сборка не удалась. Смотрите сообщения выше.
if not defined NOPAUSE pause
exit /b 1
