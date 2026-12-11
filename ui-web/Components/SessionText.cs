using Clabe.Web.Api.Hub;

namespace Clabe.Web.Components;

/// <summary>How the session history words a session: its status, its length, its people.</summary>
public static class SessionText
{
    /// <summary>The chip class of a session's status (see <c>.chip</c> in design.css).</summary>
    public static string StatusClass(string status) => status switch
    {
        "running" => "running",
        "completed" => "completed",
        "failed" or "aborted" or "crashed" or "stopped" => "failed",
        _ => "plain",
    };

    /// <summary>What a status means, for its tooltip.</summary>
    public static string StatusHint(string status) => status switch
    {
        "running" => "Going on (or last seen going on)",
        "completed" => "The run completed",
        "aborted" => "The run was aborted",
        "failed" => "The run failed with an error",
        "stopped" => "Stopped by the daemon before it recorded an outcome",
        "crashed" => "Its process ended before the run recorded an outcome",
        "ended" => "Its process is gone; its archive has not reached the hub yet",
        _ => status,
    };

    /// <summary>The state of a timeline entry, as a chip class.</summary>
    public static string StateClass(string state) => state switch
    {
        "running" => "running",
        "waiting" or "closing" => "waiting",
        "completed" or "closed" or "archived" or "online" => "completed",
        "failed" or "aborted" or "offline" or "crashed" => "failed",
        _ => "plain",
    };

    /// <summary>How long a session ran: from its start to its end, or to when it was last seen.</summary>
    public static string Length(DateTimeOffset? start, DateTimeOffset? end) =>
        start is { } a && end is { } b && b >= a ? ReportTime.Duration(b - a) : "—";

    public static string Length(StoredSession s) => Length(s.StartedAt ?? s.FirstSeenAt, s.FinishedAt ?? s.LastSeenAt);

    public static string Length(SessionDetail s) => Length(s.StartedAt ?? s.FirstSeenAt, s.FinishedAt ?? s.LastSeenAt);

    public static string People(List<string>? experimenter) => string.Join(", ", experimenter ?? []);

    public static string People(StoredSession s) => People(s.Experimenter);

    public static string Progress(long? done, long? total) => total is > 0 ? $"{done ?? 0} / {total}" : "—";
}
