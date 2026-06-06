param()

$aiStationRoot = "C:\AI_STATION"
$projectRoot = Split-Path -Parent $PSScriptRoot
$operationsConfigPath = Join-Path $aiStationRoot "hub\config\context\operations.json"
$pidFile = Join-Path (Join-Path $aiStationRoot "hub\data\context\service") "context_mcp.pid"
$supervisorPidFile = Join-Path (Join-Path $aiStationRoot "hub\data\context\service") "context_supervisor.pid"
$dependencySupervisorPidFile = Join-Path (Join-Path $aiStationRoot "hub\data\context\service") "dependency_supervisor.pid"
$serviceName = $null
$contextPatterns = @(
    "*ai_station_context_mcp_server.py*",
    "*context_supervisor.py*"
)

if (Test-Path $operationsConfigPath) {
    try {
        $ops = Get-Content -LiteralPath $operationsConfigPath -Raw | ConvertFrom-Json
        $serviceName = $ops.ai_station_context.windows_service.service_name
    } catch {
        $serviceName = $null
    }
}

function Test-IsDependencySupervisorProcess {
    param(
        [string]$CommandLine
    )

    if (-not $CommandLine) {
        return $false
    }
    if ($CommandLine -notmatch "context_supervisor\.py") {
        return $false
    }
    if ($CommandLine -notmatch "--pid-file") {
        return $false
    }
    if ($CommandLine -match "ai-station-context") {
        return $false
    }

    $normalizedCommandLine = $CommandLine.Replace("\", "/")
    $normalizedDependencyPidFile = $dependencySupervisorPidFile.Replace("\", "/")
    return (
        $normalizedCommandLine.IndexOf($normalizedDependencyPidFile, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -or
        $normalizedCommandLine.IndexOf("dependency_supervisor.pid", [System.StringComparison]::OrdinalIgnoreCase) -ge 0
    )
}

function Stop-MatchingContextProcesses {
    $matches = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $commandLine = $_.CommandLine
        $isContextPython = (
            $_.Name -eq "python.exe" -and
            $null -ne $commandLine -and
            ($contextPatterns | Where-Object { $commandLine -like $_ }).Count -gt 0 -and
            -not (Test-IsDependencySupervisorProcess -CommandLine $commandLine)
        )
        ($_.Name -eq "AIStationContextServiceHost.exe") -or $isContextPython
    }

    foreach ($match in $matches) {
        if ($match.ProcessId -eq $PID) {
            continue
        }
        Stop-Process -Id $match.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

if ($serviceName) {
    $service = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
    if ($service -and $service.Status -ne "Stopped") {
        Stop-Service -Name $serviceName -Force
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
        Stop-MatchingContextProcesses
        Write-Output "Stopped ai-station-context Windows service $serviceName."
        exit 0
    }
}

if (Test-Path $pidFile) {
    $rawPid = (Get-Content -LiteralPath $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    $stoppedPid = $null
    if ($rawPid) {
        $process = Get-Process -Id ([int]$rawPid) -ErrorAction SilentlyContinue
        if ($process) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            $stoppedPid = $process.Id
        }
    }
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
    Stop-MatchingContextProcesses
    if ($stoppedPid) {
        Write-Output "Stopped ai-station-context pid $stoppedPid."
    } else {
        Write-Output "Removed ai-station-context PID file and stopped matching context processes."
    }
    exit 0
}

if (Test-Path $supervisorPidFile) {
    $rawSupervisorPid = (Get-Content -LiteralPath $supervisorPidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawSupervisorPid) {
        $supervisor = Get-Process -Id ([int]$rawSupervisorPid) -ErrorAction SilentlyContinue
        if ($supervisor) {
            Stop-Process -Id $supervisor.Id -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
            Stop-MatchingContextProcesses
            Write-Output "Stopped ai-station-context supervisor pid $($supervisor.Id)."
            exit 0
        }
    }
    Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
}

if (-not (Test-Path $pidFile)) {
    Write-Output "ai-station-context is not running."
    exit 0
}

$rawPid = (Get-Content -LiteralPath $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
if (-not $rawPid) {
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    Write-Output "Removed empty PID file."
    exit 0
}

$process = Get-Process -Id ([int]$rawPid) -ErrorAction SilentlyContinue
if (-not $process) {
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    Stop-MatchingContextProcesses
    Write-Output "Removed stale PID file."
    exit 0
}

Stop-Process -Id $process.Id -Force
Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
Stop-MatchingContextProcesses
Write-Output "Stopped ai-station-context pid $($process.Id)."
