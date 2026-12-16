using System.Text.RegularExpressions;

namespace OrderWarnings.Api;

/// <summary>
/// 消し込みのメモを RMS のひとことメモに書く送る待ち（docs/注残警告_RMSメモ_仕様.md。タスクボード No.51）。
/// ここは楽天の注文番号の見分けだけ。送るのは rakuten_order_update.exe --only memo。
/// </summary>
public static partial class RmsMemo
{
    public const string Pending = "pending";
    public const string Sent = "sent";
    public const string Error = "error";
    public const string Canceled = "canceled";

    /// <summary>
    /// 楽天 3 店舗の店舗番号（パンドラ・パンドラ＋・ライフプラザ）。tools/rakuten_stores.py と同じにする
    /// （tests/test_rakuten_stores.py が突き合わせる）。
    /// </summary>
    public static readonly IReadOnlySet<string> RakutenPrefixes = new HashSet<string> { "210619", "431717", "242335" };

    [GeneratedRegex(@"^(\d{6})-\d{8}-\d+$")]
    private static partial Regex OrderPattern();

    /// <summary>楽天 3 店舗の注文番号（店舗番号-8 桁-数字）か。</summary>
    public static bool IsRakutenOrder(string? orderRef)
    {
        var match = OrderPattern().Match((orderRef ?? "").Trim());
        return match.Success && RakutenPrefixes.Contains(match.Groups[1].Value);
    }
}
