using System.Globalization;
using System.Reflection;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace OrderWarnings.Api;

/// <summary>画面に返すエラー。Status は HTTP のステータス、Message は画面にそのまま出す。</summary>
public sealed class ApiException(int status, string message) : Exception(message)
{
    public int Status { get; } = status;
}

public sealed record UserDto(long Id, string Name, bool IsAdmin, bool Active);

public sealed record WarningDto(
    long Id, string ImportedAt, string CsvName, string Category, string OrderNo, string OrderRef, string LineNo,
    string Webcd, string Content, string Status, long? ResolvedById, string? ResolvedBy, string? ResolvedAt, string? Memo,
    string? RmsStatus = null, string? RmsSentAt = null, string? RmsReason = null,
    string Mall = MallRules.Other,
    string? SupplierCd = null, string? SupplierName = null, string? Cutoff = null, long? Shortage = null);

public sealed record WarningList(
    IReadOnlyList<WarningDto> Items, bool Truncated, int OpenTotal, IReadOnlyDictionary<string, int> OpenByCategory);

/// <summary>期間の取込の件数の合計（No.57 の③）。Runs は取り込んだ回の数。</summary>
public sealed record RunSummary(long Runs, long Successes, long Warnings);

public sealed record AlreadyDone(long Id, string? By, string? At);

/// <summary>RmsQueued は RMS のひとことメモに送る待ちにした受注の数（No.51）。</summary>
public sealed record ResolveResult(IReadOnlyList<long> Resolved, IReadOnlyList<AlreadyDone> AlreadyDone, IReadOnlyList<long> NotFound, int RmsQueued = 0);

/// <summary>RmsKept は、戻したがもう RMS にメモを書いてある注文番号（RMS の画面で直す。No.51）。</summary>
public sealed record ReopenResult(IReadOnlyList<long> Reopened, IReadOnlyList<long> AlreadyOpen, IReadOnlyList<long> NotFound,
    IReadOnlyList<string>? RmsKept = null);

public sealed record EventDto(string Action, string? User, string At, string? Memo);

/// <summary>
/// 注残の警告一覧の SQLite（docs/注残警告一覧_仕様.md「保存」）。警告の行は注残取込が足し、ここは
/// 消し込み（状態・処理者・履歴）とユーザーだけを書く。書き込みは BEGIN IMMEDIATE で 1 つずつ通す。
/// </summary>
public sealed class WarningStore
{
    public const int MaxNameLength = 30;
    public const int MaxMemoLength = 200;
    public const int MaxRows = 1000;
    public const int MaxIds = 500;
    public const string ActionResolve = "resolve";
    public const string ActionReopen = "reopen";
    /// <summary>注残取込が、原因の解消した警告を済みにした（No.57）。処理者は空で、名前は AutoName で返す。</summary>
    public const string ActionAuto = "auto";
    public const string AutoName = "自動";
    private const string ResolvedByName = "CASE WHEN w.status = 'done' AND w.resolved_by IS NULL THEN '" + AutoName + "' ELSE u.name END";
    private const string TimeFormat = "yyyy-MM-dd HH:mm:ss";

    private readonly string _connectionString;
    private readonly TimeProvider _time;
    private readonly object _schemaLock = new();
    private bool _schemaReady;

    public WarningStore(string dbPath, TimeProvider time)
    {
        DbPath = dbPath;
        _time = time;
        _connectionString = new SqliteConnectionStringBuilder
        {
            DataSource = dbPath,
            Mode = SqliteOpenMode.ReadWriteCreate,
            DefaultTimeout = 5, // 注残取込が書いている間は待つ
        }.ToString();
    }

    public string DbPath { get; }

    /// <summary>設定の DbPath を絶対パスにする。無ければ起動を止める。</summary>
    public static string ResolvePath(string? configured, string contentRoot)
    {
        if (string.IsNullOrWhiteSpace(configured))
        {
            throw new InvalidOperationException("appsettings.json の OrderWarnings:DbPath がありません。注残の警告一覧の SQLite の場所を書いてください。");
        }
        return Path.GetFullPath(configured.Trim(), contentRoot);
    }

