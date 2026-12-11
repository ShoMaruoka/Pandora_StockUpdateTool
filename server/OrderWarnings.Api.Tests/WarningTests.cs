using System.Net;
using Microsoft.Data.Sqlite;

namespace OrderWarnings.Api.Tests;

public class WarningTests
{
    private static async Task<WarningList> List(Api api, string query = "") =>
        await api.Read<WarningList>(await api.Client.GetAsync("/api/warnings" + query));

    [Fact]
    public async Task Open_warnings_come_newest_first_with_counts()
    {
        using var api = new Api();
        var old = api.AddWarning(importedAt: "2026-12-10 08:02:00");
        var nekopos = api.AddWarning(category: "ネコポス倉庫", importedAt: "2026-12-11 09:02:00");
        var newest = api.AddWarning(category: "受注未作成", orderNo: "", importedAt: "2026-12-11 09:17:00");
        var list = await List(api);
        Assert.Equal(new[] { newest, nekopos, old }, list.Items.Select(w => w.Id));
        Assert.Equal(3, list.OpenTotal);
        Assert.Equal(1, list.OpenByCategory["ネコポス倉庫"]);
        Assert.False(list.Truncated);
        Assert.Equal("open", list.Items[0].Status);
        Assert.Null(list.Items[0].ResolvedBy);
    }

    [Fact]
    public async Task Filters_by_status_category_text_and_date()
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        var a = api.AddWarning(orderNo: "202369470", webcd: "312378", importedAt: "2026-12-09 10:00:00");
        var b = api.AddWarning(category: "ネコポス倉庫", orderNo: "202369480", orderRef: "210619-20261209-0341625648", importedAt: "2026-12-10 23:59:59");
        var c = api.AddWarning(orderNo: "202369490", webcd: "100%_x", importedAt: "2026-12-11 00:00:00");
        api.Store.Resolve(new[] { a }, admin.Id, null);

