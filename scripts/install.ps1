param([switch]$Offline)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$tools = Join-Path $root 'tools'
$models = Join-Path $root 'models'
if (!$env:UV_CACHE_DIR) { $env:UV_CACHE_DIR = Join-Path $root 'cache\uv' }
if ($Offline) { $env:UV_OFFLINE = '1' }
$env:UV_PYTHON_INSTALL_DIR = Join-Path $tools 'python'
$env:UV_PYTHON_BIN_DIR = Join-Path $tools 'bin'
foreach ($dir in @($tools,$models,(Join-Path $root "cache"),(Join-Path $root "logs"),(Join-Path $root "data"),(Join-Path $root "outputs"))) { [IO.Directory]::CreateDirectory($dir) | Out-Null }

function Native {
    param([string]$Binary, [string[]]$Arguments)
    & $Binary @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Binary exited with $LASTEXITCODE" }
}

function Fetch {
    param([string]$Url, [string]$Destination, [string]$Hash, [long]$Bytes = 0)
    if ((Test-Path -LiteralPath $Destination) -and ((Get-Item -LiteralPath $Destination).Length -eq $Bytes -or $Bytes -eq 0)) {
        return
    }
    [IO.Directory]::CreateDirectory((Split-Path -Parent $Destination)) | Out-Null
    if ($Offline) { throw "Offline asset missing: $(Split-Path -Leaf $Destination)" }
    $partial = "$Destination.download"
    Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $partial -TimeoutSec 1800
    if ($Bytes -and (Get-Item -LiteralPath $partial).Length -ne $Bytes) { throw "Size mismatch: $Url" }
    if ($Hash -and (Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash -ne $Hash) { throw "Checksum mismatch: $Url" }
    Move-Item -LiteralPath $partial -Destination $Destination -Force
}

function Fetch-Model {
    param([string]$Id, [string]$Dir, [string[]]$Files)
    $missing = @($Files | Where-Object { !(Test-Path -LiteralPath (Join-Path $Dir $_) -PathType Leaf) })
    if (!$missing.Count) { return }
    if ($Offline) { throw "Offline weights missing" }
    $api = "https://www.modelscope.cn/api/v1/models/$Id"
    $entries = (Invoke-RestMethod -UseBasicParsing "$api/repo/files?Revision=master&Recursive=true" -TimeoutSec 45).Data.Files
    foreach ($name in $missing) {
        $asset = $entries | Where-Object Path -eq $name | Select-Object -First 1
        if (!$asset) { throw "Asset unavailable: $Id/$name" }
        Fetch "$api/repo?Revision=master&FilePath=$name" (Join-Path $Dir $name) $asset.Sha256 $asset.Size
    }
}

$appPython = Join-Path $root '.venv\Scripts\python.exe'
$uv = Join-Path $tools 'uv.exe'
Write-Output 'STUDIO_STAGE_RUNTIME'
if (!(Test-Path -LiteralPath $uv)) {
    if ($Offline) { throw "Offline installer missing" }
    $asset = (Invoke-RestMethod -UseBasicParsing 'https://pypi.org/pypi/uv/0.10.12/json').urls |
        Where-Object filename -like '*win_amd64.whl' | Select-Object -First 1
    $archive = Join-Path $tools 'uv.zip'
    Fetch $asset.url $archive $asset.digests.sha256 $asset.size
    $folder = Join-Path $tools 'uv'
    Expand-Archive -LiteralPath $archive -DestinationPath $folder -Force
    $exe = Get-ChildItem -LiteralPath $folder -Recurse -Filter 'uv.exe' | Select-Object -First 1
    Copy-Item -LiteralPath $exe.FullName -Destination $uv
}
function Managed-Python {
    Get-ChildItem -LiteralPath $env:UV_PYTHON_INSTALL_DIR -Directory -ErrorAction SilentlyContinue |
        Where-Object Name -Like 'cpython-3.11.*-windows-*' |
        ForEach-Object { Get-Item -LiteralPath (Join-Path $_.FullName 'python.exe') -ErrorAction SilentlyContinue } |
        Select-Object -Last 1
}
if (!(Test-Path -LiteralPath $appPython)) {
    $basePython = Managed-Python
    if (!$basePython) {
        Native $uv @('python', 'install', '3.11', '--no-bin')
        $basePython = Managed-Python
    }
    if (!$basePython) { throw 'Python 3.11 runtime missing' }
    Native $uv @('venv', '--python', $basePython.FullName, (Join-Path $root '.venv'))
}
$driver = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($driver) {
    & $driver.Source -L | Out-Null
    if ($LASTEXITCODE -ne 0) { $driver = $null }
}
$packages = $null
try {
    $packages = & $appPython -c "import importlib.metadata as m; p={x.metadata['Name'].lower():x.version for x in m.distributions()}; print(' '.join(p.get(k,'') for k in ('torch','torchaudio','voxcpm','torchcodec','safetensors')))"
} catch { $packages = $null }
$torchVersions = if ($driver) { '2.8.0+cu128 2.8.0+cu128' } else { '2.8.0+cpu 2.8.0+cpu' }
Write-Output 'STUDIO_STAGE_PACKAGES'
$installed = $LASTEXITCODE -eq 0 -and $packages -eq "$torchVersions 2.0.3 0.7.0 0.8.0"
if (!$installed) {
if ($driver) {
    $cached = @('torch','torchaudio') | ForEach-Object {
        Join-Path $root "cache\wheels\$_-2.8.0+cu128-cp311-cp311-win_amd64.whl"
    }
    if (!($cached | Where-Object { !(Test-Path -LiteralPath $_ -PathType Leaf) })) {
        Native $uv (@('pip', 'install', '--python', $appPython) + $cached)
    } else {
        Native $uv @('pip', 'install', '--python', $appPython, '--index-url',
            'https://download.pytorch.org/whl/cu128', 'torch==2.8.0+cu128', 'torchaudio==2.8.0+cu128')
    }
} else {
    Native $uv @('pip', 'install', '--python', $appPython, '--index-url',
        'https://download.pytorch.org/whl/cpu', 'torch==2.8.0+cpu', 'torchaudio==2.8.0+cpu')
}
} else {
    Write-Output "Using installed environment: $packages"
}
Native $uv @('pip', 'install', '--python', $appPython, '-r', (Join-Path $root 'requirements.txt'))

$voxFiles = @('config.json', 'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json',
              'tokenization_voxcpm2.py', 'audiovae.pth', 'model.safetensors')
Write-Output 'STUDIO_STAGE_ASSETS'
$voxDir = Join-Path $models 'VoxCPM2'
Fetch-Model 'OpenBMB/VoxCPM2' $voxDir $voxFiles
Fetch-Model 'iic/speech_zipenhancer_ans_multiloss_16k_base' (Join-Path $models 'ZipEnhancer') @('configuration.json','pytorch_model.bin')

$ffmpegPath = Join-Path $tools 'ffmpeg\bin\ffmpeg.exe'
$ffmpegAvailable = (Get-Command ffmpeg -ErrorAction SilentlyContinue) -or (Test-Path -LiteralPath $ffmpegPath)
if (!$ffmpegAvailable) {
    $archive = Join-Path $tools 'ffmpeg.zip'
    Fetch 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' $archive
    $extract = Join-Path $tools 'ffmpeg-extract'
    Expand-Archive -LiteralPath $archive -DestinationPath $extract -Force
    $ffDir = Get-ChildItem -LiteralPath $extract -Directory | Select-Object -First 1
    [IO.Directory]::CreateDirectory((Split-Path -Parent $ffmpegPath)) | Out-Null
    Copy-Item -Path (Join-Path $ffDir.FullName 'bin\*.exe') -Destination (Split-Path -Parent $ffmpegPath)
}

$ownWhisper = Join-Path $tools 'whisper'
$installedAsr = Get-ChildItem -LiteralPath $ownWhisper -Recurse -Filter 'whisper-cli.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
if (!$installedAsr -or !(Get-ChildItem "$ownWhisper\models\ggml-*.bin" -ErrorAction SilentlyContinue)) {
    $archive = Join-Path $tools 'whisper.zip'
    Fetch 'https://github.com/ggml-org/whisper.cpp/releases/download/v1.9.1/whisper-bin-x64.zip' $archive
    Expand-Archive -LiteralPath $archive -DestinationPath $ownWhisper -Force
    Fetch 'https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin' (Join-Path $ownWhisper 'models\ggml-small-q5_1.bin')
}
Write-Output 'STUDIO_STAGE_CHECK'
Native $appPython @((Join-Path $PSScriptRoot 'generate.py'), '--doctor')