    public static string Schema { get; } = ReadSchema();

    private static string ReadSchema()
    {
        using var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("OrderWarnings.Api.schema.sql")
            ?? throw new InvalidOperationException("schema.sql が埋め込まれていません。");
        using var reader = new StreamReader(stream);
        return reader.ReadToEnd();
    }

    private SqliteConnection Open()
    {
        var folder = Path.GetDirectoryName(DbPath);
        if (!string.IsNullOrEmpty(folder))
        {
            Directory.CreateDirectory(folder);
        }
        var conn = new SqliteConnection(_connectionString);
        conn.Open();
        Execute(conn, null, "PRAGMA busy_timeout = 5000; PRAGMA foreign_keys = ON;");
        if (!_schemaReady)
        {
            lock (_schemaLock)
            {
                if (!_schemaReady)
                {
                    Execute(conn, null, "PRAGMA journal_mode = WAL;");
                    Execute(conn, null, Schema);
                    AddMissingColumns(conn);
                    _schemaReady = true;
                }
            }
        }
        return conn;
    }

    /// <summary>前の版の warning に無い列（No.57）。tools/order_warnings_store.py の ADDED_COLUMNS と同じにする。</summary>
    private static readonly (string Name, string Type)[] AddedColumns =
    {
        ("supplier_cd", "TEXT"), ("supplier_name", "TEXT"), ("cutoff", "TEXT"), ("shortage", "INTEGER"),
    };

    private static void AddMissingColumns(SqliteConnection conn)
    {
        var have = Query(conn, null, "SELECT name FROM pragma_table_info('warning')", r => r.GetString(0));
        foreach (var (name, type) in AddedColumns.Where(c => !have.Contains(c.Name)))
        {
            try
            {
                Execute(conn, null, $"ALTER TABLE warning ADD COLUMN {name} {type}");
            }
            catch (SqliteException ex) when (ex.Message.Contains("duplicate column", StringComparison.Ordinal))
            {
                // 同時に開いた注残取込が先に足した
            }
        }
    }

    private string Now() => _time.GetLocalNow().ToString(TimeFormat, CultureInfo.InvariantCulture);

    // ---- 動作確認 ----

    /// <summary>DB を開けて、書き込みの鍵を取れるか（フォルダの権限が足りないと取れない）。</summary>
    public (bool Open, bool Writable) Check()
    {
        try
        {
            using var conn = Open();
            try
            {
                using var tx = conn.BeginTransaction(deferred: false);
                tx.Rollback();
                return (true, true);
            }
            catch (SqliteException)
            {
                return (true, false);
            }
        }
        catch (Exception ex) when (ex is SqliteException or IOException or UnauthorizedAccessException)
        {
            return (false, false);
        }
    }

    // ---- ユーザー ----

    public IReadOnlyList<UserDto> ListUsers(bool includeInactive, long? actorId)
    {
        using var conn = Open();
        if (includeInactive)
        {
            RequireAdmin(conn, null, actorId ?? 0);
        }
        var sql = "SELECT id, name, is_admin, active FROM app_user"
            + (includeInactive ? "" : " WHERE active = 1")
            + " ORDER BY active DESC, name";
        return Query(conn, null, sql, ReadUser);
    }

    public UserDto CreateUser(long actorId, string? name, bool isAdmin)
    {
        var clean = CleanName(name);
        using var conn = Open();
        using var tx = conn.BeginTransaction(deferred: false);
        RequireAdmin(conn, tx, actorId);
        if (Scalar(conn, tx, "SELECT COUNT(*) FROM app_user WHERE name = $name", ("$name", clean)) > 0)
        {
            throw new ApiException(409, "同じ表示名のユーザーがいます。");
        }
        var id = Scalar(conn, tx,
            "INSERT INTO app_user (name, is_admin, active, created_at) VALUES ($name, $admin, 1, $at); SELECT last_insert_rowid();",
            ("$name", clean), ("$admin", isAdmin ? 1 : 0), ("$at", Now()));
        tx.Commit();
        return new UserDto(id, clean, isAdmin, true);
    }

