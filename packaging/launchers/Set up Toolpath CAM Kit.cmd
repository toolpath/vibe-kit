@echo off
rem Toolpath CAM Kit setup for Windows. Double-click to install for this account.
rem
rem Installs the locked dependencies and the bundled kit wheel with the bundled
rem uv into a versioned release under the kit root, then hands over to the release's own Python
rem (python -m camkit.install setup), which installs the Fusion add-in, the
rem personal skills and the camkit launcher. Extra arguments go to that step
rem (for example --addins-dir <folder>). Nothing here edits PATH, the registry
rem or agent settings. No parenthesized blocks: paths may contain ")".
setlocal EnableExtensions DisableDelayedExpansion

set "HERE=%~dp0"
if "%HERE:~-1%"=="\" set "HERE=%HERE:~0,-1%"
set "VERSION="
set "PYTHON_VERSION="
for /f "usebackq delims=" %%L in ("%HERE%\VERSION") do set "VERSION=%%L"
for /f "usebackq delims=" %%L in ("%HERE%\project\.python-version") do set "PYTHON_VERSION=%%L"
if not defined VERSION goto :fail
if not defined PYTHON_VERSION goto :fail
set "ROOT="
if defined CAMKIT_HOME set "ROOT=%CAMKIT_HOME%"
if not defined ROOT set "ROOT=%LOCALAPPDATA%\Toolpath\CAMKit"
set "RELEASE=%ROOT%\releases\%VERSION%"
set "UV=%HERE%\uv\uv.exe"

rem With CAMKIT_HOME set, setup never falls back to the default add-in and skills
rem folders. Say so before anything is downloaded (camkit.install checks it too).
if not defined CAMKIT_HOME goto :targets_ok
set "HAS_ADDINS="
set "HAS_CLAUDE="
set "HAS_CODEX="
call :scan_targets %*
set "MISSING="
if not defined HAS_ADDINS set "MISSING=--addins-dir"
if not defined HAS_CLAUDE if defined MISSING set "MISSING=%MISSING%, --claude-skills-dir"
if not defined HAS_CLAUDE if not defined MISSING set "MISSING=--claude-skills-dir"
if not defined HAS_CODEX if defined MISSING set "MISSING=%MISSING%, --codex-skills-dir"
if not defined HAS_CODEX if not defined MISSING set "MISSING=--codex-skills-dir"
if not defined MISSING goto :targets_ok
echo error [targets_required]: The kit root %ROOT% is not the default one (CAMKIT_HOME), so setup won't write to the default Fusion add-ins or skills folders. Pass %MISSING%. 1>&2
goto :fail
:targets_ok

rem Use only the kit's own uv settings: drop inherited uv and Python settings.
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
set "UV_PROJECT_ENVIRONMENT=%RELEASE%\venv"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_NO_MODIFY_PATH=1"
set "UV_NO_CONFIG=1"
set "UV_LINK_MODE=copy"

echo Toolpath CAM Kit %VERSION% setup
echo Installing for this account into: "%ROOT%"
echo.
echo Downloading Python %PYTHON_VERSION% and the kit's locked Python packages.
echo This needs internet once per kit version; afterwards the kit runs offline.

if not exist "%RELEASE%" mkdir "%RELEASE%" || goto :fail
if exist "%RELEASE%\project.incoming" rmdir /s /q "%RELEASE%\project.incoming"
robocopy "%HERE%\project" "%RELEASE%\project.incoming" /E /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto :fail
if exist "%RELEASE%\project" rmdir /s /q "%RELEASE%\project"
if exist "%RELEASE%\project" goto :fail
ren "%RELEASE%\project.incoming" project || goto :fail

"%UV%" python install "%PYTHON_VERSION%" || goto :fail
rem Locked runtime dependencies, each checked against its hash in uv.lock.
rem --inexact keeps the installed kit in place, so rerunning setup for the
rem installed version leaves it working if a later step fails.
"%UV%" sync --locked --no-dev --no-install-project --inexact --project "%RELEASE%\project" || goto :fail

rem The kit itself: the wheel built at packaging time, checked against
rem bundle.json before it is installed. No build backend is fetched here.
set "PY=%RELEASE%\venv\Scripts\python.exe"
set "WHEEL="
for %%W in ("%HERE%\wheel\*.whl") do set "WHEEL=%%~fW"
if not defined WHEEL goto :fail
"%PY%" -I -c "import hashlib,json,os,sys;b,p=sys.argv[1:3];w=json.load(open(os.path.join(b,'bundle.json'),encoding='utf-8'))['wheel'];d=hashlib.sha256(open(p,'rb').read()).hexdigest();ok=os.path.basename(p)==os.path.basename(w['file']) and d==w['sha256'];sys.exit(0 if ok else 'kit wheel does not match bundle.json: '+p)" "%HERE%" "%WHEEL%" || goto :fail
"%UV%" pip install --offline --no-deps --reinstall-package toolpath-cam-kit --python "%PY%" "%WHEEL%" || goto :fail

echo.
"%PY%" -I -m camkit.install setup --bundle "%HERE%" --version "%VERSION%" %* || goto :fail

echo.
set "ANSWER="
set /p "ANSWER=Store your Toolpath API key now? You can do it later with 'camkit auth set'. [y/N] "
if /i "%ANSWER%"=="y" "%PY%" -I -m camkit.auth set
if /i "%ANSWER%"=="yes" "%PY%" -I -m camkit.auth set

echo.
pause
exit /b 0

:fail
echo.
echo Setup did not finish. Fix the problem above and run it again;
echo it resumes where it stopped and keeps your previous install meanwhile.
pause
exit /b 1

rem Note which target-folder flags were passed (cmd splits --flag=value at "=").
:scan_targets
if "%~1"=="" exit /b 0
if "%~1"=="--addins-dir" set "HAS_ADDINS=1"
if "%~1"=="--claude-skills-dir" set "HAS_CLAUDE=1"
if "%~1"=="--codex-skills-dir" set "HAS_CODEX=1"
shift
goto :scan_targets
