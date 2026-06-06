param(
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8070,
    [switch]$RequireReady
)

$aiStationRoot = "C:\AI_STATION"
$projectRoot = Split-Path -Parent $PSScriptRoot
$serverScript = Join-Path $PSScriptRoot "ai_station_context_mcp_server.py"
$supervisorScript = Join-Path $PSScriptRoot "context_supervisor.py"
$runtimeResolver = Join-Path $PSScriptRoot "resolve_context_python.py"
$operationsConfigPath = Join-Path $aiStationRoot "hub\config\context\operations.json"
$stateDir = Join-Path $aiStationRoot "hub\data\context\service"
$logDir = Join-Path $aiStationRoot "hub\data\context\logs"
$pidFile = Join-Path $stateDir "context_mcp.pid"
$supervisorPidFile = Join-Path $stateDir "context_supervisor.pid"
$dependencySupervisorPidFile = Join-Path $stateDir "dependency_supervisor.pid"
$sessionStartLockFile = Join-Path $stateDir "session_start.lock"
$logFile = Join-Path $logDir "ai_station_context.log"
$mcpUrl = "http://$HostAddress`:$Port/mcp"
$healthUrl = "http://$HostAddress`:$Port/health"
$readyUrl = "http://$HostAddress`:$Port/ready"
$serviceName = $null
$preferWindowsService = $true
$contextPatterns = @(
    "*ai_station_context_mcp_server.py*",
    "*context_supervisor.py*"
)

if (Test-Path $operationsConfigPath) {
    try {
        $ops = Get-Content -LiteralPath $operationsConfigPath -Raw | ConvertFrom-Json
        $serviceName = $ops.ai_station_context.windows_service.service_name
        if ($null -ne $ops.ai_station_context.windows_service.prefer_windows_service) {
            $preferWindowsService = [bool]$ops.ai_station_context.windows_service.prefer_windows_service
        }
    } catch {
        $serviceName = $null
    }
}

function Test-ListenPort {
    $listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    return $null -ne $listener
}

function Test-HttpEndpoint {
    param(
        [string]$Url,
        [int[]]$AllowedStatusCodes = @(200, 400, 405, 406)
    )

    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 10 -DisableKeepAlive -ErrorAction Stop
        return $AllowedStatusCodes -contains ([int]$response.StatusCode)
    } catch {
        $response = $_.Exception.Response
        if ($null -ne $response -and $null -ne $response.StatusCode) {
            return $AllowedStatusCodes -contains ([int]$response.StatusCode)
        }
        return $false
    }
}

function Test-ContextHttpReady {
    if (-not (Test-ListenPort)) {
        return $false
    }
    if (-not (Test-HttpEndpoint -Url $healthUrl)) {
        return $false
    }
    if ($RequireReady.IsPresent -and -not (Test-HttpEndpoint -Url $readyUrl -AllowedStatusCodes @(200))) {
        return $false
    }
    return $true
}

function Wait-ContextHttpReady {
    param(
        [int]$TimeoutSeconds = 60
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-ContextHttpReady) {
            return $true
        }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Resolve-BootstrapPython {
    $candidates = @(
        "C:\Python314\python.exe",
        (Join-Path $env:LocalAppData "Programs\Python\Python312\python.exe")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) {
            return $candidate
        }
    }
    throw "No bootstrap python executable was available to resolve the ai-station-context runtime."
}

function Resolve-ContextPython {
    if (-not (Test-Path $runtimeResolver)) {
        throw "Context runtime resolver not found at $runtimeResolver"
    }
    $bootstrapPython = Resolve-BootstrapPython
    $resolved = & $bootstrapPython $runtimeResolver
    if ($LASTEXITCODE -ne 0 -or -not $resolved) {
        throw "Failed to resolve the ai-station-context runtime."
    }
    return $resolved.Trim()
}

function Remove-StalePidFile {
    if (-not (Test-Path $pidFile)) {
        return
    }
    $rawPid = (Get-Content -LiteralPath $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $rawPid) {
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        return
    }
    $existing = Get-Process -Id ([int]$rawPid) -ErrorAction SilentlyContinue
    if (-not $existing) {
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        return
    }
    if (-not (Test-ListenPort)) {
        Stop-Process -Id $existing.Id -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 1
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    }
}

