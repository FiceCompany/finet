@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

REM ============================================================
REM   Fi.Net Kennet (M3) 1.4.0 (WSS) - protected release
REM   Native build (Nuitka + Zig/MSVC ABI), no Python source in dist.
REM ============================================================

set "BUILD_NAME=Fi.Net Kennet (M3) 1.4.0 (WSS)"
REM Kept free of parentheses: cmd.exe parses ')' inside variable expansions
REM unpredictably in some blocks, and the shipped file name need not repeat
REM the marketing name.
set "EXE_NAME=FiNet-1.4.0-WSS.exe"
set "RELEASE_ROOT=%~dp0..\Fi.Net Kennet (Module 3) 1.4.0 (WSS)"
set "PAYLOAD_DIR=%RELEASE_ROOT%\FiNet-1.4.0-WSS-win64"
set "PYTHON=C:\Python314\python.exe"
set "OUTDIR=%~dp0dist_wss_1.4.0"
set "DIST=%OUTDIR%\main.dist"
set "BUILT_EXE=%DIST%\FiNet.exe"

if not exist "%PYTHON%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python not found: %PYTHON%
        exit /b 1
    )
    set "PYTHON=python"
)

set "SIGN_KEY=keys\manifest_signing.key"
if not exist "%SIGN_KEY%" if exist "%USERPROFILE%\.finet\manifest_signing.key" set "SIGN_KEY=%USERPROFILE%\.finet\manifest_signing.key"
if defined FINET_MANIFEST_KEY set "SIGN_KEY=%FINET_MANIFEST_KEY%"
if not exist "%SIGN_KEY%" (
    echo [ERROR] Signing key not found: keys\manifest_signing.key or %USERPROFILE%\.finet\manifest_signing.key
    echo [ERROR] Generate it with: python tools\sign_release.py --generate-key "%USERPROFILE%\.finet\manifest_signing.key"
    echo [ERROR] or point FINET_MANIFEST_KEY at the existing key
    exit /b 1
)

"%PYTHON%" -c "import PyQt6, aiortc, av, sounddevice, webrtcvad, numpy, cryptography, soundcard, cv2"
if errorlevel 1 (
    echo [ERROR] Build dependencies are missing for %PYTHON%
    exit /b 1
)

"%PYTHON%" -c "import sys; from importlib.metadata import version; v = tuple(int(x) for x in version('nuitka').split('.')[:2]); sys.exit(0 if v >= (4, 2) else 1)"
if errorlevel 1 (
    echo [ERROR] Nuitka 4.2+ is required
    exit /b 1
)

set "SP="
"%PYTHON%" -c "import os,_sounddevice_data;print(os.path.dirname(os.path.dirname(_sounddevice_data.__file__)))" > _finet_sp.txt 2>nul
set /p SP=<_finet_sp.txt
del _finet_sp.txt >nul 2>&1
if not defined SP (
    echo [ERROR] _sounddevice_data PortAudio DLL not found
    exit /b 1
)

REM finet lives in src\; Nuitka needs it on PYTHONPATH for static analysis.
set "PYTHONPATH=%CD%\src"

REM Python 3.14 requires MSVC 14.3+ (or a compatible backend).  This machine's
REM Visual Studio 2026 install has no VC tools, and Nuitka refuses MinGW64 on
REM 3.13+, so use Nuitka's bundled Zig compiler (MSVC ABI).  It is downloaded
REM once into the Nuitka cache and keeps the build reproducible without
REM modifying the user's Visual Studio installation.
set "CC_BACKEND=--zig"
REM CI runners have a full MSVC toolchain; use it instead of downloading Zig.
if /I "%FINET_CC%"=="msvc" set "CC_BACKEND="

echo Building %BUILD_NAME%
echo   Python:  %PYTHON%
echo   Nuitka:  %PYTHON% -m nuitka
echo   Output:  %OUTDIR%
echo This can take 20-60 minutes.
echo.

"%PYTHON%" -m nuitka ^
  --standalone ^
  --remove-output ^
  --assume-yes-for-downloads ^
  %CC_BACKEND% ^
  --enable-plugin=pyqt6 ^
  --no-prefer-source-code ^
  --file-reference-choice=runtime ^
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
  --include-package-data=soundcard ^
  --include-data-dir="%SP%\av.libs=av.libs" ^
  --include-data-dir="%SP%\numpy.libs=numpy.libs" ^
  --include-data-dir=resources=resources ^
  --include-data-dir="%SP%\_sounddevice_data\portaudio-binaries=_sounddevice_data\portaudio-binaries" ^
  --python-flag=-OO ^
  --lto=auto ^
  --nofollow-import-to=tkinter ^
  --nofollow-import-to=matplotlib ^
  --nofollow-import-to=IPython ^
  --nofollow-import-to=pytest ^
  --windows-console-mode=attach ^
  --windows-icon-from-ico=resources\icons\logo-icon.ico ^
  --company-name="Fice Company" ^
  --product-name="%BUILD_NAME%" ^
  --file-description="Fi.Net Kennet - decentralized messenger" ^
  --file-version=1.4.0.0 ^
  --product-version=1.4.0.0 ^
  --copyright="(c) 2026 Fice Company" ^
  --output-dir="%OUTDIR%" ^
  --output-filename=FiNet ^
  main.py

