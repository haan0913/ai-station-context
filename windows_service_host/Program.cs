using AIStationContextServiceHost;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;

var settings = ServiceHostSettings.Load(args);
var builder = Host.CreateApplicationBuilder(args);

builder.Services.AddWindowsService(options => options.ServiceName = settings.ServiceName);
builder.Services.AddSingleton(settings);
builder.Services.AddHostedService<ContextMcpService>();

await builder.Build().RunAsync();
