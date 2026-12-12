// AgentBridge.exe: Windows launcher for the AgentBridge window (app\agentbridge.pyw).
// It finds Python on the PATH and starts the window without a console. Build it with
// build.cmd in this folder; it uses the C# compiler included in Windows.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Windows.Forms;

[assembly: AssemblyTitle("AgentBridge")]
[assembly: AssemblyProduct("AgentBridge")]
[assembly: AssemblyDescription("Hand off coding work between AI agents")]
[assembly: AssemblyCopyright("Copyright (c) 2026 AgentBridge contributors. MIT License.")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

static class Program
{
    const string Title = "AgentBridge";

    [DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();

    [STAThread]
    static int Main()
    {
        SetProcessDPIAware();             // sharp message boxes on high-resolution displays
        Application.EnableVisualStyles(); // current Windows look for buttons and icons
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string app = Path.Combine(root, Path.Combine("app", "agentbridge.pyw"));
        if (!File.Exists(app))
        {
            MessageBox.Show("AgentBridge.exe must stay in the AgentBridge folder, next to the \"app\" and " +
                            "\"agentbridge\" folders.", Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        foreach (string python in PythonCandidates(root))
        {
            if (!Suitable(python))
                continue;
            try
            {
                var start = new ProcessStartInfo(python, "-I -B \"" + app + "\"");
                start.UseShellExecute = false;
                start.CreateNoWindow = true;
                start.WorkingDirectory = root;
                using (Process.Start(start)) { }
                return 0;
            }
            catch (System.ComponentModel.Win32Exception) { }
        }
        DialogResult answer = MessageBox.Show(
            "AgentBridge needs Python 3.8 or newer with tkinter.\n\nInstall it from python.org and select " +
            "\"Add python.exe to PATH\" during setup.\n\nOpen the Python download page now?",
            Title, MessageBoxButtons.YesNo, MessageBoxIcon.Information);
        if (answer == DialogResult.Yes)
        {
            try { Process.Start("https://www.python.org/downloads/"); }
            catch (Exception) { }
        }
        return 1;
    }

    static int CompareVersionedDesc(string a, string b)
    {
        string sa = Path.GetFileName(a), sb = Path.GetFileName(b);
        int ia = 0, ib = 0;
        while (ia < sa.Length && ib < sb.Length)
        {
            if (char.IsDigit(sa[ia]) && char.IsDigit(sb[ib]))
            {
                long va = 0, vb = 0;
                while (ia < sa.Length && char.IsDigit(sa[ia])) va = va * 10 + (sa[ia++] - '0');
                while (ib < sb.Length && char.IsDigit(sb[ib])) vb = vb * 10 + (sb[ib++] - '0');
                if (va != vb) return vb.CompareTo(va);
            }
            else
            {
                int cmp = char.ToLowerInvariant(sb[ib++]).CompareTo(char.ToLowerInvariant(sa[ia++]));
                if (cmp != 0) return cmp;
            }
        }
        return sb.Length.CompareTo(sa.Length);
    }

    static string[] MatchingDirs(string parent, string pattern)
    {
        try
        {
            if (Directory.Exists(parent))
            {
                string[] dirs = Directory.GetDirectories(parent, pattern);
                Array.Sort(dirs, CompareVersionedDesc);
                return dirs;
            }
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        return new string[0];
    }

    static string[] MatchingFiles(string parent, string pattern)
    {
        try
        {
            if (Directory.Exists(parent))
            {
                string[] files = Directory.GetFiles(parent, pattern);
                Array.Sort(files, CompareVersionedDesc);
                return files;
            }
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        return new string[0];
    }

    static IEnumerable<string> PythonCandidates(string appRoot)
    {
        string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        string aliases = Path.Combine(local, @"Microsoft\WindowsApps");
        string[] localRuntimes = MatchingDirs(Path.Combine(local, "Python"), "pythoncore-*");
        string[] classicRuntimes = MatchingDirs(Path.Combine(local, @"Programs\Python"), "Python3*");

        var folders = new List<string>((Environment.GetEnvironmentVariable("PATH") ?? "").Split(';'));
        folders.AddRange(localRuntimes);
        folders.AddRange(classicRuntimes);
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (string entry in folders)
        {
            string folder = entry.Trim().Trim('"').TrimEnd('\\');
            if (!Path.IsPathRooted(folder) || StringComparer.OrdinalIgnoreCase.Equals(folder, aliases)
                || StringComparer.OrdinalIgnoreCase.Equals(folder, appRoot.TrimEnd('\\')))
                continue;
            foreach (string name in new[] { "pythonw.exe", "pyw.exe", "python.exe", "py.exe" })
            {
                string candidate = Path.Combine(folder, name);
                if (File.Exists(candidate) && seen.Add(candidate))
                    yield return candidate;
            }
        }
        // Versioned WindowsApps aliases (pythonw3.*.exe / python3.*.exe) exist only when
        // Microsoft Store Python is installed, never as Windows' built-in Store redirect stubs.
        string[] storeGui = MatchingFiles(aliases, "pythonw3.*.exe");
        string[] storeCli = MatchingFiles(aliases, "python3.*.exe");
        foreach (string candidate in storeGui)
            if (seen.Add(candidate))
                yield return candidate;
        foreach (string candidate in storeCli)
            if (seen.Add(candidate))
                yield return candidate;
        if (storeGui.Length > 0 || storeCli.Length > 0)
        {
            foreach (string name in new[] { "pythonw.exe", "python.exe" })
            {
                string candidate = Path.Combine(aliases, name);
                if (File.Exists(candidate) && seen.Add(candidate))
                    yield return candidate;
            }
        }
    }

    // True if this Python is 3.8 or newer and has tkinter.
    static bool Suitable(string python)
    {
        try
        {
            var check = new ProcessStartInfo(python,
                "-I -B -c \"import sys, tkinter; sys.exit(0 if sys.version_info >= (3, 8) else 1)\"");
            check.UseShellExecute = false;
            check.CreateNoWindow = true;
            using (Process process = Process.Start(check))
            {
                if (!process.WaitForExit(30000))
                {
                    process.Kill();
                    return false;
                }
                return process.ExitCode == 0;
            }
        }
        catch (Exception)
        {
            return false;
        }
    }
}
