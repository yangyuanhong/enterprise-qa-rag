param(
    [Parameter(Mandatory)][string]$HermesHome,
    [Parameter(Mandatory)][int]$KnowledgeBaseId,
    [string]$ApiBaseUrl = 'http://127.0.0.1:5000',
    [string]$McpNamespace = 'enterprise-kb'
)

$ErrorActionPreference = 'Stop'
$hermesDir = (Resolve-Path -LiteralPath $HermesHome).Path
$hermesExe = Join-Path $hermesDir 'bin/hermes.exe'
if (!(Test-Path -LiteralPath $hermesExe -PathType Leaf)) {
    throw "Hermes executable missing: $hermesExe"
}
if ($KnowledgeBaseId -lt 1 -or $ApiBaseUrl -notmatch '^https?://[^\s]+$' -or
    $McpNamespace -notmatch '^[A-Za-z0-9_-]+$') {
    throw 'Invalid knowledge base ID, API URL or MCP server name'
}

$envPath = Join-Path $hermesDir '.env'
$lines = @()
if (Test-Path -LiteralPath $envPath) { $lines = @(Get-Content -LiteralPath $envPath -Encoding UTF8) }
if (!($lines -match '^KB_INTEGRATION_TOKEN=\s*\S')) {
    $secret = Read-Host 'Knowledge base integration token' -AsSecureString
    $token = [System.Net.NetworkCredential]::new('', $secret).Password
    if ($token -notmatch '^[A-Za-z0-9_-]+$') { throw 'Invalid integration token' }
    $lines = @($lines | Where-Object { $_ -notmatch '^KB_INTEGRATION_TOKEN=' })
    $lines += "KB_INTEGRATION_TOKEN=$token"
}
$lines = @($lines | Where-Object {
    $_ -notmatch '^(KB_BRIDGE_ENABLED|KB_BRIDGE_KB_ID|KB_API_BASE_URL|KB_BRIDGE_MCP_NAMESPACE|KB_BRIDGE_MEMORY_ENABLED)='
})
$lines += @(
    'KB_BRIDGE_ENABLED=1'
    "KB_BRIDGE_KB_ID=$KnowledgeBaseId"
    "KB_API_BASE_URL=$ApiBaseUrl"
    "KB_BRIDGE_MCP_NAMESPACE=$McpNamespace"
    'KB_BRIDGE_MEMORY_ENABLED=1'
)
[IO.File]::WriteAllLines($envPath, [string[]]$lines, [Text.UTF8Encoding]::new($false))

$pluginDir = Join-Path $hermesDir 'plugins/enterprise-kb-weixin-bridge'
New-Item -ItemType Directory -Force -Path $pluginDir | Out-Null
foreach ($file in '__init__.py', 'bridge.py', 'followup.py', 'memory.py', 'online_guard.py', 'online_profile.py', 'reply_guard.py', 'ocr_response.py', 'tts_guard.py', 'plugin.yaml') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $pluginDir -Force
}
$nativeDir = Join-Path $env:LOCALAPPDATA 'hermes'
$nativeHome = Get-Item -LiteralPath $nativeDir -ErrorAction SilentlyContinue
if ($nativeHome -and ($nativeHome.FullName -eq $hermesDir -or @($nativeHome.Target) -contains $hermesDir)) {
    $hermesExe = Join-Path $nativeDir 'bin/hermes.exe'
    $env:HERMES_HOME = $null
} else {
    $env:HERMES_HOME = $hermesDir
}
& $hermesExe plugins enable enterprise-kb-weixin-bridge --no-allow-tool-override
if ($LASTEXITCODE -ne 0) { throw 'Could not enable the EnterpriseQABase bridge' }
& $hermesExe gateway restart
if ($LASTEXITCODE -ne 0) { throw 'Could not restart the Hermes gateway' }
& $hermesExe gateway status
if ($LASTEXITCODE -ne 0) { throw 'Hermes gateway status check failed' }