function Remove-StaleSupervisorPidFile {
    if (-not (Test-Path $supervisorPidFile)) {
        return
    }
    $rawPid = (Get-Content -LiteralPath $supervisorPidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $rawPid) {
        Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
        return
    }
    $supervisorPid = $null
    try {
        $supervisorPid = [int]$rawPid
    } catch {
        Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
        return
    }
    $existing = Get-Process -Id $supervisorPid -ErrorAction SilentlyContinue
    if (-not $existing) {
        Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
        return
    }

    $processInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $supervisorPid" -ErrorAction SilentlyContinue
    $commandLine = ""
    if ($processInfo -and $processInfo.CommandLine) {
        $commandLine = [string]$processInfo.CommandLine
    }
    $isContextSupervisor = $commandLine -match "context_supervisor\.py"
    $hasExplicitServiceList = $commandLine -match "--service"
    $managesContext = $commandLine -match "ai-station-context"
    if ($isContextSupervisor -and $hasExplicitServiceList -and -not $managesContext) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $dependencySupervisorPidFile) -Force | Out-Null
        Set-Content -LiteralPath $dependencySupervisorPidFile -Value ([string]$supervisorPid) -Encoding UTF8
        Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
        $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -LiteralPath $logFile -Value "[$timestamp] Moved dependency-only supervisor pid $supervisorPid from context supervisor pid file to dependency supervisor pid file."
    }
}

function Get-InstalledService {
    if (-not $serviceName) {
        return $null
    }
    return Get-Service -Name $serviceName -ErrorAction SilentlyContinue
}

function Test-IsElevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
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

function Defer-WindowsServiceRestartRequired {
    param(
        [string]$Message
    )

    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $logFile -Value "[$timestamp] $Message"
    if ($RequireReady.IsPresent) {
        throw "$Message Supervisor fallback was not started because Windows service $serviceName is still running."
    }

    [pscustomobject]@{
        status = "deferred"
        reason = "windows-service-restart-required"
        message = $Message
        mcp_url = $mcpUrl
        health_url = $healthUrl
        ready_url = $readyUrl
        mode = "windows-service"
        service_name = $serviceName
        prefer_windows_service = $preferWindowsService
    } | ConvertTo-Json -Depth 4
    exit 0
}

function Restart-ContextWindowsService {
    param(
        [string]$Reason
    )

    if (-not $serviceName) {
        return $false
    }

    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $logFile -Value "[$timestamp] Restarting Windows service ${serviceName}: $Reason"
    try {
        Stop-Service -Name $serviceName -Force -ErrorAction Stop
    } catch {
        $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -LiteralPath $logFile -Value "[$timestamp] Windows service stop failed for ${serviceName}: $($_.Exception.Message)"
    }

    Start-Sleep -Seconds 2

    try {
        Start-Service -Name $serviceName -ErrorAction Stop
        return $true
    } catch {
        $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -LiteralPath $logFile -Value "[$timestamp] Windows service restart failed for ${serviceName}: $($_.Exception.Message)"
        return $false
    }
}

function Read-OptionalPid {
    param(
        [string]$Path
    )

    if (-not (Test-Path $Path)) {
        return $null
    }
    $rawPid = (Get-Content -LiteralPath $Path -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $rawPid) {
        return $null
    }
    try {
        return [int]$rawPid
    } catch {
        return $null
    }
}

function Invoke-ContextSupervisorStart {
    param(
        [string]$PythonExe
    )

    $stdoutPath = [System.IO.Path]::GetTempFileName()
    $stderrPath = [System.IO.Path]::GetTempFileName()
    try {
        $argumentList = @(
            $supervisorScript,
            "start",
            "--service",
            "ai-station-context"
        )
        $process = Start-Process `
            -FilePath $PythonExe `
            -ArgumentList $argumentList `
            -WorkingDirectory $projectRoot `
            -RedirectStandardOutput $stdoutPath `
            -RedirectStandardError $stderrPath `
            -NoNewWindow `
            -PassThru
        if (-not $process.WaitForExit(180000)) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
            Add-Content -LiteralPath $logFile -Value "[$timestamp] context_supervisor.py start --service ai-station-context timed out after 180s."
            return $false
        }
        $stdout = Get-Content -LiteralPath $stdoutPath -Raw -ErrorAction SilentlyContinue
        $stderr = Get-Content -LiteralPath $stderrPath -Raw -ErrorAction SilentlyContinue
        if ($process.ExitCode -ne 0) {
            $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
            $detail = (@($stderr, $stdout) | Where-Object { $_ -and $_.Trim() }) -join "`n"
            Add-Content -LiteralPath $logFile -Value "[$timestamp] context_supervisor.py start --service ai-station-context failed with exit $($process.ExitCode): $detail"
            return $false
        }
        return $true
    } finally {
        Remove-Item -LiteralPath $stdoutPath, $stderrPath -Force -ErrorAction SilentlyContinue
    }
}

