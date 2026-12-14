@echo off
setlocal EnableExtensions
rem ===========================================================
rem  WorkBuddy tray panel - launcher
rem
rem  Looks for the panel in this order:
rem    1. WorkBuddyTray.exe next to this script - the portable
rem       package as shipped (the exe travels inside the zip);
rem    2. dist\WorkBuddyTray.exe                - a local build;
rem    3. release\tray\tray_app.py + pythonw    - the source tree.
rem
rem  The exe is a thin shell: it starts the gateway with the
rem  python\ runtime that already sits beside it.
rem
rem  Usage: double-click, or  start-wb-tray.bat [--tray]
rem
rem  ASCII-only on purpose: .bat files are parsed using the
rem  console code page, so non-ASCII text breaks the parser.
rem
rem  NOTE: this script puts no %VAR% inside an if( ... ) block,
rem  because a path containing ( or ) breaks the cmd.exe parser.
rem  All checks use if/errorlevel/goto instead.
rem ===========================================================

set "HERE=%~dp0"

set "EXE=%HERE%WorkBuddyTray.exe"
if exist "%EXE%" goto run_exe

set "EXE=%HERE%dist\WorkBuddyTray.exe"
if exist "%EXE%" goto run_exe

set "APP=%HERE%release\tray\tray_app.py"
if not exist "%APP%" goto no_panel
if exist "%HERE%python\pythonw.exe" goto pyw_bundled
if exist "%HERE%.venv\Scripts\pythonw.exe" goto pyw_venv
pythonw --version >nul 2>nul
if not errorlevel 1 goto pyw_path
pyw --version >nul 2>nul
if not errorlevel 1 goto pyw_path_pyw
goto no_pythonw

:run_exe
start "" "%EXE%" %*
exit /b 0

:pyw_bundled
set "PYW=%HERE%python\pythonw.exe"
goto run_script

:pyw_venv
set "PYW=%HERE%.venv\Scripts\pythonw.exe"
goto run_script

:pyw_path
set "PYW=pythonw"
goto run_script

:pyw_path_pyw
set "PYW=pyw"
goto run_script

:run_script
start "" "%PYW%" "%APP%" %*
exit /b 0

:no_panel
echo [ERROR] WorkBuddyTray.exe was not found next to this script.
echo.
echo   Download WorkBuddyTray.exe from the GitHub release page and
echo   put it in this folder, then double-click this file again:
echo.
echo       %HERE%
echo.
echo   The exe is a thin shell - it starts the gateway with the
echo   python\ runtime that already sits beside it.
echo.
pause
exit /b 1

:no_pythonw
echo [ERROR] release\tray\tray_app.py is here, but no pythonw.exe
echo         could be found to run it.
echo.
echo   Either install Python 3.9+ with the tkinter component, or
echo   download WorkBuddyTray.exe into this folder instead.
echo.
pause
exit /b 1
