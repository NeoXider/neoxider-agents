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
rem Resolve the real python.exe through the launcher, then run it directly so the
rem agent process is a child of cmd.exe (never of py.exe). A temp file avoids the
rem nested-quote breakage of `for /f` around a quoted %SystemRoot% launcher path.
set "NEOXIDER_PYTHON="
if not defined TEMP set "TEMP=%SystemRoot%\Temp"
set "NEOXIDER_PYOUT=%TEMP%\neoxider-python-%RANDOM%.txt"
"%NEOXIDER_PYLAUNCHER%" -3 -c "import sys; print(sys.executable)" > "%NEOXIDER_PYOUT%" 2>nul
if errorlevel 1 goto :py_failed
set /p NEOXIDER_PYTHON=<"%NEOXIDER_PYOUT%"
del /q "%NEOXIDER_PYOUT%" >nul 2>&1
if not defined NEOXIDER_PYTHON goto :py_failed
if not exist "%NEOXIDER_PYTHON%" goto :py_failed
"%NEOXIDER_PYTHON%" "%~dp0..\agent.py" %*
exit /b %ERRORLEVEL%
:py_failed
if exist "%NEOXIDER_PYOUT%" del /q "%NEOXIDER_PYOUT%" >nul 2>&1
goto :find_python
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
