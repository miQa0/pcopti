@echo off
REM ==========================================================
REM  PC Optimizer - build a single .exe with PyInstaller
REM  Result: dist\PCOptimizer.exe (always asks for UAC admin)
REM ==========================================================
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (set "PY=py -3") else (set "PY=python")

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating virtual environment...
    %PY% -m venv .venv || goto :error
)

echo [2/4] Installing dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :error

echo [3/4] Running tests...
".venv\Scripts\python.exe" -m unittest discover -s tests -v || goto :error

set "ICON_ARG="
if exist "assets\icon.ico" set "ICON_ARG=--icon assets\icon.ico"

echo [4/4] Building PCOptimizer.exe...
".venv\Scripts\python.exe" -m PyInstaller ^
    --noconfirm --clean ^
    --onefile ^
    --windowed ^
    --uac-admin ^
    --name PCOptimizer ^
    --collect-data customtkinter ^
    %ICON_ARG% ^
    main.py || goto :error

echo.
echo Done: %cd%\dist\PCOptimizer.exe
exit /b 0

:error
echo.
echo BUILD FAILED (code %errorlevel%)
exit /b 1
