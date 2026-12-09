@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
rem Do not depend solely on PATH: an over-long or broken PATH hides py/where.
set "NEOXIDER_WHERE=where"
if exist "%SystemRoot%\System32\where.exe" set "NEOXIDER_WHERE=%SystemRoot%\System32\where.exe"
set "NEOXIDER_PYLAUNCHER=py"
if exist "%SystemRoot%\py.exe" set "NEOXIDER_PYLAUNCHER=%SystemRoot%\py.exe"
"%NEOXIDER_WHERE%" /q py.exe >nul 2>&1
if not errorlevel 1 goto :py
"%NEOXIDER_WHERE%" /q python.exe >nul 2>&1
if not errorlevel 1 goto :python
"%NEOXIDER_WHERE%" /q python3.exe >nul 2>&1
if not errorlevel 1 goto :python3
if exist "%SystemRoot%\py.exe" goto :py
echo neoxider: no Python 3.8+ found: py.exe, python.exe and python3.exe are not on PATH and %%SystemRoot%%\py.exe does not exist. Install Python 3.8+ from python.org, or repair PATH, then open a new shell. 1>&2
exit /b 127
:py
rem Call the launcher directly: resolving sys.executable via for /f breaks on a quoted %SystemRoot% path.
"%NEOXIDER_PYLAUNCHER%" -3 "%~dp0..\agent.py" %*
if "%ERRORLEVEL%"=="9009" goto :find_python
exit /b %ERRORLEVEL%
:find_python
"%NEOXIDER_WHERE%" /q python.exe >nul 2>&1
if not errorlevel 1 goto :python
"%NEOXIDER_WHERE%" /q python3.exe >nul 2>&1
if not errorlevel 1 goto :python3
echo neoxider: "py" was found but "py -3" returned no interpreter, and python.exe/python3.exe are not on PATH. Repair the Python installation or PATH, then open a new shell. 1>&2
exit /b 127
:python
python "%~dp0..\agent.py" %*
exit /b %ERRORLEVEL%
:python3
python3 "%~dp0..\agent.py" %*
exit /b %ERRORLEVEL%
