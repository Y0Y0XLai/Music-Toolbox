@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    uv sync
    if errorlevel 1 (
        pause
        exit /b 1
    )
)
".venv\Scripts\python.exe" -c "import subprocess; subprocess.Popen([r'.venv\Scripts\pythonw.exe', '-m', 'music_toolbox.app'], creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)"
