# INICIAR_TODOS_TERMINAIS.ps1
# Inicializa todos os 5 módulos operacionais do Assistente WIN B3
$Host.UI.RawUI.WindowTitle = "Inicializador Geral - Assistente WIN B3"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"

$root = $PSScriptRoot
Set-Location -Path $root

Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host "    INICIALIZANDO OS 5 TERMINAIS OPERACIONAIS (WIN B3 + SCALPER)              " -ForegroundColor Green
Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host ""

# 1. Orquestrador Multi-Agente
Write-Host "[1/5] Iniciando Orquestrador Multi-Agente..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='1. ORQUESTRADOR MULTI-AGENTE'; `$env:PYTHONIOENCODING='utf-8'; python run_orchestrator.py --interval 10 --mode COPILOT"
Start-Sleep -Seconds 2

# 2. Execution Harness Copiloto
Write-Host "[2/5] Iniciando Execution Harness Copiloto..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='2. HARNESS COPILOTO'; `$env:PYTHONIOENCODING='utf-8'; python run_harness_copilot.py --symbol WIN --mode COPILOT"
Start-Sleep -Seconds 2

# 3. Whale Flow US Monitor
Write-Host "[3/5] Iniciando Whale Flow US & NY Open Monitor..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='3. WHALE FLOW MONITOR'; `$env:PYTHONIOENCODING='utf-8'; python whale_ny_monitor.py --mode LIVE_CLIPBOARD --no-f8"
Start-Sleep -Seconds 2

# 4. Servico Tecla F8
Write-Host "[4/5] Iniciando Atalho Tecla F8 Profit..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='4. TECLA F8 PROFIT'; `$env:PYTHONIOENCODING='utf-8'; python f8_hotkey_service.py"
Start-Sleep -Seconds 2

# 5. Scalper Glaucio SMC 1M
Write-Host "[5/5] Iniciando Scalper Glaucio SMC 1M..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='5. SCALPER GLAUCIO'; `$env:PYTHONIOENCODING='utf-8'; python -u run_scalper_glaucio.py --live"

Write-Host ""
Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host "    TODOS OS 5 TERMINAIS FORAM INICIALIZADOS COM SUCESSO!                      " -ForegroundColor Green
Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host "Dica: Para encerrar qualquer módulo, pressione Ctrl+C na janela correspondente." -ForegroundColor Gray
