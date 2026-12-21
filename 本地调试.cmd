@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist "%~dp0main.py" goto missing_source
where python.exe >nul 2>nul
if not errorlevel 1 goto run_python
where py.exe >nul 2>nul
if not errorlevel 1 goto run_py
echo Python 3.10+ with tkinter is required. Install Python and enable its PATH entry.
pause
exit /b 1

:run_python
python.exe -B "%~dp0main.py" %*
set "launch_status=%errorlevel%"
goto finish

:run_py
py.exe -3 -B "%~dp0main.py" %*
set "launch_status=%errorlevel%"
goto finish

:missing_source
echo main.py is missing. Keep this launcher in the source project folder.
pause
exit /b 1

:finish
if not "%launch_status%"=="0" pause
exit /b %launch_status%
