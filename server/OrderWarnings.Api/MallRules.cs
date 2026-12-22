using System.Text.RegularExpressions;

namespace OrderWarnings.Api;

/// <summary>
/// 注文番号の形からモールを見分ける（docs/注残警告一覧_仕様.md「② モールの絞り込み」。タスクボード No.57）。
/// DB には保存しない。画面の名前は web/warnings.html の MALLS（tests/test_warnings_page.py が突き合わせる）。
/// </summary>
public static partial class MallRules
{
    public const string RakutenPandora = "rakuten_pandora";
    public const string RakutenPlus = "rakuten_plus";
    public const string RakutenLifeplaza = "rakuten_lifeplaza";
    public const string Yahoo = "yahoo";
    public const string Amazon = "amazon";
    public const string Mercari = "mercari";
    public const string Other = "other";

    public static readonly IReadOnlyList<string> All = new[]
    {
        RakutenPandora, RakutenPlus, RakutenLifeplaza, Yahoo, Amazon, Mercari, Other,
    };

    [GeneratedRegex(@"^pandora-[0-9]+$")]
    private static partial Regex YahooPattern();

    [GeneratedRegex(@"^[0-9]{3}-[0-9]{7}-[0-9]{7}$")]
    private static partial Regex AmazonPattern();

    [GeneratedRegex(@"^[0-9A-Za-z]{20,24}$")]
    private static partial Regex MercariPattern();

    public static string Detect(string? orderRef)
    {
        var text = (orderRef ?? "").Trim();
        if (RmsMemo.IsRakutenOrder(text))
        {
            return text[..6] switch
            {
                "210619" => RakutenPandora,
                "431717" => RakutenPlus,
                "242335" => RakutenLifeplaza,
                _ => Other,
            };
        }
        if (YahooPattern().IsMatch(text))
        {
            return Yahoo;
        }
        if (AmazonPattern().IsMatch(text))
        {
            return Amazon;
        }
        return MercariPattern().IsMatch(text) ? Mercari : Other;
    }
}
