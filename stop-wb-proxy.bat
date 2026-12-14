@echo off
setlocal EnableExtensions
rem ===========================================================
rem  WorkBuddy proxy - stop / quit
rem
rem  Stops every wb_proxy.py instance AND every console_tail.py
rem  log viewer on this machine (from any folder). The proxy is
rem  normally headless (pythonw, no window), so closing a window
rem  never stops it - this script is the way to actually quit it.
rem
rem  Usage: double-click, or  stop-wb-proxy.bat
rem
rem  ASCII-only on purpose: .bat files are parsed using the
rem  console code page, so non-ASCII text breaks the parser.
rem
rem  NOTE: this script puts no %VAR% inside an if( ... ) block,
rem  because a path containing ( or ) breaks the cmd.exe parser.
rem  All checks use if/errorlevel/goto instead.
rem ===========================================================

echo Stopping WorkBuddy proxy and log viewer ...
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.Name -in @('python.exe','pythonw.exe') -and ($_.CommandLine -like '*wb_proxy.py*' -or $_.CommandLine -like '*console_tail.py*') }; if ($p) { $p | ForEach-Object { Write-Host ('  stopping: PID ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Start-Sleep -Seconds 1; if (Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.Name -in @('python.exe','pythonw.exe') -and ($_.CommandLine -like '*wb_proxy.py*' -or $_.CommandLine -like '*console_tail.py*') }) { Write-Host '  [WARN] some processes survived; they may still hold the port.' } else { Write-Host '  all stopped.' } } else { Write-Host '  no running instance.' }"

echo.
pause