function Get-SessionStartLockStatus {
    if (-not (Test-Path $sessionStartLockFile)) {
        return [pscustomobject]@{
            status = "idle"
            lock_file = $sessionStartLockFile
        }
    }

    try {
        $payload = Get-Content -LiteralPath $sessionStartLockFile -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return [pscustomobject]@{
            status = "invalid"
            lock_file = $sessionStartLockFile
        }
    }

    $ownerPid = $null
    try {
        $ownerPid = [int]$payload.pid
    } catch {
        return [pscustomobject]@{
            status = "invalid"
            lock_file = $sessionStartLockFile
            payload = $payload
        }
    }

    $ownerProcess = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
    if (-not $ownerProcess) {
        return [pscustomobject]@{
            status = "stale"
            lock_file = $sessionStartLockFile
            pid = $ownerPid
            payload = $payload
        }
    }

    $commandLine = [string]$payload.command
    if (-not $commandLine) {
        $processInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerPid" -ErrorAction SilentlyContinue
        if ($processInfo -and $processInfo.CommandLine) {
            $commandLine = [string]$processInfo.CommandLine
        }
    }
    $normalizedCommand = $commandLine.Replace("\", "/").ToLowerInvariant()
    if ($normalizedCommand -notmatch "context_ops\.py" -or $normalizedCommand -notmatch "session-start") {
        return [pscustomobject]@{
            status = "running-other"
            lock_file = $sessionStartLockFile
            pid = $ownerPid
            payload = $payload
            command = $commandLine
        }
    }

    $status = "running"
    try {
        $startedAt = [datetimeoffset]::Parse([string]$payload.started_at)
        if (((Get-Date) - $startedAt.LocalDateTime).TotalSeconds -gt 900) {
            $status = "stuck"
        }
    } catch {
    }

    return [pscustomobject]@{
        status = $status
        lock_file = $sessionStartLockFile
        pid = $ownerPid
        payload = $payload
        command = $commandLine
    }
}

New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
New-Item -ItemType Directory -Path $logDir -Force | Out-Null

Remove-StaleSupervisorPidFile

$installedService = Get-InstalledService
$sessionStartLock = Get-SessionStartLockStatus
if ($sessionStartLock.status -in @("running", "stuck")) {
    if (Test-ContextHttpReady) {
        [pscustomobject]@{
            status = "ok"
            mcp_url = $mcpUrl
            health_url = $healthUrl
            ready_url = $readyUrl
            mode = "already-running"
            arbitration = "session-start-active"
            session_start_lock = $sessionStartLock
        } | ConvertTo-Json -Depth 6
        exit 0
    }

    $message = "Canonical AI_STATION session-start is $($sessionStartLock.status) (pid $($sessionStartLock.pid)); refusing context fallback launch to avoid racing C:\AI_STATION\scripts\start_ai_station_session.cmd."
    if ($RequireReady.IsPresent) {
        throw $message
    }

    [pscustomobject]@{
        status = "deferred"
        reason = "session-start-active"
        message = $message
        session_start_lock = $sessionStartLock
    } | ConvertTo-Json -Depth 6
    exit 0
}

if (Test-ContextHttpReady) {
    if ($installedService -and $installedService.Status -eq "Running") {
        [pscustomobject]@{
            status = "ok"
            mcp_url = $mcpUrl
            health_url = $healthUrl
            ready_url = $readyUrl
            mode = "windows-service"
            service_name = $serviceName
        } | ConvertTo-Json -Depth 4
        exit 0
    }

    if ($preferWindowsService -and $installedService -and (Test-IsElevated)) {
        $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -LiteralPath $logFile -Value "[$timestamp] Context listener exists while Windows service ${serviceName} is stopped; replacing process-launcher fallback with the preferred Windows service."
        Stop-MatchingContextProcesses
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }
}

if (
    (Test-ListenPort) -and
    -not (Test-ContextHttpReady) -and
    -not ($installedService -and $preferWindowsService -and $installedService.Status -eq "Running")
) {
    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $logFile -Value "[$timestamp] Context listener exists but health/ready probes failed; clearing stale context processes before restart."
    Stop-MatchingContextProcesses
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $supervisorPidFile -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}

if (Test-ContextHttpReady) {
    [pscustomobject]@{
        status = "ok"
        mcp_url = $mcpUrl
        health_url = $healthUrl
        ready_url = $readyUrl
        mode = "already-running"
        prefer_windows_service = $preferWindowsService
        service_name = $serviceName
    } | ConvertTo-Json -Depth 4
    exit 0
}

Remove-StalePidFile
Remove-StaleSupervisorPidFile

if ($installedService -and -not $preferWindowsService) {
    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $logFile -Value "[$timestamp] Windows service $serviceName is installed but not preferred for this operator model; using supervisor/process-launcher startup."
}

if ($installedService -and $preferWindowsService) {
    $serviceStartFailed = $false
    if ($installedService.Status -eq "Running") {
        if (-not (Wait-ContextHttpReady -TimeoutSeconds 10)) {
            if (Test-IsElevated) {
                $serviceStartFailed = -not (Restart-ContextWindowsService -Reason "service is running but no healthy HTTP listener is reachable")
            } else {
                $serviceStartFailed = $true
                $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
                Add-Content -LiteralPath $logFile -Value "[$timestamp] Windows service $serviceName is running but no healthy HTTP listener is reachable; elevated restart is required before any fallback is allowed."
            }
        }
    } else {
        try {
            Start-Service -Name $serviceName -ErrorAction Stop
            Start-Sleep -Seconds 2
        } catch {
            $serviceStartFailed = $true
            $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
            Add-Content -LiteralPath $logFile -Value "[$timestamp] Windows service start failed for ${serviceName}: $($_.Exception.Message)"
        }
    }

    $installedService = Get-InstalledService
    $serviceReadyTimeoutSeconds = 60
    if ($RequireReady.IsPresent) {
        $serviceReadyTimeoutSeconds = 120
    }
    if ($installedService -and $installedService.Status -eq "Running" -and (Wait-ContextHttpReady -TimeoutSeconds $serviceReadyTimeoutSeconds)) {
        [pscustomobject]@{
            status = "ok"
            mcp_url = $mcpUrl
            health_url = $healthUrl
            ready_url = $readyUrl
            mode = "windows-service"
            service_name = $serviceName
        } | ConvertTo-Json -Depth 4
        exit 0
    }

    if ($installedService -and $installedService.Status -eq "Running") {
        Defer-WindowsServiceRestartRequired -Message "Windows service $serviceName is running but no healthy HTTP listener is reachable; elevated restart is required and supervisor fallback will not start alongside the running service."
    }

    if (-not $serviceStartFailed) {
        $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -LiteralPath $logFile -Value "[$timestamp] Windows service $serviceName is installed but did not expose a healthy HTTP listener after start attempt. Falling back to supervisor."
    }
}

$pythonExe = Resolve-ContextPython
$supervisorStartAttempted = Invoke-ContextSupervisorStart -PythonExe $pythonExe
$supervisorReadyTimeoutSeconds = 60
if ($RequireReady.IsPresent) {
    $supervisorReadyTimeoutSeconds = 120
}
if (Wait-ContextHttpReady -TimeoutSeconds $supervisorReadyTimeoutSeconds) {
    [pscustomobject]@{
        status = "ok"
        mcp_url = $mcpUrl
        health_url = $healthUrl
        ready_url = $readyUrl
        pid = Read-OptionalPid -Path $pidFile
        python = $pythonExe
        mode = "supervisor-start"
        supervisor_start_attempted = $supervisorStartAttempted
        service_name = $serviceName
        log_file = $logFile
    } | ConvertTo-Json -Depth 4
    exit 0
}

if ($RequireReady.IsPresent) {
    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $logFile -Value "[$timestamp] ai-station-context supervisor-start fallback did not reach required readiness."
    throw "ai-station-context supervisor-start fallback did not reach required readiness. See $logFile."
}

$supervisorProcess = $null
if (Test-Path $supervisorPidFile) {
    $rawSupervisorPid = (Get-Content -LiteralPath $supervisorPidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawSupervisorPid) {
        $supervisorProcess = Get-Process -Id ([int]$rawSupervisorPid) -ErrorAction SilentlyContinue
    }
}

if (-not $supervisorProcess) {
    $argumentList = @(
        $supervisorScript
    )
    $supervisorProcess = Start-Process -FilePath $pythonExe -ArgumentList $argumentList -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru
    if (-not $supervisorProcess) {
        throw "Failed to start ai-station-context supervisor."
    }
    Set-Content -LiteralPath $supervisorPidFile -Value $supervisorProcess.Id
}

[pscustomobject]@{
    status = "ok"
    mcp_url = $mcpUrl
    health_url = $healthUrl
    ready_url = $readyUrl
    pid = Read-OptionalPid -Path $pidFile
    supervisor_pid = $supervisorProcess.Id
    python = $pythonExe
    mode = "supervisor"
    log_file = $logFile
    readiness_deferred = $RequireReady.IsPresent
} | ConvertTo-Json -Depth 4
exit 0
