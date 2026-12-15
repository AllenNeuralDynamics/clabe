using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text.Json.Nodes;
using Clabe.Web.Api.Hub;
using Clabe.Web.Models;

namespace Clabe.Web.Services;

/// <summary>What the reports table asks for: filters, sort and page.</summary>
public sealed record ReportQuery(
    string? Q = null,
    string? Rig = null,
    string? Experiment = null,
    string? Status = null,
    string Sort = "created_at",
    bool Descending = true,
    int Limit = 50,
    int Offset = 0,
    string? RunId = null);

/// <summary>What the session history asks for: filters, sort and page.</summary>
public sealed record SessionQuery(
    string? Q = null,
    string? Rig = null,
    string? Experiment = null,
    string? Status = null,
    string? Subject = null,
    string? Step = null,
    bool Problems = false,
    DateTimeOffset? Since = null,
    string Sort = "last_seen_at",
    bool Descending = true,
    int Limit = 50,
    int Offset = 0);

/// <summary>Where a file viewer's files come from: a stored report, an export opened for a look, or a session's
/// archive.</summary>
public sealed record ReportSource(string Id, bool Inspected, bool Session = false)
{
    /// <summary>The API path of the source's files (without the token).</summary>
    public string FilesPath =>
        Session ? $"api/hub/sessions/{Id}/files"
        : Inspected ? $"api/hub/inspect/{Id}/files"
        : $"api/hub/reports/{Id}/files";
}

/// <summary>The hub's API (<c>api/hub</c>), when the page is served by a hub.</summary>
public sealed class HubApi(HttpClient http, RunApi run)
{
    /// <summary>Whether the page is served by a hub: it answers <c>api/hub/rigs</c>.</summary>
    public async Task<bool> IsHubAsync()
    {
        try
        {
            var response = await http.GetAsync("api/hub/rigs");
            return response.StatusCode is HttpStatusCode.OK or HttpStatusCode.Unauthorized;
        }
        catch (HttpRequestException)
        {
            return false;
        }
    }

    public async Task<HubInfo> InfoAsync() =>
        (await http.GetFromJsonAsync<HubInfo>("api/hub/info", Json.Options))!;

    public async Task<List<RigStatus>> RigsAsync() =>
        (await http.GetFromJsonAsync<List<RigStatus>>("api/hub/rigs", Json.Options))!;

    /// <summary>A rig's page (or, with <paramref name="runPage"/>, its run's page), through the hub.</summary>
    public string RigUrl(string rig, bool runPage = false) =>
        WithToken(runPage ? $"rigs/{rig}/run/" : $"rigs/{rig}/");

    // ---------- enrolled rigs and exclusions ----------

    /// <summary>Restarts a rig's daemon through its own API (it answers): it ends itself and its task starts a new
    /// one. Refused (409) while it runs an experiment, unless <paramref name="force"/> (the run is stopped).</summary>
    public async Task RestartDaemonAsync(string rig, bool force) =>
        await EnsureOk(await http.PostAsync(
            $"rigs/{Uri.EscapeDataString(rig)}/api/daemon/restart?force={(force ? "true" : "false")}", null));

    /// <summary>Stops the run going on on a rig (through its daemon, which ends it and what it started).</summary>
    public async Task StopRunAsync(string rig) =>
        await EnsureOk(await http.PostAsync($"rigs/{Uri.EscapeDataString(rig)}/api/daemon/runs/current/stop", null));

