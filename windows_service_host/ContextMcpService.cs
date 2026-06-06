using System.Diagnostics;
using System.Net.Http;
using Microsoft.Extensions.Hosting;

namespace AIStationContextServiceHost;

public sealed class ContextMcpService : BackgroundService
{
    private static readonly TimeSpan HealthProbeTimeout = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan InitialHealthGracePeriod = TimeSpan.FromSeconds(120);
    private readonly ServiceHostSettings _settings;
    private readonly IHostApplicationLifetime _applicationLifetime;
    private readonly object _serviceLogLock = new();
    private readonly object _childLogLock = new();
    private Process? _childProcess;
    private DateTimeOffset _childStartedAt;
    private bool _initialHealthObserved;
    private int _failedHealthChecks;

    public ContextMcpService(ServiceHostSettings settings, IHostApplicationLifetime applicationLifetime)
    {
        _settings = settings;
        _applicationLifetime = applicationLifetime;
    }

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        EnsureDirectories();
        CleanupStateFiles();
        WriteServiceLog($"Starting Windows service host with python {_settings.PythonExe}.");
        StartChildProcess();

        using var timer = new PeriodicTimer(TimeSpan.FromSeconds(5));
        try
        {
            while (await timer.WaitForNextTickAsync(stoppingToken))
            {
                if (_childProcess is null)
                {
                    WriteServiceLog("Child process handle was missing; stopping service.");
                    _applicationLifetime.StopApplication();
                    return;
                }

                if (_childProcess.HasExited)
                {
                    WriteServiceLog($"Child process exited with code {_childProcess.ExitCode}; stopping service for SCM recovery.");
                    CleanupStateFiles();
                    _applicationLifetime.StopApplication();
                    return;
                }

                var healthOk = await ProbeHealthAsync(stoppingToken);
                if (healthOk)
                {
                    _initialHealthObserved = true;
                    _failedHealthChecks = 0;
                    continue;
                }

                if (!_initialHealthObserved)
                {
                    if ((DateTimeOffset.UtcNow - _childStartedAt) > InitialHealthGracePeriod)
                    {
                        WriteServiceLog("Child process never reached a healthy state within the initial grace period; stopping service.");
                        _applicationLifetime.StopApplication();
                        return;
                    }
                    continue;
                }

                _failedHealthChecks += 1;
                if (_failedHealthChecks >= 3)
                {
                    WriteServiceLog("Health endpoint failed three consecutive probes after startup; stopping service for SCM recovery.");
                    _applicationLifetime.StopApplication();
                    return;
                }
            }
        }
        catch (OperationCanceledException)
        {
            WriteServiceLog("Service cancellation requested.");
        }
    }

    public override Task StopAsync(CancellationToken cancellationToken)
    {
        WriteServiceLog("Stopping Windows service host.");
        StopChildProcess();
        CleanupStateFiles();
        return base.StopAsync(cancellationToken);
    }

    private void EnsureDirectories()
    {
        Directory.CreateDirectory(Path.GetDirectoryName(_settings.LogFile)!);
        Directory.CreateDirectory(Path.GetDirectoryName(_settings.HostLogFile)!);
        Directory.CreateDirectory(Path.GetDirectoryName(_settings.PidFile)!);
    }

    private void CleanupStateFiles()
    {
        DeleteIfExists(_settings.SupervisorPidFile);
        var stalePid = ReadPid(_settings.PidFile);
        if (stalePid.HasValue)
        {
            TryKillProcess(stalePid.Value);
        }
        DeleteIfExists(_settings.PidFile);
    }

    private void StartChildProcess()
    {
        var startInfo = new ProcessStartInfo
        {
            FileName = _settings.PythonExe,
            WorkingDirectory = _settings.ProjectRoot,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        startInfo.ArgumentList.Add(_settings.ServerScript);
        startInfo.ArgumentList.Add("--transport");
        startInfo.ArgumentList.Add("http");
        startInfo.ArgumentList.Add("--host");
        startInfo.ArgumentList.Add(_settings.HostAddress);
        startInfo.ArgumentList.Add("--port");
        startInfo.ArgumentList.Add(_settings.Port.ToString());
        startInfo.ArgumentList.Add("--mcp-path");
        startInfo.ArgumentList.Add(_settings.McpPath);
        startInfo.ArgumentList.Add("--log-level");
        startInfo.ArgumentList.Add("info");

        foreach (var pair in _settings.ChildEnvironment)
        {
            startInfo.Environment[pair.Key] = pair.Value;
        }

        var process = new Process { StartInfo = startInfo, EnableRaisingEvents = true };
        if (!process.Start())
        {
            throw new InvalidOperationException("Failed to start ai-station-context child process.");
        }

        _childProcess = process;
        _childStartedAt = DateTimeOffset.UtcNow;
        _initialHealthObserved = false;
        _failedHealthChecks = 0;
        File.WriteAllText(_settings.PidFile, process.Id.ToString(), new System.Text.UTF8Encoding(false));
        _ = PumpStreamAsync(process.StandardOutput, "stdout");
        _ = PumpStreamAsync(process.StandardError, "stderr");
        WriteServiceLog($"Started ai-station-context child pid {process.Id}.");
    }

    private async Task PumpStreamAsync(StreamReader reader, string streamName)
    {
        try
        {
            while (true)
            {
                var line = await reader.ReadLineAsync();
                if (line is null)
                {
                    return;
                }

                WriteChildLog($"[{streamName}] {line}");
            }
        }
        catch (ObjectDisposedException)
        {
            // Child process is shutting down.
        }
    }

    private async Task<bool> ProbeHealthAsync(CancellationToken cancellationToken)
    {
        try
        {
            using var client = new HttpClient { Timeout = HealthProbeTimeout };
            using var request = new HttpRequestMessage(HttpMethod.Get, _settings.HealthUrl);
            request.Headers.ConnectionClose = true;
            using var response = await client.SendAsync(
                request,
                HttpCompletionOption.ResponseHeadersRead,
                cancellationToken);
            return response.IsSuccessStatusCode;
        }
        catch
        {
            return false;
        }
    }

    private void StopChildProcess()
    {
        if (_childProcess is null)
        {
            return;
        }

        try
        {
            if (!_childProcess.HasExited)
            {
                _childProcess.Kill(entireProcessTree: true);
                _childProcess.WaitForExit(5000);
            }
        }
        catch (Exception exc)
        {
            WriteServiceLog($"Child stop encountered an error: {exc.Message}");
        }
        finally
        {
            _childProcess.Dispose();
            _childProcess = null;
        }
    }

    private void WriteServiceLog(string message)
    {
        var line = $"[{DateTimeOffset.Now:yyyy-MM-dd HH:mm:ss}] {message}{Environment.NewLine}";
        lock (_serviceLogLock)
        {
            File.AppendAllText(_settings.HostLogFile, line);
        }
    }

    private void WriteChildLog(string message)
    {
        var line = $"[{DateTimeOffset.Now:yyyy-MM-dd HH:mm:ss}] {message}{Environment.NewLine}";
        lock (_childLogLock)
        {
            File.AppendAllText(_settings.LogFile, line);
        }
    }

    private static int? ReadPid(string path)
    {
        if (!File.Exists(path))
        {
            return null;
        }

        var raw = File.ReadAllText(path).Trim();
        return int.TryParse(raw, out var pid) ? pid : null;
    }

    private static void DeleteIfExists(string path)
    {
        if (File.Exists(path))
        {
            File.Delete(path);
        }
    }

    private static void TryKillProcess(int pid)
    {
        try
        {
            using var process = Process.GetProcessById(pid);
            process.Kill(entireProcessTree: true);
            process.WaitForExit(5000);
        }
        catch
        {
            // Ignore stale or already-exited processes.
        }
    }
}
