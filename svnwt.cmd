@echo off
setlocal
if defined SVNWT_PYTHON goto run
set "SVNWT_PYTHON=%APPDATA%\uv\python\cpython-3.12-windows-x86_64-none\python.exe"
if exist "%SVNWT_PYTHON%" goto run
set "SVNWT_PYTHON=%APPDATA%\uv\python\cpython-3.12.16-windows-x86_64-none\python.exe"
if exist "%SVNWT_PYTHON%" goto run
set "SVNWT_PYTHON=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if exist "%SVNWT_PYTHON%" goto run
echo Python 3.12 not found. Set SVNWT_PYTHON to a Python 3.11+ executable. 1>&2
exit /b 1

:run
if not exist "%SVNWT_PYTHON%" (
    echo SVNWT_PYTHON executable not found. 1>&2
    exit /b 1
)
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
"%SVNWT_PYTHON%" -m svnwt %*
exit /b %ERRORLEVEL%
