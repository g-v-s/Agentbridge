@echo off
rem Opens the AgentBridge window directly via Python (workaround if SmartScreen blocks AgentBridge.exe).
setlocal
set "app=%~dp0app\agentbridge.pyw"
if not exist "%app%" (
    echo AgentBridge.cmd must stay next to the app folder.
    exit /b 1
)
for /f "delims=" %%P in ('"%SystemRoot%\System32\where.exe" pyw.exe pythonw.exe py.exe python.exe 2^>nul') do (
    set "candidate=%%P"
    call :try
    if not errorlevel 1 exit /b 0
)
for /d %%D in ("%LOCALAPPDATA%\Python\pythoncore-*") do (
    for %%N in (pythonw.exe python.exe) do (
        set "candidate=%%D\%%N"
        call :try
        if not errorlevel 1 exit /b 0
    )
)
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    for %%N in (pythonw.exe python.exe) do (
        set "candidate=%%D\%%N"
        call :try
        if not errorlevel 1 exit /b 0
    )
)
rem Versioned WindowsApps aliases exist only when Microsoft Store Python is installed.
for %%P in ("%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw3.*.exe" "%LOCALAPPDATA%\Microsoft\WindowsApps\python3.*.exe") do (
    set "candidate=%%~fP"
    call :try_store
    if not errorlevel 1 exit /b 0
)
goto missing

:try
if not exist "%candidate%" exit /b 1
for %%D in ("%candidate%") do (
    if /i "%%~dpD"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" exit /b 1
    if /i "%%~dpD"=="%~dp0" exit /b 1
)
:try_store
if not exist "%candidate%" exit /b 1
"%candidate%" -I -B -c "import sys, tkinter; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if errorlevel 1 exit /b 1
for %%C in ("%candidate%") do (
    if /i "%%~nxC"=="python.exe" if exist "%%~dpCpythonw.exe" set "candidate=%%~dpCpythonw.exe"
    if /i "%%~nxC"=="py.exe" if exist "%%~dpCpyw.exe" set "candidate=%%~dpCpyw.exe"
)
for %%C in ("%candidate%") do echo %%~nC| "%SystemRoot%\System32\findstr.exe" /i "^pythonw ^pyw$" >nul && (
    start "" "%candidate%" -I -B "%app%"
    exit /b 0
)
set "AB_PY=%candidate%"
set "AB_APP=%app%"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -WindowStyle Hidden -Command "$ErrorActionPreference = 'Stop'; $arguments = '-I -B ' + [char]34 + $env:AB_APP + [char]34; Start-Process -WindowStyle Hidden -FilePath $env:AB_PY -ArgumentList $arguments" >nul 2>nul
if not errorlevel 1 exit /b 0
start "" /min "%candidate%" -I -B "%app%"
exit /b %errorlevel%
:missing
echo AgentBridge needs Python 3.8 or newer with tkinter.
echo Install it from https://www.python.org/downloads/ and select "Add python.exe to PATH".
echo The command-line installer is described in README.md.
pause
exit /b 1
