# Разрешить входящие подключения к API данных (порт 8800) в частных сетях и Tailscale.
# Запускать от имени администратора:
#   powershell -ExecutionPolicy Bypass -File scripts\open_firewall.ps1
#   Убрать:  Remove-NetFirewallRule -DisplayName "algotrade API"

New-NetFirewallRule -DisplayName "algotrade API" -Direction Inbound -Protocol TCP -LocalPort 8800 `
    -Action Allow -Profile Private,Domain | Out-Null
Write-Host "Порт 8800 открыт для частных сетей. Публичные сети (кафе, гостиницы) — закрыты."
