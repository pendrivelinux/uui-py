@echo off
setlocal enabledelayedexpansion
title UUI-Python — Nuitka Windows Standalone (debug) Build Script
:: Same as build-onefile.bat but produces a folder (uui_py.dist\) instead of
:: a single exe - useful for verifying every data file actually landed where
:: uui_engine expects it before trusting a --onefile build. See the "Tip" at
:: the end of build-onefile.bat.

set "SCRIPT_DIR=%~dp0"
set "SOURCE=%SCRIPT_DIR%uui_py.py"

if not exist "%SOURCE%" (
    echo ERROR: uui_py.py not found in %SCRIPT_DIR%
    pause
    exit /b 1
)

PowerShell -Command "Add-MpPreference -ExclusionPath '%SCRIPT_DIR%' -ErrorAction SilentlyContinue" >nul 2>nul

py -3.12 -c "import sys" >nul 2>nul
if %errorlevel% neq 0 (
    echo ERROR: Python 3.12 not found via the `py` launcher. Install it and try again.
    pause
    exit /b 1
)

set "VERPY=%TEMP%\_uui_ver_%RANDOM%.py"
(
echo import sys
echo lines = [l for l in open(sys.argv[1], encoding='utf-8'^) if l.strip(^).startswith('VERSION'^)]
echo ver = lines[0].split(chr(34^)^)[1] if lines else ''
echo print(ver^)
) > "%VERPY%"
set "APP_VER="
for /f "usebackq delims=" %%V in (`py -3.12 "%VERPY%" "%SOURCE%"`) do set "APP_VER=%%V"
del "%VERPY%" >nul 2>nul
if "!APP_VER!"=="" (
    echo ERROR: could not read VERSION from %SOURCE%
    pause
    exit /b 1
)
echo Detected VERSION: !APP_VER!
set "OUTPUT_EXE=uui_py-!APP_VER!.exe"

py -3.12 -m pip install --quiet --upgrade nuitka ordered-set zstandard >nul 2>nul

py -3.12 -c "import tkinter" >nul 2>nul
if %errorlevel% neq 0 (
    echo ERROR: tkinter missing from this Python installation.
    pause
    exit /b 1
)

set "DATA_FLAGS="

if exist "%SCRIPT_DIR%distros.json" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!distros.json=distros.json"
) else (
    echo ERROR: distros.json not found - the app has no distro catalog without it.
    pause
    exit /b 1
)

if exist "%SCRIPT_DIR%iso_sources.json" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!iso_sources.json=iso_sources.json"
) else echo WARNING: iso_sources.json not found - the Download ISO button will never appear for any distro.

if exist "%SCRIPT_DIR%UUI-Copying.txt" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!UUI-Copying.txt=UUI-Copying.txt"
)

if exist "%SCRIPT_DIR%images\usb-logo-nsis.png" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!images\usb-logo-nsis.png=images/usb-logo-nsis.png"
) else echo WARNING: images\usb-logo-nsis.png not found - the header logo will fall back to text.

if exist "%SCRIPT_DIR%images\uui.ico" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!images\uui.ico=images/uui.ico"
) else echo WARNING: images\uui.ico not found - the window icon will fall back to the default Tk icon.

:: ── UUI4Windows\ - all Windows-only payload lives here. See
:: build-onefile.bat's matching comment block for the full rationale.
:: ── Shared UUI payload: UUI4Linux\UUIFILES\ (theme, ventoy.json, UUI\ skeleton) ──
:: Used by BOTH the Linux and Windows builds, so there is one copy of the theme and no theme.7z.
:: --include-raw-dir is used (like tools\ below) so nothing is silently filtered out.
if exist "!SCRIPT_DIR!UUI4Linux\UUIFILES\ventoy\theme\UUI\theme.txt" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-raw-dir=!SCRIPT_DIR!UUI4Linux\UUIFILES=UUI4Linux/UUIFILES"
) else echo WARNING: UUI4Linux\UUIFILES\ventoy\theme\UUI\theme.txt not found - Prepare Drive will skip the UUI Ventoy theme.
if not exist "!SCRIPT_DIR!UUI4Linux\UUIFILES\ventoy\ventoy.json" echo WARNING: UUI4Linux\UUIFILES\ventoy\ventoy.json not found - Prepare Drive will skip deploying the default ventoy.json.

if exist "%SCRIPT_DIR%UUI4Windows\AutoUnattend.xml" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!UUI4Windows\AutoUnattend.xml=UUI4Windows/AutoUnattend.xml"
) else echo WARNING: UUI4Windows\AutoUnattend.xml not found - Windows-To-Go installs will fail at the unattend-copy step.

if exist "%SCRIPT_DIR%UUI4Windows\tools" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-raw-dir=!SCRIPT_DIR!UUI4Windows\tools=UUI4Windows/tools"
) else (
    echo ERROR: UUI4Windows\tools folder not found - Prepare Drive and persistence creation cannot work without it.
    pause
    exit /b 1
)