    public UserDto SetActive(long actorId, long id, bool active)
    {
        using var conn = Open();
        using var tx = conn.BeginTransaction(deferred: false);
        RequireAdmin(conn, tx, actorId);
        var target = GetUser(conn, tx, id) ?? throw new ApiException(404, "ユーザーが見つかりません。");
        if (!active && target.IsAdmin && target.Active && ActiveAdmins(conn, tx) <= 1)
        {
            throw new ApiException(409, "最後の管理者は無効にできません。先にほかのユーザーを管理者にしてください。");
        }
        Execute(conn, tx, "UPDATE app_user SET active = $active WHERE id = $id", ("$active", active ? 1 : 0), ("$id", id));
        tx.Commit();
        return target with { Active = active };
    }

    public UserDto SetAdmin(long actorId, long id, bool on)
    {
        using var conn = Open();
        using var tx = conn.BeginTransaction(deferred: false);
        RequireAdmin(conn, tx, actorId);
        var target = GetUser(conn, tx, id) ?? throw new ApiException(404, "ユーザーが見つかりません。");
        if (!on && target.IsAdmin && target.Active && ActiveAdmins(conn, tx) <= 1)
        {
            throw new ApiException(409, "最後の管理者は外せません。先にほかのユーザーを管理者にしてください。");
        }
        Execute(conn, tx, "UPDATE app_user SET is_admin = $admin WHERE id = $id", ("$admin", on ? 1 : 0), ("$id", id));
        tx.Commit();
        return target with { IsAdmin = on };
    }

    /// <summary>サーバーでのコマンド（--add-admin）。いなければ作り、いれば管理者にして有効にする。</summary>
    public UserDto AddAdmin(string? name)
    {
        var clean = CleanName(name);
        using var conn = Open();
        using var tx = conn.BeginTransaction(deferred: false);
        var existing = Query(conn, tx, "SELECT id, name, is_admin, active FROM app_user WHERE name = $name", ReadUser, ("$name", clean));
        long id;
        if (existing.Count > 0)
        {
            id = existing[0].Id;
            Execute(conn, tx, "UPDATE app_user SET is_admin = 1, active = 1 WHERE id = $id", ("$id", id));
        }
        else
        {
            id = Scalar(conn, tx,
                "INSERT INTO app_user (name, is_admin, active, created_at) VALUES ($name, 1, 1, $at); SELECT last_insert_rowid();",
                ("$name", clean), ("$at", Now()));
        }
        tx.Commit();
        return new UserDto(id, clean, true, true);
    }

    private static string CleanName(string? name)
    {
        var clean = (name ?? "").Trim();
        if (clean.Length == 0 || clean.Length > MaxNameLength)
        {
            throw new ApiException(400, $"表示名は 1〜{MaxNameLength} 文字で入れてください。");
        }
        return clean;
    }

    private static UserDto ReadUser(SqliteDataReader r) =>
        new(r.GetInt64(0), r.GetString(1), r.GetInt64(2) != 0, r.GetInt64(3) != 0);

    private static UserDto? GetUser(SqliteConnection conn, SqliteTransaction? tx, long id) =>
        Query(conn, tx, "SELECT id, name, is_admin, active FROM app_user WHERE id = $id", ReadUser, ("$id", id)).FirstOrDefault();

    private static long ActiveAdmins(SqliteConnection conn, SqliteTransaction? tx) =>
        Scalar(conn, tx, "SELECT COUNT(*) FROM app_user WHERE is_admin = 1 AND active = 1");

    private static void RequireAdmin(SqliteConnection conn, SqliteTransaction? tx, long actorId)
    {
        var actor = GetUser(conn, tx, actorId);
        if (actor is null || !actor.Active || !actor.IsAdmin)
        {
            throw new ApiException(403, "ユーザーの管理は管理者だけができます。");
        }
    }

