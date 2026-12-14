@echo off
setlocal
rem ============================================================
rem  Xiaomu Downloader  -  double click this file to start
rem  You can also drag a download link onto this file.
rem
rem  Every candidate is checked with "import tkinter" first.
rem  Reason: the first pythonw on PATH may be a stripped build
rem  (no tkinter). Launching the GUI with it dies silently and
rem  looks like "nothing happened".
rem ============================================================
set "APP=%~dp0gui\app.py"
if not exist "%APP%" goto nofile

rem --- 1) pythonw from PATH (no console window) ---
for %%P in (pythonw.exe) do if not "%%~$PATH:P"=="" (
    "%%~$PATH:P" -c "import tkinter" >nul 2>nul
    if not errorlevel 1 (
        start "" "%%~$PATH:P" "%APP%" %*
        exit /b 0
    )
)

rem --- 2) known install locations ---
for %%D in ("C:/Python314" "C:/Python313" "C:/Python312" "C:/Python311" "D:/Python3.13.15" "%LOCALAPPDATA%\Programs\Python\Python313" "%LOCALAPPDATA%\Programs\Python\Python312" "%LOCALAPPDATA%\Programs\Python\Python311" "%LOCALAPPDATA%\Programs\Python\Python310") do (
    if exist "%%~D\pythonw.exe" (
        "%%~D\pythonw.exe" -c "import tkinter" >nul 2>nul
        if not errorlevel 1 (
            start "" "%%~D\pythonw.exe" "%APP%" %*
            exit /b 0
        )
    )
)

rem --- 3) last resort: python.exe in PATH, console visible for errors ---
for %%P in (python.exe) do if not "%%~$PATH:P"=="" (
    "%%~$PATH:P" -c "import tkinter" >nul 2>nul
    if not errorlevel 1 (
        "%%~$PATH:P" "%APP%" %*
        exit /b 0
    )
)

echo [ERROR] No Python with tkinter found.
echo Install Python 3.10+ from python.org (keep "tcl/tk" checked), then retry.
pause
exit /b 2

:nofile
echo [ERROR] gui\app.py is missing next to this launcher.
pause
exit /b 1
