@echo off
rem ============================================================
rem  MsgAssistant - one-click bootstrap installer
rem  Downloads embedded Python 3.11, installs deps, creates
rem  desktop shortcut and launches the app.
rem
rem  IMPORTANT: keep this file PURE ASCII + CRLF.
rem  cmd.exe parses .bat as ANSI; any non-ASCII byte breaks it.
rem ============================================================
setlocal EnableDelayedExpansion
chcp 936 >nul 2>&1

set "APP_NAME=MsgAssistant"
set "TITLE=MsgAssistant Setup"

rem Install dir: default to per-user Programs folder.
rem Override by setting MSGASSISTANT_HOME before running.
if not defined MSGASSISTANT_HOME (
    set "DST=%LOCALAPPDATA%\Programs\MsgAssistant"
) else (
    set "DST=%MSGASSISTANT_HOME%"
)

set "PY_VER=3.11.9"
set "PY_ZIP=python-%PY_VER%-embed-amd64.zip"
set "PY_URL=https://www.python.org/ftp/python/%PY_VER%/%PY_ZIP%"
set "PIP_URL=https://bootstrap.pypa.io/get-pip.py"

rem pip mirrors, tried in order
set "MIRROR_1=https://pypi.tuna.tsinghua.edu.cn/simple"
set "MIRROR_2=https://mirrors.aliyun.com/pypi/simple"

title %TITLE%
cls
echo.
echo   ================================================
echo      MsgAssistant - WeChat AI Auto-Reply Assistant
echo      One-click setup
echo   ================================================
echo.
echo   Install dir : %DST%
echo   Python      : %PY_VER% (embedded, portable)
echo.
echo   This will download about 20 MB. Please wait.
echo.

if not exist "%DST%" mkdir "%DST%" 2>nul
if not exist "%DST%" (
    echo   [ERROR] Cannot create install dir: %DST%
    echo   Try running as administrator, or set MSGASSISTANT_HOME.
    pause
    exit /b 1
)
cd /d "%DST%"

rem ---------- 0. stop running copy ----------
echo   [1/5] Stopping any running copy ...
powershell -NoProfile -Command "Get-Process pythonw -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*MsgAssistant*' } | Stop-Process -Force -ErrorAction SilentlyContinue" >nul 2>&1

rem ---------- 1. copy source files from repo alongside ----------
echo   [2/5] Copying program files ...
set "SRC=%~dp0"
rem Always overwrite py/html: upgrades must ship new code.
rem data\ is NOT in this list, so user config/data always survives.
for %%F in (core.py listener.py server.py desktop.py page.html broadcast.py media_img.py) do (
    if exist "%SRC%%%F" copy /y "%SRC%%%F" "%DST%\%%F" >nul
)
if not exist "%DST%\app.ico" (
    if exist "%SRC%assets\app.ico" copy /y "%SRC%assets\app.ico" "%DST%\app.ico" >nul
    if exist "%SRC%assets\app.png" copy /y "%SRC%assets\app.png" "%DST%\app.png" >nul
)
rem data dir must survive upgrades
if not exist "%DST%\data" mkdir "%DST%\data"

rem ---------- 2. download embedded python ----------
echo   [3/5] Preparing Python runtime ...
if not exist "%DST%\python.exe" (
    echo         Downloading %PY_ZIP% ...
    powershell -NoProfile -Command "$ProgressPreference='SilentlyContinue'; try { Invoke-WebRequest -Uri '%PY_URL%' -OutFile '%DST%\%PY_ZIP%' -UseBasicParsing -TimeoutSec 600 } catch { exit 1 }"
    if errorlevel 1 (
        echo   [ERROR] Download failed. Check your network.
        echo           URL: %PY_URL%
        pause
        exit /b 1
    )
    echo         Extracting ...
    powershell -NoProfile -Command "Expand-Archive -Path '%DST%\%PY_ZIP%' -DestinationPath '%DST%' -Force"
    if errorlevel 1 (
        echo   [ERROR] Extract failed. Disk full?
        pause
        exit /b 1
    )
    del /q "%DST%\%PY_ZIP%" >nul 2>&1
) else (
    echo         Python runtime already present, skip.
)

rem ---------- 3. enable site-packages in ._pth ----------
rem Embedded python ships with "import site" commented out and no
rem site-packages on path; both must be fixed or pip installs go nowhere.
echo   [4/5] Configuring Python ...
set "PTH=%DST%\python311._pth"
> "%PTH%" echo python311.zip
>> "%PTH%" echo .
>> "%PTH%" echo Lib\site-packages
>> "%PTH%" echo import site

