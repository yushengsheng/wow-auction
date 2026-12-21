using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("魔兽拍卖助手")]
[assembly: AssemblyProduct("魔兽拍卖助手")]
[assembly: AssemblyVersion(Build.Version + ".0")]
[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]

internal static class Program
{
    internal const string Title = "魔兽拍卖助手";
    internal const string Executable = "WoWAuctionAssist.exe";
    internal const string Uninstaller = "Uninstall.exe";
    internal const string Marker = ".waa-install";
    internal const string Product = "WoWAuctionAssist-8BF46F39-0E39-4012-B2A0-BE70F5552B35";
    const string Key = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\" + Product;
    internal static readonly string DefaultDir = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "WoWAuctionAssist");
    static readonly string Shortcut = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), Title + ".lnk");
    internal static string Registered
    {
        get { return Registry.GetValue(@"HKEY_CURRENT_USER\" + Key, "InstallLocation", "") as string ?? ""; }
    }

    internal static bool Same(string a, string b)
    {
        return string.Equals(a, b, StringComparison.OrdinalIgnoreCase);
    }

    internal static string DirectoryName(string path)
    {
        if (String.IsNullOrWhiteSpace(path) || !Path.IsPathRooted(path) || path.StartsWith(@"\\")
            || path.Length < 4 || path[1] != ':' || path[2] != '\\')
            throw new IOException("请选择本地磁盘上的独立安装文件夹。");
        path = Path.GetFullPath(path).TrimEnd('\\');
        if (path.Length < 4 || path.IndexOf(':', 2) >= 0 ||
            path.Split('\\').Any(s => s.EndsWith(".") || s.EndsWith(" ")))
            throw new IOException("安装目录无效，请换一个独立文件夹。");
        foreach (DirectoryInfo d in Parents(new DirectoryInfo(path)))
            if (d.Exists && (d.Attributes & FileAttributes.ReparsePoint) != 0)
                throw new IOException("目录包含文件链接或重定向，请选择普通文件夹。");
        return path;
    }

    static System.Collections.Generic.IEnumerable<DirectoryInfo> Parents(DirectoryInfo directory)
    {
        while (directory != null) { yield return directory; directory = directory.Parent; }
    }

    internal static bool Installed(string root)
    {
        string file = Path.Combine(root, Marker);
        return File.Exists(file) && File.ReadAllText(file) == Product;
    }

    internal static void CheckDestination(string root, bool removing)
    {
        if (!Installed(root))
        {
            if (removing) throw new IOException("此目录缺少安装标记，已取消卸载。");
            if (Directory.Exists(root) && Directory.EnumerateFileSystemEntries(root).Any(
                p => !Same(Path.GetFileName(p), "data") || !File.Exists(Path.Combine(p, Marker))
                    || File.ReadAllText(Path.Combine(p, Marker)) != Product))
                throw new IOException("此文件夹已有其他文件。请新建一个空文件夹，不要选择便携版或游戏目录。");
        }
        string data = Path.Combine(root, "data");
        if (Directory.Exists(data)) DirectoryName(data);
    }

    internal static bool NeedAdmin(string root)
    {
        try {
            Directory.CreateDirectory(root);
            using (var f = new FileStream(Path.Combine(root, Path.GetRandomFileName()), FileMode.CreateNew,
                FileAccess.Write, FileShare.None, 1, FileOptions.DeleteOnClose)) { }
            return false;
        }
        catch (UnauthorizedAccessException) {
            if (new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator))
                throw new IOException("该目录禁止写入，请选择可写目录。");
            return true;
        }
    }

    internal static void Elevated(string action, string root)
    {
        var child = new ProcessStartInfo(Application.ExecutablePath, action + " \"" + root + "\"") {
            UseShellExecute = true, Verb = "runas", WorkingDirectory = Path.GetTempPath()
        };
        using (Process worker = Process.Start(child)) {
            worker.WaitForExit();
            if (worker.ExitCode != 0) throw new IOException("授权操作未完成，未继续安装。");
        }
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool QueryFullProcessImageName(IntPtr process, uint flags, StringBuilder path, ref int size);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr handle);

    // A process must match the installed image, acknowledge a safe drain, then exit.
    internal static void StopAssistant(string root)
    {
        foreach (var process in Process.GetProcessesByName("WoWAuctionAssist"))
        using (process) {
            IntPtr handle = OpenProcess(0x1000, false, process.Id);
            if (handle == IntPtr.Zero) continue;
            var name = new StringBuilder(32768);
            int size = name.Capacity;
            try {
                if (!QueryFullProcessImageName(handle, 0, name, ref size)) continue;
            } finally { CloseHandle(handle); }
            if (!Same(name.ToString(), Path.Combine(root, Executable))) continue;
            var prefix = @"Local\WoWAuctionAssist.v1." + process.Id + ".";
            try {
                using (var request = EventWaitHandle.OpenExisting(prefix + "request"))
                using (var ready = EventWaitHandle.OpenExisting(prefix + "ready"))
                using (var refused = EventWaitHandle.OpenExisting(prefix + "refused")) {
                    request.Set();
                    int result = WaitHandle.WaitAny(new WaitHandle[] { ready, refused }, 120000);
                    if (result != 0 || !process.WaitForExit(15000))
                        throw new IOException("助手未确认交易和数据已保存，未替换程序。请检查助手后重试。");
                }
            } catch (WaitHandleCannotBeOpenedException) {
                throw new IOException("当前进程仍在启动或有命令行任务，请等它结束后重试。");
            }
        }
    }

    static void ShortcutFor(string root, bool remove)
    {
        var type = Type.GetTypeFromProgID("WScript.Shell", true);
        dynamic shell = Activator.CreateInstance(type);
        dynamic link = shell.CreateShortcut(Shortcut);
        string exe = Path.Combine(root, Executable);
        if (File.Exists(Shortcut) && !Same(link.TargetPath, exe)) {
            if (remove) return;
            throw new IOException("桌面存在同名的其他快捷方式，请先将它改名。");
        }
        if (remove) { if (File.Exists(Shortcut)) File.Delete(Shortcut); return; }
        link.TargetPath = exe;
        link.WorkingDirectory = root;
        link.Description = Title;
        link.Save();
    }

    internal static void Register(string root)
    {
        ShortcutFor(root, false);
        using (RegistryKey key = Registry.CurrentUser.CreateSubKey(Key)) {
            key.SetValue("DisplayName", Title);
            key.SetValue("DisplayVersion", Build.Version);
            key.SetValue("InstallLocation", root);
            key.SetValue("DisplayIcon", Path.Combine(root, Executable));
            key.SetValue("UninstallString", "\"" + Path.Combine(root, Uninstaller) + "\"");
            key.SetValue("NoModify", 1);
            key.SetValue("NoRepair", 1);
        }
    }

    internal static void Unregister(string root)
    {
        if (!Same(Registered, root)) return;
        ShortcutFor(root, true);
        Registry.CurrentUser.DeleteSubKey(Key, false);
    }

    static int MainWindow()
    {
        using (var mutex = new Mutex(false, @"Local\" + Product)) {
            try { if (!mutex.WaitOne(0)) throw new IOException("另一个安装或卸载程序正在运行。"); }
            catch (AbandonedMutexException) { }
            try {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                using (var window = new SetupForm()) {
                    Application.Run(window);
                    return window.Success ? 0 : 1;
                }
            } finally { mutex.ReleaseMutex(); }
        }
    }

    [STAThread]
    static int Main(string[] args)
    {
        try {
            if (args.Length == 2 && (args[0] == "/write" || args[0] == "/stop")) {
                string folder = DirectoryName(args[1]);
                bool write = args[0] == "/write" && !Build.Remover;
                CheckDestination(folder, !write);
                if (Installed(folder)) StopAssistant(folder);
                if (write) SetupFiles.Install(folder, delegate { });
                return 0;
            }
            if (Build.Remover && args.Length == 4 && args[0] == "/remove") {
                string root = DirectoryName(args[1]);
                if (!Same(root, Registered) || !Installed(root)) return 2;
                if (Same(Path.GetDirectoryName(Application.ExecutablePath), root)) return 2;
                // The form releases its mutex just before Windows unlocks Uninstall.exe.
                try {
                    using (Process parent = Process.GetProcessById(int.Parse(args[3]))) {
                        if (!parent.WaitForExit(20000)) throw new IOException("卸载窗口仍在运行。");
                    }
                } catch (ArgumentException) { } // The parent has already exited.
                using (var mutex = new Mutex(false, @"Local\" + Product)) {
                    try { if (!mutex.WaitOne(20000)) throw new IOException("卸载程序仍在运行。"); }
                    catch (AbandonedMutexException) { }
                    CheckDestination(root, true);
                    bool purge = args[2] == "purge";
                    if (purge && MessageBox.Show("将永久删除此安装目录的全部资料，包括策略、账本与行情历史。\n" +
                        root + "\n确定删除并卸载？", Title, MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                        MessageBoxDefaultButton.Button2) != DialogResult.Yes) return 1;
                    SetupFiles.Remove(root, purge);
                    Unregister(root);
                }
                return 0;
            }
            return MainWindow();
        } catch (Exception ex) {
            MessageBox.Show(ex.Message, Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 2;
        }
    }
}

internal sealed class SetupForm : Form
{
    readonly TextBox destination = new TextBox();
    readonly Label status = new Label();
    readonly Button start = new Button(), browse = new Button();
    readonly CheckBox purge = new CheckBox();
    readonly ProgressBar bar = new ProgressBar();
    readonly bool removing = Build.Remover;
    readonly bool upgrade;
    bool running;
    internal bool Success;

    internal SetupForm()
    {
        string previous = Program.Registered;
        upgrade = !removing && previous.Length > 0 && Program.Installed(Program.DirectoryName(previous));
        if (removing && (!Program.Same(Path.GetDirectoryName(Application.ExecutablePath), previous) ||
            !Program.Installed(previous))) throw new IOException("请从原安装目录运行卸载程序。");
        string action = removing ? "卸载" : upgrade ? "升级" : "安装";
        Text = Program.Title + "  " + Build.Version + "  ·  " + action;
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(554, 290);
        Font = new Font("Microsoft YaHei UI", 9);
        BackColor = Color.White;
        var title = new Label {Text = action + "魔兽拍卖助手", Font = new Font(Font.FontFamily, 15, FontStyle.Bold),
            ForeColor = Color.FromArgb(22, 46, 71)};
        title.SetBounds(26, 21, 480, 36);
        var hint = new Label {Text = removing ? "默认保留 data 资料，重装到本目录即可继续使用。"
            : upgrade ? "等待助手保存资料后升级，保留原有 data 文件夹。"
            : "安装后将创建桌面快捷方式，并打开助手。"};
        hint.SetBounds(28, 65, 500, 36);
        destination.Text = removing || upgrade ? previous : Program.DefaultDir;
        destination.ReadOnly = removing || upgrade;
        destination.SetBounds(30, 102, destination.ReadOnly ? 494 : 400, 28);
        browse.Text = "浏览…";
        browse.Visible = !destination.ReadOnly;
        browse.SetBounds(438, 99, 86, 30);
        browse.Click += delegate {
            using (var picker = new FolderBrowserDialog { Description = "选择上级目录，将在其中建立 WoWAuctionAssist 文件夹" }) {
                if (picker.ShowDialog(this) == DialogResult.OK)
                    destination.Text = Program.Same(Path.GetFileName(picker.SelectedPath), "WoWAuctionAssist") ?
                        picker.SelectedPath : Path.Combine(picker.SelectedPath, "WoWAuctionAssist");
            }
        };
        purge.Text = "同时删除所有用户资料";
        purge.SetBounds(30, 132, 410, 28);
        purge.Visible = removing;
        status.SetBounds(28, 164, 500, 44);
        status.Text = removing ? "" : "游戏插件请在助手内手动安装或更新。";
        destination.TextChanged += delegate { if (!running) status.Text = ""; };
        bar.SetBounds(30, 209, 494, 5);
        bar.Visible = false;
        start.Text = removing ? "卸载" : upgrade ? "升级并启动" : "安装并启动";
        start.SetBounds(371, 228, 153, 39);
        start.BackColor = Color.FromArgb(19, 125, 83);
        start.ForeColor = Color.White;
        start.FlatStyle = FlatStyle.Flat;
        start.FlatAppearance.BorderSize = 0;
        start.Click += delegate { Begin(); };
        Controls.AddRange(new Control[]{title, hint, destination, browse, purge, status, bar, start});
        AcceptButton = start;
        FormClosing += delegate(object s, FormClosingEventArgs e) { if (running) e.Cancel = true; };
        if (upgrade) Shown += delegate { BeginInvoke(new Action(Begin)); };
    }

    void Note(string message)
    {
        BeginInvoke(new Action(delegate {status.Text = message;}));
    }

    void Begin()
    {
        if (running) return;
        string root;
        try {
            root = Program.DirectoryName(destination.Text.Trim());
            if (root.Length > Build.MaxRoot && !removing) {
                if (upgrade) throw new IOException("安装路径过长，已保留原版本及资料。");
                destination.Text = Program.DefaultDir;
                status.Text = "路径过长，请确认建议路径，或另选不超过 " + Build.MaxRoot + " 个字符的目录。";
                return;
            }
            Program.CheckDestination(root, removing);
        } catch (Exception ex) { status.Text = ex.Message; return; }
        running = true;
        start.Enabled = browse.Enabled = purge.Enabled = destination.Enabled = false;
        bar.Visible = true;
        bar.Style = ProgressBarStyle.Marquee;
        bool erase = purge.Checked;
        var job = new BackgroundWorker();
        job.DoWork += delegate {
            Note("正在检查目录和写入权限…");
            bool elevate = Program.NeedAdmin(root);
            if (!elevate && (upgrade || removing)) {
                Note("正在等待助手完成交易确认、保存资料并退出…");
                try { Program.StopAssistant(root); }
                catch (UnauthorizedAccessException) { Program.Elevated("/stop", root); }
            }
            if (removing) {
                string copy = Path.Combine(Path.GetTempPath(), "WAA-Uninstall-" + Guid.NewGuid().ToString("N") + ".exe");
                File.Copy(Application.ExecutablePath, copy, false);
                var remove = new ProcessStartInfo(copy, "/remove \"" + root + "\" " +
                    (erase ? "purge" : "keep") + " " + Process.GetCurrentProcess().Id);
                remove.UseShellExecute = true;
                remove.WorkingDirectory = Path.GetTempPath();
                if (elevate) remove.Verb = "runas";
                Process.Start(remove).Dispose();
            } else {
                if (elevate) {
                    Note("此目录需管理员授权，仅用于写入程序文件。");
                    Program.Elevated("/write", root);
                } else SetupFiles.Install(root, Note);
                Program.Register(root);
                Note("正在启动助手…");
                Process.Start(new ProcessStartInfo(Path.Combine(root, Program.Executable), "--installed-start") {
                    WorkingDirectory = root, UseShellExecute = false }).Dispose();
            }
        };
        job.RunWorkerCompleted += delegate(object sender, RunWorkerCompletedEventArgs e) {
            running = false;
            if (e.Error == null) { Success = true; Close(); return; }
            status.Text = e.Error.Message;
            bar.Visible = false;
            start.Enabled = browse.Enabled = purge.Enabled = destination.Enabled = true;
        };
        job.RunWorkerAsync();
    }
}
