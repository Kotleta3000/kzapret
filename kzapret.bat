@echo off
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

:: Python that is installed locally when the system has none (change here to upgrade it)
set "PY_VERSION=3.12.8"

:: --- 1. Administrator rights (winws / WinDivert require admin) ---
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting administrator rights ^(accept the UAC prompt^)...
    if "%~1"=="" (
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    ) else (
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    )
    if errorlevel 1 (
        echo.
        echo [ERROR] Could not elevate. Right-click kzapret.bat -^> "Run as administrator".
        pause
    )
    exit /b
)

title kzapret
echo [kzapret] Administrator: OK
echo [kzapret] Folder: %cd%

:: --- 2. git or curl (needed to download zapret / tg-ws-proxy / updates) ---
if exist "%~dp0tools\curl\curl.exe" set "PATH=%~dp0tools\curl;%PATH%"
set "HAVE_FETCH="
where curl >nul 2>&1 && set "HAVE_FETCH=1"
where git >nul 2>&1 && set "HAVE_FETCH=1"
if not defined HAVE_FETCH (
    echo [kzapret] Neither git nor curl found - installing curl...
    call :install_curl
    where curl >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Could not install curl. Install it manually: https://curl.se/windows/
        pause
        exit /b 1
    )
)

:: --- 3. Python virtual environment ---
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
    if errorlevel 1 (
        echo [kzapret] The venv is broken ^(its base Python was removed?^) - recreating...
        rmdir /s /q ".venv"
    )
)
set "NEWVENV="
if not exist ".venv\Scripts\python.exe" (
    call :make_venv
    if errorlevel 1 exit /b 1
)

:: --- 4. Keep venv packages in sync with requirements.txt ---
call :req_hash
set "STORED="
if exist ".venv\requirements.sha256" set /p STORED=<".venv\requirements.sha256"
if not "!STORED!"=="!REQ_HASH!" (
    echo [kzapret] Installing Python packages from requirements.txt...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        if defined NEWVENV (
            echo [ERROR] pip install failed. Check your internet connection.
            pause
            exit /b 1
        )
        echo [WARN] pip install failed - continuing with the packages already installed.
    ) else (
        >".venv\requirements.sha256" echo !REQ_HASH!
    )
)

:: --- 5. Run kzapret ---
echo [kzapret] Starting...
echo.
set "PYTHONUTF8=1"
".venv\Scripts\python.exe" -X utf8 -m kzapret %*
set "RC=%errorlevel%"

:: --- 6. Self-update hand-off: exit code 75 = kzapret updated itself, start it again.
:: A running .bat must not be edited in place, so the new one waits as kzapret.bat.new
:: and is swapped in here. Both blocks end with "exit": nothing is read from the file after.
if "%RC%"=="75" (
    if exist "kzapret.bat.new" move /y "kzapret.bat.new" "%~f0" >nul
    echo [kzapret] Updated - restarting...
    start "" "%~f0" %*
    exit
)
if exist "kzapret.bat.new" (
    move /y "kzapret.bat.new" "%~f0" >nul
    exit /b %RC%
)

echo.
echo [kzapret] Finished (exit code %RC%).
if not "%RC%"=="0" echo See logs\kzapret.log for error details.
echo Press any key to close this window...
pause >nul
endlocal & exit /b %RC%


:: ============================ subroutines ============================

:req_hash
set "REQ_HASH="
for /f "skip=1 delims=" %%h in ('certutil -hashfile "%~dp0requirements.txt" SHA256 2^>nul') do if not defined REQ_HASH set "REQ_HASH=%%h"
if not defined REQ_HASH set "REQ_HASH=unknown"
exit /b 0

:download
:: %1 = url, %2 = output file. curl if present, PowerShell otherwise.
if exist "%~2" del /q "%~2" >nul 2>&1
where curl >nul 2>&1
if not errorlevel 1 (
    curl -fsSL --ssl-no-revoke -o "%~2" "%~1"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri '%~1' -OutFile '%~2'"
exit /b

:install_curl
where winget >nul 2>&1
if not errorlevel 1 (
    winget install -e --id cURL.cURL --silent --accept-package-agreements --accept-source-agreements
    if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\curl.exe" set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Links;%PATH%"
)
where curl >nul 2>&1
if not errorlevel 1 exit /b 0
echo [kzapret] Downloading curl from curl.se into tools\curl ...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install-curl.ps1"
if exist "%~dp0tools\curl\curl.exe" set "PATH=%~dp0tools\curl;%PATH%"
exit /b 0

:try_python
:: %1 = python.exe candidate; accepted when it is Python 3.8+ with the venv module
if defined BASEPY exit /b 0
"%~1" -c "import sys, venv; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>&1
if not errorlevel 1 set "BASEPY=%~1"
exit /b 0

:find_python
set "BASEPY="
if exist "%~dp0.python\python.exe" call :try_python "%~dp0.python\python.exe"
if not defined BASEPY for /f "delims=" %%p in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do call :try_python "%%p"
if not defined BASEPY for /f "delims=" %%p in ('python -c "import sys;print(sys.executable)" 2^>nul') do call :try_python "%%p"
exit /b 0

:install_python
:: Private copy in .\.python - no PATH changes, no system-wide install, no file associations
set "PY_ARCH=amd64"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "PY_ARCH=arm64"
set "PY_EXE=python-%PY_VERSION%-%PY_ARCH%.exe"
set "PY_URL=https://www.python.org/ftp/python/%PY_VERSION%/%PY_EXE%"
set "PY_TMP=%TEMP%\%PY_EXE%"
echo [kzapret] Downloading %PY_URL%
call :download "%PY_URL%" "%PY_TMP%"
if not exist "%PY_TMP%" (
    echo [ERROR] Python download failed.
    exit /b 1
)
echo [kzapret] Installing Python %PY_VERSION% into "%~dp0.python" ...
start /wait "" "%PY_TMP%" /quiet InstallAllUsers=0 TargetDir="%~dp0.python" PrependPath=0 Include_launcher=0 InstallLauncherAllUsers=0 Include_test=0 Include_doc=0 Include_tcltk=0 Shortcuts=0 AssociateFiles=0 Include_pip=1
del /q "%PY_TMP%" >nul 2>&1
exit /b 0

:make_venv
call :find_python
if not defined BASEPY (
    echo [kzapret] Python 3.8+ not found - installing it for kzapret...
    call :install_python
    call :find_python
)
if not defined BASEPY (
    echo [ERROR] Could not get Python. Install Python 3 manually: https://python.org
    pause
    exit /b 1
)
echo [kzapret] Creating Python venv ^(first run, internet needed^) using !BASEPY!
"!BASEPY!" -m venv .venv
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] venv creation failed.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check
set "NEWVENV=1"
exit /b 0