if not exist "%DST%\Lib\site-packages" mkdir "%DST%\Lib\site-packages"

rem ---------- 4. ensure pip ----------
if not exist "%DST%\Lib\site-packages\pip" (
    echo         Installing pip ...
    powershell -NoProfile -Command "$ProgressPreference='SilentlyContinue'; try { Invoke-WebRequest -Uri '%PIP_URL%' -OutFile '%DST%\get-pip.py' -UseBasicParsing -TimeoutSec 300 } catch { exit 1 }"
    if errorlevel 1 (
        echo   [ERROR] Cannot download get-pip.py
        pause
        exit /b 1
    )
    "%DST%\python.exe" "%DST%\get-pip.py" -i %MIRROR_1% --no-warn-script-location
    if errorlevel 1 (
        echo         Mirror 1 failed, trying mirror 2 ...
        "%DST%\python.exe" "%DST%\get-pip.py" -i %MIRROR_2% --no-warn-script-location
        if errorlevel 1 (
            echo   [ERROR] pip install failed on all mirrors.
            pause
            exit /b 1
        )
    )
    del /q "%DST%\get-pip.py" >nul 2>&1
)

rem ---------- 5. install dependencies ----------
echo   [5/5] Installing dependencies (may take a few minutes) ...
"%DST%\python.exe" -m pip install --upgrade "wechatauto-replica>=1.3.0.2" "pywin32>=312" "opencv-python>=5.1.0.95" "pywebview>=5.0" -i %MIRROR_1% --no-warn-script-location 2>nul
if errorlevel 1 (
    echo         Mirror 1 failed, retrying with mirror 2 ...
    "%DST%\python.exe" -m pip install --upgrade "wechatauto-replica>=1.3.0.2" "pywin32>=312" "opencv-python>=5.1.0.95" "pywebview>=5.0" -i %MIRROR_2% --no-warn-script-location
    if errorlevel 1 (
        echo   [ERROR] Dependency install failed.
        echo           Run this file again, or check your network / mirror.
        pause
        exit /b 1
    )
)

rem ---------- 6. create shortcuts ----------
echo.
echo   Creating desktop shortcut ...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ws = New-Object -ComObject WScript.Shell;" ^
  "$dst = '%DST%';" ^
  "$py = Join-Path $dst 'pythonw.exe';" ^
  "$app = Join-Path $dst 'desktop.py';" ^
  "$ico = Join-Path $dst 'app.ico';" ^
  "$desk = [Environment]::GetFolderPath('Desktop');" ^
  "$lnk = Join-Path $desk 'MsgAssistant.lnk';" ^
  "$s = $ws.CreateShortcut($lnk);" ^
  "$s.TargetPath = $py;" ^
  "$s.Arguments = '\"' + $app + '\"';" ^
  "$s.WorkingDirectory = $dst;" ^
  "if (Test-Path $ico) { $s.IconLocation = \"$ico,0\" };" ^
  "$s.Description = 'MsgAssistant - WeChat AI Auto-Reply';" ^
  "$s.Save();" ^
  "try { $sm = Join-Path ([Environment]::GetFolderPath('StartMenu')) 'Programs'; $s2 = $ws.CreateShortcut((Join-Path $sm 'MsgAssistant.lnk')); $s2.TargetPath = $py; $s2.Arguments = '\"' + $app + '\"'; $s2.WorkingDirectory = $dst; if (Test-Path $ico) { $s2.IconLocation = \"$ico,0\" }; $s2.Save() } catch {}"

rem ---------- 7. launch ----------
echo   Starting MsgAssistant ...
start "" "%DST%\pythonw.exe" "%DST%\desktop.py"

echo.
echo   ================================================
echo      DONE
echo   ================================================
echo.
echo   1. A "MsgAssistant" icon is now on your desktop.
echo   2. Double-click it any time to open the app window.
echo   3. The window opens directly - no browser needed.
echo      - Fill in YOUR OWN API Key / Base URL / Model
echo      - Import your knowledge base (Excel)
echo.
echo   Note: this app needs the Microsoft Edge WebView2 runtime.
echo   Windows 10/11 usually ships with it. If the window does
echo   not appear, install it from:
echo   https://go.microsoft.com/fwlink/p/?LinkId=2124703
echo.
echo   Config is stored in: %DST%\data\
echo.
pause
endlocal
