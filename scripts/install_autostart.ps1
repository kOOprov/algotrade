# Автозапуск сервера (сборщик + интерфейс + API + робот) при входе в Windows
# через Планировщик заданий; при падении — перезапуск через минуту.
#
#   powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
#   Убрать:  Unregister-ScheduledTask -TaskName algotrade -Confirm:$false
#
# Логи — в logs\algotrade.log.

$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $python)) { throw "нет $python — сначала установите зависимости (README, шаг 2)" }

$action = New-ScheduledTaskAction -Execute $python -Argument "-m algotrade run" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName "algotrade" -Action $action -Trigger $trigger -Settings $settings `
    -Description "algotrade: сбор свечей T-Invest в PostgreSQL, интерфейс, API, робот" -Force | Out-Null
Start-ScheduledTask -TaskName "algotrade"
Write-Host "Задача algotrade зарегистрирована и запущена. Интерфейс: http://127.0.0.1:8765"
Write-Host "Чтобы ноутбук не засыпал от сети: powercfg /change standby-timeout-ac 0"
