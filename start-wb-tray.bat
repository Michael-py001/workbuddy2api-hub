@echo off
setlocal EnableExtensions
rem ===========================================================
rem  WorkBuddy tray panel - dev launcher (no exe yet)
rem
rem  Prefer WorkBuddyTray.exe when it exists; otherwise start
rem  the Python version in release\tray with pythonw so no
rem  console window appears.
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
set "EXE=%HERE%dist\WorkBuddyTray.exe"
set "APP=%HERE%release\tray\tray_app.py"

if not exist "%APP%" goto no_app
if not exist "%EXE%" goto find_pythonw

start "" "%EXE%" %*
exit /b 0

:find_pythonw
if exist "%HERE%python\pythonw.exe" goto pyw_bundled
if exist "%HERE%.venv\Scripts\pythonw.exe" goto pyw_venv
pythonw --version >nul 2>nul
if not errorlevel 1 goto pyw_path
pyw --version >nul 2>nul
if not errorlevel 1 goto pyw_path_pyw
goto no_pythonw

:pyw_bundled
set "PYW=%HERE%python\pythonw.exe"
goto run

:pyw_venv
set "PYW=%HERE%.venv\Scripts\pythonw.exe"
goto run

:pyw_path
set "PYW=pythonw"
goto run

:pyw_path_pyw
set "PYW=pyw"
goto run

:run
start "" "%PYW%" "%APP%" %*
exit /b 0

:no_pythonw
echo [ERROR] Neither dist\WorkBuddyTray.exe nor a pythonw.exe was found.
echo.
echo   Build the exe:   python release\tray\build.py
echo   Or install Python 3.9+ with the tkinter component.
echo.
pause
exit /b 1

:no_app
echo [ERROR] release\tray\tray_app.py not found next to this script.
echo         expected: %APP%
echo.
pause
exit /b 1