        Assert.Equal(new[] { c, b }, (await List(api)).Items.Select(w => w.Id));
        Assert.Equal(new[] { a }, (await List(api, "?status=done")).Items.Select(w => w.Id));
        Assert.Equal(3, (await List(api, "?status=all")).Items.Count);
        Assert.Equal(new[] { b }, (await List(api, "?category=" + Uri.EscapeDataString("ネコポス倉庫"))).Items.Select(w => w.Id));
        Assert.Equal(new[] { b }, (await List(api, "?q=0341625648")).Items.Select(w => w.Id)); // 注文番号
        Assert.Equal(new[] { a }, (await List(api, "?status=all&q=312378")).Items.Select(w => w.Id)); // WebCD
        Assert.Equal(new[] { c }, (await List(api, "?q=" + Uri.EscapeDataString("%_"))).Items.Select(w => w.Id)); // % と _ は文字として探す
        Assert.Equal(new[] { b }, (await List(api, "?status=all&from=2026-12-10&to=2026-12-10")).Items.Select(w => w.Id));
        Assert.Equal(HttpStatusCode.BadRequest, (await api.Client.GetAsync("/api/warnings?from=12/10")).StatusCode);
        Assert.Equal(HttpStatusCode.BadRequest, (await api.Client.GetAsync("/api/warnings?status=x")).StatusCode);
    }

    [Fact]
    public async Task Resolve_records_who_when_and_memo_with_history()
    {
        using var api = new Api();
        var user = api.Store.AddAdmin("丸岡");
        var id = api.AddWarning();
        var response = await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = user.Id, memo = " 販売管理で引当を直した " });
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        var result = await api.Read<ResolveResult>(response);
        Assert.Equal(new[] { id }, result.Resolved);

        var done = (await List(api, "?status=done")).Items.Single();
        Assert.Equal("done", done.Status);
        Assert.Equal("丸岡", done.ResolvedBy);
        Assert.Equal("2026-12-11 10:00:00", done.ResolvedAt);
        Assert.Equal("販売管理で引当を直した", done.Memo);
        Assert.Equal(0, (await List(api)).OpenTotal);

        var events = await api.Read<List<EventDto>>(await api.Client.GetAsync($"/api/warnings/{id}/events"));
        Assert.Equal(new EventDto("resolve", "丸岡", "2026-12-11 10:00:00", "販売管理で引当を直した"), Assert.Single(events));
    }

    [Fact]
    public async Task Already_done_rows_keep_the_first_record()
    {
        using var api = new Api();
        var first = api.Store.AddAdmin("丸岡");
        var second = api.Store.CreateUser(first.Id, "受注", false);
        var id = api.AddWarning();
        await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = first.Id });
        api.Time.Now = Api.Start.AddMinutes(5);
        var result = await api.Read<ResolveResult>(await api.Post("/api/warnings/resolve", new { ids = new[] { id, 999 }, userId = second.Id, memo = "後から" }));
        Assert.Empty(result.Resolved);
        Assert.Equal(new AlreadyDone(id, "丸岡", "2026-12-11 10:00:00"), Assert.Single(result.AlreadyDone));
        Assert.Equal(new long[] { 999 }, result.NotFound);
        Assert.Equal(1, api.Count("SELECT COUNT(*) FROM warning_event"));
        Assert.Null((await List(api, "?status=done")).Items.Single().Memo);
    }

    [Fact]
    public async Task Reopen_clears_the_record_and_adds_history()
    {
        using var api = new Api();
        var user = api.Store.AddAdmin("丸岡");
        var id = api.AddWarning();
        var open = api.AddWarning(orderNo: "202369480");
        await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = user.Id, memo = "間違い" });
        api.Time.Now = Api.Start.AddMinutes(3);
        var result = await api.Read<ReopenResult>(await api.Post("/api/warnings/reopen", new { ids = new[] { id, open, 999 }, userId = user.Id }));
        Assert.Equal(new[] { id }, result.Reopened);
        Assert.Equal(new[] { open }, result.AlreadyOpen);
        Assert.Equal(new long[] { 999 }, result.NotFound);

        var row = (await List(api)).Items.Single(w => w.Id == id);
        Assert.Equal("open", row.Status);
        Assert.Null(row.ResolvedBy);
        Assert.Null(row.ResolvedAt);
        Assert.Null(row.Memo);
        var events = await api.Read<List<EventDto>>(await api.Client.GetAsync($"/api/warnings/{id}/events"));
        Assert.Equal(new[] { "resolve", "reopen" }, events.Select(e => e.Action));
        Assert.Equal("2026-12-11 10:03:00", events[1].At);
    }

    [Fact]
    public async Task Bad_requests_are_refused()
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        var user = api.Store.CreateUser(admin.Id, "受注", false);
        api.Store.SetActive(admin.Id, user.Id, false);
        var id = api.AddWarning();

        Assert.Equal(HttpStatusCode.BadRequest, (await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = 999 })).StatusCode);
        var inactive = await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = user.Id });
        Assert.Equal(HttpStatusCode.BadRequest, inactive.StatusCode);
        Assert.Contains("選び直して", await api.Error(inactive));
        Assert.Equal(HttpStatusCode.BadRequest, (await api.Post("/api/warnings/resolve", new { ids = Array.Empty<long>(), userId = admin.Id })).StatusCode);
        Assert.Equal(HttpStatusCode.BadRequest, (await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = admin.Id, memo = new string('あ', 201) })).StatusCode);
        Assert.Equal(HttpStatusCode.BadRequest, (await api.Post("/api/warnings/resolve", new { ids = Enumerable.Range(1, 501).ToArray(), userId = admin.Id })).StatusCode);
        Assert.Equal(HttpStatusCode.OK, (await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = admin.Id, memo = new string('あ', 200) })).StatusCode);
        Assert.Equal(HttpStatusCode.NotFound, (await api.Client.GetAsync("/api/warnings/999/events")).StatusCode);
    }

    [Fact]
    public async Task Two_people_resolving_the_same_rows_at_once_leave_one_record()
    {
        using var api = new Api();
        var first = api.Store.AddAdmin("丸岡");
        var second = api.Store.CreateUser(first.Id, "受注", false);
        var ids = Enumerable.Range(0, 50).Select(i => api.AddWarning(orderNo: (202369000 + i).ToString())).ToArray();

        var results = await Task.WhenAll(
            Enumerable.Range(0, 6).Select(i => api.Post("/api/warnings/resolve", new { ids, userId = i % 2 == 0 ? first.Id : second.Id })));
        Assert.All(results, r => Assert.Equal(HttpStatusCode.OK, r.StatusCode));
        var parsed = await Task.WhenAll(results.Select(api.Read<ResolveResult>));
        Assert.Equal(50, parsed.Sum(r => r.Resolved.Count));
        Assert.Equal(50, api.Count("SELECT COUNT(*) FROM warning_event"));
        Assert.Equal(50, api.Count("SELECT COUNT(*) FROM warning WHERE status = 'done'"));
    }

    [Fact]
    public async Task List_is_cut_at_the_limit()
    {
        using var api = new Api();
        _ = api.Store.Check();
        using (var conn = new SqliteConnection($"Data Source={api.DbPath}"))
        {
            conn.Open();
            using var tx = conn.BeginTransaction();
            using var cmd = conn.CreateCommand();
            cmd.Transaction = tx;
            cmd.CommandText = "INSERT INTO warning (imported_at, csv_name, category, order_no) VALUES ('2026-12-11 09:00:00', 'a.csv', '引当', $no)";
            var no = cmd.Parameters.Add("$no", SqliteType.Text);
            for (var i = 0; i < WarningStore.MaxRows + 5; i++)
            {
                no.Value = i.ToString();
                cmd.ExecuteNonQuery();
            }
            tx.Commit();
        }
        var list = await List(api);
        Assert.True(list.Truncated);
        Assert.Equal(WarningStore.MaxRows, list.Items.Count);
        Assert.Equal(WarningStore.MaxRows + 5, list.OpenTotal);
    }
}