if not exist "%SCRIPT_DIR%UUI4Windows\tools\mke2fs.exe" echo WARNING: UUI4Windows\tools\mke2fs.exe not found - persistence files will not be ext4-formatted.
if not exist "%SCRIPT_DIR%UUI4Windows\tools\wimlib\wimlib-imagex.exe" echo WARNING: UUI4Windows\tools\wimlib\wimlib-imagex.exe not found - Windows-To-Go will fail on any Windows edition without Dism.exe.
:: Download the latest official Ventoy (ventoy-<ver>-windows.zip) into UUI4Windows\tools\
:: and drop older ones. Needs internet; offline it keeps what is already there.
:: Set UUI_SKIP_VENTOY_FETCH=1 to skip (e.g. to pin a specific version by hand).
if exist "%SCRIPT_DIR%fetch_ventoy.py" (
    echo Checking for the latest Ventoy...
    py -3.12 "%SCRIPT_DIR%fetch_ventoy.py" --windows
) else echo WARNING: fetch_ventoy.py not found - using whatever Ventoy zip is already in UUI4Windows\tools.
set "VENTOY_ZIP_FOUND="
set "VENTOY_ZIP_COUNT=0"
:: Ventoy's own, unmodified ventoy-<version>-windows.zip is used as-is - to
:: update Ventoy just drop the new official zip into UUI4Windows\tools\.
:: The app picks the highest version at runtime.
if exist "%SCRIPT_DIR%UUI4Windows\tools" (
    for /f "delims=" %%Z in ('dir /b "%SCRIPT_DIR%UUI4Windows\tools\ventoy-*-windows.zip" 2^>nul') do (
        set /a VENTOY_ZIP_COUNT+=1
        if defined VENTOY_ZIP_FOUND (set "VENTOY_ZIP_FOUND=!VENTOY_ZIP_FOUND! %%Z") else set "VENTOY_ZIP_FOUND=%%Z"
    )
)
if not defined VENTOY_ZIP_FOUND (
    echo WARNING: No UUI4Windows\tools\ventoy-*-windows.zip found - Prepare/Update Drive will fail at runtime.
) else (
    echo Found Windows Ventoy zip: !VENTOY_ZIP_FOUND!
    if !VENTOY_ZIP_COUNT! GTR 1 echo WARNING: more than one Ventoy zip is in UUI4Windows\tools - the app uses the highest version. Delete the older ones to shrink the exe.
)

echo Building %OUTPUT_EXE% (standalone folder) ...
cd /d "%SCRIPT_DIR%"

set "ICON_FLAG="
if exist "%SCRIPT_DIR%images\uui.ico" set "ICON_FLAG=found"
if defined ICON_FLAG (
    set ICON_FLAG="--windows-icon-from-ico=!SCRIPT_DIR!images\uui.ico"
    echo Using icon: !SCRIPT_DIR!images\uui.ico
) else (
    echo WARNING: images\uui.ico not found - exe will use the generic Windows icon.
)

:: --lto=no: link-time optimization makes the build slower for no difference
:: you'd notice in a GUI app.
py -3.12 -m nuitka ^
    --standalone ^
    --lto=no ^
    --enable-plugin=tk-inter ^
    --windows-console-mode=disable ^
    --windows-uac-admin ^
    --windows-product-name="UUI-Python" ^
    --windows-company-name="pendrivelinux.com" ^
    --windows-product-version="!APP_VER!" ^
    --windows-file-version="!APP_VER!" ^
    --windows-file-description="Universal USB Installer - Python" ^
    !ICON_FLAG! ^
    --output-filename="%OUTPUT_EXE%" ^
    --assume-yes-for-downloads ^
    --show-progress ^
    --remove-output ^
    !DATA_FLAGS! ^
    "%SOURCE%"

if exist "uui_py.dist\%OUTPUT_EXE%" (
    echo.
    echo Done: %CD%\uui_py.dist\%OUTPUT_EXE%
    echo Compare uui_py.dist\UUI4Windows\ against the source UUI4Windows\ folder
    echo ^(e.g. a recursive dir /s /b or a diff tool^) to confirm nothing was
    echo silently dropped, then switch back to build-onefile.bat once confirmed.
    echo.
    echo Compressing the whole folder for sharing ...
    set "ZIP_NAME=uui_py-!APP_VER!-windows-standalone.zip"
    if exist "!ZIP_NAME!" del "!ZIP_NAME!"
    PowerShell -Command "Compress-Archive -Path '%CD%\uui_py.dist\*' -DestinationPath '%CD%\!ZIP_NAME!' -CompressionLevel Optimal"
    if exist "!ZIP_NAME!" (
        for %%F in ("!ZIP_NAME!") do set "ZIP_SIZE=%%~zF"
        echo Done: %CD%\!ZIP_NAME!  (!ZIP_SIZE! bytes^)
        echo Share the .zip, not the raw uui_py.dist\ folder - this is a
        echo debug/verification build, not the one to actually distribute; once
        echo you've confirmed nothing's missing, share build-onefile.bat's much
        echo smaller single-exe .zip instead.
    ) else (
        echo WARNING: Compress-Archive failed - share the uui_py.dist\ folder directly instead.
    )
) else (
    echo.
    echo ERROR: Build failed - uui_py.dist\%OUTPUT_EXE% was not created.
)
pause
endlocal
