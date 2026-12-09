@echo off
rem Start the Agent Center node on Windows. Autostart: Win+R, shell:startup, put a shortcut to this file there.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (py -3 center.py %*) else (python center.py %*)
