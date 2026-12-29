@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem Портативный запуск: сначала встроенный Python из папки программы, потом системный
if exist "python\pythonw.exe" (
  start "" "python\pythonw.exe" main.py --app
  exit /b
)
py -3-32 --version >nul 2>&1
if %errorlevel%==0 (
  start "" pyw -3-32 main.py --app
  exit /b
)
where pythonw >nul 2>&1
if %errorlevel%==0 (
  start "" pythonw main.py --app
  exit /b
)
echo Python не найден. Запустите install.bat (нужен интернет один раз).
pause
