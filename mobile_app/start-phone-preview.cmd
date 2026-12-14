@echo off
cd /d "%~dp0.."
rem No credential refresh needed. This runs the isolated prototype, not the bot.
python -m mobile_app.preview
pause
