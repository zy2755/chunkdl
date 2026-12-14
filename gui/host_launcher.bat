@echo off
setlocal
rem ==========================================================
rem  Native messaging host launcher for Xiaomu Downloader
rem  Edge starts this file when the extension asks for the host.
rem  Do not add any echo/print here: stdout is the message pipe.
rem ==========================================================
set "HOST=%~dp0host.py"

rem --- 1) pythonw from PATH ---
for %%P in (pythonw.exe) do if not "%%~$PATH:P"=="" (
    "%%~$PATH:P" "%~dp0host.py"
    exit /b
)

rem --- 2) known install locations ---
for %%D in ("C:/Python314" "C:/Python313" "C:/Python312" "D:/Python3.13.15" "%LOCALAPPDATA%\Programs\Python\Python313" "%LOCALAPPDATA%\Programs\Python\Python312" "%LOCALAPPDATA%\Programs\Python\Python311" "%LOCALAPPDATA%\Programs\Python\Python310") do (
    if exist "%%~D\pythonw.exe" (
        "%%~D\pythonw.exe" "%~dp0host.py"
        exit /b
    )
)

rem --- 3) last resort: console python (a window may flash) ---
for %%P in (python.exe) do if not "%%~$PATH:P"=="" (
    "%%~$PATH:P" "%~dp0host.py"
    exit /b
)
exit /b 3
