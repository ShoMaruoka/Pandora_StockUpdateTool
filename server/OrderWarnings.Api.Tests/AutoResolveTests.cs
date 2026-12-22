using Microsoft.Data.Sqlite;

namespace OrderWarnings.Api.Tests;

/// <summary>注残取込が自動で済みにした行の見え方と、人の操作（No.57）。</summary>
public class AutoResolveTests
{
    [Fact]
    public async Task Auto_resolved_row_shows_auto_and_can_be_reopened()
    {
        using var api = new Api();
        var user = api.Store.AddAdmin("見本");
        var id = api.AddWarning();
        using (var conn = new SqliteConnection($"Data Source={api.DbPath}"))
        {
            conn.Open();
            using var cmd = conn.CreateCommand(); // tools/order_warnings_store.py の auto_resolve と同じ書き方
            cmd.CommandText = $"UPDATE warning SET status = 'done', resolved_at = '2026-12-11 09:45:00', memo = '自動: 欠品が解消しました' WHERE id = {id};"
                + $"INSERT INTO warning_event (warning_id, action, at, memo) VALUES ({id}, 'auto', '2026-12-11 09:45:00', '自動: 欠品が解消しました');";
            cmd.ExecuteNonQuery();
        }
        var row = Assert.Single((await api.Read<WarningList>(await api.Client.GetAsync("/api/warnings?status=done"))).Items);
        Assert.Equal(("自動", null, "自動: 欠品が解消しました"), (row.ResolvedBy, row.ResolvedById, row.Memo));

        var again = await api.Read<ResolveResult>(await api.Post("/api/warnings/resolve", new { ids = new[] { id }, userId = user.Id }));
        Assert.Equal(new AlreadyDone(id, "自動", "2026-12-11 09:45:00"), Assert.Single(again.AlreadyDone));

        await api.Post("/api/warnings/reopen", new { ids = new[] { id }, userId = user.Id });
        var open = Assert.Single((await api.Read<WarningList>(await api.Client.GetAsync("/api/warnings"))).Items);
        Assert.Null(open.ResolvedBy); // 未処理の行は「自動」にならない
        var events = await api.Read<List<EventDto>>(await api.Client.GetAsync($"/api/warnings/{id}/events"));
        Assert.Equal(new[] { ("auto", "自動"), ("reopen", "見本") }, events.Select(e => (e.Action, e.User!)));
    }
}
