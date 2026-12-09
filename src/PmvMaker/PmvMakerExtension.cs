using System.Diagnostics;
using System.IO.Compression;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text.Json;
using Cove.Core.Entities;
using Cove.Core.Enums;
using Cove.Core.Auth;
using Cove.Core.Interfaces;
using Cove.Data;
using Cove.Plugins;
using Cove.Sdk;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.AspNetCore.Routing;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;

namespace Cove.PmvMaker;

public sealed class PmvMakerExtension : IExtension, IUIExtension, IApiExtension, IStatefulExtension
{
    public const string ExtensionId = "io.github.jiwenjimiran.auto-pmv-maker";
    private const string SettingsTab = "auto-pmv-maker";
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);
    private static readonly HashSet<string> AudioUploadExtensions = new(StringComparer.OrdinalIgnoreCase)
        { ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".aiff" };
    private const long MaxAudioUploadBytes = 200L * 1024 * 1024;
    private static readonly SemaphoreSlim OrderGate = new(1, 1);
    private readonly System.Collections.Concurrent.ConcurrentDictionary<string, string> _acceptedOrders = new();
    private IExtensionStore? _store;
    private IExtensionServiceScopeFactory? _scopes;
    private LocalCompanion? _local;
    private readonly HttpClient _http = new() { Timeout = TimeSpan.FromSeconds(20) };

    public string Id => ExtensionId;
    public string Name => "Auto PMV Maker";
    public string Version => "0.3.2";
    public string? Description => "Song-led DaVinci Resolve Studio PMVs for Cove.";
    public string? Author => "jiwenji";
    public string? Url => null;
    public string? IconUrl => null;
    public string? MinCoveVersion => "1.5.1";
    public IReadOnlyList<string> Categories => ["video", "automation", "tools"];

    public void ConfigureServices(IServiceCollection services, ExtensionContext context)
    {
        services.AddScoped<ISourceResolver, SourceResolver>();
        _local ??= new LocalCompanion(Path.Combine(context.DataDirectory, ExtensionId, "companion", "AutoPmvMakerCompanion.zip"));
    }
    public void SetStore(IExtensionStore store) => _store = store;
    public async Task InitializeAsync(IServiceProvider services, CancellationToken ct = default)
    {
        _scopes = services.GetRequiredService<IExtensionServiceScopeFactory>();
        if ((await SettingsAsync(ct)).CompanionMode == "auto" && _local is not null)
            await _local.EnsureRunningAsync(ct);
    }
    public async Task ShutdownAsync(CancellationToken ct = default)
    {
        if (_local is not null) await _local.StopAsync(ct);
    }

    public UIManifest GetUIManifest() => new()
    {
        // Its own entry under Settings → Extensions (route /settings/auto-pmv-maker),
        // holding the panel, instead of a panel below the installed-extension list.
        SettingsTabs = [new UISettingsTab(SettingsTab, "Auto PMV Maker", ExtensionId, Order: 270, Icon: "monitor",
            Description: "Companion connection, renderer checks and default PMV settings.")],
        SettingsPanels = [new UISettingsPanel($"{ExtensionId}:settings", "Auto PMV Maker", ExtensionId, "PmvSettingsPanel", 270, SettingsTab)],
        Actions =
        [
            new("pmv-video-bulk", "Create PMV", ExtensionId, "bulk", ["video"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" },
            new("pmv-performer-bulk", "Create PMV", ExtensionId, "bulk", ["performer"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" },
            new("pmv-studio-bulk", "Create PMV", ExtensionId, "bulk", ["studio"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" },
            new("pmv-tag-bulk", "Create PMV", ExtensionId, "bulk", ["tag"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" },
            new("pmv-segment-bulk", "Create PMV", ExtensionId, "bulk", ["segment"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "segments.read" },
            new("pmv-video-detail", "Create PMV", ExtensionId, "toolbar", ["video"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" }
            ,new("pmv-performer-detail", "Create PMV from filtered videos", ExtensionId, "toolbar", ["performer"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" }
            ,new("pmv-studio-detail", "Create PMV from filtered videos", ExtensionId, "toolbar", ["studio"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" }
            ,new("pmv-tag-detail", "Create PMV from filtered segments", ExtensionId, "toolbar", ["tag"], "Clapperboard", HandlerName: "openPmv") { RequiredPermission = "videos.read" }
        ],
        Slots = [new UISlotContribution($"{ExtensionId}:launcher", "app-floating-ui", ExtensionId, ComponentName: "PmvLauncher")]
    };

    public void MapEndpoints(IEndpointRouteBuilder endpoints)
    {
        MapGetResult(endpoints, "/api/ext/pmv/settings", async (HttpContext ctx) => Results.Json(PublicSettings(await SettingsAsync(ctx.RequestAborted)), Json))
            .RequireCovePermission("system.settings.write");
        MapGetResult(endpoints, "/api/ext/pmv/scan-roots", (HttpContext ctx) =>
        {
            var roots = ctx.RequestServices.GetService<CoveConfiguration>()?.CovePaths
                .Where(path => !path.ExcludeVideo && !string.IsNullOrWhiteSpace(path.Path))
                .Select(path => new { name = path.Path, path = path.Path, hasChildren = true })
                .ToArray() ?? [];
            return Task.FromResult<IResult>(Results.Json(roots, Json));
        }).RequireCovePermission("system.settings.write");
        MapGetResult(endpoints, "/api/ext/pmv/folders", (HttpContext ctx) =>
        {
            try
            {
                var requested = ctx.Request.Query["path"].ToString();
                if (string.IsNullOrWhiteSpace(requested))
                {
                    var drives = DriveInfo.GetDrives().Where(drive => Directory.Exists(drive.RootDirectory.FullName))
                        .Select(drive => new { name = drive.RootDirectory.FullName, path = drive.RootDirectory.FullName, hasChildren = true })
                        .ToArray();
                    return Task.FromResult<IResult>(Results.Json(drives, Json));
                }
                var full = Path.GetFullPath(requested);
                if (!Path.IsPathRooted(requested) || !Directory.Exists(full))
                    return Task.FromResult<IResult>(Results.BadRequest(new { message = "That folder is unavailable to Cove." }));
                var folders = Directory.EnumerateDirectories(full)
                    .Select(path => new { name = Path.GetFileName(Path.TrimEndingDirectorySeparator(path)), path, hasChildren = true })
                    .OrderBy(folder => folder.name, StringComparer.OrdinalIgnoreCase).ToArray();
                return Task.FromResult<IResult>(Results.Json(folders, Json));
            }
            catch (Exception ex) when (ex is ArgumentException or IOException or UnauthorizedAccessException)
            {
                return Task.FromResult<IResult>(Results.BadRequest(new { message = "Cove cannot browse this folder: " + ex.Message }));
            }
        }).RequireCovePermission("system.settings.write");
        MapPostResult(endpoints, "/api/ext/pmv/upload-audio", async (HttpContext ctx) =>
        {
            var extension = ctx.Request.Headers["X-PMV-Extension"].ToString().ToLowerInvariant();
            if (!AudioUploadExtensions.Contains(extension) || ctx.Request.ContentLength > MaxAudioUploadBytes)
                return Results.BadRequest(new { message = "Choose an audio file under 200 MB (MP3, WAV, FLAC, M4A, AAC, OGG, OPUS, or AIFF)." });
            var sizeFeature = ctx.Features.Get<IHttpMaxRequestBodySizeFeature>();
            if (sizeFeature is { IsReadOnly: false }) sizeFeature.MaxRequestBodySize = MaxAudioUploadBytes;
            var temp = Path.Combine(Path.GetTempPath(), "pmvmaker-song-" + Guid.NewGuid().ToString("N"));
            try
            {
                long length = 0;
                await using (var file = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                {
                    var buffer = new byte[1024 * 1024];
                    int read;
                    while ((read = await ctx.Request.Body.ReadAsync(buffer, ctx.RequestAborted)) > 0)
                    {
                        length += read;
                        if (length > MaxAudioUploadBytes)
                            return Results.BadRequest(new { message = "The song file is larger than 200 MB." });
                        await file.WriteAsync(buffer.AsMemory(0, read), ctx.RequestAborted);
                    }
                }
                if (length == 0) return Results.BadRequest(new { message = "Choose an audio file first." });
                var settings = await EffectiveSettingsAsync(ctx.RequestAborted);
                using var post = NewRequest(HttpMethod.Post, settings, "uploads");
                post.Headers.TryAddWithoutValidation("X-PMV-Extension", extension);
                post.Content = new StreamContent(File.OpenRead(temp));
                post.Content.Headers.ContentType = new MediaTypeHeaderValue("application/octet-stream");
                post.Content.Headers.ContentLength = length;
                using var client = new HttpClient { Timeout = TimeSpan.FromMinutes(5) };
                using var response = await client.SendAsync(post, ctx.RequestAborted);
                var result = await response.Content.ReadFromJsonAsync<JsonElement>(Json, ctx.RequestAborted);
                if (!response.IsSuccessStatusCode)
                    return Results.BadRequest(new { message = result.TryGetProperty("message", out var error)
                        ? error.GetString() : "The companion could not read this song." });
                return Results.Json(result, Json);
            }
            catch (Exception ex) when (ex is IOException or HttpRequestException or InvalidOperationException)
            {
                return Results.BadRequest(new { message = "Song upload failed: " + ex.Message });
            }
            finally { File.Delete(temp); }
        }).RequireCovePermission("videos.read").RequireCovePermission("jobs.run");
        MapDeleteResult(endpoints, "/api/ext/pmv/uploads/{id}", async (HttpContext ctx) =>
        {
            var id = ctx.Request.RouteValues["id"]?.ToString() ?? "";
            if (!Guid.TryParseExact(id, "N", out _)) return Results.BadRequest(new { message = "Invalid uploaded song ID." });
            try
            {
                using var request = NewRequest(HttpMethod.Delete, await EffectiveSettingsAsync(ctx.RequestAborted), "uploads/" + id);
                using var response = await _http.SendAsync(request, ctx.RequestAborted);
                response.EnsureSuccessStatusCode();
                return Results.Json(new { deleted = true }, Json);
            }
            catch (Exception ex) { return Results.BadRequest(new { message = ex.Message }); }
        }).RequireCovePermission("videos.read").RequireCovePermission("jobs.run");
        MapGetResult(endpoints, "/api/ext/pmv/local-companion", async (HttpContext ctx) =>
        {
            var settings = await SettingsAsync(ctx.RequestAborted);
            if (settings.CompanionMode == "auto" && _local is not null)
                await _local.EnsureRunningAsync(ctx.RequestAborted);
            return Results.Json(_local?.Status ?? new LocalCompanionStatus(false, false, "Local companion control is unavailable."), Json);
        }).RequireCovePermission("system.settings.write");
        MapPostResult(endpoints, "/api/ext/pmv/local-companion/start", async (HttpContext ctx) =>
        {
            if ((await SettingsAsync(ctx.RequestAborted)).CompanionMode != "auto")
                return Results.BadRequest(new { message = "Switch to automatic local mode first." });
            return Results.Json(_local is null
                ? new LocalCompanionStatus(false, false, "Local companion control is unavailable.")
                : await _local.RestartAsync(ctx.RequestAborted), Json);
        }).RequireCovePermission("system.settings.write");
        MapGetResult(endpoints, "/api/ext/pmv/defaults", async (HttpContext ctx) =>
        {
            var settings = await SettingsAsync(ctx.RequestAborted);
            return Results.Json(new { settings.DefaultAudioKind, settings.DefaultFaceGender, settings.Defaults }, Json);
        })
            .RequireCovePermission("videos.read");
        MapGetResult(endpoints, "/api/ext/pmv/performers", async (HttpContext ctx) =>
        {
            var query = ctx.Request.Query["q"].ToString().Trim();
            if (query.Length < 2) return Results.Json(Array.Empty<object>(), Json);
            await using var scope = _scopes!.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<CoveContext>();
            var performers = await db.Performers.AsNoTracking().Where(p => p.Name.Contains(query))
                .OrderBy(p => p.Name).Take(30).Select(p => new { p.Id, p.Name, p.Gender,
                    HasReference = p.ImageBlobId != null || p.ImageOverrideBlobId != null || db.Faces.Any(f => f.PerformerId == p.Id && !f.Ignored && (f.CoverBlobId != null || f.DetectionCount > 0)) })
                .ToArrayAsync(ctx.RequestAborted);
            return Results.Json(performers, Json);
        }).RequireCovePermission("performers.read");
        MapGetResult(endpoints, "/api/ext/pmv/segment-tags", async (HttpContext ctx) =>
        {
            var query = ctx.Request.Query["q"].ToString().Trim();
            var ids = ctx.Request.Query["ids"].ToString().Split(',', StringSplitOptions.RemoveEmptyEntries)
                .Select(value => int.TryParse(value, out var id) ? id : 0).Where(id => id > 0).Distinct().Take(100).ToArray();
            await using var scope = _scopes!.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<CoveContext>();
            var tagQuery = db.Tags.AsNoTracking();
            if (ids.Length > 0)
                tagQuery = tagQuery.Where(tag => ids.Contains(tag.Id));
            else
            {
                tagQuery = tagQuery.Where(tag => db.Segments.Any(segment => segment.HostType == SegmentHostType.Video
                    && segment.TagId == tag.Id && segment.EndSec > segment.StartSec));
                if (query.Length > 0)
                {
                    var pattern = "%" + query.Replace("\\", "\\\\").Replace("%", "\\%").Replace("_", "\\_") + "%";
                    tagQuery = tagQuery.Where(tag => EF.Functions.ILike(tag.Name, pattern, "\\"));
                }
            }
            var tags = await tagQuery.OrderBy(tag => tag.Name).Take(100)
                .Select(tag => new { tag.Id, tag.Name,
                    HasTimedSegments = db.Segments.Any(segment => segment.HostType == SegmentHostType.Video
                        && segment.TagId == tag.Id && segment.EndSec > segment.StartSec) })
                .ToArrayAsync(ctx.RequestAborted);
            var principal = ctx.RequestServices.GetRequiredService<ICurrentPrincipalAccessor>().Current;
            var decisions = await scope.ServiceProvider.GetRequiredService<IAuthorizationService>().AuthorizeManyAsync(principal,
                "tags.read", tags.Select(tag => new EntityRef(EntityKinds.Tag, tag.Id.ToString())).ToArray(), ctx.RequestAborted);
            return Results.Json(tags.Where((_, index) => decisions[index].Allowed), Json);
        }).RequireCovePermission("tags.read");
        MapPutResult(endpoints, "/api/ext/pmv/settings", async (HttpContext ctx) =>
        {
            var settings = await ctx.Request.ReadFromJsonAsync<PmvSettings>(Json, ctx.RequestAborted) ?? new();
            settings.Defaults ??= new PmvOptions();
            if (settings.DefaultAudioKind is not ("cove" or "folder" or "upload" or "youtube" or "video"))
                return Results.BadRequest(new { message = "Choose a supported default backing audio source." });
            if (settings.DefaultFaceGender is not ("female" or "male" or "trans" or "all"))
                return Results.BadRequest(new { message = "Choose a supported face performer gender preset." });
            if (NewOptionError(settings.Defaults, requireIncludedTags: false) is { } optionError)
                return Results.BadRequest(new { message = optionError });
            if (settings.CompanionMode is not ("auto" or "external"))
                return Results.BadRequest(new { message = "Choose automatic or external companion mode." });
            if (settings.CompanionMode == "auto" && !LocalCompanion.IsSupported)
                return Results.BadRequest(new { message = "Automatic mode requires native Cove in a signed-in Windows desktop session." });
            if (settings.CompanionMode == "external" && (string.IsNullOrWhiteSpace(settings.CompanionUrl)
                || !Uri.TryCreate(settings.CompanionUrl, UriKind.Absolute, out var uri) || uri.Scheme != "http"))
                return Results.BadRequest(new { message = "Enter a local HTTP companion URL." });
            if (!string.IsNullOrWhiteSpace(settings.OutputFolder) && !OutputInScanRoot(settings.OutputFolder, ctx.RequestServices))
                return Results.BadRequest(new { message = "Choose an output folder inside a Cove library path that scans videos." });
            if (_store is null) return Results.Problem("Extension storage unavailable.");
            if (settings.CompanionMode == "external" && string.IsNullOrWhiteSpace(settings.CompanionToken))
                settings.CompanionToken = (await SettingsAsync(ctx.RequestAborted)).CompanionToken;
            if (settings.CompanionMode == "auto")
            {
                settings.CompanionUrl = "http://127.0.0.1:8765";
                settings.CompanionToken = "";
            }
            await _store.SetAsync("settings", JsonSerializer.Serialize(settings, Json), ctx.RequestAborted);
            if (settings.CompanionMode == "auto" && _local is not null)
                await _local.EnsureRunningAsync(ctx.RequestAborted);
            else if (_local is not null)
                await _local.StopAsync(ctx.RequestAborted);
            return Results.Json(PublicSettings(settings), Json);
        }).RequireCovePermission("system.settings.write");
        MapPostResult(endpoints, "/api/ext/pmv/pick-folder", async (HttpContext ctx) =>
        {
            try
            {
                var request = await ctx.Request.ReadFromJsonAsync<FolderPickerRequest>(Json, ctx.RequestAborted) ?? new();
                var title = request.Kind switch
                {
                    "musicFolder" => "Choose music folder",
                    "projectFolder" => "Choose Resolve project folder",
                    _ => null
                };
                if (title is null) return Results.BadRequest(new { message = "Choose a supported folder setting." });
                var settings = await EffectiveSettingsAsync(ctx.RequestAborted);
                var initial = string.IsNullOrWhiteSpace(request.InitialPath) ? "" : ToHost(request.InitialPath, settings);
                using var post = NewRequest(HttpMethod.Post, settings, "pick-folder");
                post.Content = JsonBody(new { title, initialPath = initial });
                using var pickerClient = new HttpClient { Timeout = TimeSpan.FromMinutes(11) };
                using var response = await pickerClient.SendAsync(post, ctx.RequestAborted);
                var result = await response.Content.ReadFromJsonAsync<JsonElement>(Json, ctx.RequestAborted);
                if (!response.IsSuccessStatusCode)
                    return Results.BadRequest(new { message = result.TryGetProperty("message", out var error)
                        ? error.GetString() : "Windows folder dialog failed." });
                if (result.TryGetProperty("cancelled", out var cancelled) && cancelled.GetBoolean())
                    return Results.Json(new { cancelled = true }, Json);
                var hostPath = result.GetProperty("path").GetString() ?? "";
                var covePath = ToCove(hostPath, settings);
                if (request.Kind != "projectFolder" && !Directory.Exists(covePath))
                    return Results.BadRequest(new { message = "The selected Windows folder is not readable by Cove. For Docker, add its container-to-Windows path mapping, save settings, then browse again." });
                return Results.Json(new { path = covePath }, Json);
            }
            catch (Exception ex) { return Results.BadRequest(new { message = ex.Message }); }
        }).RequireCovePermission("system.settings.write");
        MapGetResult(endpoints, "/api/ext/pmv/health", async (HttpContext ctx) =>
        {
            try { return Results.Json(await CompanionGetAsync(await EffectiveSettingsAsync(ctx.RequestAborted), "health", ctx.RequestAborted), Json); }
            catch (Exception ex) { return Results.Json(new { ok = false, error = ex.Message }, Json); }
        }).RequireCovePermission("videos.read");
        MapGetResult(endpoints, "/api/ext/pmv/validation", async (HttpContext ctx) =>
        {
            try { return Results.Json(await CompanionGetAsync(await EffectiveSettingsAsync(ctx.RequestAborted), "validation", ctx.RequestAborted), Json); }
            catch (Exception ex) { return Results.Json(new { state = "failed", error = ex.Message }, Json); }
        }).RequireCovePermission("system.settings.write");
        MapPostResult(endpoints, "/api/ext/pmv/validation", async (HttpContext ctx) =>
        {
            try
            {
                using var request = NewRequest(HttpMethod.Post, await EffectiveSettingsAsync(ctx.RequestAborted), "validation");
                using var response = await _http.SendAsync(request, ctx.RequestAborted);
                response.EnsureSuccessStatusCode();
                return Results.Json(await response.Content.ReadFromJsonAsync<JsonElement>(Json, ctx.RequestAborted), Json);
            }
            catch (Exception ex) { return Results.BadRequest(new { message = ex.Message }); }
        }).RequireCovePermission("system.settings.write");
        MapGetResult(endpoints, "/api/ext/pmv/audio", async (HttpContext ctx) =>
        {
            var q = ctx.Request.Query["q"].ToString().Trim().ToLowerInvariant();
            await using var scope = _scopes!.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<CoveContext>();
            var rows = await db.Audios.AsNoTracking().Where(a => q == "" || a.Title != null && a.Title.ToLower().Contains(q))
                .OrderBy(a => a.Title).Take(100).Select(a => new { a.Id, a.Title, a.MaxDuration, a.MinPath }).ToListAsync(ctx.RequestAborted);
            var auth = scope.ServiceProvider.GetRequiredService<IAuthorizationService>();
            var principal = ctx.RequestServices.GetRequiredService<ICurrentPrincipalAccessor>().Current;
            var decisions = await auth.AuthorizeManyAsync(principal, "audios.read",
                rows.Select(a => new EntityRef(EntityKinds.Audio, a.Id.ToString())).ToArray(), ctx.RequestAborted);
            return Results.Json(rows.Where((_, i) => decisions[i].Allowed).Take(50), Json);
        }).RequireCovePermission("audios.read");
        MapGetResult(endpoints, "/api/ext/pmv/videos", async (HttpContext ctx) =>
        {
            var q = ctx.Request.Query["q"].ToString();
            await using var scope = _scopes!.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<CoveContext>();
            var rows = await db.Videos.AsNoTracking().Where(v => q == "" || v.Title != null && v.Title.Contains(q))
                .OrderBy(v => v.Title).Take(100).Select(v => new { v.Id, v.Title, v.MinPath }).ToListAsync(ctx.RequestAborted);
            var auth = scope.ServiceProvider.GetRequiredService<IAuthorizationService>();
            var principal = ctx.RequestServices.GetRequiredService<ICurrentPrincipalAccessor>().Current;
            var decisions = await auth.AuthorizeManyAsync(principal, "videos.read",
                rows.Select(v => new EntityRef(EntityKinds.Video, v.Id.ToString())).ToArray(), ctx.RequestAborted);
            return Results.Json(rows.Where((_, i) => decisions[i].Allowed).Take(50), Json);
        }).RequireCovePermission("videos.read");
        MapGetResult(endpoints, "/api/ext/pmv/music", async (HttpContext ctx) =>
        {
            var settings = await SettingsAsync(ctx.RequestAborted);
            if (string.IsNullOrWhiteSpace(settings.MusicFolder)) return Results.BadRequest(new { message = "Set a music folder first." });
            var root = Path.GetFullPath(settings.MusicFolder);
            var rel = ctx.Request.Query["path"].ToString();
            var path = Path.GetFullPath(Path.Combine(root, rel));
            if (!IsAtOrBelow(path, root) || !Directory.Exists(root) || !Directory.Exists(path)) return Results.BadRequest(new { message = "Invalid music folder." });
            var folders = Directory.EnumerateDirectories(path).Select(p => new { name = Path.GetFileName(p), path = Path.GetRelativePath(root, p), kind = "folder" });
            var files = Directory.EnumerateFiles(path).Where(p => AudioUploadExtensions.Contains(Path.GetExtension(p)))
                .Select(p => new { name = Path.GetFileName(p), path = Path.GetRelativePath(root, p), kind = "file" });
            return Results.Json(folders.Concat(files).OrderBy(x => x.kind).ThenBy(x => x.name), Json);
        }).RequireCovePermission("files.read");
        MapGetResult(endpoints, "/api/ext/pmv/music-preview", async (HttpContext ctx) =>
        {
            var settings = await SettingsAsync(ctx.RequestAborted);
            if (string.IsNullOrWhiteSpace(settings.MusicFolder)) return Results.BadRequest(new { message = "Set a music folder first." });
            var root = Path.GetFullPath(settings.MusicFolder);
            var relative = ctx.Request.Query["path"].ToString();
            if (string.IsNullOrWhiteSpace(relative) || Path.IsPathRooted(relative)) return Results.BadRequest(new { message = "Choose a track inside the music folder." });
            var path = Path.GetFullPath(Path.Combine(root, relative));
            if (!IsAtOrBelow(path, root) || !AudioUploadExtensions.Contains(Path.GetExtension(path)) || !File.Exists(path))
                return Results.NotFound();
            var contentType = Path.GetExtension(path).ToLowerInvariant() switch
            {
                ".mp3" => "audio/mpeg", ".wav" => "audio/wav", ".flac" => "audio/flac",
                ".m4a" => "audio/mp4", ".aac" => "audio/aac", ".ogg" => "audio/ogg",
                ".opus" => "audio/ogg", ".aiff" => "audio/aiff", _ => "application/octet-stream"
            };
            return Results.File(path, contentType, enableRangeProcessing: true);
        }).RequireCovePermission("files.read");
        MapPostResult(endpoints, "/api/ext/pmv/preview", async (HttpContext ctx) =>
        {
            var request = await ctx.Request.ReadFromJsonAsync<PmvRequest>(Json, ctx.RequestAborted) ?? new();
            if (request.Options is not null && NewOptionError(request.Options) is { } optionError)
                return Results.BadRequest(new { message = optionError });
            await using var scope = _scopes!.CreateAsyncScope();
            var principal = ctx.RequestServices.GetRequiredService<ICurrentPrincipalAccessor>().Current;
            var settings = await SettingsAsync(ctx.RequestAborted);
            var options = request.Options ?? settings.Defaults;
            ScopeResult result;
            try { result = await scope.ServiceProvider.GetRequiredService<ISourceResolver>().ResolveAsync(request.Scope, principal, ctx.RequestAborted, options); }
            catch (UnauthorizedAccessException) { return Results.Forbid(); }
            result = FilterSourcesForLayout(result, options);
            var stem = result.Videos.Count == 0 ? "PMVMAKER_Multi" : PmvNaming.Stem(result, result.Videos, result.Videos.SelectMany(v => v.AllowedSegments ?? v.Segments).Select(s => s.Id).ToArray());
            var performerIds = result.Videos.SelectMany(v => v.PerformerIds).Distinct().ToArray();
            var db = scope.ServiceProvider.GetRequiredService<CoveContext>();
            var performers = await db.Performers.AsNoTracking()
                .Where(p => performerIds.Contains(p.Id)).OrderBy(p => p.Name)
                .Select(p => new { p.Id, p.Name, p.Gender,
                    HasReference = p.ImageBlobId != null || p.ImageOverrideBlobId != null || db.Faces.Any(f => f.PerformerId == p.Id && !f.Ignored && (f.CoverBlobId != null || f.DetectionCount > 0)) })
                .ToArrayAsync(ctx.RequestAborted);
            var modes = EffectiveLayoutModes(options);
            var gridShort = modes.Contains("grid") && result.Videos.Count(video => video.Height <= video.Width) < 4;
            var portraitShort = modes.Contains("three-pane") && options.UseVerticalVideosOnly
                && !result.Videos.Any(video => video.Height > video.Width);
            return Results.Json(new { eligibleCount = result.Videos.Count, canCreate = result.Videos.Count > 0 && !gridShort && !portraitShort,
                eligibilityNote = gridShort ? "Grid needs at least four eligible landscape videos." : portraitShort
                    ? "Three-pane phases need at least one portrait video." : (string?)null,
                exclusions = result.Exclusions, performers,
                proposedFilename = PmvNaming.Proposed(settings.OutputFolder, stem, settings.ProjectFolder,
                    request.Options?.SaveProject ?? settings.Defaults.SaveProject) }, Json);
        }).RequireCovePermission("videos.read");
        MapPostResult(endpoints, "/api/ext/pmv/create", async (HttpContext ctx) =>
        {
            var cart = await ctx.Request.ReadFromJsonAsync<PmvRequest>(Json, ctx.RequestAborted) ?? new();
            if (cart.Orders is { Count: 0 or > 20 })
                return Results.BadRequest(new { message = "Add between 1 and 20 versions to the cart." });
            if (cart.Orders?.Any(line => line is null || line.Audio is null || line.Options is null) == true)
                return Results.BadRequest(new { message = "Each cart version needs audio and edit settings." });
            var submission = cart.SubmissionId ?? Guid.NewGuid().ToString("N");
            if (!Guid.TryParseExact(submission, "N", out _))
                return Results.BadRequest(new { message = "Invalid order submission ID." });
            await OrderGate.WaitAsync(ctx.RequestAborted);
            try
            {
            var owner = ctx.RequestServices.GetService<ICurrentPrincipalAccessor>()?.Current;
            var receiptKey = $"order-submission-{owner?.UserId ?? 0}-{owner?.TokenId}-{submission}";
            var existing = _acceptedOrders.GetValueOrDefault(receiptKey)
                ?? (_store is null ? null : await _store.GetAsync(receiptKey, ctx.RequestAborted));
            if (existing is not null) return Results.Content(existing, "application/json", statusCode: 202);
            var requests = cart.Orders is null ? new List<PmvRequest> { cart } : cart.Orders.Select(line => new PmvRequest
            { Scope = cart.Scope, Audio = line.Audio, Options = line.Options, FacePerformerIds = line.FacePerformerIds, Name = line.Name }).ToList();
            // Acceptance only validates local settings. All media/Resolve work belongs to
            // the cancellable job, never the HTTP request or global submission gate.
            var settings = await SettingsAsync(ctx.RequestAborted);
            foreach (var request in requests)
            {
                request.Options ??= JsonSerializer.Deserialize<PmvOptions>(JsonSerializer.Serialize(settings.Defaults, Json), Json)!;
                if (NewOptionError(request.Options) is { } optionError)
                    return Results.BadRequest(new { message = optionError });
                if (request.Audio is null)
                    return Results.BadRequest(new { message = "Choose a backing song." });
            }
            if (string.IsNullOrWhiteSpace(settings.OutputFolder))
                return Results.BadRequest(new { message = "Set an output folder first." });
            if (!OutputInScanRoot(settings.OutputFolder, ctx.RequestServices))
                return Results.BadRequest(new { message = "Choose an output folder inside a Cove library path that scans videos." });
            if (settings.CompanionMode != "auto" && string.IsNullOrWhiteSpace(settings.CompanionToken))
                return Results.BadRequest(new { message = "Set the companion token first." });
            if (cart.Scope?.EntityIds is not { Count: > 0 } || string.IsNullOrWhiteSpace(cart.Scope.EntityType))
                return Results.BadRequest(new { message = "Select at least one source." });
            if (_store is null) return Results.Problem("Extension storage unavailable.");
            var previousNumber = await _store.GetAsync("last-order-number", ctx.RequestAborted);
            var orderNumber = (long.TryParse(previousNumber, out var parsed) ? parsed : 0) + 1;
            await _store.SetAsync("last-order-number", orderNumber.ToString(), ctx.RequestAborted);
            for (var index = 0; index < requests.Count; index++)
            {
                requests[index].OrderNumber = orderNumber;
                requests[index].VariantIndex = index + 1;
                requests[index].Options!.RandomSeed ??= (int)(orderNumber % int.MaxValue);
            }
            var jobs = ctx.RequestServices.GetRequiredService<IJobService>();
            var id = jobs.Enqueue($"ext:{ExtensionId}:render", $"[PMV] ORDER{orderNumber} · {requests.Count} versions",
                (progress, ct) => RunOrderAsync(requests, settings, owner, orderNumber, progress, ct), exclusive: false);
            var receipt = JsonSerializer.Serialize(new { jobId = id, orderNumber, variants = requests.Count,
                message = $"ORDER{orderNumber} queued. Preparation and rendering progress are in Cove Jobs." }, Json);
            // Persist after acceptance; retries in this host return the existing job.
            _acceptedOrders[receiptKey] = receipt;
            try { await _store.SetAsync(receiptKey, receipt, CancellationToken.None); }
            catch (Exception ex) { ctx.RequestServices.GetService<ILogger<PmvMakerExtension>>()?.LogWarning(ex, "[PMV] Could not persist accepted order receipt {OrderNumber}", orderNumber); }
            return Results.Content(receipt, "application/json", statusCode: 202);
            }
            finally { OrderGate.Release(); }
        }).RequireCovePermission("videos.read").RequireCovePermission("videos.write").RequireCovePermission("jobs.run");
    }

    // Use the Delegate overload. The RequestDelegate overload accepts the async lambda but drops
    // its IResult, producing HTTP 200 with an empty body.
    private static RouteHandlerBuilder MapGetResult(IEndpointRouteBuilder endpoints, string pattern, Func<HttpContext, Task<IResult>> handler)
        => endpoints.MapGet(pattern, (Delegate)handler);

    private static RouteHandlerBuilder MapPutResult(IEndpointRouteBuilder endpoints, string pattern, Func<HttpContext, Task<IResult>> handler)
        => endpoints.MapPut(pattern, (Delegate)handler);

    private static RouteHandlerBuilder MapPostResult(IEndpointRouteBuilder endpoints, string pattern, Func<HttpContext, Task<IResult>> handler)
        => endpoints.MapPost(pattern, (Delegate)handler);

    private static RouteHandlerBuilder MapDeleteResult(IEndpointRouteBuilder endpoints, string pattern, Func<HttpContext, Task<IResult>> handler)
        => endpoints.MapDelete(pattern, (Delegate)handler);

    private static string? NewOptionError(PmvOptions options, bool requireIncludedTags = true)
    {
        if (options.EffectIntensity is not ("subtle" or "bold" or "max"))
            return "Choose Subtle, Bold, or Max for effect strength.";
        if (options.SourceAudio is not ("muted" or "mixed" or "all"))
            return "Choose None, Some, or All for audio mode.";
        if (options.PreviewSeconds is not null and not 25)
            return "Preview length must be 25 seconds or full song.";
        if (options.Style is not ("cinematic" or "rhythmic-polish" or "high-energy"))
            return "Choose a supported editing style.";
        if (options.LayoutModes is null || options.LayoutModes.Any(mode => mode is not ("grid" or "three-pane" or "full-screen"))
            || options.LayoutModes.Distinct().Count() != options.LayoutModes.Length)
            return "Choose each supported PMV layout mode at most once.";
        if (options.OutputCodec is not ("h264" or "h265" or "av1"))
            return "Choose H.264, H.265, or AV1 for the MP4 render.";
        if (options.SegmentMode is not ("include" or "exclude"))
            return "Choose Include or Exclude for segments.";
        if (options.SegmentTagIds is null || options.SegmentTagIds.Length > 100 || options.SegmentTagIds.Any(id => id <= 0))
            return "Segment list must contain at most 100 valid tags.";
        if (requireIncludedTags && options.SegmentMode == "include" && options.SegmentTagIds.Length == 0)
            return "Include mode needs at least one segment tag.";
        if (options.FaceSimilarityThreshold is < 0.55 or > 0.8 || !double.IsFinite(options.FaceSimilarityThreshold))
            return "Performer face match minimum must be between 55% and 80% SFace similarity.";
        if (options.MinimumTimestampSeconds < 0 || options.EndBufferSeconds < 0
            || !double.IsFinite(options.MinimumTimestampSeconds) || !double.IsFinite(options.EndBufferSeconds))
            return "Clip timestamp and end buffer must be nonnegative seconds.";
        if (options.RotatedClipLengthSeconds is < 1 or > 300 || !double.IsFinite(options.RotatedClipLengthSeconds))
            return "Rotated scene length must be between 1 and 300 seconds.";
        if (options.CycleLongerClipIntoSegments && options.RotatedClipLengthSeconds < options.MaxClipSeconds)
            return "Rotated scene length must be at least the maximum clip length when cycling is enabled.";
        if (options.BeatsPerBar is not ("auto" or "3" or "4" or "6"))
            return "Beats per bar must be Auto, 3, 4, or 6.";
        return null;
    }

    private static HttpContent JsonBody<T>(T value)
    {
        var bytes = JsonSerializer.SerializeToUtf8Bytes(value, Json);
        var content = new ByteArrayContent(bytes);
        content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
        content.Headers.ContentLength = bytes.Length;
        return content;
    }

    private async Task RunOrderAsync(IReadOnlyList<PmvRequest> requests, PmvSettings settings,
        CovePrincipal? principal, long orderNumber, Cove.Core.Interfaces.IJobProgress progress, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        progress.Report(0, $"ORDER{orderNumber} · Starting companion");
        settings = await EffectiveSettingsAsync(ct, settings);
        var cache = new OrderSourceCache();
        var failures = new System.Collections.Concurrent.ConcurrentDictionary<int, string>();
        var orderProgress = new OrderProgress(progress, requests.Count, orderNumber);
        try
        {
            await using var scope = _scopes!.CreateAsyncScope();
            var logger = scope.ServiceProvider.GetRequiredService<ILogger<PmvMakerExtension>>();
            progress.Report(0, $"ORDER{orderNumber} · Checking output folder");
            logger.LogInformation("[PMV ORDER{OrderNumber}] Preparing {Count} versions in the job queue", orderNumber, requests.Count);
            if (!OutputInScanRoot(settings.OutputFolder, scope.ServiceProvider))
                throw new InvalidOperationException("The output folder is no longer inside a Cove video library path.");
            if (requests.Any(request => request.Options!.ScanToCove))
            {
                Directory.CreateDirectory(settings.OutputFolder);
                var marker = Path.Combine(settings.OutputFolder, ".pmv-preflight-" + Guid.NewGuid().ToString("N"));
                try { await File.WriteAllTextAsync(marker, "preflight", ct); }
                finally { if (File.Exists(marker)) File.Delete(marker); }
            }
            await OrderPipeline.RunAsync(requests.Count, async (index, versionToken) =>
            {
                var ct = versionToken;
                await using var versionScope = _scopes!.CreateAsyncScope();
                ct.ThrowIfCancellationRequested();
                var request = requests[index];
                var options = request.Options!;
                var versionProgress = orderProgress.ForVersion(index);
                var preparation = new PhaseProgress(versionProgress, 0, 0.15);
                try
                {
                    preparation.Report(0, "Resolving selected videos and segments");
                    logger.LogInformation("[PMV ORDER{OrderNumber}] Preparing version {Version}", orderNumber, index + 1);
                    var reused = true;
                    var sources = await cache.ResolveAsync(request, async token =>
                    {
                        reused = false;
                        return await versionScope.ServiceProvider.GetRequiredService<ISourceResolver>()
                            .ResolveAsync(request.Scope, principal, token, options, preparation);
                    }, ct);
                    logger.LogInformation("[PMV ORDER{OrderNumber}] Version {Version}: {Action} {Count} source videos",
                        orderNumber, index + 1, reused ? "Reused" : "Resolved", sources.Videos.Count);
                    var resolved = FilterSourcesForLayout(sources, options);
                    preparation.Report(1, "Sources ready; checking layout");
                    if (NeedsFaceReferences(options)
                        && !versionScope.ServiceProvider.GetRequiredService<IAuthorizationService>().Has(principal, "performers.read"))
                        throw new UnauthorizedAccessException("Performer matching requires performers.read permission.");
                    if (resolved.Videos.Count == 0)
                        throw new InvalidOperationException("No eligible sources. " + string.Join("; ", resolved.Exclusions.Take(3)));
                    var modes = EffectiveLayoutModes(options);
                    if (modes.Contains("grid") && resolved.Videos.Count(video => video.Height <= video.Width) < 4)
                        throw new InvalidOperationException("Grid needs at least four eligible landscape videos.");
                    if (modes.Contains("three-pane") && options.UseVerticalVideosOnly
                        && !resolved.Videos.Any(video => video.Height > video.Width))
                        throw new InvalidOperationException("Three-pane phases need a portrait video.");
                    // The companion checks Resolve, the codec, audio and media paths inside
                    // its job. Do not repeat those native calls in an HTTP preflight.
                    await RunAsync(request, settings, principal, new PhaseProgress(versionProgress, 0.15, 0.85), ct, resolved);
                }
                catch (OperationCanceledException) { throw; }
                catch (Exception ex)
                {
                    failures[index] = $"Version {index + 1}: {ex.Message}";
                    logger.LogError(ex, "[PMV ORDER{OrderNumber}] Version {Version} failed", orderNumber, index + 1);
                    versionProgress.Report(1, "Failed: " + ex.Message);
                }
            }, ct);
        }
        finally
        {
            foreach (var audio in requests.Select(request => request.Audio)
                         .Where(audio => audio.Kind == "upload").DistinctBy(audio => audio.UploadId))
            {
                try
                {
                    using var delete = NewRequest(HttpMethod.Delete, settings, "uploads/" + audio.UploadId);
                    using var response = await _http.SendAsync(delete, CancellationToken.None);
                }
                catch { }
            }
        }
        if (failures.Count > 0) throw new InvalidOperationException(string.Join("; ", failures.OrderBy(pair => pair.Key).Select(pair => pair.Value)));
        progress.Report(1, $"ORDER{orderNumber}: all {requests.Count} versions rendered"
            + (requests.Any(request => request.Options!.ScanToCove) ? "; full asset scans queued in Cove Jobs" : ""));
    }

    private async Task RunAsync(PmvRequest request, PmvSettings settings, CovePrincipal? principal, Cove.Core.Interfaces.IJobProgress progress, CancellationToken ct, ScopeResult? frozenSources = null)
    {
        await using var scope = _scopes!.CreateAsyncScope();
        var db = scope.ServiceProvider.GetRequiredService<CoveContext>();
        var logger = scope.ServiceProvider.GetRequiredService<ILogger<PmvMakerExtension>>();
        var options = request.Options ?? settings.Defaults;
        var resolved = frozenSources ?? FilterSourcesForLayout(await scope.ServiceProvider.GetRequiredService<ISourceResolver>().ResolveAsync(request.Scope, principal, ct, options), options);
        if (resolved.Videos.Count == 0) throw new InvalidOperationException("All selected media became unavailable before the job started.");
        var activeModes = EffectiveLayoutModes(options);
        var portraitSelection = activeModes.Contains("three-pane") && !options.UseVerticalVideosOnly
            ? options.SelectionMode : "inactive";
        logger.LogInformation("[PMV] Resolved {SourceCount} eligible videos; {ExclusionCount} excluded; modes {Modes}, segments {SegmentMode} ({SegmentTagCount} tags), portrait slice {PortraitSelection}, audio {AudioKind}",
            resolved.Videos.Count, resolved.Exclusions.Count, string.Join(",", activeModes), options.SegmentMode,
            options.SegmentTagIds.Length, portraitSelection, request.Audio.Kind);
        var referenceIds = new List<string>();
        try
        {
        progress.Report(0, "Preparing performer references and backing song");
        var faceMode = NeedsFaceReferences(options);
        var faceObservations = faceMode
            ? await LoadFaceObservationsAsync(db, resolved, request.FacePerformerIds, settings, ct)
            : new Dictionary<int, IReadOnlyList<FaceObservation>>();
        var references = faceMode
            ? await UploadFaceReferencesAsync(db, scope.ServiceProvider.GetRequiredService<IBlobService>(),
                request.FacePerformerIds, resolved, settings, referenceIds, ct)
            : new List<FaceReference>();
        if (faceMode && references.Count == 0 && faceObservations.Values.All(rows => rows.Count == 0))
            throw new InvalidOperationException("No linked Cove face detections or reference images were found for the selected performers. Choose performers with face data or images, or disable performer matching.");
        if (faceMode)
            logger.LogInformation("[PMV] Uploaded {ReferenceCount} face reference images for {PerformerCount} performers; similarity threshold {Threshold:P0}",
                references.Count, references.Select(row => row.PerformerId).Distinct().Count(), options.FaceSimilarityThreshold);
        if (faceMode)
            logger.LogInformation("[PMV] Loaded {DetectionCount} linked Cove face detections across {VideoCount} eligible videos",
                faceObservations.Values.Sum(rows => rows.Count), faceObservations.Count);
        var payload = new
        {
            sources = resolved.Videos.Select(v => new { v.Id, path = ToHost(v.Path, settings), v.Duration, v.Width, v.Height, v.Fps,
                tagOnly = v.AllowedSegments is not null,
                v.StudioId, v.StudioName, v.PerformerIds, v.PerformerNames,
                segments = v.AllowedSegments ?? v.Segments, allSegments = v.Segments, v.SavedRanges,
                faceObservations = faceObservations.GetValueOrDefault(v.Id, []) }),
            orderNumber = request.OrderNumber,
            variantIndex = request.VariantIndex,
            variantName = request.Name,
            retainUpload = request.OrderNumber > 0,
            launchName = resolved.LaunchName,
            launchKind = resolved.LaunchKind,
            audio = await AudioPayloadAsync(request.Audio, settings, db, scope.ServiceProvider.GetRequiredService<IAuthorizationService>(), principal, ct),
            options,
            references,
            outputFolder = ToHost(settings.OutputFolder, settings),
            projectFolder = string.IsNullOrWhiteSpace(settings.ProjectFolder) ? "" : ToHost(settings.ProjectFolder, settings),
            skipSetupChecks = settings.SkipSetupChecks
        };
        progress.Report(0.02, "Submitting edit to the render companion");
        var submitted = await SubmitJobWithRetryAsync(settings, payload, logger, ct);
        logger.LogInformation("[PMV {CompanionJobId}] Companion accepted render job", submitted.Id[..Math.Min(8, submitted.Id.Length)]);
        long eventCursor = 0;
        try
        {
            while (true)
            {
                await Task.Delay(TimeSpan.FromSeconds(1), ct);
                CompanionJob state;
                do
                {
                    state = (await CompanionJobGetWithRetryAsync(settings, submitted.Id, eventCursor, logger, ct)).Deserialize<CompanionJob>(Json)
                        ?? throw new InvalidOperationException("Companion job state missing.");
                    foreach (var entry in state.Events ?? [])
                    {
                        if (entry.Sequence <= eventCursor) continue;
                        eventCursor = entry.Sequence;
                        if (entry.Level == "error")
                            logger.LogError("[PMV {CompanionJobId}] {Diagnostic}", submitted.Id[..Math.Min(8, submitted.Id.Length)], entry.Message);
                        else if (entry.Level == "warning")
                            logger.LogWarning("[PMV {CompanionJobId}] {Diagnostic}", submitted.Id[..Math.Min(8, submitted.Id.Length)], entry.Message);
                        else
                            logger.LogInformation("[PMV {CompanionJobId}] {Diagnostic}", submitted.Id[..Math.Min(8, submitted.Id.Length)], entry.Message);
                    }
                } while (state.Events?.Count == 250);
                progress.Report(Math.Clamp(state.Progress, 2, 98) / 100.0, state.Message);
                if (state.State == "failed") throw new InvalidOperationException(state.Error ?? state.Message ?? "Resolve render failed.");
                if (state.State == "cancelled") throw new OperationCanceledException("Resolve render cancelled.");
                if (state.State != "complete") continue;
                if (string.IsNullOrWhiteSpace(state.OutputPath)) throw new InvalidOperationException("Companion returned no output path.");
                var covePath = ToCove(state.OutputPath, settings);
                if (!File.Exists(covePath)) throw new InvalidOperationException("Cove cannot read rendered output: " + covePath);
                if (options.ScanToCove)
                {
                    progress.Report(0.98, "Importing PMV into Cove");
                    logger.LogInformation("[PMV {CompanionJobId}] Importing finished MP4 into Cove", submitted.Id[..Math.Min(8, submitted.Id.Length)]);
                    var scanner = scope.ServiceProvider.GetRequiredService<IScanService>();
                    var importedId = await scanner.ImportDownloadedVideoAsync(covePath, null, ct);
                    // PMV orchestration is non-exclusive: the normal scan can run while
                    // another version prepares or renders. Finish metadata before queuing it.
                    await ApplyMetadataAsync(db, importedId, state, resolved, options, ct, request.OrderNumber);
                    var scanJobId = scanner.StartScan(CompletedPmvImport.FullScan(covePath));
                    logger.LogInformation("[PMV {CompanionJobId}] Full asset scan queued: {ScanJobId} (cover, preview, sprites, pHash, MD5)", submitted.Id[..Math.Min(8, submitted.Id.Length)], scanJobId);
                    logger.LogInformation("[PMV {CompanionJobId}] Cove import complete: video {VideoId}", submitted.Id[..Math.Min(8, submitted.Id.Length)], importedId);
                }
                progress.Report(1.0, (options.ScanToCove ? "PMV saved; full Cove asset scan queued: " : "PMV saved: ") + covePath);
                return;
            }
        }
        catch (OperationCanceledException)
        {
            using var cancel = NewRequest(HttpMethod.Delete, settings, "jobs/" + submitted.Id);
            try { await _http.SendAsync(cancel, CancellationToken.None); } catch { }
            throw;
        }
        }
        finally
        {
            foreach (var id in referenceIds)
            {
                using var delete = NewRequest(HttpMethod.Delete, settings, "references/" + id);
                try { await _http.SendAsync(delete, CancellationToken.None); } catch { }
            }
        }
    }

    private static async Task<Dictionary<int, IReadOnlyList<FaceObservation>>> LoadFaceObservationsAsync(
        CoveContext db, ScopeResult scope, List<int>? selectedIds, PmvSettings settings, CancellationToken ct)
    {
        var videos = scope.Videos.ToDictionary(video => video.Id);
        var allowedIds = scope.Videos.SelectMany(video => video.PerformerIds).ToHashSet();
        if (selectedIds is not null) allowedIds.IntersectWith(selectedIds);
        else
        {
            var genderIds = await db.Performers.AsNoTracking().Where(p => allowedIds.Contains(p.Id))
                .Select(p => new { p.Id, p.Gender }).ToArrayAsync(ct);
            allowedIds.IntersectWith(genderIds.Where(p => settings.DefaultFaceGender switch
            {
                "female" => p.Gender == GenderEnum.Female,
                "male" => p.Gender == GenderEnum.Male,
                "trans" => p.Gender is GenderEnum.TransgenderFemale or GenderEnum.TransgenderMale,
                _ => true
            }).Select(p => p.Id));
        }
        if (allowedIds.Count == 0) return [];
        var faces = await db.Faces.AsNoTracking()
            .Where(face => !face.Ignored && face.MergedIntoFaceId == null && face.PerformerId.HasValue
                && allowedIds.Contains(face.PerformerId.Value))
            .Select(face => new { face.Id, PerformerId = face.PerformerId!.Value }).ToArrayAsync(ct);
        var performerByFace = faces.ToDictionary(face => (long)face.Id, face => face.PerformerId);
        if (performerByFace.Count == 0) return [];
        var faceIds = performerByFace.Keys.ToArray();
        var results = new Dictionary<int, IReadOnlyList<FaceObservation>>();
        foreach (var batch in videos.Keys.Chunk(50))
        {
            var detections = await db.Detections.AsNoTracking()
                .Where(d => d.HostType == DetectionHostType.Video && batch.Contains(d.HostId)
                    && d.SourceKey == "ext:ai.faces" && d.RefKind == "face" && d.RefId.HasValue
                    && faceIds.Contains(d.RefId.Value) && d.ObservedAtSec.HasValue)
                .Select(d => new { d.HostId, d.RefId, d.ObservedAtSec, d.FrameWidth, d.X, d.W, d.Score })
                .ToArrayAsync(ct);
            foreach (var group in detections.GroupBy(d => d.HostId))
            {
                var video = videos[group.Key];
                var valid = group.Where(d => d.Score > 0 && d.FrameWidth > 0 && d.W > 0
                    && performerByFace.TryGetValue(d.RefId!.Value, out var performerId)
                    && video.PerformerIds.Contains(performerId)
                    && (video.AllowedSegments ?? video.Segments).Any(segment =>
                        d.ObservedAtSec!.Value >= segment.Start - 2.5 && d.ObservedAtSec.Value <= segment.End + 2.5))
                    .OrderBy(d => d.ObservedAtSec)
                    .Take(4000)
                    .Select(d => new FaceObservation(performerByFace[d.RefId!.Value], d.ObservedAtSec!.Value,
                        Math.Clamp((d.X + d.W / 2) / d.FrameWidth, 0, 1),
                        Math.Clamp(d.W / d.FrameWidth, 0, 1), d.Score))
                    .ToArray();
                if (valid.Length > 0) results[group.Key] = valid;
            }
        }
        return results;
    }

    private async Task<List<FaceReference>> UploadFaceReferencesAsync(CoveContext db, IBlobService blobs,
        List<int>? selectedIds, ScopeResult scope, PmvSettings settings, List<string> uploaded, CancellationToken ct)
    {
        var linkedIds = scope.Videos.SelectMany(v => v.PerformerIds).ToHashSet();
        var ids = selectedIds?.Where(linkedIds.Contains).Distinct().ToArray() ?? linkedIds.ToArray();
        if (ids.Length == 0) return [];
        var performers = await db.Performers.AsNoTracking().Where(p => ids.Contains(p.Id))
            .Select(p => new { p.Id, p.Name, p.Gender, p.ImageBlobId, p.ImageOverrideBlobId }).ToArrayAsync(ct);
        if (selectedIds is null)
            performers = performers.Where(p => settings.DefaultFaceGender switch
            {
                "female" => p.Gender == GenderEnum.Female,
                "male" => p.Gender == GenderEnum.Male,
                "trans" => p.Gender is GenderEnum.TransgenderFemale or GenderEnum.TransgenderMale,
                _ => true
            }).ToArray();
        var result = new List<FaceReference>();
        foreach (var performer in performers)
        {
            var faceBlob = await db.Faces.AsNoTracking().Where(f => f.PerformerId == performer.Id && !f.Ignored && f.CoverBlobId != null)
                .OrderByDescending(f => f.DetectionCount).Select(f => f.CoverBlobId).FirstOrDefaultAsync(ct);
            foreach (var blobId in new[] { faceBlob, performer.ImageOverrideBlobId, performer.ImageBlobId }.OfType<string>().Distinct().Take(2))
            {
                var blob = await blobs.GetBlobAsync(blobId, ct);
                if (blob is null) continue;
                await using var stream = blob.Value.Stream;
                using var buffer = new MemoryStream();
                await stream.CopyToAsync(buffer, ct);
                if (buffer.Length == 0 || buffer.Length > 10_000_000) continue;
                using var post = NewRequest(HttpMethod.Post, settings, "references");
                post.Headers.Add("X-PMV-Performer-Id", performer.Id.ToString());
                post.Content = new ByteArrayContent(buffer.ToArray());
                using var response = await _http.SendAsync(post, ct);
                response.EnsureSuccessStatusCode();
                var reply = await response.Content.ReadFromJsonAsync<JsonElement>(Json, ct);
                var id = reply.GetProperty("referenceId").GetString()!;
                uploaded.Add(id);
                result.Add(new FaceReference(performer.Id, id, performer.Name));
            }
        }
        return result;
    }

    private async Task<object> AudioPayloadAsync(AudioSelection audio, PmvSettings settings, CoveContext db, IAuthorizationService authorization, CovePrincipal? principal, CancellationToken ct)
    {
        if (audio.Kind == "cove" && (!audio.CoveAudioId.HasValue ||
            !(await authorization.AuthorizeAsync(principal, "audios.read", new EntityRef(EntityKinds.Audio, audio.CoveAudioId.Value.ToString()), ct)).Allowed))
            throw new UnauthorizedAccessException("Backing Cove audio is not accessible.");
        if (audio.Kind == "video" && (!audio.CoveVideoId.HasValue ||
            !(await authorization.AuthorizeAsync(principal, "videos.read", new EntityRef(EntityKinds.Video, audio.CoveVideoId.Value.ToString()), ct)).Allowed))
            throw new UnauthorizedAccessException("Backing Cove video is not accessible.");
        if (audio.Kind == "folder" && !authorization.Has(principal, "files.read"))
            throw new UnauthorizedAccessException("Music folder access requires files.read.");
        if (audio.Kind == "upload")
        {
            if (!Guid.TryParseExact(audio.UploadId, "N", out _))
                throw new ArgumentException("Choose a song file to upload.");
            return new { kind = "upload", uploadId = audio.UploadId };
        }
        if (audio.Kind == "youtube")
        {
            if (!Uri.TryCreate(audio.Url, UriKind.Absolute, out var uri) || uri.Scheme != "https" ||
                !(uri.Host.Equals("youtube.com", StringComparison.OrdinalIgnoreCase) || uri.Host.EndsWith(".youtube.com", StringComparison.OrdinalIgnoreCase) || uri.Host.Equals("youtu.be", StringComparison.OrdinalIgnoreCase)))
                throw new ArgumentException("Enter an HTTPS YouTube URL.");
            return new { kind = "youtube", url = audio.Url };
        }
        string? path = audio.Kind switch
        {
            "cove" => await db.AudioFiles.Where(f => f.AudioId == audio.CoveAudioId).OrderByDescending(f => f.BitRate).Select(f => f.Path).FirstOrDefaultAsync(ct),
            "video" => await db.VideoFiles.Where(f => f.VideoId == audio.CoveVideoId).OrderByDescending(f => f.Id).Select(f => f.Path).FirstOrDefaultAsync(ct),
            "folder" => Path.GetFullPath(Path.Combine(settings.MusicFolder, audio.Path ?? "")),
            _ => null
        };
        if (path is null || !File.Exists(path)) throw new ArgumentException("Selected backing audio is missing.");
        if (audio.Kind == "folder" && !IsAtOrBelow(path, Path.GetFullPath(settings.MusicFolder))) throw new ArgumentException("Music path is outside the configured folder.");
        return new { kind = audio.Kind, path = ToHost(path, settings) };
    }

    private static async Task ApplyMetadataAsync(CoveContext db, int videoId, CompanionJob job, ScopeResult scope, PmvOptions options, CancellationToken ct, long orderNumber = 0)
    {
        var used = scope.Videos.Where(v => job.UsedVideoIds?.Contains(v.Id) == true).ToList();
        var tagIds = new HashSet<int>();
        if (options.KeepPerformers)
        {
            var performerIds = CompletedPmvImport.Performers(job, scope);
            var existingPerformers = await db.Set<VideoPerformer>().Where(x => x.VideoId == videoId)
                .Select(x => x.PerformerId).ToArrayAsync(ct);
            performerIds.ExceptWith(existingPerformers);
            foreach (var id in performerIds)
                db.Set<VideoPerformer>().Add(new VideoPerformer { VideoId = videoId, PerformerId = id });
        }
        if (options.KeepTags)
            foreach (var id in used.SelectMany(v => v.AllowedSegments ?? v.Segments).Where(s => job.UsedSegmentIds?.Contains(s.Id) == true)
                .Where(s => s.TagId.HasValue).Select(s => s.TagId!.Value).Distinct())
                tagIds.Add(id);
        foreach (var name in new[] { options.AddPmvTag ? "PMV" : null, options.AddAutoPmvTag ? "Auto_PMV" : null,
                     orderNumber > 0 ? $"PMVMAKER_ORDER{orderNumber}" : null }.OfType<string>())
        {
            var tag = await db.Tags.FirstOrDefaultAsync(t => t.Name == name, ct);
            if (tag is null) { tag = new Tag { Name = name }; db.Tags.Add(tag); await db.SaveChangesAsync(ct); }
            tagIds.Add(tag.Id);
        }
        var existing = await db.Set<VideoTag>().Where(x => x.VideoId == videoId).Select(x => x.TagId).ToArrayAsync(ct);
        tagIds.ExceptWith(existing);
        foreach (var id in tagIds) db.Set<VideoTag>().Add(new VideoTag { VideoId = videoId, TagId = id });
        await db.SaveChangesAsync(ct);
    }

    private static ScopeResult FilterSourcesForLayout(ScopeResult source, PmvOptions options)
    {
        var modes = EffectiveLayoutModes(options);
        var excluded = new List<string>(source.Exclusions);
        var eligible = new List<SourceVideo>();
        foreach (var video in source.Videos)
        {
            // The companion converts only the selected ranges from these files.
            // When disabled, show them as exclusions before the job starts.
            if (!options.ReencodeIncompatibleContainers
                && (Path.GetExtension(video.Path).Equals(".wmv", StringComparison.OrdinalIgnoreCase)
                    || Path.GetExtension(video.Path).Equals(".asf", StringComparison.OrdinalIgnoreCase)))
            {
                excluded.Add($"Video {video.Id}: Windows Media source excluded because re-encoding is off ({Path.GetFileName(video.Path)})");
                continue;
            }
            var lower = Math.Max(0, options.MinimumTimestampSeconds);
            var upper = video.Duration - Math.Max(0, options.EndBufferSeconds);
            if (upper - lower < options.MinClipSeconds)
            {
                excluded.Add($"Video {video.Id}: timestamp limits leave less than the minimum clip length");
                continue;
            }
            if (video.AllowedSegments is not null && !video.AllowedSegments.Any(s =>
                Math.Min(upper, s.End) - Math.Max(lower, s.Start) >= options.MinClipSeconds))
            {
                excluded.Add($"Video {video.Id}: no matching timed segment inside timestamp limits");
                continue;
            }
            if (modes.SequenceEqual(["grid"]) && video.Height > video.Width)
            {
                excluded.Add($"Video {video.Id}: portrait source excluded from grid");
                continue;
            }
            if (modes.SequenceEqual(["three-pane"]) && options.UseVerticalVideosOnly && video.Height <= video.Width)
            {
                excluded.Add($"Video {video.Id}: not vertical");
                continue;
            }
            eligible.Add(video);
        }
        return new ScopeResult(eligible, excluded, source.LaunchName, source.LaunchKind);
    }

    private static bool NeedsFaceReferences(PmvOptions options)
    {
        var modes = EffectiveLayoutModes(options);
        var multiFace = options.SelectionMode == "face" && modes.Contains("three-pane")
            && !options.UseVerticalVideosOnly;
        return options.MatchSelectedPerformers && multiFace;
    }

    private static string[] EffectiveLayoutModes(PmvOptions options)
        => options.LayoutModes is { Length: > 0 } ? options.LayoutModes : ["full-screen"];

    private static string[] LegacyLayoutModes(string layout) => layout switch
    {
        "grid-full" => ["grid", "full-screen"],
        "three-pane-full" => ["three-pane", "full-screen"],
        "grid" or "three-pane" or "full-screen" => [layout],
        _ => []
    };

    private static bool OutputInScanRoot(string path, IServiceProvider services)
    {
        var config = services.GetService<CoveConfiguration>();
        if (config is null) return false;
        try
        {
            var full = Path.GetFullPath(path);
            return config.CovePaths.Where(root => !root.ExcludeVideo && !string.IsNullOrWhiteSpace(root.Path))
                .Any(root => IsAtOrBelow(full, Path.GetFullPath(root.Path)));
        }
        catch { return false; }
    }

    private async Task<PmvSettings> SettingsAsync(CancellationToken ct)
    {
        var raw = _store is null ? null : await _store.GetAsync("settings", ct);
        if (raw is null) return new PmvSettings { CompanionMode = LocalCompanion.IsSupported ? "auto" : "external" };
        try
        {
            var settings = JsonSerializer.Deserialize<PmvSettings>(raw, Json) ?? new();
            settings.Defaults ??= new PmvOptions();
            using var document = JsonDocument.Parse(raw);
            if (document.RootElement.TryGetProperty("defaults", out var rawDefaults)
                && rawDefaults.ValueKind == JsonValueKind.Object
                && !rawDefaults.TryGetProperty("layoutModes", out _)
                && rawDefaults.TryGetProperty("layout", out _))
                settings.Defaults.LayoutModes = LegacyLayoutModes(settings.Defaults.Layout);
            settings.Defaults.FaceSimilarityThreshold = Math.Max(0.55, settings.Defaults.FaceSimilarityThreshold);
            if (!document.RootElement.TryGetProperty("colorDefaultsVersion", out _) && settings.Defaults.ColorTreatment == "matched")
                settings.Defaults.ColorTreatment = "natural";
            settings.ColorDefaultsVersion = 1;
            if (!document.RootElement.TryGetProperty("faceDefaultsVersion", out _)
                && settings.Defaults.SelectionMode == "center")
                settings.Defaults.SelectionMode = "face";
            settings.FaceDefaultsVersion = 1;
            if (document.RootElement.TryGetProperty("defaults", out var savedDefaults)
                && !savedDefaults.TryGetProperty("segmentMode", out _)
                && settings.Defaults.SegmentTagIds is { Length: > 0 })
                settings.Defaults.SegmentMode = "include";
            if (!document.RootElement.TryGetProperty("codecDefaultsVersion", out _)
                && settings.Defaults.OutputCodec == "h264")
                settings.Defaults.OutputCodec = "av1";
            settings.CodecDefaultsVersion = 1;
            if (!document.RootElement.TryGetProperty("companionMode", out _))
                settings.CompanionMode = LocalCompanion.IsSupported
                    && settings.PathMappings.Count == 0
                    && Uri.TryCreate(settings.CompanionUrl, UriKind.Absolute, out var legacyUri)
                    && legacyUri.IsLoopback ? "auto" : "external";
            return settings;
        }
        catch { return new PmvSettings { CompanionMode = LocalCompanion.IsSupported ? "auto" : "external" }; }
    }

    private async Task<PmvSettings> EffectiveSettingsAsync(CancellationToken ct, PmvSettings? settings = null)
    {
        settings ??= await SettingsAsync(ct);
        if (settings.CompanionMode != "auto") return settings;
        if (_local is null) throw new InvalidOperationException("Local companion control is unavailable.");
        var status = await _local.EnsureRunningAsync(ct);
        var connection = _local.Connection;
        if (connection is null) throw new InvalidOperationException(status.Error ?? "The local companion did not start.");
        settings.CompanionUrl = connection.Value.Url;
        settings.CompanionToken = connection.Value.Token;
        settings.PathMappings = [];
        return settings;
    }

    private PmvSettings PublicSettings(PmvSettings settings)
    {
        settings.CompanionConfigured = settings.CompanionMode == "auto"
            ? _local?.Connection is not null : !string.IsNullOrWhiteSpace(settings.CompanionToken);
        settings.CompanionToken = "";
        return settings;
    }
    private async Task<JsonElement> CompanionGetAsync(PmvSettings settings, string path, CancellationToken ct)
    {
        using var request = NewRequest(HttpMethod.Get, settings, path);
        using var response = await _http.SendAsync(request, ct);
        response.EnsureSuccessStatusCode();
        return await response.Content.ReadFromJsonAsync<JsonElement>(Json, ct);
    }
    private async Task<CompanionJob> SubmitJobWithRetryAsync(PmvSettings settings, object payload,
        ILogger logger, CancellationToken ct)
    {
        // A lost response must not create a second render. The companion stores this
        // key before replying and returns the original job on retry.
        var requestId = Guid.NewGuid().ToString("N");
        var raw = JsonSerializer.SerializeToUtf8Bytes(payload, Json);
        using var packed = new MemoryStream();
        using (var compressor = new GZipStream(packed, CompressionLevel.Fastest, leaveOpen: true))
            compressor.Write(raw);
        var body = packed.ToArray();
        logger.LogInformation("[PMV] Submitting {PayloadBytes} bytes to companion ({CompressedBytes} bytes compressed)",
            raw.Length, body.Length);
        for (var attempt = 1; ; attempt++)
        {
            using var post = NewRequest(HttpMethod.Post, settings, "jobs");
            post.Headers.Add("X-PMV-Request-Id", requestId);
            post.Content = new ByteArrayContent(body);
            post.Content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
            post.Content.Headers.ContentEncoding.Add("gzip");
            try
            {
                using var response = await _http.SendAsync(post, ct);
                if (!response.IsSuccessStatusCode)
                {
                    var detail = await response.Content.ReadAsStringAsync(ct);
                    throw new InvalidOperationException($"Companion rejected PMV job ({(int)response.StatusCode}): {detail}");
                }
                return await response.Content.ReadFromJsonAsync<CompanionJob>(Json, ct)
                    ?? throw new InvalidOperationException("Companion gave no job ID.");
            }
            catch (Exception ex) when (!ct.IsCancellationRequested && attempt < 4 &&
                ex is HttpRequestException { StatusCode: null } or IOException or TaskCanceledException)
            {
                var status = settings.CompanionMode == "auto" ? _local?.Status : null;
                if (status is { Running: false })
                    throw new InvalidOperationException("The PMV companion stopped before accepting the render. "
                        + (status.Error ?? "Restart the companion from PMV settings."), ex);
                logger.LogWarning(ex, "[PMV] Companion submission connection interrupted; retrying request {RequestId} ({Attempt}/4)",
                    requestId[..8], attempt + 1);
                await Task.Delay(TimeSpan.FromSeconds(attempt), ct);
            }
            catch (Exception ex) when (!ct.IsCancellationRequested &&
                ex is HttpRequestException { StatusCode: null } or IOException or TaskCanceledException)
            {
                var recent = settings.CompanionMode == "auto" ? _local?.RecentLogs : null;
                throw new InvalidOperationException("The PMV companion connection failed during job submission after four attempts. "
                    + (string.IsNullOrWhiteSpace(recent) ? "Check companion status in PMV settings." : "Companion: " + recent), ex);
            }
        }
    }
    private async Task<JsonElement> CompanionJobGetWithRetryAsync(PmvSettings settings, string jobId, long after,
        ILogger logger, CancellationToken ct)
    {
        var elapsed = Stopwatch.StartNew();
        var attempts = 0;
        while (true)
        {
            try { return await CompanionGetAsync(settings, "jobs/" + jobId + "?after=" + after, ct); }
            catch (Exception ex) when (!ct.IsCancellationRequested &&
                (ex is HttpRequestException { StatusCode: null } or IOException or TaskCanceledException))
            {
                attempts++;
                var localStatus = settings.CompanionMode == "auto" ? _local?.Status : null;
                if (localStatus is { Running: false })
                    throw new InvalidOperationException("The PMV companion stopped during the render. "
                        + (localStatus.Error ?? "Restart it from Auto PMV Maker settings and retry."), ex);
                if (elapsed.Elapsed >= TimeSpan.FromMinutes(2))
                    throw new InvalidOperationException("Cove lost the PMV companion connection for two minutes while "
                        + "polling an active render. The companion may still be working; check its status before restarting. "
                        + ex.Message, ex);
                if (attempts == 1 || attempts % 5 == 0)
                    logger.LogWarning(ex, "[PMV {CompanionJobId}] Companion status connection interrupted; retrying ({Attempt}, {ElapsedSeconds:F0}s)",
                        jobId[..Math.Min(8, jobId.Length)], attempts, elapsed.Elapsed.TotalSeconds);
                await Task.Delay(TimeSpan.FromSeconds(Math.Min(5, attempts)), ct);
            }
        }
    }
    private static HttpRequestMessage NewRequest(HttpMethod method, PmvSettings settings, string path)
    {
        var baseUri = new Uri(settings.CompanionUrl.TrimEnd('/') + "/");
        if (!baseUri.IsLoopback && settings.PathMappings.Count == 0) throw new InvalidOperationException("Remote companion requires explicit path mappings.");
        var request = new HttpRequestMessage(method, new Uri(baseUri, path));
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.CompanionToken);
        request.Headers.ConnectionClose = true;
        return request;
    }
    public static string ToHost(string path, PmvSettings settings) => Map(path, settings.PathMappings.Select(m => (m.ContainerPrefix, m.HostPrefix)));
    public static string ToCove(string path, PmvSettings settings) => Map(path, settings.PathMappings.Select(m => (m.HostPrefix, m.ContainerPrefix)));
    private static string Map(string path, IEnumerable<(string From, string To)> mappings)
    {
        foreach (var (from, to) in mappings.OrderByDescending(m => m.From.Length))
        {
            if (string.IsNullOrEmpty(from) || string.IsNullOrEmpty(to) || !IsAtOrBelow(path, from))
                continue;
            var fromPosix = from.StartsWith('/');
            var toPosix = to.StartsWith('/');
            var sourceRoot = fromPosix ? from.TrimEnd('/') : from.TrimEnd('/', '\\');
            var targetRoot = toPosix ? to.TrimEnd('/') : to.TrimEnd('/', '\\');
            var suffix = path[sourceRoot.Length..];
            if (fromPosix && !toPosix)
                suffix = suffix.Replace('/', '\\');
            else if (!fromPosix)
                suffix = toPosix ? suffix.Replace('\\', '/') : suffix.Replace('/', '\\');
            if (suffix.Length == 0 && (targetRoot.Length == 0 || targetRoot.EndsWith(':')))
                return toPosix ? "/" : targetRoot + "\\";
            return targetRoot + suffix;
        }
        return path;
    }

    private static bool IsAtOrBelow(string path, string root)
    {
        if (root.StartsWith('/'))
        {
            var prefix = root.TrimEnd('/');
            return path.TrimEnd('/').Equals(prefix, StringComparison.Ordinal)
                || path.StartsWith(prefix + "/", StringComparison.Ordinal);
        }
        var normalizedPath = path.Replace('/', '\\').TrimEnd('\\');
        var normalizedRoot = root.Replace('/', '\\').TrimEnd('\\');
        return normalizedPath.Equals(normalizedRoot, StringComparison.OrdinalIgnoreCase)
            || normalizedPath.StartsWith(normalizedRoot + "\\", StringComparison.OrdinalIgnoreCase);
    }
}
