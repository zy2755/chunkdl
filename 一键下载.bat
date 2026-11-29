@echo off
chcp 936 >nul 2>nul
setlocal
title 一键下载

set "DL=%~dp0chunkdl.py"
set "OUTDIR=%~dp0downloads"

if not exist "%DL%" goto :nodl
if not exist "%OUTDIR%" mkdir "%OUTDIR%"

REM ---------- 找可用的 Python（3.7 以上就够，有 dataclasses 即可） ----------
REM ---------- 注意：注释里不要写尖括号，cmd 会把它当重定向 ----------
set "PY="
python -c "import dataclasses" >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY goto :trypy
goto :havepy

:trypy
py -3 -c "import dataclasses" >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if not defined PY goto :nopython

:havepy

REM 用法一：把链接拖到这个文件上。
REM 必须用 goto 而不是 if (...)：没有参数时 %~1 展开为空，
REM 引号会对消成 if not ==""，cmd 直接把整段解析崩掉（踩过）。
if "%~1"=="" goto :interactive

echo.
echo 开始下载：%~1
echo 保存到  ：%OUTDIR%
echo.
%PY% "%DL%" "%~1" -o "%OUTDIR%" -t 8
echo.
pause
exit /b

REM 用法二：双击打开，手动粘贴
:interactive
echo ============================================================
echo    一键下载  -  断点续传 + 多线程
echo ============================================================
echo.
echo   保存目录：%OUTDIR%
echo   小技巧：也可以把下载链接直接拖到这个 bat 的图标上，一步开下。
echo   中断了不要紧：下次用同样的链接会自动接着下。
echo.
set /p URL=  请粘贴下载链接（输入 Q 退出）：

if /i "%URL%"=="Q" exit /b
if "%URL%"=="" exit /b

echo.
set /p TH=  线程数（直接回车 = 8）：
if "%TH%"=="" set "TH=8"

echo.
echo  开始下载...
echo.
%PY% "%DL%" "%URL%" -o "%OUTDIR%" -t %TH%

echo.
echo  下载结束，文件在：%OUTDIR%
echo.

:bye
pause
exit /b


:nodl
echo.
echo  [错误] 这个文件夹里缺少 chunkdl.py
echo         请把 chunkdl.py 和本文件放在同一个文件夹里再用。
echo.
pause
exit /b 1


:nopython
cls
echo ============================================================
echo    没有找到 Python
echo ============================================================
echo.
echo   这个小工具要靠 Python 来跑，需要 3.7 或更新的版本。
echo.
echo   办法一：装个 Python（免费，装完就能用）
echo           下载地址：https://www.python.org/downloads/
echo           安装时记得勾上最下面那个
echo           [ Add python.exe to PATH ]
echo.
echo   办法二：直接找发给你文件的人要「免安装版」，
echo           那个不用装任何东西，双击就能跑。
echo.
echo   按任意键打开 Python 下载页面...
pause >nul
start "" "https://www.python.org/downloads/"
exit /b 1
