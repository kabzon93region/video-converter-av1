@chcp 65001
@echo off
setlocal enabledelayedexpansion
set "PYTHONUTF8=1"

REM --- Script directory ---
pushd "%~dp0"

REM --- Python detection ---
echo Определение интерпретатора Python...
set "PYEXE="
set "PYFOUND=0"

rem Verify python can actually work (not just a stub/launcher)
rem Usage: verifyPy <path>
rem Returns PYFOUND=1 if python is real and functional

rem 1) Python из PATH
where python >nul 2>&1
if %errorlevel% equ 0 (
    python -c "import sys; v=sys.version_info; exit(0 if (v.major,v.minor)>=(3,11) and hasattr(sys,'base_prefix') else 1)" >nul 2>&1
    if !errorlevel! equ 0 (
        python -m pip --version >nul 2>&1
        if !errorlevel! equ 0 (
            set "PYEXE=python"
            set "PYFOUND=1"
        )
    )
)

rem 2) Прямые пути
if %PYFOUND% equ 0 (
    for %%P in ("C:\Python\python.exe" "C:\python\python.exe" "C:\Python3\python.exe" "C:\python3\python.exe") do (
        if exist %%P (
            %%~P -c "import sys; v=sys.version_info; exit(0 if (v.major,v.minor)>=(3,11) and hasattr(sys,'base_prefix') else 1)" >nul 2>&1
            if !errorlevel! equ 0 (
                %%~P -m pip --version >nul 2>&1
                if !errorlevel! equ 0 (
                    set "PYEXE=%%~P"
                    set "PYFOUND=1"
                    goto :foundPy
                )
            )
        )
    )
)

rem 3) C:\Program Files\Python3*\python.exe
if %PYFOUND% equ 0 (
    for /d %%D in ("C:\Program Files\Python3*") do (
        if exist "%%D\python.exe" (
            "%%D\python.exe" -c "import sys; v=sys.version_info; exit(0 if (v.major,v.minor)>=(3,11) and hasattr(sys,'base_prefix') else 1)" >nul 2>&1
            if !errorlevel! equ 0 (
                "%%D\python.exe" -m pip --version >nul 2>&1
                if !errorlevel! equ 0 (
                    set "PYEXE=%%D\python.exe"
                    set "PYFOUND=1"
                    goto :foundPy
                )
            )
        )
    )
)

rem 4) C:\Python\Python* и C:\python\Python*
if %PYFOUND% equ 0 (
    for /d %%D in (C:\Python\Python* C:\python\Python*) do (
        if exist "%%D\python.exe" (
            "%%D\python.exe" -c "import sys; v=sys.version_info; exit(0 if (v.major,v.minor)>=(3,11) and hasattr(sys,'base_prefix') else 1)" >nul 2>&1
            if !errorlevel! equ 0 (
                "%%D\python.exe" -m pip --version >nul 2>&1
                if !errorlevel! equ 0 (
                    set "PYEXE=%%D\python.exe"
                    set "PYFOUND=1"
                    goto :foundPy
                )
            )
        )
    )
)

rem 5) Python Launcher (py -3)
if %PYFOUND% equ 0 (
    where py >nul 2>&1
    if !errorlevel! equ 0 (
        py -3 -c "import sys; v=sys.version_info; exit(0 if (v.major,v.minor)>=(3,11) and hasattr(sys,'base_prefix') else 1)" >nul 2>&1
        if !errorlevel! equ 0 (
            py -3 -m pip --version >nul 2>&1
            if !errorlevel! equ 0 (
                for /f "delims=" %%E in ('py -3 -c "import sys; print(sys.executable)"') do set "PYEXE=%%E"
                if defined PYEXE set "PYFOUND=1"
            )
        )
    )
)

rem 6) User-installed Python in AppData
if %PYFOUND% equ 0 (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if exist "%%D\python.exe" (
            "%%D\python.exe" -c "import sys; v=sys.version_info; exit(0 if (v.major,v.minor)>=(3,11) and hasattr(sys,'base_prefix') else 1)" >nul 2>&1
            if !errorlevel! equ 0 (
                "%%D\python.exe" -m pip --version >nul 2>&1
                if !errorlevel! equ 0 (
                    set "PYEXE=%%D\python.exe"
                    set "PYFOUND=1"
                    goto :foundPy
                )
            )
        )
    )
)

:foundPy
if %PYFOUND% equ 0 (
    echo ОШИБКА: Python 3.11 или новее не найден.
    echo Требуется Python 3.11 или новее - он нужен для установки numpy из requirements.txt.
    echo Установите Python с https://www.python.org/downloads/ и добавьте его в PATH.
    pause
    exit /b 1
)
echo Найден Python: !PYEXE!

REM --- Virtual environment ---
set "VENV_DIR=%~dp0vo_venv"

rem Check if existing venv is valid
if exist "%VENV_DIR%\Scripts\python.exe" (
    "%VENV_DIR%\Scripts\python.exe" -m pip --version >nul 2>&1
    if !errorlevel! neq 0 (
        echo Виртуальное окружение сломано, пересоздаю...
        rmdir /s /q "%VENV_DIR%"
    )
)

if not exist "%VENV_DIR%\Scripts\python.exe" (
    echo Создание виртуального окружения...
    "!PYEXE!" -m venv "%VENV_DIR%"
    if !errorlevel! neq 0 (
        echo ОШИБКА: Не удалось создать виртуальное окружение
        pause
        exit /b 1
    )
)
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"

echo Checking for ffmpeg
where ffmpeg >nul 2>&1
if %ERRORLEVEL%==0 (
    echo ffmpeg detected.
    goto end
)
echo [ОШИБКА] FFmpeg не найден в PATH.
echo Установите FFmpeg вручную или задайте VO_FFMPEG_DIR, затем повторите установку.
pause
exit /b 1

:end

echo Installing requirements (без pip upgrade/cache purge)
"!VENV_PY!" -m pip install -r requirements.txt
"!VENV_PY!" -m pip check

echo Done. Starting program.
"!VENV_PY!" vo.py

echo Program finished.
pause
