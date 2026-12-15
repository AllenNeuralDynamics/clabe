using Clabe.Web.Api.Hub;

namespace Clabe.Web.Components;

/// <summary>The name each rig goes by on the hub's pages: its comp_id in the computer directory, else its hostname, else
/// its id in the hub. Kept up to date by the hub's page as it polls, so every table and view names a rig the same way.</summary>
public static class RigNames
{
    private static Dictionary<string, string> _names = new(StringComparer.OrdinalIgnoreCase);

    /// <summary>Raised when a rig's name changes (the first poll names them all): views showing names render again.</summary>
    public static event Action? Changed;

    /// <summary>Takes the names of the rigs as last polled.</summary>
    public static void Update(IEnumerable<RigStatus> rigs)
    {
        var names = rigs.ToDictionary(r => r.Id, HubRigCard.DisplayName, StringComparer.OrdinalIgnoreCase);
        if (names.Count == _names.Count && names.All(n => _names.TryGetValue(n.Key, out var name) && name == n.Value))
            return;
        _names = names;
        Changed?.Invoke();
    }

    /// <summary>The name of rig <paramref name="id"/> (its id when the hub does not follow it, "—" without one).</summary>
    public static string Of(string? id) => id is null ? "—" : _names.GetValueOrDefault(id, id);
}
