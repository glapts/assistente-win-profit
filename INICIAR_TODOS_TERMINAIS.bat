@echo off
chcp 65001 >nul
title INICIAR TODOS OS TERMINAIS - ASSISTENTE WIN
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
if not exist "%ROOT%\run_orchestrator.py" set "ROOT=C:\Users\glaci\assistente-win-profit"
cd /d "%ROOT%"

echo ===============================================================================
echo     INICIALIZANDO OS 5 TERMINAIS OPERACIONAIS (WIN B3)
echo ===============================================================================
echo.
echo 1. Orquestrador Multi-Agente...
start "1. ORQUESTRADOR MULTI-AGENTE" /D "%ROOT%" cmd /k ""%ROOT%\EXECUTAR_ORQUESTRADOR_AGENTES.bat""
timeout /t 2 /nobreak > nul

echo 2. Execution Harness Copiloto...
start "2. HARNESS COPILOTO" /D "%ROOT%" cmd /k ""%ROOT%\EXECUTAR_HARNESS_COPILOTO.bat""
timeout /t 2 /nobreak > nul

echo 3. Whale Flow US Monitor...
start "3. WHALE FLOW MONITOR" /D "%ROOT%" cmd /k "cd /d "%ROOT%" && python whale_ny_monitor.py --mode LIVE_CLIPBOARD --no-f8"
timeout /t 2 /nobreak > nul

echo 4. Servico Tecla F8...
start "4. TECLA F8 PROFIT" /D "%ROOT%" cmd /k ""%ROOT%\ATIVAR_TECLA_F8.bat""
timeout /t 2 /nobreak > nul

echo 5. Scalper Glaucio SMC 1M...
start "5. SCALPER GLAUCIO" /D "%ROOT%" cmd /k ""%ROOT%\INICIAR_SCALPER_GLAUCIO.bat""

echo.
echo ===============================================================================
echo     TODOS OS 5 TERMINAIS FORAM INICIADOS COM SUCESSO!
echo ===============================================================================
pause
