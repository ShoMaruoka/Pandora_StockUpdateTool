using System.Net;

namespace OrderWarnings.Api.Tests;

public class UserTests
{
    [Fact]
    public async Task Admin_creates_users_and_everyone_sees_active_ones()
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        var response = await api.Post("/api/users", new { name = " 受注 太郎 ", isAdmin = false, actorId = admin.Id });
        Assert.Equal(HttpStatusCode.Created, response.StatusCode);
        var user = await api.Read<UserDto>(response);
        Assert.Equal("受注 太郎", user.Name); // 前後の空白は落とす
        Assert.False(user.IsAdmin);

        var list = await api.Read<List<UserDto>>(await api.Client.GetAsync("/api/users"));
        Assert.Equal(new[] { "丸岡", "受注 太郎" }.OrderBy(n => n), list.Select(u => u.Name).OrderBy(n => n));
    }

    [Fact]
    public async Task Non_admin_cannot_manage_users()
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        var user = api.Store.CreateUser(admin.Id, "受注", false);
        var create = await api.Post("/api/users", new { name = "誰か", actorId = user.Id });
        Assert.Equal(HttpStatusCode.Forbidden, create.StatusCode);
        Assert.Contains("管理者だけ", await api.Error(create));
        Assert.Equal(HttpStatusCode.Forbidden, (await api.Post($"/api/users/{admin.Id}/disable", new { actorId = user.Id })).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await api.Post($"/api/users/{user.Id}/admin", new { actorId = user.Id, on = true })).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await api.Client.GetAsync($"/api/users?all=1&actorId={user.Id}")).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await api.Post("/api/users", new { name = "誰か", actorId = 999 })).StatusCode);
    }

    [Theory]
    [InlineData("", HttpStatusCode.BadRequest)]
    [InlineData("   ", HttpStatusCode.BadRequest)]
    [InlineData("1234567890123456789012345678901", HttpStatusCode.BadRequest)] // 31 文字
    [InlineData("丸岡", HttpStatusCode.Conflict)] // 同じ名前
    public async Task Bad_names_are_refused(string name, HttpStatusCode expected)
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        Assert.Equal(expected, (await api.Post("/api/users", new { name, actorId = admin.Id })).StatusCode);
    }

    [Fact]
    public async Task Disabled_users_are_hidden_but_admins_see_them()
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        var user = api.Store.CreateUser(admin.Id, "受注", false);
        Assert.Equal(HttpStatusCode.OK, (await api.Post($"/api/users/{user.Id}/disable", new { actorId = admin.Id })).StatusCode);

        var active = await api.Read<List<UserDto>>(await api.Client.GetAsync("/api/users"));
        Assert.DoesNotContain(active, u => u.Id == user.Id);
        var all = await api.Read<List<UserDto>>(await api.Client.GetAsync($"/api/users?all=1&actorId={admin.Id}"));
        Assert.Contains(all, u => u.Id == user.Id && !u.Active);

        Assert.Equal(HttpStatusCode.OK, (await api.Post($"/api/users/{user.Id}/enable", new { actorId = admin.Id })).StatusCode);
        Assert.Contains(await api.Read<List<UserDto>>(await api.Client.GetAsync("/api/users")), u => u.Id == user.Id);
    }

    [Fact]
    public async Task The_last_admin_cannot_be_disabled_or_demoted()
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        var disable = await api.Post($"/api/users/{admin.Id}/disable", new { actorId = admin.Id });
        Assert.Equal(HttpStatusCode.Conflict, disable.StatusCode);
        Assert.Contains("最後の管理者", await api.Error(disable));
        Assert.Equal(HttpStatusCode.Conflict, (await api.Post($"/api/users/{admin.Id}/admin", new { actorId = admin.Id, on = false })).StatusCode);

        var second = api.Store.CreateUser(admin.Id, "佐々木", false);
        Assert.Equal(HttpStatusCode.OK, (await api.Post($"/api/users/{second.Id}/admin", new { actorId = admin.Id, on = true })).StatusCode);
        Assert.Equal(HttpStatusCode.OK, (await api.Post($"/api/users/{admin.Id}/admin", new { actorId = second.Id, on = false })).StatusCode);
        Assert.Equal(1, api.Count("SELECT COUNT(*) FROM app_user WHERE is_admin = 1 AND active = 1"));
    }

    [Fact]
    public async Task Disabled_admin_cannot_manage_users()
    {
        using var api = new Api();
        var first = api.Store.AddAdmin("丸岡");
        var second = api.Store.AddAdmin("佐々木");
        Assert.Equal(HttpStatusCode.OK, (await api.Post($"/api/users/{first.Id}/disable", new { actorId = second.Id })).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await api.Post("/api/users", new { name = "誰か", actorId = first.Id })).StatusCode);
    }

    [Fact]
    public async Task Unknown_user_is_404()
    {
        using var api = new Api();
        var admin = api.Store.AddAdmin("丸岡");
        Assert.Equal(HttpStatusCode.NotFound, (await api.Post("/api/users/999/enable", new { actorId = admin.Id })).StatusCode);
    }

    [Fact]
    public void Add_admin_creates_or_promotes()
    {
        using var api = new Api();
        var first = api.Store.AddAdmin("丸岡");
        var user = api.Store.CreateUser(first.Id, "受注", false);
        api.Store.SetActive(first.Id, user.Id, false);
        var promoted = api.Store.AddAdmin(" 受注 ");
        Assert.Equal(user.Id, promoted.Id);
        Assert.Equal(1, api.Count($"SELECT is_admin * active FROM app_user WHERE id = {user.Id}"));
        Assert.Equal(2, api.Count("SELECT COUNT(*) FROM app_user"));
        Assert.Throws<ApiException>(() => api.Store.AddAdmin(""));
    }
}
