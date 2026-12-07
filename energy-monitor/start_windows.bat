@echo off
rem Starts the logger on Windows with the settings from shelly.env
cd /d "%~dp0"
py shelly_dashboard.py %*
pause
