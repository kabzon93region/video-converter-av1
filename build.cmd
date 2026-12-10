@chcp 65001 >nul
@echo off
setlocal enabledelayedexpansion
set "PYTHONUTF8=1"

REM --- Каталог скрипта ---
pushd "%~dp0"

set "VENV_PY=%~dp0vo_venv\Scripts\python.exe"
set "OUT_DIR=%~dp0dist\vo-onedir"
set "WORK_DIR=%~dp0build\vo-onedir"
set "SPEC=%~dp0vo.spec"

echo ============================================
echo   Сборка onedir (PyInstaller, без onefile)
echo ============================================

if not exist "%VENV_PY%" (
    echo [ОШИБКА] Виртуальное окружение не найдено: %VENV_PY%
    pause
    exit /b 1
)

REM PyInstaller должен быть уже установлен; build.cmd не меняет окружение.
"%VENV_PY%" -c "import PyInstaller; print(PyInstaller.__version__)" >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] PyInstaller не установлен в vo_venv. Установите его вручную;
    echo build.cmd не меняет окружение и не устанавливает пакеты.
    pause
    exit /b 1
)

if not exist "%SPEC%" (
    echo [ОШИБКА] Не найден vo.spec.
    pause
    exit /b 1
)

REM Никогда не удаляем прежние dist/build и не перезаписываем существующий результат.
if exist "%OUT_DIR%" (
    echo [ОШИБКА] Каталог "%OUT_DIR%" уже существует.
    echo Удалите/переименуйте его вручную; build.cmd не удаляет старые сборки.
    pause
    exit /b 1
)

echo Сборка в "%OUT_DIR%"...
"%VENV_PY%" -m PyInstaller --noconfirm --distpath "%OUT_DIR%" --workpath "%WORK_DIR%" "%SPEC%"
if errorlevel 1 (
    echo [ОШИБКА] Сборка не удалась. Смотрите вывод PyInstaller выше.
    pause
    exit /b 1
)

if not exist "%OUT_DIR%\vo\vo.exe" (
    echo [ОШИБКА] Не найден "%OUT_DIR%\vo\vo.exe".
    pause
    exit /b 1
)

echo.
echo [OK] onedir собран: %OUT_DIR%\vo\vo.exe
echo     (рядом лежат зависимости и test_video; TMP для распаковки не используется)
echo.
pause
exit /b 0
