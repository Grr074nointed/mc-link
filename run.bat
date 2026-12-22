@echo off
setlocal
title MC Link - 我的世界联机工具
cd /d "%~dp0"

rem 找一个真正能用的 Python（跳过微软商店的空壳 python.exe）
set "PYCMD="
python -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=python"
if defined PYCMD goto run

py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3"
if defined PYCMD goto run

echo [错误] 未找到可用的 Python，请先安装 Python 3.10 及以上版本：https://www.python.org/downloads/
echo 安装时请勾选 Add python.exe to PATH，装完后重新双击本文件。
pause
exit /b 1

:run
echo 正在启动 MC Link 控制台，浏览器会自动打开操作页面...
echo 请保持这个黑色窗口开着（可以最小化），关掉它网页就断开了。
echo.
%PYCMD% mc_link.py %*
echo.
echo 控制台已退出。如果上面有报错信息，可以截图反馈。
pause
