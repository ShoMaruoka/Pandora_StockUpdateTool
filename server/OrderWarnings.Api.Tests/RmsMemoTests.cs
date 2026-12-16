using System.Net;

namespace OrderWarnings.Api.Tests;

/// <summary>消し込みのメモを RMS に送る待ち（docs/注残警告_RMSメモ_仕様.md。No.51）。</summary>
public class RmsMemoTests
{
    private const string Rakuten = "210619-20261204-0555623950";

    private static async Task<WarningList> List(Api api, string query = "") =>
        await api.Read<WarningList>(await api.Client.GetAsync("/api/warnings" + query));

    [Theory]
    [InlineData("210619-20261204-0555623950", true)]
    [InlineData(" 431717-20261204-1 ", true)]
    [InlineData("242335-20261204-0901123786", true)]
    [InlineData("999999-20261204-0901123786", false)]
    [InlineData("249-0854022-3910237", false)]
    [InlineData("pandora-10032491", false)]
    [InlineData("", false)]
    [InlineData(null, false)]
    public void Rakuten_orders_are_recognized(string? orderRef, bool expected) =>
        Assert.Equal(expected, RmsMemo.IsRakutenOrder(orderRef));

    [Fact]
    public async Task Memo_on_rakuten_rows_is_queued_once_per_order()
    {
        using var api = new Api();
        var user = api.Store.AddAdmin("丸岡");
        var a = api.AddWarning(orderRef: Rakuten, webcd: "1");
        var b = api.AddWarning(orderRef: Rakuten, webcd: "2");
        var amazon = api.AddWarning(orderRef: "249-0854022-3910237");
        var result = await api.Read<ResolveResult>(await api.Post("/api/warnings/resolve",
            new { ids = new[] { a, b, amazon }, userId = user.Id, memo = " 欠品のため直送 " }));
        Assert.Equal(1, result.RmsQueued);
        Assert.Equal(1, api.Count("SELECT COUNT(*) FROM rms_memo"));
        Assert.Equal(1, api.Count($"SELECT COUNT(*) FROM rms_memo WHERE order_ref = '{Rakuten}' AND memo = '欠品のため直送' AND status = 'pending'"));

        var rows = (await List(api, "?status=done")).Items;
        Assert.All(rows.Where(w => w.OrderRef == Rakuten), w => Assert.Equal("pending", w.RmsStatus));
        Assert.Null(rows.Single(w => w.Id == amazon).RmsStatus);
    }

    [Fact]
    public async Task No_memo_or_already_done_is_not_queued()
    {
        using var api = new Api();
        var user = api.Store.AddAdmin("丸岡");
        var a = api.AddWarning(orderRef: Rakuten);
        var result = await api.Read<ResolveResult>(await api.Post("/api/warnings/resolve", new { ids = new[] { a }, userId = user.Id, memo = "  " }));
        Assert.Equal(0, result.RmsQueued);
        result = await api.Read<ResolveResult>(await api.Post("/api/warnings/resolve", new { ids = new[] { a }, userId = user.Id, memo = "後から" }));
        Assert.Equal(0, result.RmsQueued); // すでに済みの行
        Assert.Equal(0, api.Count("SELECT COUNT(*) FROM rms_memo"));
    }

    [Fact]
    public async Task Reopen_cancels_unsent_and_reports_sent()
    {
        using var api = new Api();
        var user = api.Store.AddAdmin("丸岡");
        var a = api.AddWarning(orderRef: Rakuten);
        var other = "431717-20261204-1";
        var b = api.AddWarning(orderRef: other);
        api.Store.Resolve(new[] { a }, user.Id, "まだ送らない");
        api.Store.Resolve(new[] { b }, user.Id, "もう送った");
        api.Count($"UPDATE rms_memo SET status = 'sent', sent_at = '2026-12-15 10:00:00' WHERE order_ref = '{other}'; SELECT 0");

        var result = await api.Read<ReopenResult>(await api.Post("/api/warnings/reopen", new { ids = new[] { a, b }, userId = user.Id }));
        Assert.Equal(new[] { other }, result.RmsKept);
        Assert.Equal(1, api.Count($"SELECT COUNT(*) FROM rms_memo WHERE order_ref = '{Rakuten}' AND status = 'canceled'"));
        Assert.Equal(1, api.Count($"SELECT COUNT(*) FROM rms_memo WHERE order_ref = '{other}' AND status = 'sent'"));
        Assert.All((await List(api)).Items, w => Assert.Null(w.RmsStatus)); // 未処理の行には出さない
    }

    [Fact]
    public async Task List_shows_sent_and_reason()
    {
        using var api = new Api();
        var user = api.Store.AddAdmin("丸岡");
        var a = api.AddWarning(orderRef: Rakuten);
        api.Store.Resolve(new[] { a }, user.Id, "メモ");
        api.Count("UPDATE rms_memo SET status = 'skipped', reason = 'ひとことメモが 1,000 文字を超える'; SELECT 0");
        var row = (await List(api, "?status=done")).Items.Single();
        Assert.Equal("skipped", row.RmsStatus);
        Assert.Equal("ひとことメモが 1,000 文字を超える", row.RmsReason);
    }
}