    /// <summary>Restarts a rig's daemon over SSH (it hangs or is not running), with the operator's rig account: sent
    /// with this request only.</summary>
    public async Task<ReviveResult> ReviveAsync(string rig, string username, string password)
    {
        var response = await http.PostAsJsonAsync(
            $"api/hub/rigs/{Uri.EscapeDataString(rig)}/revive", new ReviveBody(username, password), Json.Options);
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<ReviveResult>(Json.Options))!;
    }

    /// <summary>Removes a rig from the hub (it is followed again if its daemon enrolls again).</summary>
    public async Task RemoveAsync(string rig) =>
        await EnsureOk(await http.DeleteAsync($"api/hub/rigs/{Uri.EscapeDataString(rig)}"));

    /// <summary>Confirms that a rig moved to the address it enrolled from: the hub follows it there again.</summary>
    public async Task ConfirmAsync(string rig) =>
        await EnsureOk(await http.PostAsync($"api/hub/rigs/{Uri.EscapeDataString(rig)}/confirm", null));

    /// <summary>Enters a rig's daemon token (its DAEMON_CLABE_TOKEN); null deletes it. Never read back.</summary>
    public async Task SetTokenAsync(string rig, string? token) =>
        await EnsureOk(await http.PutAsJsonAsync($"api/hub/rigs/{Uri.EscapeDataString(rig)}/token", new TokenBody(token), Json.Options));

    public async Task<List<Exclusion>> ExclusionsAsync()
    {
        var response = await http.GetAsync("api/hub/exclusions");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<List<Exclusion>>(Json.Options))!;
    }

    /// <summary>Keeps out the rigs matching <paramref name="pattern"/>; the rigs it dropped.</summary>
    public async Task<ExcludeResult> ExcludeAsync(string pattern, string? comment)
    {
        var response = await http.PostAsJsonAsync("api/hub/exclusions", new ExcludeBody(pattern, comment), Json.Options);
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<ExcludeResult>(Json.Options))!;
    }

    public async Task UnexcludeAsync(string pattern) =>
        await EnsureOk(await http.DeleteAsync($"api/hub/exclusions?pattern={Uri.EscapeDataString(pattern)}"));

    // ---------- the computer directory ----------

    /// <summary>The computer directory that names the rigs (comp_id, rig_id): where from, and when fetched.</summary>
    public async Task<DirectoryStatus> ComputersAsync()
    {
        var response = await http.GetAsync("api/hub/computers");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<DirectoryStatus>(Json.Options))!;
    }

    /// <summary>Fetches the computer directory now (otherwise once a day).</summary>
    public async Task<DirectoryStatus> RefreshComputersAsync()
    {
        var response = await http.PostAsync("api/hub/computers/refresh", null);
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<DirectoryStatus>(Json.Options))!;
    }

    // ---------- reports ----------

    public async Task<ReportPage> ReportsAsync(ReportQuery query)
    {
        var args = new List<string>
        {
            $"sort={query.Sort}",
            $"order={(query.Descending ? "desc" : "asc")}",
            $"limit={query.Limit}",
            $"offset={query.Offset}",
        };
        void Add(string name, string? value)
        {
            if (!string.IsNullOrWhiteSpace(value))
            {
                args.Add($"{name}={Uri.EscapeDataString(value.Trim())}");
            }
        }
        Add("q", query.Q);
        Add("rig", query.Rig);
        Add("experiment", query.Experiment);
        Add("status", query.Status);
        Add("run_id", query.RunId);
        var response = await http.GetAsync($"api/hub/reports?{string.Join('&', args)}");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<ReportPage>(Json.Options))!;
    }

    public async Task<StoredReport> ReportAsync(string id)
    {
        var response = await http.GetAsync($"api/hub/reports/{id}");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<StoredReport>(Json.Options))!;
    }

    public async Task<StoredReport> SetStatusAsync(string id, string status)
    {
        var response = await http.PatchAsJsonAsync($"api/hub/reports/{id}", new StatusBody(status), Json.Options);
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<StoredReport>(Json.Options))!;
    }

    public async Task DeleteAsync(string id) => await EnsureOk(await http.DeleteAsync($"api/hub/reports/{id}"));

    public async Task<long> DeleteManyAsync(IEnumerable<string> ids)
    {
        var response = await http.PostAsJsonAsync("api/hub/reports/delete", new DeleteBody([.. ids]), Json.Options);
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<DeleteResult>(Json.Options))!.Deleted;
    }

    public async Task<List<ZipEntry>> FilesAsync(string id)
    {
        var response = await http.GetAsync($"api/hub/reports/{id}/files");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<List<ZipEntry>>(Json.Options))!;
    }

    /// <summary>A file of a report (or of an opened export), as text.</summary>
    public async Task<string> FileTextAsync(ReportSource source, string path)
    {
        var response = await http.GetAsync($"{source.FilesPath}/{EscapePath(path)}");
        await EnsureOk(response);
        return await response.Content.ReadAsStringAsync();
    }

    /// <summary>Opens an export (a zip) for a look, without storing it: sent as the raw request body.</summary>
    public async Task<InspectResult> InspectAsync(Stream zip)
    {
        using var content = new StreamContent(zip);
        content.Headers.ContentType = new MediaTypeHeaderValue("application/zip");
        var response = await http.PostAsync("api/hub/inspect", content);
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<InspectResult>(Json.Options))!;
    }

    // ---------- session history ----------

    public async Task<SessionPage> SessionsAsync(SessionQuery query)
    {
        var args = new List<string>
        {
            $"sort={query.Sort}",
            $"order={(query.Descending ? "desc" : "asc")}",
            $"limit={query.Limit}",
            $"offset={query.Offset}",
        };
        void Add(string name, string? value)
        {
            if (!string.IsNullOrWhiteSpace(value))
            {
                args.Add($"{name}={Uri.EscapeDataString(value.Trim())}");
            }
        }
        // empty: the sessions without one (a problem group's unknown experiment or step)
        void Known(string name, string? value)
        {
            if (value is not null)
            {
                args.Add($"{name}={Uri.EscapeDataString(value.Trim())}");
            }
        }
        Add("q", query.Q);
        Add("rig", query.Rig);
        Known("experiment", query.Experiment);
        Add("status", query.Status);
        Add("subject", query.Subject);
        Known("step", query.Step);
        Add("problems", query.Problems ? "true" : null);
        Add("since", query.Since?.ToString("o"));
        var response = await http.GetAsync($"api/hub/sessions?{string.Join('&', args)}");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<SessionPage>(Json.Options))!;
    }

    /// <summary>The sessions that went on between <paramref name="since"/> and <paramref name="until"/>, laid out in
    /// time (for the fleet's timeline).</summary>
    public async Task<List<SessionActivity>> ActivityAsync(DateTimeOffset since, DateTimeOffset until)
    {
        var response = await http.GetAsync(
            $"api/hub/sessions/activity?since={Uri.EscapeDataString(since.ToString("o"))}&until={Uri.EscapeDataString(until.ToString("o"))}");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<List<SessionActivity>>(Json.Options))!;
    }

    /// <summary>What went wrong since <paramref name="since"/>: repeated failures, and rigs failing in a row.</summary>
    public async Task<Problems> ProblemsAsync(DateTimeOffset since)
    {
        var response = await http.GetAsync($"api/hub/sessions/problems?since={Uri.EscapeDataString(since.ToString("o"))}");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<Problems>(Json.Options))!;
    }

    /// <summary>One session, with its timeline.</summary>
    public async Task<SessionDetail> SessionAsync(string runId)
    {
        var response = await http.GetAsync($"api/hub/sessions/{Uri.EscapeDataString(runId)}");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<SessionDetail>(Json.Options))!;
    }

    /// <summary>How much the stored sessions take, and the limits they are kept within.</summary>
    public async Task<SessionUsage> SessionUsageAsync()
    {
        var response = await http.GetAsync("api/hub/sessions/usage");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<SessionUsage>(Json.Options))!;
    }

    public async Task DeleteSessionAsync(string runId) =>
        await EnsureOk(await http.DeleteAsync($"api/hub/sessions/{Uri.EscapeDataString(runId)}"));

    public async Task<long> DeleteSessionsAsync(IEnumerable<string> runIds)
    {
        var response = await http.PostAsJsonAsync("api/hub/sessions/delete", new SessionDeleteBody([.. runIds]), Json.Options);
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<DeleteResult>(Json.Options))!.Deleted;
    }

    /// <summary>The files of a session's archive.</summary>
    public async Task<List<ZipEntry>> SessionFilesAsync(string runId)
    {
        var response = await http.GetAsync($"api/hub/sessions/{Uri.EscapeDataString(runId)}/files");
        await EnsureOk(response);
        return (await response.Content.ReadFromJsonAsync<List<ZipEntry>>(Json.Options))!;
    }

    /// <summary>A session's archive, to download (the token in the query).</summary>
    public string SessionZipUrl(string runId) => WithToken($"api/hub/sessions/{Uri.EscapeDataString(runId)}/zip");

    /// <summary>A stored report's zip, to download (the token in the query).</summary>
    public string ZipUrl(string id) => WithToken($"api/hub/reports/{id}/zip");

    /// <summary>A file of a report or export, to download (the token in the query).</summary>
    public string FileUrl(ReportSource source, string path) => WithToken($"{source.FilesPath}/{EscapePath(path)}");

    private static string EscapePath(string path) => string.Join('/', path.Split('/').Select(Uri.EscapeDataString));

    private string WithToken(string path) =>
        run.Token is null ? path : $"{path}{(path.Contains('?') ? '&' : '?')}token={Uri.EscapeDataString(run.Token)}";

    private static async Task EnsureOk(HttpResponseMessage response)
    {
        if (response.IsSuccessStatusCode)
        {
            return;
        }
        if (response.StatusCode == HttpStatusCode.Unauthorized)
        {
            throw new HttpRequestException("The hub requires a token: sign in again.", null, response.StatusCode);
        }
        var detail = await response.Content.ReadAsStringAsync();
        try
        {
            detail = JsonNode.Parse(detail)?["detail"]?.ToString() ?? detail;
        }
        catch (System.Text.Json.JsonException)
        {
            // not JSON: keep the text
        }
        throw new HttpRequestException(string.IsNullOrWhiteSpace(detail) ? response.ReasonPhrase : detail, null, response.StatusCode);
    }
}
