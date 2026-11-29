$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$cf = Get-Command cloudflared -ErrorAction SilentlyContinue
if (-not $cf) {
    $candidates = @(
        "C:\Program Files (x86)\cloudflared\cloudflared.exe",
        "C:\Program Files\cloudflared\cloudflared.exe"
    )
    $found = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $found) {
        Write-Error "cloudflared not found. Install it with: winget install Cloudflare.cloudflared"
    }
    $cfPath = $found
} else {
    $cfPath = $cf.Source
}

$port = if ($env:APP_PORT) { $env:APP_PORT } else { "4009" }
Write-Host "Starting EduVista backend on http://127.0.0.1:$port ..."
$server = Start-Process -FilePath python -ArgumentList "-m", "app.main" -PassThru -NoNewWindow

try {
    Start-Sleep -Seconds 2
    Write-Host "Starting Cloudflare free HTTPS tunnel (HTTP/2, press Ctrl+C to stop)..."
    & $cfPath tunnel --protocol http2 --url "http://127.0.0.1:$port"
} finally {
    if ($server -and -not $server.HasExited) {
        Stop-Process -Id $server.Id -Force
    }
}