    private static UserDto RequireActiveUser(SqliteConnection conn, SqliteTransaction? tx, long userId)
    {
        var user = GetUser(conn, tx, userId);
        if (user is null || !user.Active)
        {
            throw new ApiException(400, "ユーザーを選び直してください（見つからないか、無効になっています）。");
        }
        return user;
    }

    // ---- 警告 ----

    public WarningList ListWarnings(string? status, string? category, string? q, string? from, string? to, string? mall = null)
    {
        var where = new List<string>();
        var args = new List<(string, object?)>();
        switch ((status ?? "open").Trim())
        {
            case "open":
            case "":
                where.Add("w.status = 'open'");
                break;
            case "done":
                where.Add("w.status = 'done'");
                break;
            case "all":
                break;
            default:
                throw new ApiException(400, "status は open・done・all のどれかにしてください。");
        }
        if (!string.IsNullOrWhiteSpace(category))
        {
            where.Add("w.category = $category");
            args.Add(("$category", category.Trim()));
        }
        if (!string.IsNullOrWhiteSpace(q))
        {
            var like = "%" + q.Trim().Replace("\\", "\\\\").Replace("%", "\\%").Replace("_", "\\_") + "%";
            where.Add("(w.order_no LIKE $q ESCAPE '\\' OR w.order_ref LIKE $q ESCAPE '\\' OR w.webcd LIKE $q ESCAPE '\\')");
            args.Add(("$q", like));
        }
        if (ParseDate(from, "from") is { } fromDate)
        {
            where.Add("w.imported_at >= $from");
            args.Add(("$from", fromDate.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture) + " 00:00:00"));
        }
        if (ParseDate(to, "to") is { } toDate)
        {
            where.Add("w.imported_at < $to");
            args.Add(("$to", toDate.AddDays(1).ToString("yyyy-MM-dd", CultureInfo.InvariantCulture) + " 00:00:00"));
        }

        var mallCode = (mall ?? "").Trim();
        if (mallCode.Length > 0 && !MallRules.All.Contains(mallCode))
        {
            throw new ApiException(400, "mall の値が正しくありません。画面を開き直してください。");
        }

