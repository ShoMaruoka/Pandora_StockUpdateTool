// 注残の警告一覧の API（docs/注残警告一覧_仕様.md「API」）。
// IIS では WholesaleAlert サイトの下のアプリケーション /api で動く（パスの頭の /api は IIS が外す）。
// 開発 PC の dotnet run でも同じ URL（/api/...）になるよう、UsePathBase("/api") を入れている。
//
//   OrderWarnings.Api.exe --add-admin <表示名>   最初の管理者を作る（Web サーバーは起動しない）
using System.Text.Encodings.Web;
using System.Text.Unicode;
using OrderWarnings.Api;

var builder = WebApplication.CreateBuilder(args);
builder.Services.AddSingleton(TimeProvider.System);
builder.Services.AddSingleton(services => new WarningStore(
    WarningStore.ResolvePath(
        services.GetRequiredService<IConfiguration>()["OrderWarnings:DbPath"],
        services.GetRequiredService<IHostEnvironment>().ContentRootPath),
    services.GetRequiredService<TimeProvider>()));
builder.Services.ConfigureHttpJsonOptions(options =>
    options.SerializerOptions.Encoder = JavaScriptEncoder.Create(UnicodeRanges.All)); // 日本語を \uXXXX にしない

var app = builder.Build();
var store = app.Services.GetRequiredService<WarningStore>(); // DbPath が無ければここで止まる

var addAdmin = Array.IndexOf(args, "--add-admin");
if (addAdmin >= 0)
{
    if (addAdmin + 1 >= args.Length)
    {
        Console.Error.WriteLine("使い方: OrderWarnings.Api.exe --add-admin <表示名>");
        return 2;
    }
    try
    {
        var user = store.AddAdmin(args[addAdmin + 1]);
        Console.WriteLine($"管理者にしました: {user.Name}（ID {user.Id}）。DB: {store.DbPath}");
        return 0;
    }
    catch (ApiException ex)
    {
        Console.Error.WriteLine(ex.Message);
        return 2;
    }
}

app.UsePathBase("/api");
if (app.Environment.IsDevelopment())
{
    // 開発 PC だけ: リポジトリの web/ も配る（http://localhost:5087/warnings.html で画面と API を一緒に試す）。
    // 本番は IIS の WholesaleAlert サイトが web/ を配り、この API は /api の下だけを受け持つ
    var web = Path.GetFullPath(Path.Combine(app.Environment.ContentRootPath, "..", "..", "web"));
    if (Directory.Exists(web))
    {
        var files = new Microsoft.Extensions.FileProviders.PhysicalFileProvider(web);
        app.UseDefaultFiles(new DefaultFilesOptions { FileProvider = files, DefaultFileNames = { "warnings.html" } });
        app.UseStaticFiles(new StaticFileOptions { FileProvider = files });
    }
}
app.Use(async (context, next) =>
{
    // ほかのサイトのページからのなりすまし送信を防ぐ（画面の fetch はこのヘッダーを付ける）
    if (HttpMethods.IsPost(context.Request.Method) && context.Request.Headers["X-Requested-With"] != "OrderWarnings")
    {
        context.Response.StatusCode = StatusCodes.Status400BadRequest;
        await context.Response.WriteAsJsonAsync(new { error = "画面から操作してください（X-Requested-With がありません）。" });
        return;
    }
    try
    {
        await next(context);
    }
    catch (ApiException ex) when (!context.Response.HasStarted)
    {
        context.Response.StatusCode = ex.Status;
        await context.Response.WriteAsJsonAsync(new { error = ex.Message });
    }
    catch (Exception ex) when (!context.Response.HasStarted && ex is not BadHttpRequestException)
    {
        app.Logger.LogError(ex, "API でエラーが起きました: {Path}", context.Request.Path);
        context.Response.StatusCode = StatusCodes.Status500InternalServerError;
        await context.Response.WriteAsJsonAsync(new { error = "サーバーでエラーが起きました。時間をおいてやり直してください。" });
    }
});
app.Use(async (context, next) =>
{
    context.Response.Headers.CacheControl = "no-store"; // 一覧は毎回取り直す
    await next(context);
});

app.MapGet("/health", (WarningStore s) =>
{
    var (open, writable) = s.Check();
    var body = new { ok = open && writable, open, writable };
    return open && writable ? Results.Ok(body) : Results.Json(body, statusCode: StatusCodes.Status500InternalServerError);
});

app.MapGet("/users", (WarningStore s, int? all, long? actorId) => s.ListUsers(all == 1, actorId));
app.MapPost("/users", (WarningStore s, CreateUserRequest body) =>
{
    var user = s.CreateUser(body.ActorId, body.Name, body.IsAdmin);
    return Results.Created($"/api/users/{user.Id}", user);
});
app.MapPost("/users/{id:long}/disable", (WarningStore s, long id, ActorRequest body) => s.SetActive(body.ActorId, id, false));
app.MapPost("/users/{id:long}/enable", (WarningStore s, long id, ActorRequest body) => s.SetActive(body.ActorId, id, true));
app.MapPost("/users/{id:long}/admin", (WarningStore s, long id, AdminRequest body) => s.SetAdmin(body.ActorId, id, body.On));

app.MapGet("/warnings", (WarningStore s, string? status, string? category, string? q, string? from, string? to, string? mall) =>
    s.ListWarnings(status, category, q, from, to, mall));
app.MapGet("/runs", (WarningStore s, string? from, string? to) => s.Runs(from, to));
app.MapPost("/warnings/resolve", (WarningStore s, ResolveRequest body) => s.Resolve(body.Ids, body.UserId, body.Memo));
app.MapPost("/warnings/reopen", (WarningStore s, ReopenRequest body) => s.Reopen(body.Ids, body.UserId));
app.MapGet("/warnings/{id:long}/events", (WarningStore s, long id) => s.Events(id));

app.Run();
return 0;

public sealed record CreateUserRequest(string? Name, bool IsAdmin, long ActorId);
public sealed record ActorRequest(long ActorId);
public sealed record AdminRequest(long ActorId, bool On);
public sealed record ResolveRequest(long[]? Ids, long UserId, string? Memo);
public sealed record ReopenRequest(long[]? Ids, long UserId);

public partial class Program;
