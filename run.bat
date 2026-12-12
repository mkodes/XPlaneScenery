@echo off
rem Starts X-Plane Scenery Builder. On first run it creates a private Python environment
rem in the .venv folder next to this file and installs the required packages there.
setlocal
cd /d "%~dp0"
set "VPY=%~dp0.venv\Scripts\python.exe"

if not exist "%VPY%" goto create
"%VPY%" -c "import sys" >nul 2>nul
if not errorlevel 1 goto check
echo The .venv folder is broken (was Python updated or removed?), recreating it...
rmdir /s /q ".venv"

:create
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
echo Creating a private Python environment in the .venv folder (only needed once)...
%PY% -m venv .venv
if errorlevel 1 goto venv_failed

:check
"%VPY%" -c "import numpy, PIL, shapely, requests, customtkinter, tkintermapview, py7zr" >nul 2>nul
if not errorlevel 1 goto run
echo Installing the required Python packages into .venv (only needed once)...
"%VPY%" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto install_failed

:run
"%VPY%" -m xpscenery %*
if errorlevel 1 pause
exit /b

:venv_failed
echo.
echo Could not create the Python environment. Is Python 3.10 or newer installed?
echo Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
pause
exit /b 1

:install_failed
echo.
echo Could not install the packages. Check your internet connection and run this again.
pause
exit /b 1