        using var conn = Open();
        var (ids, truncated) = PickRows(conn, where, args, mallCode);
        var sql = "SELECT w.id, w.imported_at, w.csv_name, w.category, w.order_no, w.order_ref, w.line_no, w.webcd, w.content, "
            + "w.status, w.resolved_by, " + ResolvedByName + ", w.resolved_at, w.memo, m.status, m.sent_at, m.reason, "
            + "w.supplier_cd, w.supplier_name, w.cutoff, w.shortage "
            + "FROM warning w LEFT JOIN app_user u ON u.id = w.resolved_by "
            // RMS の送る待ちは、消し込んだときに同じ時刻で足している（No.51）
            + "LEFT JOIN rms_memo m ON m.id = (SELECT x.id FROM rms_memo x WHERE w.status = 'done' AND x.order_ref = w.order_ref "
            + "AND x.created_at = w.resolved_at ORDER BY x.id DESC LIMIT 1)"
            + " WHERE w.id IN (SELECT value FROM json_each($ids)) ORDER BY w.imported_at DESC, w.id DESC";
        var items = Query(conn, null, sql, r => new WarningDto(
            r.GetInt64(0), r.GetString(1), r.GetString(2), r.GetString(3), r.GetString(4), r.GetString(5), r.GetString(6),
            r.GetString(7), r.GetString(8), r.GetString(9),
            r.IsDBNull(10) ? null : r.GetInt64(10), r.IsDBNull(11) ? null : r.GetString(11),
            r.IsDBNull(12) ? null : r.GetString(12), r.IsDBNull(13) ? null : r.GetString(13),
            r.IsDBNull(14) ? null : r.GetString(14), r.IsDBNull(15) ? null : r.GetString(15),
            r.IsDBNull(16) ? null : r.GetString(16), MallRules.Detect(r.GetString(5)),
            r.IsDBNull(17) ? null : r.GetString(17), r.IsDBNull(18) ? null : r.GetString(18),
            r.IsDBNull(19) ? null : r.GetString(19), r.IsDBNull(20) ? null : r.GetInt64(20)),
            ("$ids", JsonSerializer.Serialize(ids)));
        var counts = Query(conn, null, "SELECT category, COUNT(*) FROM warning WHERE status = 'open' GROUP BY category ORDER BY category",
            r => (Category: r.GetString(0), Count: r.GetInt32(1)));
        return new WarningList(items, truncated, counts.Sum(c => c.Count), counts.ToDictionary(c => c.Category, c => c.Count));
    }

    /// <summary>
    /// 一覧に出す行の ID。新しい注文から MaxRows 行に達するまで取り、注文の途中では切らない（No.57 の④）。
    /// モールは注文番号の形で決まり SQL では絞れないので、上限を数える前にここで絞る。
    /// </summary>
    private static (List<long> Ids, bool Truncated) PickRows(
        SqliteConnection conn, List<string> where, List<(string, object?)> args, string mall)
    {
        var rows = Query(conn, null,
            "SELECT w.id, w.order_ref FROM warning w"
            + (where.Count > 0 ? " WHERE " + string.Join(" AND ", where) : "")
            + " ORDER BY w.imported_at DESC, w.id DESC",
            r => (Id: r.GetInt64(0), Ref: r.GetString(1).Trim()), args.ToArray());
        var ids = new List<long>();
        var orders = new HashSet<string>();
        var truncated = false;
        foreach (var (id, orderRef) in rows)
        {
            if (mall.Length > 0 && MallRules.Detect(orderRef) != mall)
            {
                continue;
            }
            var hasOrder = orderRef.Length > 0 && orderRef != "-"; // 注文番号が無い行は 1 行ずつ
            if (!(hasOrder && orders.Contains(orderRef)))
            {
                if (truncated || ids.Count >= MaxRows)
                {
                    truncated = true; // 新しい注文はもう足さず、すでに出す注文の残りだけを拾う
                    continue;
                }
                if (hasOrder)
                {
                    orders.Add(orderRef);
                }
            }
            ids.Add(id);
        }
        return (ids, truncated);
    }

    /// <summary>取り込んだ回の成功・警告の件数の合計。日付がどちらも無ければ今日。</summary>
    public RunSummary Runs(string? from, string? to)
    {
        var first = ParseDate(from, "from");
        var last = ParseDate(to, "to");
        if (first is null && last is null)
        {
            first = last = DateOnly.FromDateTime(_time.GetLocalNow().DateTime);
        }
        using var conn = Open();
        return Query(conn, null,
            "SELECT COUNT(*), COALESCE(SUM(successes), 0), COALESCE(SUM(warnings), 0) FROM import_run WHERE imported_at >= $from AND imported_at < $to",
            r => new RunSummary(r.GetInt64(0), r.GetInt64(1), r.GetInt64(2)),
            ("$from", first?.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture) ?? ""),
            ("$to", last is { } day && day < DateOnly.MaxValue ? day.AddDays(1).ToString("yyyy-MM-dd", CultureInfo.InvariantCulture) : "~"))[0];
    }

    private static DateOnly? ParseDate(string? value, string name)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return null;
        }
        if (DateOnly.TryParseExact(value.Trim(), "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var date))
        {
            return date;
        }
        throw new ApiException(400, $"{name} は YYYY-MM-DD で入れてください。");
    }

    public ResolveResult Resolve(IReadOnlyList<long>? ids, long userId, string? memo)
    {
        var list = CleanIds(ids);
        var note = CleanMemo(memo);
        using var conn = Open();
        using var tx = conn.BeginTransaction(deferred: false);
        RequireActiveUser(conn, tx, userId);
        var at = Now();
        var resolved = new List<long>();
        var already = new List<AlreadyDone>();
        var notFound = new List<long>();
        var rmsOrders = new List<string>();
        foreach (var id in list)
        {
            var changed = Execute(conn, tx,
                "UPDATE warning SET status = 'done', resolved_by = $user, resolved_at = $at, memo = $memo WHERE id = $id AND status = 'open'",
                ("$user", userId), ("$at", at), ("$memo", note), ("$id", id));
            if (changed == 1)
            {
                AddEvent(conn, tx, id, ActionResolve, userId, at, note);
                resolved.Add(id);
                var orderRef = Query(conn, tx, "SELECT order_ref FROM warning WHERE id = $id", r => r.GetString(0), ("$id", id))[0].Trim();
                if (note is not null && RmsMemo.IsRakutenOrder(orderRef) && !rmsOrders.Contains(orderRef))
                {
                    rmsOrders.Add(orderRef);
                }
                continue;
            }
            var row = Query(conn, tx,
                "SELECT " + ResolvedByName + ", w.resolved_at FROM warning w LEFT JOIN app_user u ON u.id = w.resolved_by WHERE w.id = $id",
                r => new AlreadyDone(id, r.IsDBNull(0) ? null : r.GetString(0), r.IsDBNull(1) ? null : r.GetString(1)), ("$id", id));
            if (row.Count == 0)
            {
                notFound.Add(id);
            }
            else
            {
                already.Add(row[0]); // 先に済みにした人の記録を残す
            }
        }
        // メモを書いた楽天の受注は、受注ごとに 1 件 RMS に送る待ちにする（No.51。送るのは rakuten_order_update.exe）
        foreach (var orderRef in rmsOrders)
        {
            Execute(conn, tx,
                "INSERT INTO rms_memo (order_ref, memo, user_id, created_at, status) VALUES ($ref, $memo, $user, $at, $status)",
                ("$ref", orderRef), ("$memo", note), ("$user", userId), ("$at", at), ("$status", RmsMemo.Pending));
        }
        tx.Commit();
        return new ResolveResult(resolved, already, notFound, rmsOrders.Count);
    }

    public ReopenResult Reopen(IReadOnlyList<long>? ids, long userId)
    {
        var list = CleanIds(ids);
        using var conn = Open();
        using var tx = conn.BeginTransaction(deferred: false);
        RequireActiveUser(conn, tx, userId);
        var at = Now();
        var reopened = new List<long>();
        var alreadyOpen = new List<long>();
        var notFound = new List<long>();
        var rmsKept = new List<string>();
        foreach (var id in list)
        {
            var before = Query(conn, tx, "SELECT order_ref, resolved_at FROM warning WHERE id = $id AND status = 'done'",
                r => (Ref: r.GetString(0).Trim(), At: r.IsDBNull(1) ? null : r.GetString(1)), ("$id", id));
            var changed = Execute(conn, tx,
                "UPDATE warning SET status = 'open', resolved_by = NULL, resolved_at = NULL, memo = NULL WHERE id = $id AND status = 'done'",
                ("$id", id));
            if (changed == 1)
            {
                AddEvent(conn, tx, id, ActionReopen, userId, at, null);
                reopened.Add(id);
                if (before.Count == 1 && before[0].At is not null && before[0].Ref.Length > 0)
                {
                    // まだ送っていなければ送らない。送った後なら RMS のメモは残る（画面で知らせる）
                    Execute(conn, tx,
                        "UPDATE rms_memo SET status = $canceled WHERE order_ref = $ref AND created_at = $at AND status IN ($pending, $error)",
                        ("$canceled", RmsMemo.Canceled), ("$ref", before[0].Ref), ("$at", before[0].At),
                        ("$pending", RmsMemo.Pending), ("$error", RmsMemo.Error));
                    var sent = Scalar(conn, tx, "SELECT COUNT(*) FROM rms_memo WHERE order_ref = $ref AND created_at = $at AND status = $sent",
                        ("$ref", before[0].Ref), ("$at", before[0].At), ("$sent", RmsMemo.Sent));
                    if (sent > 0 && !rmsKept.Contains(before[0].Ref))
                    {
                        rmsKept.Add(before[0].Ref);
                    }
                }
            }
            else if (Scalar(conn, tx, "SELECT COUNT(*) FROM warning WHERE id = $id", ("$id", id)) > 0)
            {
                alreadyOpen.Add(id);
            }
            else
            {
                notFound.Add(id);
            }
        }
        tx.Commit();
        return new ReopenResult(reopened, alreadyOpen, notFound, rmsKept);
    }

    public IReadOnlyList<EventDto> Events(long warningId)
    {
        using var conn = Open();
        if (Scalar(conn, null, "SELECT COUNT(*) FROM warning WHERE id = $id", ("$id", warningId)) == 0)
        {
            throw new ApiException(404, "警告が見つかりません。");
        }
        return Query(conn, null,
            "SELECT e.action, u.name, e.at, e.memo FROM warning_event e LEFT JOIN app_user u ON u.id = e.user_id "
            + "WHERE e.warning_id = $id ORDER BY e.id",
            r => new EventDto(r.GetString(0), r.GetString(0) == ActionAuto ? AutoName : r.IsDBNull(1) ? null : r.GetString(1), r.GetString(2), r.IsDBNull(3) ? null : r.GetString(3)),
            ("$id", warningId));
    }

    private static void AddEvent(SqliteConnection conn, SqliteTransaction tx, long warningId, string action, long userId, string at, string? memo) =>
        Execute(conn, tx,
            "INSERT INTO warning_event (warning_id, action, user_id, at, memo) VALUES ($w, $action, $user, $at, $memo)",
            ("$w", warningId), ("$action", action), ("$user", userId), ("$at", at), ("$memo", memo));

    private static List<long> CleanIds(IReadOnlyList<long>? ids)
    {
        if (ids is null || ids.Count == 0)
        {
            throw new ApiException(400, "行を選んでください。");
        }
        var list = ids.Distinct().ToList();
        if (list.Count > MaxIds)
        {
            throw new ApiException(400, $"一度に選べるのは {MaxIds} 行までです。");
        }
        return list;
    }

    private static string? CleanMemo(string? memo)
    {
        var clean = (memo ?? "").Trim();
        if (clean.Length > MaxMemoLength)
        {
            throw new ApiException(400, $"メモは {MaxMemoLength} 文字までにしてください。");
        }
        return clean.Length == 0 ? null : clean;
    }

    // ---- SQL の小道具 ----

    private static SqliteCommand Command(SqliteConnection conn, SqliteTransaction? tx, string sql, (string Name, object? Value)[] args)
    {
        var cmd = conn.CreateCommand();
        cmd.Transaction = tx;
        cmd.CommandText = sql;
        foreach (var (name, value) in args)
        {
            cmd.Parameters.AddWithValue(name, value ?? DBNull.Value);
        }
        return cmd;
    }

    private static int Execute(SqliteConnection conn, SqliteTransaction? tx, string sql, params (string Name, object? Value)[] args)
    {
        using var cmd = Command(conn, tx, sql, args);
        return cmd.ExecuteNonQuery();
    }

    private static long Scalar(SqliteConnection conn, SqliteTransaction? tx, string sql, params (string Name, object? Value)[] args)
    {
        using var cmd = Command(conn, tx, sql, args);
        return Convert.ToInt64(cmd.ExecuteScalar(), CultureInfo.InvariantCulture);
    }

    private static List<T> Query<T>(SqliteConnection conn, SqliteTransaction? tx, string sql, Func<SqliteDataReader, T> read,
        params (string Name, object? Value)[] args)
    {
        using var cmd = Command(conn, tx, sql, args);
        using var reader = cmd.ExecuteReader();
        var rows = new List<T>();
        while (reader.Read())
        {
            rows.Add(read(reader));
        }
        return rows;
    }
}
