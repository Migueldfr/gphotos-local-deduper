@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
title Limpieza Local de Duplicados en Google Fotos

echo ====================================================================
echo   LIMPIEZA SEGURA DE DUPLICADOS EN GOOGLE FOTOS (100%% LOCAL)
echo ====================================================================
echo.
if not exist "datos\escaneo_gphotos.json" goto :ESCANEAR

echo Ya existe un escaneo previo guardado en la carpeta "datos".
echo.
echo   [1] Hacer un NUEVO escaneo en Google Fotos (modo solo lectura)
echo   [2] Abrir directamente el PANEL DE REVISION con el ultimo escaneo
echo.
set "OPCION="
set /p "OPCION=Elige una opcion [1 o 2, Enter = 2]: "
set "OPCION=!OPCION: =!"
if "!OPCION!"=="1" goto :ESCANEAR

python 2_revisar_y_borrar.py
goto :FIN

:ESCANEAR
python 1_escanear.py

:FIN
pause
