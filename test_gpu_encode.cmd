@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"
cd /d "%SCRIPT_DIR%"

set "TEST_VIDEO=test_video\test.mp4"
set "DURATION=5"
set "OUT_PREFIX=test_gpu_"
set "MIN_SIZE=10000"
set "PASS=0"
set "FAIL=0"
set "RC=0"

echo ============================================
echo   Тест конвертации: кодеки видеокарты
echo ============================================
echo.
echo Тестовый файл: %TEST_VIDEO%
echo Длительность отрезка: %DURATION% сек
echo Успех = файл создан и размер ^> %MIN_SIZE% байт
echo.

where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] ffmpeg не найден в PATH.
    set "RC=1"
    goto :end
)

if not exist "%TEST_VIDEO%" (
    echo [ОШИБКА] Не найден файл: %TEST_VIDEO%
    set "RC=1"
    goto :end
)

call :run_test "%OUT_PREFIX%av1_nvenc.mp4" "av1_nvenc (NVIDIA)" "av1_nvenc -rc:v vbr -cq 30 -preset p5 -pix_fmt yuv420p"
call :run_test "%OUT_PREFIX%av1_qsv.mp4" "av1_qsv (Intel QSV)" "av1_qsv -global_quality 30"
call :run_test "%OUT_PREFIX%av1_amf.mp4" "av1_amf (AMD)" "av1_amf -qp_i 30"
call :run_test "%OUT_PREFIX%av1_mf.mp4" "av1_mf (WMF)" "av1_mf -q:v 30"
call :run_test "%OUT_PREFIX%h264_nvenc.mp4" "h264_nvenc (NVIDIA H.264)" "h264_nvenc -cq 23"
call :run_test "%OUT_PREFIX%hevc_nvenc.mp4" "hevc_nvenc (NVIDIA HEVC)" "hevc_nvenc -cq 28"

echo ============================================
echo   Тест завершён
echo ============================================
echo Успешно: !PASS!   Ошибок: !FAIL!
goto :end

:run_test
set "OUTFILE=%~1"
set "LABEL=%~2"
set "ENC_OPTS=%~3"
set "OK=0"
echo --------------------------------------------
echo %LABEL%
echo --------------------------------------------
ffmpeg -y -i "%TEST_VIDEO%" -c:v %ENC_OPTS% -t %DURATION% -an "%OUTFILE%" -hide_banner -loglevel error 2>nul
if exist "%OUTFILE%" for %%A in ("%OUTFILE%") do if %%~zA GTR %MIN_SIZE% set "OK=1"
REM %LABEL% со скобками нельзя подставлять внутри if-блока — парсер cmd закроет блок по ")",
REM поэтому сначала считаем счётчики и статус, а подпись печатаем отдельной строкой вне блока.
if "!OK!"=="1" (
    set /a PASS+=1
    set "RESULT=[OK]"
) else (
    set /a FAIL+=1
    set "RESULT=[FAIL]"
)
echo !RESULT! %LABEL%
del "%OUTFILE%" 2>nul
echo.
goto :eof

:end
if !FAIL! gtr 0 set "RC=1"
echo.
echo Нажмите любую клавишу для выхода...
pause >nul
endlocal & exit /b %RC%
