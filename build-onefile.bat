@echo off
setlocal enabledelayedexpansion
title UUI-Python — Nuitka Windows Build Script

set "SCRIPT_DIR=%~dp0"
set "SOURCE=%SCRIPT_DIR%uui_py.py"

if not exist "!SOURCE!" (
    echo ERROR: uui_py.py not found in !SCRIPT_DIR!
    pause
    exit /b 1
)

:: ── Add build folder to Defender exclusions ──────────────────────────────────
:: Defender sometimes briefly locks the output exe while Nuitka is embedding
:: icon/version resources, causing a harmless retry. Adding an exclusion for
:: the script directory prevents the lock. Silently ignored if Defender isn't
:: running or the user lacks permission.
PowerShell -Command "Add-MpPreference -ExclusionPath '%SCRIPT_DIR%' -ErrorAction SilentlyContinue" >nul 2>nul

:: ── Verify Python 3.12 ─────────────────────────────────────────────────────────
py -3.12 -c "import sys" >nul 2>nul
if %errorlevel% neq 0 (
    echo ERROR: Python 3.12 not found via the `py` launcher. Install it and try again.
    pause
    exit /b 1
)

:: ── Read VERSION out of uui_py.py (single source of truth) ───────────────────
:: so the exe's filename can never drift out of sync with the version the
:: running app reports in its title bar / bottom status line.
set "VERPY=%TEMP%\_uui_ver_%RANDOM%.py"
(
echo import sys
echo lines = [l for l in open(sys.argv[1], encoding='utf-8'^) if l.strip(^).startswith('VERSION'^)]
echo ver = lines[0].split(chr(34^)^)[1] if lines else ''
echo print(ver^)
) > "%VERPY%"
set "APP_VER="
for /f "usebackq delims=" %%V in (`py -3.12 "%VERPY%" "!SOURCE!"`) do set "APP_VER=%%V"
del "%VERPY%" >nul 2>nul
if "!APP_VER!"=="" (
    echo ERROR: could not read VERSION from !SOURCE!
    pause
    exit /b 1
)
echo Detected VERSION: !APP_VER!
set "OUTPUT_EXE=uui_py-!APP_VER!.exe"

:: ── Install/upgrade Nuitka silently ───────────────────────────────────────────
py -3.12 -m pip install --quiet --upgrade nuitka ordered-set zstandard >nul 2>nul

:: ── Check tkinter ─────────────────────────────────────────────────────────────
py -3.12 -c "import tkinter" >nul 2>nul
if %errorlevel% neq 0 (
    echo ERROR: tkinter missing from this Python installation.
    pause
    exit /b 1
)

:: ── Assemble data file flags ──────────────────────────────────────────────────
:: All existence checks use single-line if (no parenthetical block) so that
:: parens in %SCRIPT_DIR% (e.g. "Downloads\uui-py (1)\") never prematurely
:: close a block. Inside multi-line blocks, !SCRIPT_DIR! (delayed expansion)
:: is used for the same reason — it fires after block parsing. This also
:: applies to the "if exist" CONDITION line itself whenever that line is the
:: one opening a multi-line ( ... ) block: %SCRIPT_DIR% expands immediately,
:: before cmd finishes matching that block's parens, so any "(" / ")" in the
:: path (e.g. "New folder (3)") can desync the block and throw "was
:: unexpected at this time." !SCRIPT_DIR! defers expansion until after
:: parsing, so it's safe there too.
set "DATA_FLAGS="

if exist "!SCRIPT_DIR!distros.json" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!distros.json=distros.json"
) else (
    echo ERROR: distros.json not found - the app has no distro catalog without it.
    pause
    exit /b 1
)

if exist "!SCRIPT_DIR!iso_sources.json" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!iso_sources.json=iso_sources.json"
) else echo WARNING: iso_sources.json not found - the Download ISO button will never appear for any distro.

if exist "!SCRIPT_DIR!UUI-Copying.txt" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!UUI-Copying.txt=UUI-Copying.txt"
)

if exist "!SCRIPT_DIR!images\usb-logo-nsis.png" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!images\usb-logo-nsis.png=images/usb-logo-nsis.png"
) else echo WARNING: images\usb-logo-nsis.png not found - the header logo will fall back to text.

if exist "!SCRIPT_DIR!images\uui.ico" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!images\uui.ico=images/uui.ico"
) else echo WARNING: images\uui.ico not found - the window icon will fall back to the default Tk icon.

:: uui.png is the Linux build's icon equivalent - uui_py.py's
:: _set_window_icon() uses it as the iconphoto() fallback wherever
:: iconbitmap()+.ico doesn't apply. Optional/non-fatal like uui.ico above,
:: since Windows already has the .ico as its primary icon source.
if exist "!SCRIPT_DIR!images\uui.png" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!images\uui.png=images/uui.png"
) else echo WARNING: images\uui.png not found - iconphoto() fallback will have nothing to load.

