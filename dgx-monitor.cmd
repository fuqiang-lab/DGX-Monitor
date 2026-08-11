@echo off
setlocal
rem DGX Spark Monitor - Windows launcher (calls git-bash bash)

where bash >nul 2>nul
if %errorlevel%==0 (
  cd /d "%~dp0"
  bash -lc "exec ./dgx-monitor.sh %*"
) else (
  if exist "%ProgramFiles%\Git\bin\bash.exe" (
    cd /d "%~dp0"
    "%ProgramFiles%\Git\bin\bash.exe" -lc "exec ./dgx-monitor.sh %*"
  ) else (
    echo [ERROR] Git Bash not found. Install Git for Windows.
  )
)

echo.
echo Exit. Press any key to close.
pause >nul
endlocal
