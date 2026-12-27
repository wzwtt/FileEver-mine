@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "FileEver.pyw"
    exit /b
)
where py >nul 2>&1 && (py -3 FileEver.pyw & exit /b)
python FileEver.pyw
if errorlevel 1 pause
