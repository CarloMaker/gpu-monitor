@echo off
rem Avvia GPU Monitor in background (pythonw = nessuna finestra di console).
cd /d "%~dp0"
start "" "C:\Python311\pythonw.exe" "%~dp0gpu_monitor.py"
