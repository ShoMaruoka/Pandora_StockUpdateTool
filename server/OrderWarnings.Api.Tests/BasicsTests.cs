using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Mvc.Testing;

namespace OrderWarnings.Api.Tests;

public class BasicsTests
{
    [Fact]
    public async Task Health_creates_the_database_and_reports_ok()
    {
        using var api = new Api();
        var response = await api.Client.GetAsync("/api/health");
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        var body = await api.Read<JsonElement>(response);
        Assert.True(body.GetProperty("ok").GetBoolean());
        Assert.True(File.Exists(api.DbPath));
        Assert.Equal(0, api.Count("SELECT COUNT(*) FROM warning"));
        Assert.Equal("no-store", response.Headers.CacheControl?.ToString());
    }

    [Fact]
    public async Task Post_without_the_header_is_refused()
    {
        using var api = new Api();
        using var client = api.Factory.CreateClient(); // ヘッダーなし
        var response = await client.PostAsJsonAsync("/api/warnings/resolve", new { ids = new[] { 1 }, userId = 1 });
        Assert.Equal(HttpStatusCode.BadRequest, response.StatusCode);
        Assert.Contains("X-Requested-With", await api.Error(response));
    }

    [Fact]
    public void Missing_db_path_stops_the_start()
    {
        using var factory = new WebApplicationFactory<Program>().WithWebHostBuilder(b => b.UseSetting("OrderWarnings:DbPath", " "));
        var ex = Assert.ThrowsAny<Exception>(() => factory.CreateClient());
        Assert.Contains("OrderWarnings:DbPath", ex.ToString());
    }

    [Fact]
    public void Relative_db_path_is_taken_from_the_app_folder()
    {
        var path = WarningStore.ResolvePath(@"..\..\data\w.db", @"D:\repo\server\OrderWarnings.Api");
        Assert.Equal(@"D:\repo\data\w.db", path);
    }

    [Fact]
    public void Schema_is_embedded()
    {
        Assert.Contains("CREATE TABLE IF NOT EXISTS warning_event", WarningStore.Schema);
    }
}
