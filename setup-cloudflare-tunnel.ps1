# Pushkar Arbitrage Cloudflare Tunnel setup
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$tunnelName = "arbitrage-trading"
$hostname = "trade.akparbitragepusk.trade"
$originUrl = "http://127.0.0.1:8888"
$cryptoHostname = "crypto.akparbitragepusk.trade"
$cryptoOriginUrl = "http://127.0.0.1:5175"
$cloudflaredDir = Join-Path $env:USERPROFILE ".cloudflared"
$certPath = Join-Path $cloudflaredDir "cert.pem"

if (-not (Get-Command cloudflared -ErrorAction SilentlyContinue)) {
    throw "cloudflared is not installed or is not on PATH."
}

if (-not (Test-Path $certPath)) {
    Write-Host "Opening Cloudflare login. Sign in and authorize this domain, then return here." -ForegroundColor Yellow
    cloudflared tunnel login
}

if (-not (Test-Path $certPath)) {
    throw "Cloudflare authorization is incomplete. cert.pem was not created."
}

$existingTunnels = cloudflared tunnel list --output json | ConvertFrom-Json
$tunnel = $existingTunnels | Where-Object { $_.name -eq $tunnelName } | Select-Object -First 1

if (-not $tunnel) {
    Write-Host "Creating tunnel '$tunnelName'..." -ForegroundColor Cyan
    cloudflared tunnel create $tunnelName
    $existingTunnels = cloudflared tunnel list --output json | ConvertFrom-Json
    $tunnel = $existingTunnels | Where-Object { $_.name -eq $tunnelName } | Select-Object -First 1
}

if (-not $tunnel) {
    throw "Tunnel '$tunnelName' could not be created or found."
}

$tunnelId = [string]$tunnel.id
$credentialsFile = Join-Path $cloudflaredDir "$tunnelId.json"
if (-not (Test-Path $credentialsFile)) {
    throw "Tunnel credentials file was not found: $credentialsFile"
}

$configPath = Join-Path $PSScriptRoot "cloudflared\config.yml"
$config = @"
tunnel: $tunnelId
credentials-file: $credentialsFile

ingress:
  - hostname: $hostname
    service: $originUrl
  - hostname: $cryptoHostname
    service: $cryptoOriginUrl
  - service: http_status:404
"@
Set-Content -Path $configPath -Value $config -Encoding ascii

foreach ($routeHostname in @($hostname, $cryptoHostname)) {
    Write-Host "Routing $routeHostname to tunnel '$tunnelName'..." -ForegroundColor Cyan
    cloudflared tunnel route dns --overwrite-dns $tunnelName $routeHostname
}

Write-Host "Validating tunnel configuration..." -ForegroundColor Cyan
cloudflared tunnel --config $configPath ingress validate

Write-Host ""
Write-Host "Configuration complete." -ForegroundColor Green
Write-Host "Start the app: .\run.ps1"
Write-Host "Ensure the crypto project is running at $cryptoOriginUrl."
Write-Host "Start the tunnel: cloudflared tunnel --config `"$configPath`" run"
