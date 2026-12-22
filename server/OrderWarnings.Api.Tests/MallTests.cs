using System.Net;
using Microsoft.Data.Sqlite;

namespace OrderWarnings.Api.Tests;

/// <summary>モールの判定と絞り込み、注文の途中で切れない一覧（No.57 の②④）。</summary>
public class MallTests
{
    private static async Task<WarningList> List(Api api, string query = "") =>
        await api.Read<WarningList>(await api.Client.GetAsync("/api/warnings" + query));

    [Theory]
    [InlineData("210619-20261222-0000000001", "rakuten_pandora")]
    [InlineData("431717-20261222-0000000001", "rakuten_plus")]
    [InlineData("242335-20261222-0000000001", "rakuten_lifeplaza")]
    [InlineData("999999-20261222-0000000001", "other")] // 知らない店舗番号
    [InlineData("pandora-10012345", "yahoo")]
    [InlineData("503-1111111-2222222", "amazon")]
    [InlineData(" 503-1111111-2222222 ", "amazon")]
    [InlineData("AbCdEfGhIjKlMnOpQrStUv", "mercari")]
    [InlineData("AbCdEfGhIjKlMnOpQrS", "other")] // 19 文字
    [InlineData("LOGILESS-batch_1", "other")]
    [InlineData("-", "other")]
    [InlineData("", "other")]
    [InlineData(null, "other")]
    public void Mall_comes_from_the_order_number(string? orderRef, string expected)
    {
        Assert.Equal(expected, MallRules.Detect(orderRef));
        Assert.Contains(expected, MallRules.All);
    }

    [Fact]
    public async Task Filters_by_mall_and_returns_it()
    {
        using var api = new Api();
        var amazon = api.AddWarning();
        var yahoo = api.AddWarning(orderRef: "pandora-10012345");
        var none = api.AddWarning(category: "受注未作成", orderRef: "-");
        Assert.Equal(3, (await List(api)).Items.Count);
        var list = await List(api, "?mall=yahoo");
        Assert.Equal(yahoo, Assert.Single(list.Items).Id);
        Assert.Equal("yahoo", list.Items[0].Mall);
        Assert.Equal(3, list.OpenTotal); // 上の件数は絞り込みで変えない（区分の絞り込みと同じ）
        Assert.Equal(amazon, Assert.Single((await List(api, "?mall=amazon")).Items).Id);
        Assert.Equal(none, Assert.Single((await List(api, "?mall=other")).Items).Id);
        Assert.Equal(HttpStatusCode.BadRequest, (await api.Client.GetAsync("/api/warnings?mall=rakuten")).StatusCode);
    }

    [Fact]
    public async Task Limit_is_counted_after_the_mall_filter()
    {
        using var api = new Api();
        var old = api.AddWarning(orderRef: "pandora-10012345", importedAt: "2026-12-01 09:00:00");
        AddMany(api, WarningStore.MaxRows + 5, i => $"503-1111111-{i:D7}", "2026-12-11 09:00:00");
        var list = await List(api, "?mall=yahoo");
        Assert.Equal(old, Assert.Single(list.Items).Id);
        Assert.False(list.Truncated);
    }

    [Fact]
    public async Task Last_order_is_not_cut_in_the_middle()
    {
        using var api = new Api();
        // いちばん古い回に残りの 2 行がある注文が、上限の最後の 1 行に当たる
        AddMany(api, 2, _ => "pandora-10000001", "2026-12-01 09:00:00");
        AddMany(api, 3, i => $"pandora-2000000{i}", "2026-12-05 09:00:00");
        AddMany(api, 1, _ => "pandora-10000001", "2026-12-10 09:00:00");
        AddMany(api, WarningStore.MaxRows - 1, i => $"503-1111111-{i:D7}", "2026-12-11 09:00:00");
        var list = await List(api);
        Assert.True(list.Truncated);
        Assert.Equal(WarningStore.MaxRows + 2, list.Items.Count);
        Assert.Equal(3, list.Items.Count(w => w.OrderRef == "pandora-10000001"));
        Assert.DoesNotContain(list.Items, w => w.OrderRef.StartsWith("pandora-2", StringComparison.Ordinal));
    }

    private static void AddMany(Api api, int count, Func<int, string> orderRef, string importedAt)
    {
        _ = api.Store.Check();
        using var conn = new SqliteConnection($"Data Source={api.DbPath}");
        conn.Open();
        using var tx = conn.BeginTransaction();
        using var cmd = conn.CreateCommand();
        cmd.Transaction = tx;
        cmd.CommandText = "INSERT INTO warning (imported_at, csv_name, category, order_ref, line_no) VALUES ($at, $at, '引当', $ref, $line)";
        cmd.Parameters.AddWithValue("$at", importedAt);
        var order = cmd.Parameters.Add("$ref", SqliteType.Text);
        var line = cmd.Parameters.Add("$line", SqliteType.Text);
        for (var i = 0; i < count; i++)
        {
            order.Value = orderRef(i);
            line.Value = i.ToString();
            cmd.ExecuteNonQuery();
        }
        tx.Commit();
    }
}
