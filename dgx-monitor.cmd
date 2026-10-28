@echo off
setlocal
rem DGX Spark Monitor - Windows launcher (calls git-bash bash)
rem
rem Exit code must be passed through: this .cmd is also a non-interactive
rem entry (start-bg / stop / status) and callers (scripts, CI, acceptance.py)
rem rely on it. The old trailing "pause" reset errorlevel to 0, so every
rem failure looked like success.
rem
rem NOTE: keep this file ASCII-only and CRLF - cmd.exe garbles UTF-8 Chinese
rem comments on a GBK console, and LF-only files break label parsing.

set "RC=0"
where bash >nul 2>nul
if not errorlevel 1 goto use_path_bash
if exist "%ProgramFiles%\Git\bin\bash.exe" goto use_full_bash
echo [ERROR] Git Bash not found. Install Git for Windows.
set "RC=127"
goto after_run

:use_path_bash
cd /d "%~dp0"
bash -lc "exec ./dgx-monitor.sh %*"
set "RC=%errorlevel%"
goto after_run

:use_full_bash
cd /d "%~dp0"
"%ProgramFiles%\Git\bin\bash.exe" -lc "exec ./dgx-monitor.sh %*"
set "RC=%errorlevel%"

:after_run
rem Only pause on double-click (no args); script/CI calls must not block.
if "%~1"=="" (
  echo.
  echo Exit. Press any key to close.
  pause >nul
)
endlocal & exit /b %RC%
