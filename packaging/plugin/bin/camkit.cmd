@echo off
rem NEVER RUN YET. Written to mirror bin/camkit (macOS); test it on Windows
rem before relying on it.
rem
rem Toolpath CAM Kit for Claude Code on Windows: the vibe-kit plugin's camkit.
rem Runs the installed launcher when exactly this version is active (cmd does
rem not compare versions; for any other, bootstrap.py answers "set up" fast).
rem Otherwise downloads the pinned uv with curl.exe, checks it with certutil,
rem unpacks it with tar.exe (Windows 10 and later ship all three), has uv
rem install the kit's Python and runs bootstrap.py with it.
rem No parenthesized blocks: paths may contain ")".
setlocal EnableExtensions DisableDelayedExpansion
set "VERSION=@CAMKIT_VERSION@"
for %%I in ("%~dp0..") do set "PLUGIN=%%~fI"
set "FOLDER=%PLUGIN%\ToolpathCAMKit"
set "ROOT="
if defined CAMKIT_HOME set "ROOT=%CAMKIT_HOME%"
if not defined ROOT set "ROOT=%LOCALAPPDATA%\Toolpath\CAMKit"
set "LAUNCHER=%ROOT%\bin\camkit.cmd"
set "HAVE="
if exist "%ROOT%\active.json" for /f "usebackq tokens=2 delims={}: " %%V in ("%ROOT%\active.json") do set "HAVE=%%~V"
if exist "%LAUNCHER%" if "%HAVE%"=="%VERSION%" goto :run

if not exist "%ROOT%\runtime" mkdir "%ROOT%\runtime" || goto :fail
set "LOCK=%ROOT%\setup.lock"
mkdir "%LOCK%" 2>nul || goto :busy
set "LOG=%ROOT%\runtime\bootstrap.log"
set "UVDIR=%ROOT%\uv\plugin"
set "UV=%UVDIR%\uv.exe"
if exist "%UV%" goto :python

set "N=0"
for /f "usebackq delims=" %%L in ("%FOLDER%\kit\uv-pin.windows-x64") do call :pin "%%L"
if not defined MEMBER goto :fail
echo camkit: Setting up Toolpath CAM Kit %VERSION% (first use; this takes a few minutes). 1>&2
echo camkit: Downloading uv 1>&2
if not exist "%UVDIR%" mkdir "%UVDIR%" || goto :fail
curl.exe --fail --silent --show-error --location --proto =https --proto-redir =https --max-time 600 --output "%UVDIR%\download.zip" "%URL%" 2>>"%LOG%" || goto :fail
set "DIGEST="
for /f "skip=1 delims=" %%H in ('certutil -hashfile "%UVDIR%\download.zip" SHA256') do if not defined DIGEST set "DIGEST=%%H"
set "DIGEST=%DIGEST: =%"
if /i not "%DIGEST%"=="%SHA%" goto :digest
tar.exe -xf "%UVDIR%\download.zip" -C "%UVDIR%" "%MEMBER%" 2>>"%LOG%" || goto :fail
del "%UVDIR%\download.zip"
if not "%MEMBER%"=="uv.exe" move /y "%UVDIR%\%MEMBER%" "%UV%" >nul || goto :fail

:python
for /f "usebackq delims=" %%P in ("%FOLDER%\kit\project\.python-version") do set "PYV=%%P"
for /f "delims==" %%V in ('set UV_ 2^>nul') do set "%%V="
set "VIRTUAL_ENV="
set "CONDA_PREFIX="
set "PYTHONHOME="
set "PYTHONPATH="
set "UV_PYTHON_INSTALL_DIR=%ROOT%\python"
set "UV_PYTHON_BIN_DIR=%ROOT%\python-bin"
set "UV_PYTHON_INSTALL_BIN=0"
set "UV_PYTHON_INSTALL_REGISTRY=0"
set "UV_CACHE_DIR=%ROOT%\uv-cache"
set "UV_PROJECT_ENVIRONMENT=%ROOT%\releases\%VERSION%\venv"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_NO_MODIFY_PATH=1"
set "UV_NO_CONFIG=1"
set "UV_LINK_MODE=copy"
echo camkit: Installing Python %PYV% 1>&2
"%UV%" python install "%PYV%" >>"%LOG%" 2>&1 || goto :fail
set "PY="
for /f "usebackq delims=" %%P in (`call "%UV%" python find "%PYV%"`) do set "PY=%%P"
if not defined PY goto :fail
"%PY%" -I "%FOLDER%\camkit_host\bootstrap.py" --folder "%FOLDER%" --mode plugin --root "%ROOT%" --lock-held 1>&2 <nul || goto :failed
rmdir /s /q "%LOCK%"

:run
if not exist "%LAUNCHER%" goto :fail
rem Hand the kit's Claude Code skills to this plugin once (bin/camkit's grep).
findstr /r /c:"claude_skills_from_plugin.: true" "%ROOT%\installed.json" >nul 2>&1 || call "%LAUNCHER%" install-skills --from-plugin --yes >nul 2>&1
"%LAUNCHER%" %*
exit /b %ERRORLEVEL%

:pin
set /a N+=1
if %N%==1 set "URL=%~1"
if %N%==2 set "SHA=%~1"
if %N%==3 set "MEMBER=%~1"
exit /b 0

:busy
echo camkit: Another camkit call is setting up Toolpath CAM Kit; try again in a minute. 1>&2
exit /b 1

:digest
echo camkit: The uv download does not have the pinned SHA-256 %SHA%; nothing was installed. 1>&2
del "%UVDIR%\download.zip"
goto :failed

:fail
echo camkit: Setting up Toolpath CAM Kit failed. The details are in "%LOG%". 1>&2
:failed
if defined LOCK rmdir /s /q "%LOCK%" 2>nul
exit /b 1
