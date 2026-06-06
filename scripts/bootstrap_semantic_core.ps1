param(
    [string]$PythonPath = "C:\Users\amirk\AppData\Local\Programs\Python\Python312\python.exe",
    [switch]$SkipUvInstall,
    [string]$TorchPackage = $env:SEMANTIC_CORE_TORCH_PACKAGE,
    [string]$TorchIndexUrl = $env:SEMANTIC_CORE_TORCH_INDEX_URL,
    [switch]$SkipCudaTorch
)

$root = "C:\AI_STATION"
$venvPath = Join-Path $root "venvs\semantic-core"
$projectRoot = Join-Path $root "projects\source\ai_station_context"
$requirements = Join-Path $projectRoot "requirements.lock.txt"
$uvLock = Join-Path $projectRoot "uv.lock"
$tmpRoot = Join-Path $root "hub\data\context\tmp\semantic-core"
$venvSitePackages = Join-Path $venvPath "Lib\site-packages"

if ([string]::IsNullOrWhiteSpace($TorchPackage)) {
    $TorchPackage = "torch==2.11.0+cu130"
}
if ([string]::IsNullOrWhiteSpace($TorchIndexUrl)) {
    $TorchIndexUrl = "https://download.pytorch.org/whl/cu130"
}

function Test-NvidiaGpuAvailable {
    $nvidiaSmi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if (-not $nvidiaSmi) {
        return $false
    }

    & $nvidiaSmi.Source --query-gpu=name --format=csv,noheader 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}

function Assert-CudaTorchReady {
    param([string]$PythonExe)

    & $PythonExe -c @"
import torch
if not torch.cuda.is_available():
    raise SystemExit(f"CUDA Torch is not available: torch={torch.__version__} cuda={torch.version.cuda}")
print(f"CUDA Torch ready: torch={torch.__version__} cuda={torch.version.cuda} device={torch.cuda.get_device_name(0)}")
"@
    if ($LASTEXITCODE -ne 0) {
        throw "semantic-core Torch runtime is not CUDA-capable after install."
    }
}

if (-not (Test-Path $PythonPath)) {
    throw "Preferred Python 3.12 runtime not found at $PythonPath"
}

New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null
$env:TEMP = $tmpRoot
$env:TMP = $tmpRoot

if (-not (Test-Path $venvPath)) {
    & $PythonPath -m venv $venvPath
}

$pythonExe = Join-Path $venvPath "Scripts\python.exe"
if (-not (Test-Path $pythonExe)) {
    throw "semantic-core venv creation did not produce $pythonExe"
}

$pipProbe = & $pythonExe -m pip --version 2>$null
$venvHasPip = $LASTEXITCODE -eq 0
New-Item -ItemType Directory -Path $venvSitePackages -Force | Out-Null

$uvProbe = & $pythonExe -m uv --version 2>$null
$venvHasUv = $LASTEXITCODE -eq 0

if (-not $venvHasUv -and -not $SkipUvInstall -and $venvHasPip) {
    & $pythonExe -m pip install --upgrade pip
    & $pythonExe -m pip install uv
    $uvProbe = & $pythonExe -m uv --version 2>$null
    $venvHasUv = $LASTEXITCODE -eq 0
}

if ($venvHasUv -and $venvHasPip) {
    & $pythonExe -m pip install --upgrade pip
    & $pythonExe -m uv pip sync --python $pythonExe $requirements
} elseif ($venvHasPip) {
    & $pythonExe -m pip install --upgrade pip
    & $pythonExe -m pip install -r $requirements
} else {
    Write-Warning "semantic-core venv pip is unavailable; using the base Python 3.12 installer to populate venv site-packages."
    & $PythonPath -m pip install --upgrade --target $venvSitePackages pip
    & $PythonPath -m pip install --disable-pip-version-check --no-warn-script-location --upgrade --target $venvSitePackages -r $requirements
}

if (-not $SkipCudaTorch) {
    if (Test-NvidiaGpuAvailable) {
        Write-Output "Installing CUDA Torch for semantic-core from $TorchIndexUrl ($TorchPackage)"
        & $pythonExe -m pip install --upgrade --index-url $TorchIndexUrl $TorchPackage
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to install CUDA Torch package $TorchPackage from $TorchIndexUrl"
        }
        Assert-CudaTorchReady -PythonExe $pythonExe
    } else {
        Write-Warning "nvidia-smi did not report an NVIDIA GPU. Leaving semantic-core Torch in CPU/default mode. Use -SkipCudaTorch to make this explicit on CPU-only hosts."
    }
}

if (-not (Test-Path $uvLock)) {
    Write-Warning "uv.lock is not present yet. requirements.lock.txt is still acting as the bridge lockfile."
}

Write-Output "semantic-core runtime bootstrapped at $venvPath"
