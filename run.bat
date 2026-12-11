@echo off
setlocal
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% -c "import numpy, PIL, shapely, requests, customtkinter, tkintermapview, py7zr" >nul 2>nul
if errorlevel 1 (
  echo Installing the required Python packages, this only happens once...
  %PY% -m pip install -r requirements.txt
  if errorlevel 1 (
    echo.
    echo Could not install the packages. Is Python 3.10 or newer installed?
    pause
    exit /b 1
  )
)
%PY% -m xpscenery %*
if errorlevel 1 pause
