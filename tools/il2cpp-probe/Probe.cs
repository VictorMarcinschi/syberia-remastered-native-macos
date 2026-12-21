// Minimal assembly fed to Unity's IL2CPP to make it build its runtime
// (libil2cpp) for macOS arm64 exactly as a real player build would. Our own
// code; contains nothing from the game.
public static class Probe
{
    public static int Add(int a, int b) => a + b;

    public static string Throw(string s)
    {
        try { throw new System.InvalidOperationException(s); }
        catch (System.Exception e) { return e.Message; }
    }
}
