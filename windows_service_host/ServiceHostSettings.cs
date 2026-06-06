using System.Text.Json;

namespace AIStationContextServiceHost;

public sealed class ServiceHostSettings
{
    public required string AiStationRoot { get; init; }
    public required string ProjectRoot { get; init; }
    public required string ServiceName { get; init; }
    public required string DisplayName { get; init; }
    public required string Description { get; init; }
    public required string PythonExe { get; init; }
    public required string ServerScript { get; init; }
    public required string LogFile { get; init; }
    public required string HostLogFile { get; init; }
    public required string PidFile { get; init; }
    public required string SupervisorPidFile { get; init; }
    public required string HealthUrl { get; init; }
    public required string ReadyUrl { get; init; }
    public required string HostAddress { get; init; }
    public required int Port { get; init; }
    public required string McpPath { get; init; }
    public required IReadOnlyDictionary<string, string> ChildEnvironment { get; init; }

    public static ServiceHostSettings Load(string[] args)
    {
        var aiStationRoot = ResolveAiStationRoot(args);
        var operationsPath = Path.Combine(aiStationRoot, "hub", "config", "context", "operations.json");
        var servicesPath = Path.Combine(aiStationRoot, "hub", "config", "context", "services.json");
        var runtimePath = Path.Combine(aiStationRoot, "hub", "config", "context", "runtime.json");

        using var operationsDocument = JsonDocument.Parse(File.ReadAllText(operationsPath));
        using var servicesDocument = JsonDocument.Parse(File.ReadAllText(servicesPath));
        using var runtimeDocument = JsonDocument.Parse(File.ReadAllText(runtimePath));

        var serviceSettings = operationsDocument.RootElement
            .GetProperty("ai_station_context")
            .GetProperty("windows_service");
        var aiStationContext = servicesDocument.RootElement
            .GetProperty("services")
            .GetProperty("ai-station-context");
        var runtimeSettings = runtimeDocument.RootElement;
        var semanticCore = runtimeSettings.GetProperty("semantic_core");

        var healthUrl = aiStationContext.GetProperty("health_url").GetString() ?? "http://127.0.0.1:8070/health";
        var readyUrl = aiStationContext.GetProperty("ready_url").GetString() ?? "http://127.0.0.1:8070/ready";
        var mcpUrl = aiStationContext.GetProperty("url").GetString() ?? "http://127.0.0.1:8070/mcp";
        var mcpUri = new Uri(mcpUrl);

        var pythonCandidates = new List<string?>
        {
            Path.Combine(semanticCore.GetProperty("venv_path").GetString() ?? string.Empty, "Scripts", "python.exe"),
            semanticCore.GetProperty("preferred_python").GetString(),
            semanticCore.GetProperty("fallback_python").GetString(),
        };
        var pythonExe = pythonCandidates
            .Where(candidate => !string.IsNullOrWhiteSpace(candidate) && File.Exists(candidate))
            .FirstOrDefault();
        if (pythonExe is null)
        {
            throw new InvalidOperationException("No usable Python runtime could be found for ai-station-context.");
        }

        var childEnvironment = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (runtimeSettings.TryGetProperty("shared_service_env", out var sharedEnv))
        {
            foreach (var property in sharedEnv.EnumerateObject())
            {
                childEnvironment[property.Name] = property.Value.GetString() ?? string.Empty;
            }
        }

        var enableOfflineEnv = false;
        if (runtimeSettings.TryGetProperty("huggingface_cache_probes", out var cacheProbes))
        {
            enableOfflineEnv = cacheProbes.EnumerateArray().Any(item => File.Exists(item.GetString()) || Directory.Exists(item.GetString()));
        }
        if (enableOfflineEnv && runtimeSettings.TryGetProperty("offline_env", out var offlineEnv))
        {
            foreach (var property in offlineEnv.EnumerateObject())
            {
                childEnvironment[property.Name] = property.Value.GetString() ?? string.Empty;
            }
        }

        childEnvironment["AI_STATION_ROOT"] = aiStationRoot;
        childEnvironment["PYTHONUNBUFFERED"] = "1";

        return new ServiceHostSettings
        {
            AiStationRoot = aiStationRoot,
            ProjectRoot = Path.Combine(aiStationRoot, "projects", "source", "ai_station_context"),
            ServiceName = serviceSettings.GetProperty("service_name").GetString() ?? "AIStationContextMCP",
            DisplayName = serviceSettings.GetProperty("display_name").GetString() ?? "AI_STATION Context MCP",
            Description = serviceSettings.GetProperty("description").GetString() ?? "Canonical semantic context layer for AI_STATION agents.",
            PythonExe = pythonExe,
            ServerScript = Path.Combine(aiStationRoot, "projects", "source", "ai_station_context", "scripts", "ai_station_context_mcp_server.py"),
            LogFile = Path.Combine(aiStationRoot, "hub", "data", "context", "logs", "ai_station_context.log"),
            HostLogFile = Path.Combine(aiStationRoot, "hub", "data", "context", "logs", "ai_station_context_service_host.log"),
            PidFile = Path.Combine(aiStationRoot, "hub", "data", "context", "service", "context_mcp.pid"),
            SupervisorPidFile = Path.Combine(aiStationRoot, "hub", "data", "context", "service", "context_supervisor.pid"),
            HealthUrl = healthUrl,
            ReadyUrl = readyUrl,
            HostAddress = mcpUri.Host,
            Port = mcpUri.Port,
            McpPath = mcpUri.AbsolutePath,
            ChildEnvironment = childEnvironment,
        };
    }

    private static string ResolveAiStationRoot(string[] args)
    {
        for (var index = 0; index < args.Length; index += 1)
        {
            if (!string.Equals(args[index], "--ai-station-root", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            if (index + 1 >= args.Length)
            {
                throw new InvalidOperationException("--ai-station-root requires a value.");
            }

            return Path.GetFullPath(args[index + 1]);
        }

        var fromEnvironment = Environment.GetEnvironmentVariable("AI_STATION_ROOT");
        if (!string.IsNullOrWhiteSpace(fromEnvironment))
        {
            return Path.GetFullPath(fromEnvironment);
        }

        return @"C:\AI_STATION";
    }
}
