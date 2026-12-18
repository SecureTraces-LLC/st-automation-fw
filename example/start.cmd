@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1

set "NoDefaultCurrentDirectoryInExePath=1"
call :resolve uv.exe
if errorlevel 1 call :resolve uv.cmd
if errorlevel 1 call :find_installed_uv
if errorlevel 1 goto offer_uv

:uv_ready
set "UV_EXE=%TOOL%"
call :resolve git.exe
if errorlevel 1 call :resolve git.cmd
if errorlevel 1 call :find_installed_git
if errorlevel 1 goto offer_git

:git_ready
for %%I in ("%TOOL%") do set "PATH=%%~dpI;%PATH%"

if exist "uv.lock" goto sync
call "%UV_EXE%" lock
if errorlevel 1 exit /b %errorlevel%

:sync
call "%UV_EXE%" sync --locked
if errorlevel 1 exit /b %errorlevel%

call "%UV_EXE%" run --locked python -c "from sta_fw.setup_checks import chromium_install_exit_code; raise SystemExit(chromium_install_exit_code())"
if "%errorlevel%"=="3" goto install_chromium
if errorlevel 1 exit /b %errorlevel%
goto dashboard

:install_chromium
call "%UV_EXE%" run --locked playwright install chromium
if errorlevel 1 exit /b %errorlevel%

:dashboard
set "STA_FW_SWITCH_FILE=%TEMP%\sta-fw-switch-%RANDOM%%RANDOM%.txt"
if exist "%STA_FW_SWITCH_FILE%" del /f /q "%STA_FW_SWITCH_FILE%"
call "%UV_EXE%" run --locked sta-fw dashboard
set "DASHBOARD_EXIT=%errorlevel%"
if not exist "%STA_FW_SWITCH_FILE%" exit /b %DASHBOARD_EXIT%
set "SWITCH_TO="
set "LAUNCHER_CP="
for /f "tokens=2 delims=:." %%C in ('"%SystemRoot%\System32\chcp.com"') do set "LAUNCHER_CP=%%C"
"%SystemRoot%\System32\chcp.com" 65001 >nul
set /p "SWITCH_TO=" < "%STA_FW_SWITCH_FILE%"
if defined LAUNCHER_CP "%SystemRoot%\System32\chcp.com" %LAUNCHER_CP% >nul
del /f /q "%STA_FW_SWITCH_FILE%"
set "STA_FW_SWITCH_FILE="
if not defined SWITCH_TO exit /b %DASHBOARD_EXIT%
if not exist "%SWITCH_TO%\start.cmd" exit /b %DASHBOARD_EXIT%
rem Without endlocal: a window started with delayed expansion would strip ! and ^ from the path.
"%SWITCH_TO%\start.cmd"

:offer_uv
set "ANSWER="
set /p "ANSWER=uv is not installed. Install it now with the official installer from releases.astral.sh? [y/N] "
call :confirm_install
if errorlevel 1 goto missing_uv
set "TOOL_DIR=%SystemRoot%\System32\WindowsPowerShell\v1.0"
call :find_installed_tool powershell.exe
if errorlevel 1 goto missing_uv
set "UV_POWERSHELL=%TOOL%"
"%UV_POWERSHELL%" -NoProfile -NonInteractive -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12; $folder = Join-Path $env:TEMP ('sta-fw-uv-' + [guid]::NewGuid()); New-Item -ItemType Directory -Path $folder -ErrorAction Stop | Out-Null; try { $installer = Join-Path $folder 'uv-installer.ps1'; Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -Uri https://releases.astral.sh/installers/uv/latest/uv-installer.ps1 -OutFile $installer -ErrorAction Stop; & $env:UV_POWERSHELL -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $installer; exit $LASTEXITCODE } finally { Remove-Item -LiteralPath $folder -Recurse -Force }"
if not "%errorlevel%"=="0" goto missing_uv
call :find_installed_uv
if not errorlevel 1 goto uv_ready
>&2 echo uv was not found after installation.
goto missing_uv

:missing_uv
>&2 echo uv is required. Install it with:
>&2 echo powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
exit /b 1

:offer_git
call :resolve winget.exe
if errorlevel 1 goto missing_git
set "ANSWER="
set /p "ANSWER=Git is not installed. Install it now with winget (winget install --id Git.Git -e --source winget)? [y/N] "
call :confirm_install
if errorlevel 1 goto missing_git
"%TOOL%" install --id Git.Git -e --source winget
call :find_installed_git
if not errorlevel 1 goto git_ready

:missing_git
>&2 echo Git is required. Install it with:
>&2 echo winget install --id Git.Git -e --source winget
exit /b 1

:find_installed_uv
set "TOOL_DIR=%UV_INSTALL_DIR%"
call :find_installed_tool uv.exe
if not errorlevel 1 goto add_uv_dir
set "TOOL_DIR=%XDG_BIN_HOME%"
call :find_installed_tool uv.exe
if not errorlevel 1 goto add_uv_dir
set "TOOL_DIR=%XDG_DATA_HOME%\..\bin"
call :find_installed_tool uv.exe
if not errorlevel 1 goto add_uv_dir
set "TOOL_DIR=%USERPROFILE%\.local\bin"
call :find_installed_tool uv.exe
if errorlevel 1 exit /b 1

:add_uv_dir
for %%I in ("%TOOL%") do set "PATH=%PATH%;%%~dpI"
exit /b 0

:find_installed_git
set "TOOL_DIR=%ProgramFiles%\Git\cmd"
call :find_installed_tool git.exe
if not errorlevel 1 exit /b 0
set "TOOL_DIR=%LOCALAPPDATA%\Programs\Git\cmd"
call :find_installed_tool git.exe
exit /b %errorlevel%

:confirm_install
setlocal EnableDelayedExpansion
if /i "!ANSWER!"=="y" (endlocal & exit /b 0)
endlocal & exit /b 1

:find_installed_tool
if not defined TOOL_DIR exit /b 1
if "%TOOL_DIR:~1,2%"==":\" goto check_install_dir
if "%TOOL_DIR:~1,2%"==":/" goto check_install_dir
if "%TOOL_DIR:~0,2%"=="\\" goto check_install_dir
exit /b 1

:check_install_dir
for %%I in ("%TOOL_DIR%\.") do set "TOOL_DIR=%%~fI"
for %%I in ("%TOOL_DIR%\..") do set "TOOL_PARENT=%%~fI"
if /i "%TOOL_DIR%"=="%TOOL_PARENT%" exit /b 1
set "TOOL=%TOOL_DIR%\%~1"
set "TOOL_ATTR="
for %%I in ("%TOOL%") do set "TOOL_ATTR=%%~aI"
if not defined TOOL_ATTR exit /b 1
if /i "%TOOL_ATTR:~0,1%"=="d" exit /b 1
goto check_tool_dir

:resolve
set "TOOL="
for %%I in (%~1) do set "TOOL=%%~$PATH:I"
if not defined TOOL exit /b 1
for %%I in ("%TOOL%") do set "TOOL=%%~fI"
for %%I in ("%TOOL%") do set "TOOL_DIR=%%~dpI"
for %%I in ("%TOOL_DIR%.") do set "TOOL_DIR=%%~fI"

:check_tool_dir
if /i "%TOOL_DIR%"=="%CD%" exit /b 1
for %%I in ("%TOOL_DIR%\..") do set "TOOL_PARENT=%%~fI"
if /i "%TOOL_DIR%"=="%TOOL_PARENT%" exit /b 0
set "TOOL_DIR=%TOOL_PARENT%"
goto check_tool_dir
