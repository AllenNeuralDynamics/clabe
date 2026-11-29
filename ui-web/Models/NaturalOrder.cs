using System.Text.RegularExpressions;

namespace Clabe.Web.Models;

/// <summary>Orders names with their numbers as numbers, ignoring case: FRG.2 before FRG.12, Box2 before Box10.</summary>
public sealed partial class NaturalOrder : IComparer<string>
{
    public static readonly NaturalOrder Instance = new();

    [GeneratedRegex(@"\d+|\D+")]
    private static partial Regex Parts();

    public int Compare(string? x, string? y)
    {
        if (ReferenceEquals(x, y)) return 0;
        if (x is null) return -1;
        if (y is null) return 1;
        var a = Parts().Matches(x);
        var b = Parts().Matches(y);
        for (var i = 0; i < Math.Min(a.Count, b.Count); i++)
        {
            var (p, q) = (a[i].Value, b[i].Value);
            var order = char.IsDigit(p[0]) && char.IsDigit(q[0])
                ? p.TrimStart('0').Length != q.TrimStart('0').Length
                    ? p.TrimStart('0').Length.CompareTo(q.TrimStart('0').Length)
                    : string.CompareOrdinal(p.TrimStart('0'), q.TrimStart('0'))
                : string.Compare(p, q, StringComparison.OrdinalIgnoreCase);
            if (order != 0) return order;
        }
        return a.Count.CompareTo(b.Count);
    }
}
