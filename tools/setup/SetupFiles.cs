using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;

internal static class SetupFiles
{
    const string FileList = ".waa-files";
    static readonly string[] Roots = { "_internal", "docs", "licenses" };
    static readonly string[] Files = {Program.Executable, Program.Uninstaller, "启动助手.vbs", "BUILD_INFO.json",
        "README.md", "使用说明.md", "THIRD_PARTY_NOTICES.md", Program.Marker, FileList};

    static string Owned(string root, string name)
    {
        string[] parts = name.Replace('/', '\\').Split('\\');
        if ((parts.Length == 1 ? !Files.Contains(parts[0]) : !Roots.Contains(parts[0]))
            || parts.Any(p => p.Length == 0 || p.EndsWith(".") || p.EndsWith(" ") || p.Contains(":")))
            throw new IOException("程序清单包含非程序文件，操作已取消。");
        string path = root;
        foreach (string part in parts) {
            path = Path.Combine(path, part);
            if ((Directory.Exists(path) || File.Exists(path)) && (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("程序目录内有重定向，已停止操作。");
        }
        return path;
    }

    static string[] Existing(string root)
    {
        if (!Program.Installed(root)) return new string[0];
        string[] files = File.ReadAllLines(Owned(root, FileList), Encoding.UTF8);
        foreach (string name in files) Owned(root, name);
        return files;
    }

    static void Move(string from, string to)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(to));
        File.Move(from, to);
    }

    static void RemoveEmpty(string folder)
    {
        if (Directory.Exists(folder) && !Directory.EnumerateFileSystemEntries(folder).Any()) Directory.Delete(folder);
    }

    static void RemoveTree(string folder)
    {
        if (!Directory.Exists(folder)) return;
        foreach (string path in Directory.GetFileSystemEntries(folder)) {
            var attr = File.GetAttributes(path);
            if ((attr & FileAttributes.ReparsePoint) != 0)
                throw new IOException("发现链接，已停止清理。");
            if ((attr & FileAttributes.Directory) != 0) RemoveTree(path);
            else File.Delete(path);
        }
        Directory.Delete(folder);
    }

    static string[] Extract(string stage)
    {
        var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var assembly = Assembly.GetExecutingAssembly();
        using (var payload = assembly.GetManifestResourceStream("payload"))
        using (var sha = SHA256.Create()) {
            if (payload == null || BitConverter.ToString(sha.ComputeHash(payload)).Replace("-", "") != Build.Sha256)
                throw new IOException("安装包校验失败，请重新获取完整安装程序。");
            payload.Position = 0;
            using (var archive = new ZipArchive(payload, ZipArchiveMode.Read)) {
                const string prefix = "WoWAuctionAssist/";
                foreach (var entry in archive.Entries) {
                    if (!entry.FullName.StartsWith(prefix, StringComparison.Ordinal)) throw new InvalidDataException();
                    string name = entry.FullName.Substring(prefix.Length).Replace('/', '\\');
                    string path = Owned(stage, name);
                    if (!names.Add(name)) throw new InvalidDataException();
                    Directory.CreateDirectory(Path.GetDirectoryName(path));
                    using (var dest = File.Open(path, FileMode.CreateNew))
                    using (var src = entry.Open()) {
                        src.CopyTo(dest);
                        if (dest.Length != entry.Length) throw new InvalidDataException();
                    }
                }
            }
        }
        if (!names.Contains(Program.Executable)) throw new InvalidDataException();
        using (var src = assembly.GetManifestResourceStream("uninstaller"))
        using (var dest = File.Open(Owned(stage, Program.Uninstaller), FileMode.CreateNew)) src.CopyTo(dest);
        File.WriteAllText(Owned(stage, Program.Marker), Program.Product);
        names.Add(Program.Uninstaller);
        names.Add(Program.Marker);
        names.Add(FileList);
        File.WriteAllLines(Owned(stage, FileList), names, Encoding.UTF8);
        return names.ToArray();
    }

    internal static void Install(string root, Action<string> note)
    {
        Program.CheckDestination(root, false);
        Directory.CreateDirectory(root);
        string[] old = Existing(root);
        string scratch = Path.Combine(root, ".w" + Path.GetRandomFileName());
        string stage = Path.Combine(scratch, "n"), prior = Path.Combine(scratch, "o");
        Directory.CreateDirectory(stage);
        bool clean = true;
        try {
            note("正在校验安装包并解压运行环境…");
            string[] names = Extract(stage);
            var known = new HashSet<string>(old, StringComparer.OrdinalIgnoreCase);
            foreach (string name in names)
                if (File.Exists(Owned(root, name)) && !known.Contains(name))
                    throw new IOException("目标位置已有同名文件，已保留原文件。");
            var replaced = new Stack<string>();
            var installed = new Stack<string>();
            note("正在更新程序文件，保留原有资料…");
            try {
                foreach (string name in old) {
                    string file = Owned(root, name);
                    if (File.Exists(file)) {
                        Move(file, Owned(prior, name));
                        replaced.Push(name);
                    }
                }
                foreach (string name in names) {
                    Move(Owned(stage, name), Owned(root, name));
                    installed.Push(name);
                }
                string data = Path.Combine(root, "data");
                Directory.CreateDirectory(data);
                string marker = Path.Combine(data, Program.Marker);
                if (!File.Exists(marker)) File.WriteAllText(marker, Program.Product);
            } catch {
                clean = false;
                foreach (string name in installed) File.Delete(Owned(root, name));
                foreach (string name in replaced) Move(Owned(prior, name), Owned(root, name));
                clean = true;
                throw;
            }
        } finally {
            if (clean) RemoveTree(scratch);
        }
    }

    internal static void Remove(string root, bool purge)
    {
        Program.CheckDestination(root, true);
        Program.StopAssistant(root);
        string[] files = Existing(root);
        var dirs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        string data = Path.Combine(root, "data");
        if (purge && Directory.Exists(data)) {
            if (!Program.Installed(data)) throw new IOException("资料目录归属无法确认，已保留。");
            RemoveTree(data);
        }
        foreach (string name in files.OrderBy(n => n == FileList || n == Program.Marker ? 1 : 0)) {
            string path = Owned(root, name);
            if (File.Exists(path)) File.Delete(path);
            for (string parent = Path.GetDirectoryName(path); parent != root; parent = Path.GetDirectoryName(parent))
                dirs.Add(parent);
        }
        foreach (string dir in dirs.OrderByDescending(d => d.Length)) RemoveEmpty(dir);
        RemoveEmpty(root);
    }
}
