@echo off
echo Installing required Python packages...
pip install -r requirements.txt
echo.
echo Building DigitalWellbeing.exe (100%% offline)...
pyinstaller --noconfirm --onefile --noconsole --name "DigitalWellbeing" --add-data "templates;templates" wellbeing_tracker.py
echo.
echo Done! Your EXE is inside the "dist" folder: dist\DigitalWellbeing.exe
pause
