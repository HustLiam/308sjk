@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "OPENBLAS_NUM_THREADS=1"
set "APP=workspace\assembly-env\Scripts\python.exe"
set "OPTS=-m src.agent.web --open-assembly --runs-root workspace/abc_ui_lx/ui --port 8765"
if exist "%APP%" goto run
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import OCP, mujoco, src.agent.web" >nul 2>&1
    if not errorlevel 1 (
        set "APP=.venv\Scripts\python.exe"
        goto run
    )
)
where uv >nul 2>&1
if errorlevel 1 (
    py -3.12 -m venv workspace\assembly-env || goto error
    "%APP%" -m pip install -r requirements-step.txt || goto error
) else (
    uv venv workspace\assembly-env --python 3.12 || goto error
    uv pip install --python "%APP%" -r requirements-step.txt || goto error
)
:run
"%APP%" -c "import urllib.request as u, webbrowser; assert b'AssemblyFlow' in u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8765/assembly_flow.js',timeout=2).read(); webbrowser.open('http://127.0.0.1:8765/?view=scenes&motion_dae=step')" >nul 2>&1
if not errorlevel 1 exit /b 0
"%APP%" %OPTS% || goto error
exit /b 0
:error
echo Please check the error above. This window can now be closed.
pause
exit /b 1
