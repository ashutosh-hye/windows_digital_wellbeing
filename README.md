# Digital Wellbeing (Offline Windows Edition)

100% offline Windows app tracker — tracks app usage time (with idle detection), laptop unlocks, and notifications locally in SQLite.

## How to build your `.exe` on Windows
1. Install Python 3.10+ from python.org (check **"Add Python to PATH"** during install).
2. Extract this zip folder.
3. Double-click `build_exe.bat`.
4. After 1-2 minutes, your `DigitalWellbeing.exe` will be ready inside the `dist` folder.

## Auto-Start on Boot
Press `Win + R`, type `shell:startup`, press Enter, and paste a shortcut of `DigitalWellbeing.exe` inside that folder.