:: ── UUI4Windows\ - all Windows-only payload lives here (see
:: drives.py's TOOLS_DIR and prepare.py's WIN_ASSETS_DIR).
:: AutoUnattend.xml sits at UUI4Windows\ root;
:: tools\ (mke2fs.exe, persistence zips, ventoy-*-windows.zip,
:: tools\wimlib\) is one level down.
:: ── Shared UUI payload: UUI4Linux\UUIFILES\ (theme, ventoy.json, UUI\ skeleton) ──
:: Used by BOTH the Linux and Windows builds, so there is one copy of the theme and no theme.7z.
:: --include-raw-dir is used (like tools\ below) so nothing is silently filtered out.
if exist "!SCRIPT_DIR!UUI4Linux\UUIFILES\ventoy\theme\UUI\theme.txt" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-raw-dir=!SCRIPT_DIR!UUI4Linux\UUIFILES=UUI4Linux/UUIFILES"
) else echo WARNING: UUI4Linux\UUIFILES\ventoy\theme\UUI\theme.txt not found - Prepare Drive will skip the UUI Ventoy theme.
if not exist "!SCRIPT_DIR!UUI4Linux\UUIFILES\ventoy\ventoy.json" echo WARNING: UUI4Linux\UUIFILES\ventoy\ventoy.json not found - Prepare Drive will skip deploying the default ventoy.json.

:: Both files below are read straight from WIN_ASSETS_DIR at runtime, only
:: reached when the user selects a Windows-On-VHD category distro
:: (currently "Windows X-Lite"/"Phoenix LiteOS" - distros.is_windows_on_vhd()).
:: Missing either one doesn't crash the app, but does mean that specific
:: install path fails at runtime instead of at build time, so both warn
:: loudly rather than erroring the build.
if exist "!SCRIPT_DIR!UUI4Windows\AutoUnattend.xml" (
    set DATA_FLAGS=!DATA_FLAGS! "--include-data-files=!SCRIPT_DIR!UUI4Windows\AutoUnattend.xml=UUI4Windows/AutoUnattend.xml"
) else echo WARNING: UUI4Windows\AutoUnattend.xml not found - Windows-To-Go installs will fail at the unattend-copy step.

:: NOTE: --include-data-dir silently drops .exe/.dll/.zip files from a directory
:: tree (Nuitka treats them as "data", not data, and ignores them with no
:: warning). UUI4Windows\tools\ contains mke2fs.exe, the Ventoy/persistence
:: zips, and tools\wimlib\ (wimlib-imagex.exe + libwim-15.dll - the DISM
:: fallback for Windows-To-Go, see wintogo.py's _wimlib_path()), so
:: --include-raw-dir is used instead, which copies byte-for-byte with no
:: filtering, recursing into wimlib\ automatically.
if exist "!SCRIPT_DIR!UUI4Windows\tools" (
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
if exist "!SCRIPT_DIR!fetch_ventoy.py" (
    echo Checking for the latest Ventoy...
    py -3.12 "!SCRIPT_DIR!fetch_ventoy.py" --windows
) else echo WARNING: fetch_ventoy.py not found - using whatever Ventoy zip is already in UUI4Windows\tools.
set "VENTOY_ZIP_FOUND="
set "VENTOY_ZIP_COUNT=0"
:: Ventoy's own, unmodified ventoy-<version>-windows.zip is used as-is - to
:: update Ventoy just drop the new official zip into UUI4Windows\tools\.
:: The app picks the highest version at runtime.
if exist "!SCRIPT_DIR!UUI4Windows\tools" (
    for /f "delims=" %%Z in ('dir /b "!SCRIPT_DIR!UUI4Windows\tools\ventoy-*-windows.zip" 2^>nul') do (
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

:: NOTE: deliberately NOT passing --onefile-tempdir-spec below - a fixed
:: cache dir can silently keep serving an old bundled Ventoy zip after a
:: rebuild. Omitting it means Nuitka extracts to a fresh per-process temp
:: dir every launch instead, self-contained and cleaned up automatically
:: on exit, at the cost of a small extraction step each run.

:: ── Build ─────────────────────────────────────────────────────────────────────
echo Building %OUTPUT_EXE% ...
cd /d "!SCRIPT_DIR!"
if exist "%OUTPUT_EXE%" del "%OUTPUT_EXE%"

set "ICON_FLAG="
if exist "!SCRIPT_DIR!images\uui.ico" set "ICON_FLAG=found"
if defined ICON_FLAG (
    set ICON_FLAG="--windows-icon-from-ico=!SCRIPT_DIR!images\uui.ico"
    echo Using icon: !SCRIPT_DIR!images\uui.ico
) else (
    echo WARNING: images\uui.ico not found - exe will use the generic Windows icon.
)

:: --lto=no: link-time optimization makes the build slower for no difference
:: you'd notice in a GUI app.
py -3.12 -m nuitka ^
    --onefile ^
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
    "!SOURCE!"

if exist "%OUTPUT_EXE%" (
    echo.
    echo Done: %CD%\%OUTPUT_EXE%
    echo Run as Administrator or it will prompt for UAC elevation automatically.
    echo.
    echo Tip: if you ever suspect files are missing from the bundle again, rerun
    echo this script's nuitka command with --mode=standalone instead of --onefile,
    echo then compare the resulting uui_py.dist\UUI4Windows folder file-for-file
    echo against the source UUI4Windows folder before switching back to --onefile.
    echo.
    for %%F in ("%OUTPUT_EXE%") do set "EXE_SIZE=%%~zF"
    echo Size: !EXE_SIZE! bytes ^(already zstandard-compressed internally by Nuitka's --onefile^)
) else (
    echo.
    echo ERROR: Build failed - %OUTPUT_EXE% was not created.
)
pause
endlocal
