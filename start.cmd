@chcp 65001
@echo off
setlocal enabledelayedexpansion
set "PYTHONUTF8=1"

REM --- Script directory ---
pushd "%~dp0"

REM --- Virtual environment ---
set "VENV_DIR=%~dp0vo_venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo Виртуальное окружение не найдено. Запустите install.cmd для установки.
    pause
    exit /b 1
)

REM Проверяем работоспособность venv
"%VENV_PY%" -c "import sys" >nul 2>&1
if !errorlevel! neq 0 (
    echo Виртуальное окружение сломано. Запустите install.cmd для переустановки.
    pause
    exit /b 1
)

REM Предупреждение, если ffmpeg отсутствует (не блокируем запуск — проверка есть и в программе)
where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo [ВНИМАНИЕ] ffmpeg не найден в PATH: конвертация и тест не будут работать.
    echo Установите FFmpeg через install.cmd или добавьте его в PATH.
)

echo Запуск программы...
"%VENV_PY%" vo.py

echo Программа завершена.
pause
