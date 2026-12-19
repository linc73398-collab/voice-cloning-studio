param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Install', 'Start')]
    [string]$Mode,
    [switch]$Offline,
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [switch]$NoBrowser,
    [switch]$Remote
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$consoleEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $consoleEncoding
$env:PYTHONUTF8 = '1'
$python = Join-Path $root '.venv\Scripts\python.exe'

if ($Mode -eq 'Install') {
    $logs = Join-Path $root 'logs'
    try {
        [IO.Directory]::CreateDirectory($logs) | Out-Null
    } catch {
        Write-Host '当前目录不可写。请先完整解压到有写入权限的文件夹。' -ForegroundColor Red
        exit 1
    }
    $log = Join-Path $logs 'install.log'
    try {
        $lock = [IO.File]::Open((Join-Path $logs 'install.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    } catch {
        Write-Host '无法获取安装锁。如果已经打开了安装窗口，请等待该窗口完成。' -ForegroundColor Yellow
        exit 1
    }
    Write-Host '正在安装运行环境，首次安装可能需要下载数 GB 文件。'
    Write-Host "安装日志：$log"
    $writer = $null
    $result = 0
    $status = @{
        STUDIO_STAGE_RUNTIME = '正在准备项目运行环境…'
        STUDIO_STAGE_PACKAGES = '正在安装依赖，首次安装可能需要几分钟…'
        STUDIO_STAGE_ASSETS = '正在检查声音引擎和音频工具…'
        STUDIO_STAGE_CHECK = '正在检测显卡和运行环境…'
    }
    try {
        $writer = [IO.StreamWriter]::new($log, $false, [Text.UTF8Encoding]::new($true))
        $writer.AutoFlush = $true
        $writer.WriteLine((Get-Date).ToString('yyyy-MM-dd HH:mm:ss'))
        $engine = Join-Path $PSHOME 'powershell.exe'
        $installArguments = @('-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                              '-File', (Join-Path $PSScriptRoot 'install.ps1'))
        if ($Offline) { $installArguments += '-Offline' }
        try {
            # Installer subprocesses send progress to stderr, including on success.
            $ErrorActionPreference = 'Continue'
            & $engine @installArguments 2>&1 | ForEach-Object {
                $line = $_.ToString()
                $writer.WriteLine($line)
                $message = $status[$line.Trim()]
                if ($message) { Write-Host $message }
            }
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = 'Stop'
        }
        if ($code -ne 0) { throw "安装程序退出（代码 $code）。详情见安装日志。" }
        $writer.WriteLine('安装完成。')
        Write-Host '安装完成。现在可以双击 start.bat。' -ForegroundColor Green
    } catch {
        if ($writer) { $writer.WriteLine($_.Exception.Message) }
        Write-Host "安装失败：$($_.Exception.Message)" -ForegroundColor Red
        Write-Host '请查看本窗口和 logs\install.log。修复问题后可以重新运行 install.bat。'
        $result = 1
    } finally {
        if ($writer) { $writer.Dispose() }
        $lock.Dispose()
    }
    exit $result
}

if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    Write-Host '尚未安装运行环境。请在当前文件夹双击 install.bat，安装完成后再启动。' -ForegroundColor Yellow
    exit 1
}

$check = "import importlib.util as u; import sys; sys.exit(not all(u.find_spec(x) for x in ('fastapi', 'uvicorn', 'voxcpm', 'soundfile', 'markdown_it', 'opencc', 'PIL')))"
& $python -c $check
if ($LASTEXITCODE -ne 0) {
    Write-Host '运行依赖尚未安装完成。请等待正在运行的安装窗口，或重新双击 install.bat。' -ForegroundColor Yellow
    exit 1
}

if (!$PSBoundParameters.ContainsKey('Port')) {
    $identityCode = 'from pathlib import Path; import hashlib, os, sys; print(hashlib.sha256(os.path.normcase(str(Path(sys.argv[1]).resolve())).encode()).hexdigest())'
    $identity = & $python -c $identityCode $root
    $freePort = $null
    foreach ($candidate in 8765..8770) {
        $probe = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $candidate)
        $probe.ExclusiveAddressUse = $true
        try {
            $probe.Start()
            if (!$freePort) { $freePort = $candidate }
            continue
        } catch [Net.Sockets.SocketException] {
            # Only reuse an already-open workbench if it is this very directory.
        } finally {
            $probe.Stop()
        }
        if (!$Remote -and $identity) {
            try {
                $address = "http://127.0.0.1:$candidate"
                $running = Invoke-RestMethod -Uri "$address/api/instance" -UseBasicParsing -TimeoutSec 1
                if ($running.instance -eq $identity) {
                    Write-Host "工作台已运行：$address"
                    if (!$NoBrowser) { Start-Process $address }
                    exit 0
                }
            } catch {
                # The occupied port may belong to a different local application.
            }
        }
    }
    if (!$freePort) {
        Write-Host '8765 至 8770 端口均被占用。可重试 start.bat -Port 8876。' -ForegroundColor Yellow
        exit 1
    }
    $Port = $freePort
    if ($Port -ne 8765) { Write-Host "8765 已被其他程序占用，当前工作台使用 $Port。" }
}

$arguments = @('-X', 'utf8', (Join-Path $PSScriptRoot 'server.py'), '--port', $Port)
if (!$NoBrowser) { $arguments += '--open' }
if ($Remote) { $arguments += '--remote' }
Write-Host '工作台运行期间请保持此窗口开启。'
& $python @arguments
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Host '工作台启动失败。请查看上方错误或 logs\server.log。' -ForegroundColor Red
    Write-Host '如果端口被占用，可运行 start.bat -Port 8876，并按窗口中的地址打开。'
}
exit $code
