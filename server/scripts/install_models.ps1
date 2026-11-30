param([switch]$ReportOnly)

$ErrorActionPreference = 'Stop'
$server = Split-Path -Parent $PSScriptRoot
$path = Join-Path $server '.env'
$url = 'http://127.0.0.1:11434'

function Get-Setting($content, $key, $default) {
    $matchesFound = [regex]::Matches($content, "(?m)^[ \t]*(?:export[ \t]+)?$key[ \t]*=([^\r\n]*)")
    if (!$matchesFound.Count) { return $default }
    return ($matchesFound[$matchesFound.Count-1].Groups[1].Value -split '\s+#', 2)[0].Trim().Trim('"').Trim("'")
}

try {
    $ram = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB
    $cores = (Get-CimInstance Win32_Processor | Measure-Object NumberOfCores -Sum).Sum
    $vram = 0
    $smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if ($smi) {
        $sizes = @(& $smi.Source --query-gpu=memory.total --format=csv,noheader,nounits 2>$null |
            Where-Object { $_ -match '^\s*\d+\s*$' } | ForEach-Object { [int]$_ })
        if ($sizes.Count) { $vram = ($sizes | Measure-Object -Maximum).Maximum / 1024 }
    }
    $store = $env:OLLAMA_MODELS
    if (!$store) { $store = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS','User') }
    if (!$store) { $store = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS','Machine') }
    if (!$store) { $store = Join-Path $env:USERPROFILE '.ollama\models' }
    $free = [IO.DriveInfo]::new([IO.Path]::GetPathRoot([IO.Path]::GetFullPath($store))).AvailableFreeSpace / 1GB
    $tiers = @(
        @{Name='轻量'; Tag='qwen3:4b'; Ram=15; Gpu=0; Disk=8},
        @{Name='标准'; Tag='qwen3:8b'; Ram=15; Gpu=8; Disk=12},
        @{Name='增强'; Tag='qwen3:14b'; Ram=30; Gpu=16; Disk=17},
        @{Name='高配'; Tag='qwen3:32b'; Ram=60; Gpu=24; Disk=30}
    )
    Write-Host ('CPU {0} 核，内存 {1:N1} GiB，模型盘剩余 {2:N1} GiB' -f $cores,$ram,$free)
    if ($vram) { Write-Host ('最大 NVIDIA 显存 {0:N1} GiB' -f $vram) }
    else { Write-Host '未测到 NVIDIA 显存，按 CPU 档估算。' }
    $recommended = 0
    for ($i=0; $i -lt $tiers.Count; $i++) {
        $tier = $tiers[$i]
        if ($cores -ge 4 -and $ram -ge $tier.Ram -and $vram -ge $tier.Gpu -and $free -ge $tier.Disk) {
            $recommended = $i + 1
        }
    }
    for ($i=0; $i -lt $tiers.Count; $i++) {
        $mark = if ($i + 1 -eq $recommended) { '（推荐）' } else { '' }
        Write-Host "$($i+1). $($tiers[$i].Name) $($tiers[$i].Tag)$mark"
    }
    if (!$recommended) { Write-Host '当前资源未达到自动推荐条件，可手动选择已验证的模型。' }
    if ($ReportOnly) { exit 0 }

    $existing = Test-Path -LiteralPath $path
    $original = if ($existing) { [IO.File]::ReadAllText($path) } else { $null }
    $config = if ($existing) { $original } else { [IO.File]::ReadAllText((Join-Path $server '.env.example')) }
    $configuredUrl = Get-Setting $config OLLAMA_BASE_URL $url
    if ($env:OLLAMA_BASE_URL) { $configuredUrl = $env:OLLAMA_BASE_URL }
    if ($configuredUrl.TrimEnd('/') -notin @($url,'http://localhost:11434') -or $env:OLLAMA_HOST) {
        throw '当前配置使用自定义 Ollama 服务，请在推理主机上安装所选模型。'
    }
    foreach ($key in 'LLM_MODEL','EMBEDDING_MODEL','VISION_MODEL','QUERY_REWRITE_MODEL') {
        if (Test-Path "Env:$key") { throw "Windows 环境变量 $key 优先于配置文件，请清除该覆盖后重开向导。" }
    }
    try { $catalog = Invoke-RestMethod "$url/api/tags" -TimeoutSec 5 }
    catch { throw '请先安装并打开 Ollama，然后重新打开模型安装向导。' }
    $choice = (Read-Host '输入档位编号，回车使用推荐，输入 C 自定义，输入 Q 退出').Trim()
    if ($choice -eq 'q') { exit 0 }
    if (!$choice -and $recommended) { $choice = [string]$recommended }
    $disk = 0
    if ($choice -eq 'c') { $model = (Read-Host '输入 Ollama 模型标签').Trim() }
    elseif ($choice -match '^[1-4]$') {
        $selected = $tiers[[int]$choice-1]
        $model = $selected.Tag
        $disk = $selected.Disk
    } else { throw '请选择 1 到 4，或输入 C 自定义。' }
    $embedding = Get-Setting $config EMBEDDING_MODEL 'qwen3-embedding:4b'
    $vision = ''
    if ($ram -ge 30 -and $vram -ge 12) {
        if (((Read-Host '启用文档识图？ [y/N]').Trim()) -eq 'y') { $vision = 'qwen3-vl:8b-instruct'; $disk += 7 }
    }
    $checks = @(
        @{Tag=$model; Required=@('completion','tools')},
        @{Tag=$embedding; Required=@('embedding')}
    )
    if ($vision) { $checks += @{Tag=$vision; Required=@('vision','completion')} }
    foreach ($item in $checks) {
        if ($item.Tag -notmatch '^[a-zA-Z0-9][a-zA-Z0-9_./:-]*$') { throw '模型标签格式有误。' }
    }
    $installed = @($catalog.models | ForEach-Object { $_.name })
    $missing = @($checks | Where-Object { $_.Tag -notin $installed -and "$($_.Tag):latest" -notin $installed })
    if ($missing.Count) {
        Write-Host "待安装模型 $($missing.Tag -join '、')"
        Write-Host '离线交付时，请先导入交付包中的模型，再重新打开向导。'
        if (((Read-Host '从 Ollama 下载缺少的模型？ [y/N]').Trim()) -ne 'y') { exit 0 }
        if ($free -lt $disk) { throw '模型盘空间不足，请清理空间或改选较小的模型。' }
        $ollama = Get-Command ollama.exe -ErrorAction SilentlyContinue
        $exe = if ($ollama) { $ollama.Source } else { Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe' }
        foreach ($item in $missing) {
            & $exe pull $item.Tag
            if ($LASTEXITCODE -ne 0) { throw "下载 $($item.Tag) 失败，可改用离线模型包。" }
        }
    }
    foreach ($item in $checks) {
        $info = Invoke-RestMethod "$url/api/show" -Method Post -ContentType 'application/json' -TimeoutSec 15 -Body (@{model=$item.Tag} | ConvertTo-Json -Compress)
        foreach ($capability in $item.Required) {
            if ($capability -notin $info.capabilities) { throw "模型 $($item.Tag) 缺少 $capability 能力，请另选模型。" }
        }
    }
    Write-Host "问答 $model，向量化 $embedding，识图 $(if ($vision) { $vision } else { '关闭' })"
    if (((Read-Host '保存并应用于下次启动？ [Y/n]').Trim()) -notin @('', 'y')) { exit 0 }
    $settings = [ordered]@{ LLM_MODEL=$model; VISION_MODEL=$vision }
    if (!$existing) { $settings['RERANK_MODEL'] = '' }
    foreach ($key in $settings.Keys) {
        $pattern = "(?m)^[ \t]*(?:export[ \t]+)?$key[ \t]*=[^\r\n]*"
        $line = "$key=$($settings[$key])"
        if ([regex]::IsMatch($config,$pattern)) { $config = [regex]::Replace($config,$pattern,$line) }
        else { $config = $config.TrimEnd() + [Environment]::NewLine + $line + [Environment]::NewLine }
    }
    $temp = Join-Path $server ('.model-setup-' + [guid]::NewGuid() + '.tmp')
    try {
        [IO.File]::WriteAllText($temp,$config,[Text.UTF8Encoding]::new($false))
        if ($existing) {
            if ([IO.File]::ReadAllText($path) -cne $original) { throw '配置已被其他程序更新，请重开向导。' }
            [IO.File]::Replace($temp,$path,($path + '.model-setup.bak'))
        } else { [IO.File]::Move($temp,$path) }
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
    }
    Write-Host '模型设置已保存，重启知识库后生效。'
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}