if errorlevel 1 (
    echo [ERROR] Nuitka build failed
    exit /b 1
)
if not exist "%BUILT_EXE%" (
    echo [ERROR] Compiled executable not found: "%BUILT_EXE%"
    exit /b 1
)

REM The shipped executable carries the registered build name. The linker can
REM keep the freshly written file locked for a few seconds, so retry for up
REM to ~30 seconds instead of failing the whole build.
set "SHIPPED_EXE=%DIST%\%EXE_NAME%"
set "RENAME_OK="
for /L %%i in (1,1,15) do (
    "%PYTHON%" -c "import os,sys; os.replace(sys.argv[1], sys.argv[2])" "%BUILT_EXE%" "%SHIPPED_EXE%" >nul 2>&1
    if exist "%SHIPPED_EXE%" if not exist "%BUILT_EXE%" set "RENAME_OK=1"
    if defined RENAME_OK goto :exe_renamed
    "%PYTHON%" -c "import time; time.sleep(2)"
)
:exe_renamed
if not defined RENAME_OK (
    echo [ERROR] Could not rename the executable
    exit /b 1
)

REM -- Windows application manifest (DPI, UAC, long paths) --------------------
REM Windows reads this resource at process start.  It is not a signature and
REM does not affect SmartScreen; Authenticode below is what SmartScreen checks.
set "APP_MANIFEST=packaging\windows\FiNet.manifest"
if not exist "%APP_MANIFEST%" (
    echo [ERROR] Windows application manifest not found: "%APP_MANIFEST%"
    exit /b 1
)
echo Embedding the Windows application manifest...
"%PYTHON%" tools\embed_windows_manifest.py "%SHIPPED_EXE%" "%APP_MANIFEST%"
if errorlevel 1 (
    echo [ERROR] Could not embed the Windows application manifest
    exit /b 1
)

REM -- Authenticode signing (SmartScreen) ------------------------------------
REM SmartScreen trusts a SHA-256 Authenticode signature with a trusted
REM timestamp; an unsigned release always gets "Windows protected your PC".
REM Set FINET_WINDOWS_PFX + FINET_WINDOWS_PFX_PASSWORD for a .pfx file, or
REM FINET_WINDOWS_CERT_SHA1 for a certificate already in the user's store.
REM The signature must be applied BEFORE tools\sign_release.py, because that
REM manifest records the executable's hash.
set "SIGNTOOL="
for /f "delims=" %%i in ('where signtool 2^>nul') do if not defined SIGNTOOL set "SIGNTOOL=%%i"
if not defined SIGNTOOL (
    for /d %%d in ("%ProgramFiles(x86)%\Windows Kits\10\bin\10.*") do (
        if exist "%%d\x64\signtool.exe" set "SIGNTOOL=%%d\x64\signtool.exe"
    )
)
if not defined SIGNTOOL if exist "%ProgramFiles%\Windows Kits\10\bin\x64\signtool.exe" set "SIGNTOOL=%ProgramFiles%\Windows Kits\10\bin\x64\signtool.exe"
set "TIMESTAMP_URL=%FINET_TIMESTAMP_URL%"
if not defined TIMESTAMP_URL set "TIMESTAMP_URL=http://timestamp.digicert.com"

