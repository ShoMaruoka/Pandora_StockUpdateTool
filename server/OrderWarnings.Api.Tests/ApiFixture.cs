using System.Globalization;
using System.Net.Http.Json;
using System.Text.Json;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.DependencyInjection.Extensions;

namespace OrderWarnings.Api.Tests;

/// <summary>時刻を決めて動かす（サーバーのローカル時刻＝UTC として扱う）。</summary>
public sealed class FixedTime(DateTimeOffset now) : TimeProvider
{
    public DateTimeOffset Now { get; set; } = now;
    public override DateTimeOffset GetUtcNow() => Now;
    public override TimeZoneInfo LocalTimeZone => TimeZoneInfo.Utc;
}

/// <summary>テストごとに一時フォルダの SQLite で API を起動する。</summary>
public sealed class Api : IDisposable
{
    public static readonly DateTimeOffset Start = new(2026, 12, 11, 10, 0, 0, TimeSpan.Zero);
    public static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);

    private readonly string _folder;

    public Api(string? dbPath = null)
    {
        _folder = Path.Combine(Path.GetTempPath(), "order_warnings_test_" + Guid.NewGuid().ToString("N"));
        DbPath = dbPath ?? Path.Combine(_folder, "data", "order_warnings.db");
        Time = new FixedTime(Start);
        Factory = new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseSetting("OrderWarnings:DbPath", DbPath);
            builder.ConfigureServices(services =>
            {
                services.RemoveAll<TimeProvider>();
                services.AddSingleton<TimeProvider>(Time);
            });
        });
        Client = Factory.CreateClient();
        Client.DefaultRequestHeaders.Add("X-Requested-With", "OrderWarnings");
    }

    public string DbPath { get; }
    public FixedTime Time { get; }
    public WebApplicationFactory<Program> Factory { get; }
    public HttpClient Client { get; }
    public WarningStore Store => Factory.Services.GetRequiredService<WarningStore>();

    public Task<HttpResponseMessage> Post(string path, object body) => Client.PostAsJsonAsync(path, body);

    public async Task<T> Read<T>(HttpResponseMessage response) =>
        (await response.Content.ReadFromJsonAsync<T>(Json))!;

    public async Task<string> Error(HttpResponseMessage response) =>
        (await response.Content.ReadFromJsonAsync<JsonElement>(Json)).GetProperty("error").GetString()!;

    /// <summary>注残取込が足すのと同じ形で、警告の行を入れる。返すのは ID。</summary>
    public long AddWarning(string category = "引当", string orderNo = "202369470", string orderRef = "503-1111111-2222222",
        string webcd = "123456", string importedAt = "2026-12-11 09:32:00", string csvName = "SalesOrderLine-1.csv", string content = "引当が出来ませんでした。")
    {
        _ = Store.Check(); // 表を作る
        using var conn = new SqliteConnection($"Data Source={DbPath}");
        conn.Open();
        using var cmd = conn.CreateCommand();
        cmd.CommandText = "INSERT INTO warning (imported_at, csv_name, category, order_no, order_ref, line_no, webcd, content) "
            + "VALUES ($at, $csv, $cat, $no, $ref, '1', $webcd, $content); SELECT last_insert_rowid();";
        cmd.Parameters.AddWithValue("$at", importedAt);
        cmd.Parameters.AddWithValue("$csv", csvName);
        cmd.Parameters.AddWithValue("$cat", category);
        cmd.Parameters.AddWithValue("$no", orderNo);
        cmd.Parameters.AddWithValue("$ref", orderRef);
        cmd.Parameters.AddWithValue("$webcd", webcd);
        cmd.Parameters.AddWithValue("$content", content);
        return Convert.ToInt64(cmd.ExecuteScalar(), CultureInfo.InvariantCulture);
    }

    public long Count(string sql)
    {
        using var conn = new SqliteConnection($"Data Source={DbPath}");
        conn.Open();
        using var cmd = conn.CreateCommand();
        cmd.CommandText = sql;
        return Convert.ToInt64(cmd.ExecuteScalar(), CultureInfo.InvariantCulture);
    }

    public void Dispose()
    {
        Client.Dispose();
        Factory.Dispose();
        SqliteConnection.ClearAllPools();
        try
        {
            Directory.Delete(_folder, recursive: true);
        }
        catch (IOException)
        {
            // 一時フォルダは残っても害がない
        }
    }
}
