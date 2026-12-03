@echo off
rem ============================================================
rem  Local Gallery - Windows launcher
rem  Start: double click, or run `start.bat` in cmd / PowerShell
rem  NOTE: this file is intentionally ASCII-only so it renders
rem        correctly under any console code page.
rem ============================================================
setlocal
cd /d "%~dp0"

echo.
echo  ============================================
echo    Local Gallery  -  starting...
echo  ============================================
echo.

rem ---- locate Python: py launcher first, then python on PATH ----
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo  [ERROR] Python not found.
    echo          Install Python 3.10+ from https://www.python.org/downloads/
    echo          and tick "Add python.exe to PATH" during setup.
    echo.
    pause
    exit /b 1
)

%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)"
if errorlevel 1 (
    echo  [ERROR] Python 3.10+ is required, current version:
    %PY% --version
    echo.
    pause
    exit /b 1
)

rem ---- first run: build category folders from catalog.json ----
if not exist "images" mkdir "images"
if not exist ".cache\.initialized" (
    echo  [1/2] First run - creating category folders from catalog.json ...
    %PY% scripts\init_folders.py
    if errorlevel 1 (
        echo  [ERROR] init_folders.py failed. Paste the error above if you need help.
        pause
        exit /b 1
    )
    if not exist ".cache" mkdir ".cache"
    echo ok> ".cache\.initialized"
) else (
    echo  [1/2] Category folders ready
)

rem ---- read port from config.json (fallback 8791) ----
set "PORT=8791"
for /f "usebackq delims=" %%A in (`%PY% -c "import json;print(json.load(open('config.json',encoding='utf-8')).get('port',8791))"`) do set "PORT=%%A"
echo  [2/2] Serving on http://127.0.0.1:%PORT%
echo.
echo  Press Ctrl+C to stop. Your browser will open in 2 seconds.
echo.

rem ---- open browser after the server has had time to bind ----
start "" cmd /c "timeout /t 2 >nul & start "" http://127.0.0.1:%PORT%"

%PY% server.py

echo.
echo  Server stopped.
pause