if defined FINET_WINDOWS_PFX (
    if not defined SIGNTOOL (
        echo [ERROR] signtool.exe not found; install the Windows SDK or unset FINET_WINDOWS_PFX
        exit /b 1
    )
    echo Signing %EXE_NAME% with Authenticode...
    if defined FINET_WINDOWS_PFX_PASSWORD (
        "%SIGNTOOL%" sign /fd SHA256 /f "%FINET_WINDOWS_PFX%" /p "%FINET_WINDOWS_PFX_PASSWORD%" /tr "%TIMESTAMP_URL%" /td SHA256 "%SHIPPED_EXE%"
    ) else (
        "%SIGNTOOL%" sign /fd SHA256 /f "%FINET_WINDOWS_PFX%" /tr "%TIMESTAMP_URL%" /td SHA256 "%SHIPPED_EXE%"
    )
    if errorlevel 1 (
        echo [ERROR] Authenticode signing failed
        exit /b 1
    )
    "%SIGNTOOL%" verify /pa /v "%SHIPPED_EXE%"
    if errorlevel 1 (
        echo [ERROR] Authenticode verification failed
        exit /b 1
    )
) else if defined FINET_WINDOWS_CERT_SHA1 (
    if not defined SIGNTOOL (
        echo [ERROR] signtool.exe not found; install the Windows SDK
        exit /b 1
    )
    echo Signing %EXE_NAME% with the certificate %FINET_WINDOWS_CERT_SHA1%...
    "%SIGNTOOL%" sign /fd SHA256 /sha1 "%FINET_WINDOWS_CERT_SHA1%" /tr "%TIMESTAMP_URL%" /td SHA256 "%SHIPPED_EXE%"
    if errorlevel 1 (
        echo [ERROR] Authenticode signing failed
        exit /b 1
    )
    "%SIGNTOOL%" verify /pa /v "%SHIPPED_EXE%"
    if errorlevel 1 (
        echo [ERROR] Authenticode verification failed
        exit /b 1
    )
) else (
    if /I "%FINET_REQUIRE_SIGNING%"=="1" (
        echo [ERROR] FINET_REQUIRE_SIGNING=1 but no Authenticode certificate is configured.
        echo [ERROR] Set FINET_WINDOWS_PFX or FINET_WINDOWS_CERT_SHA1.
        exit /b 1
    )
    echo [WARN] No Authenticode certificate configured.
    echo [WARN] SmartScreen will warn until the release is signed with a trusted certificate.
)

REM Ship the user guide and the licence inside the signed payload, next to the
REM executable the user actually launches.
if exist "RELEASE_README.txt" copy /Y "RELEASE_README.txt" "%DIST%\README-RU.txt" >nul
if exist "LICENSE.md" copy /Y "LICENSE.md" "%DIST%\LICENSE.md" >nul
if exist "LICENSE.en.md" copy /Y "LICENSE.en.md" "%DIST%\LICENSE.en.md" >nul
if exist "LICENSE.es.md" copy /Y "LICENSE.es.md" "%DIST%\LICENSE.es.md" >nul
if not exist "%DIST%\README-RU.txt" (
    echo [ERROR] Could not stage the user guide
    exit /b 1
)
if not exist "%DIST%\LICENSE.md" (
    echo [ERROR] Could not stage LICENSE.md
    exit /b 1
)

REM Sign the immutable payload before the smoke test, so smoke also proves
REM that the startup integrity check accepts this exact build.
if exist "%DIST%\FiNet.manifest" del /Q "%DIST%\FiNet.manifest"
if exist "%DIST%\FiNet.manifest.sig" del /Q "%DIST%\FiNet.manifest.sig"
"%PYTHON%" tools\sign_release.py "%DIST%" --key "%SIGN_KEY%"
if errorlevel 1 (
    echo [ERROR] Manifest signing failed
    exit /b 1
)
"%PYTHON%" tools\verify_release.py "%DIST%"
if errorlevel 1 (
    echo [ERROR] Manifest verification failed
    exit /b 1
)

REM Self-check: resources, Qt platform, voice stack, QThread signals,
REM manifest integrity and the per-profile instance marker.
echo.
echo Running packaged smoke test...
set "FINET_SMOKE=1"
"%SHIPPED_EXE%"
set "SMOKE_RC=%ERRORLEVEL%"
set "FINET_SMOKE="
if not "%SMOKE_RC%"=="0" (
    echo [ERROR] Packaged smoke test failed
    exit /b 1
)

REM First run creates working folders next to the exe; they belong to the user.
for %%d in (users files temp data sounds banwords) do (
    if exist "%DIST%\%%d" rmdir /S /Q "%DIST%\%%d"
)
if exist "%DIST%\finet.log" del /Q "%DIST%\finet.log"
if exist "%DIST%\finet-crash.log" del /Q "%DIST%\finet-crash.log"
if exist "%DIST%\finet-integrity.log" del /Q "%DIST%\finet-integrity.log"
if exist "%DIST%\.finet-instance.lock" del /Q "%DIST%\.finet-instance.lock"

echo.
echo Copying release to:
echo   %PAYLOAD_DIR%
if not exist "%RELEASE_ROOT%" mkdir "%RELEASE_ROOT%"
if not exist "%PAYLOAD_DIR%" mkdir "%PAYLOAD_DIR%"
if exist "%PAYLOAD_DIR%\FiNet.dist" rmdir /S /Q "%PAYLOAD_DIR%\FiNet.dist"
xcopy /E /I /Y /Q "%DIST%" "%PAYLOAD_DIR%\FiNet.dist" >nul
if errorlevel 1 (
    echo [ERROR] Could not copy the release
    exit /b 1
)

echo.
echo ============================================================
echo   DONE: %BUILD_NAME%
echo ============================================================
echo   %PAYLOAD_DIR%\FiNet.dist\%EXE_NAME%
echo.
exit /b 0
