@echo off
setlocal
chcp 65001 >nul

set "RC=0"

echo ============================================
echo   Проверка поддержки кодирования в AV1
echo ============================================
echo.

rem --- Проверка наличия ffmpeg ---
where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] ffmpeg не найден в PATH.
    echo Установите FFmpeg и добавьте его в переменную PATH.
    set "RC=1"
    goto :end
)

rem --- Информация о видеокарте(ах) --- (wmic удалён в новых Windows — используем PowerShell)
echo [ИНФО] Обнаруженные видеокарты:
powershell -NoProfile -Command "Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name }"

echo.
echo [ИНФО] Проверка списка доступных видеокодеков ffmpeg...
echo.

rem --- Получаем список энкодеров ffmpeg ---
set "FFTMP=%TEMP%\ff_encoders_av1.txt"
ffmpeg -hide_banner -encoders > "%FFTMP%" 2>&1

if errorlevel 1 (
    echo [ОШИБКА] Не удалось получить список энкодеров ffmpeg.
    del "%FFTMP%" >nul 2>&1
    set "RC=1"
    goto :end
)

set "HAS_AV1_SW=0"
set "HAS_AV1_HW=0"

rem --- Проверка программных AV1-кодеков ---
findstr /I "libaom-av1" "%FFTMP%" >nul 2>&1 && set "HAS_AV1_SW=1"
findstr /I "libsvtav1" "%FFTMP%"   >nul 2>&1 && set "HAS_AV1_SW=1"
findstr /I "librav1e" "%FFTMP%"    >nul 2>&1 && set "HAS_AV1_SW=1"

rem --- Проверка аппаратных AV1-кодеков ---
findstr /I "av1_nvenc" "%FFTMP%" >nul 2>&1 && set "HAS_AV1_HW=1"
findstr /I "av1_qsv"   "%FFTMP%" >nul 2>&1 && set "HAS_AV1_HW=1"
findstr /I "av1_amf"   "%FFTMP%" >nul 2>&1 && set "HAS_AV1_HW=1"
findstr /I "av1_mf"    "%FFTMP%" >nul 2>&1 && set "HAS_AV1_HW=1"
findstr /I "av1_vaapi" "%FFTMP%" >nul 2>&1 && set "HAS_AV1_HW=1"

del "%FFTMP%" >nul 2>&1

echo --------------------------------------------
if "%HAS_AV1_SW%"=="1" (
    echo [OK] Обнаружена поддержка программного кодирования AV1:
    echo      Доступные возможные кодеки: libaom-av1, libsvtav1, librav1e
) else (
    echo [ВНИМАНИЕ] Программные AV1-кодеки libaom-av1 / libsvtav1 / librav1e не найдены.
)

if "%HAS_AV1_HW%"=="1" (
    echo [OK] В сборке FFmpeg есть аппаратные AV1-энкодеры:
    echo      av1_nvenc, av1_qsv, av1_amf, av1_mf, av1_vaapi
    echo      Учтите: не каждая видеокарта умеет кодировать AV1. Например,
    echo      RTX 30xx — только декодер AV1; кодирование AV1 — у RTX 40xx и новее.
) else (
    echo [ВНИМАНИЕ] Аппаратные AV1-кодеки av1_nvenc / av1_qsv / av1_amf / av1_mf / av1_vaapi не найдены.
    echo           Возможные причины:
    echo           - видеокарта не поддерживает аппаратное кодирование AV1;
    echo           - устаревший драйвер видеокарты;
    echo           - ваша сборка ffmpeg собрана без поддержки аппаратных AV1-энкодеров.
)

echo --------------------------------------------

rem --- Итоговый вывод (без вложенных IF/ELSE, чтобы избежать ошибок парсера) ---
set "STATE=NONE"
if "%HAS_AV1_SW%"=="1" set "STATE=SW"
if "%HAS_AV1_HW%"=="1" (
    if "%STATE%"=="SW" (
        set "STATE=BOTH"
    ) else (
        set "STATE=HW"
    )
)

rem По умолчанию считаем, что AV1 недоступен
set "RC=1"

if "%STATE%"=="BOTH" (
    echo [ИТОГ] Доступно программное и аппаратное кодирование AV1.
    set "RC=0"
)

if "%STATE%"=="SW" (
    echo [ИТОГ] Доступно только программное кодирование AV1.
    set "RC=0"
)

if "%STATE%"=="HW" (
    echo [ИТОГ] Доступно только аппаратное кодирование AV1.
    set "RC=0"
)

if "%STATE%"=="NONE" (
    echo [ИТОГ] AV1-кодирование недоступно в текущей конфигурации ffmpeg/видеокарты.
    set "RC=1"
)

:end
echo.
echo Нажмите любую клавишу для выхода...
pause >nul
endlocal & exit /b %RC%