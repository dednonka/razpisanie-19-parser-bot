@echo off
rem Сборка ScheduleBot.exe. Запускать из папки проекта. Нужен Python 3.10-3.12 (64 bit).
setlocal
if not exist .venv python -m venv .venv || goto :err
call .venv\Scripts\activate.bat || goto :err
python -m pip install --upgrade pip || goto :err
python -m pip install requests openpyxl telethon pywebview pyinstaller || goto :err
pyinstaller --noconfirm --clean --onefile --windowed --name ScheduleBot ^
  --add-data "launcher_ui.html;." ^
  --add-data "schedule_bot.py;." ^
  --add-data "schedule_bot_mtproto.py;." ^
  --add-data "school_calendar.py;." ^
  --hidden-import sources --hidden-import requests --hidden-import openpyxl --hidden-import et_xmlfile ^
  --collect-submodules telethon --collect-submodules webview ^
  desktop_app.py || goto :err
echo.
echo Готово: dist\ScheduleBot.exe
exit /b 0
:err
echo ОШИБКА СБОРКИ
exit /b 1
