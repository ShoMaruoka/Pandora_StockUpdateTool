using System.Net;
using Microsoft.Data.Sqlite;

namespace OrderWarnings.Api.Tests;

/// <summary>仕入先の列・取込の件数・前の版の DB からの移行（No.57 の⑤③）。</summary>
public class SupplierAndRunTests
{
    private static void Run(string dbPath, string sql)
    {
        using var conn = new SqliteConnection($"Data Source={dbPath}");
        conn.Open();
        using var cmd = conn.CreateCommand();
        cmd.CommandText = sql;
        cmd.ExecuteNonQuery();
    }

    [Fact]
    public async Task Supplier_is_returned_and_may_be_empty()
    {
        using var api = new Api();
        var old = api.AddWarning(csvName: "old.csv", importedAt: "2026-12-10 09:00:00");
        var id = api.AddWarning();
        Run(api.DbPath, $"UPDATE warning SET supplier_cd = '5', supplier_name = '見本商事', cutoff = '12：00　翌営業日', shortage = 2 WHERE id = {id}");
        var list = await api.Read<WarningList>(await api.Client.GetAsync("/api/warnings"));
        var row = list.Items.Single(w => w.Id == id);
        Assert.Equal(("5", "見本商事", "12：00　翌営業日", 2L), (row.SupplierCd, row.SupplierName, row.Cutoff, row.Shortage));
        Assert.Null(list.Items.Single(w => w.Id == old).SupplierCd);
        Assert.Null(list.Items.Single(w => w.Id == old).Shortage);
    }

    [Fact]
    public async Task Runs_are_summed_for_today_or_the_given_days()
    {
        using var api = new Api(); // 今日は 2026-12-11
        _ = api.Store.Check();
        Run(api.DbPath, "INSERT INTO import_run VALUES ('a', '2026-12-10 23:59:59', 10, 1), ('b', '2026-12-11 00:00:00', 5, 0), ('c', '2026-12-11 09:00:00', 3, 2)");
        async Task<RunSummary> Get(string query) => await api.Read<RunSummary>(await api.Client.GetAsync("/api/runs" + query));
        Assert.Equal(new RunSummary(2, 8, 2), await Get(""));
        Assert.Equal(new RunSummary(1, 10, 1), await Get("?from=2026-12-10&to=2026-12-10"));
        Assert.Equal(new RunSummary(3, 18, 3), await Get("?from=2026-12-10"));
        Assert.Equal(new RunSummary(1, 10, 1), await Get("?to=2026-12-10"));
        Assert.Equal(new RunSummary(0, 0, 0), await Get("?from=2026-12-12"));
        Assert.Equal(HttpStatusCode.BadRequest, (await api.Client.GetAsync("/api/runs?from=x")).StatusCode);
    }

    [Fact]
    public async Task Existing_database_gets_the_new_columns_and_keeps_its_rows()
    {
        var folder = Path.Combine(Path.GetTempPath(), "order_warnings_old_" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        var path = Path.Combine(folder, "old.db");
        // No.51 までの表の形
        var schema = WarningStore.Schema.Replace("\r\n", "\n");
        var old = schema[..schema.IndexOf("-- 取り込んだ回ごとの件数", StringComparison.Ordinal)];
        var start = old.IndexOf("    -- 発注の目安", StringComparison.Ordinal);
        old = old[..start] + old[old.IndexOf("    UNIQUE (csv_name", StringComparison.Ordinal)..];
        Assert.DoesNotContain("supplier", old);
        Run(path, old + "INSERT INTO app_user (name, is_admin, created_at) VALUES ('見本', 1, 'x');"
            + "INSERT INTO warning (imported_at, csv_name, category) VALUES ('2026-12-11 09:00:00', 'a.csv', '引当');");
        using (var api = new Api(path))
        {
            var row = Assert.Single((await api.Read<WarningList>(await api.Client.GetAsync("/api/warnings"))).Items);
            Assert.Null(row.SupplierName);
            Assert.Single(api.Store.ListUsers(false, null));
            Assert.Equal(new RunSummary(0, 0, 0), api.Store.Runs(null, null));
            Assert.Equal(4, api.Count("SELECT COUNT(*) FROM pragma_table_info('warning') WHERE name IN ('supplier_cd','supplier_name','cutoff','shortage')"));
        }
        Directory.Delete(folder, recursive: true);
    }
}
