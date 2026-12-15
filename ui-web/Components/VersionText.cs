using System.Text.RegularExpressions;

namespace Clabe.Web.Components;

/// <summary>Comparing clabe versions ("0.18.3", "0.18.3rc1", "0.19.0.dev4+g1a2b3c"): by their release numbers.</summary>
public static partial class VersionText
{
    [GeneratedRegex(@"^v?(\d+)\.(\d+)(?:\.(\d+))?")]
    private static partial Regex Release();

    /// <summary>The release numbers of a version (major, minor, patch); null when it has none.</summary>
    public static (int, int, int)? Parse(string? version)
    {
        var match = Release().Match(version ?? "");
        if (!match.Success)
        {
            return null;
        }
        int Part(int i) => match.Groups[i].Success ? int.Parse(match.Groups[i].Value) : 0;
        return (Part(1), Part(2), Part(3));
    }

    /// <summary>Whether <paramref name="version"/> is an older release than <paramref name="reference"/> (false when
    /// either is unknown).</summary>
    public static bool IsBehind(string? version, string? reference) =>
        Parse(version) is { } v && Parse(reference) is { } r && v.CompareTo(r) < 0;

    /// <summary>The versions, newest release first (unknown ones last).</summary>
    public static IOrderedEnumerable<T> NewestFirst<T>(IEnumerable<T> items, Func<T, string?> version) =>
        items.OrderByDescending(i => Parse(version(i)) ?? (-1, -1, -1)).ThenBy(i => version(i), StringComparer.Ordinal);
}
