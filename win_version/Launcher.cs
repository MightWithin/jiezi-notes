using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class Launcher
{
    [STAThread]
    static int Main()
    {
        var root = AppDomain.CurrentDomain.BaseDirectory;
        var script = Path.Combine(root, "resources", "components-setup.ps1");
        try
        {
            if (!File.Exists(script))
                throw new FileNotFoundException("缺少启动文件，请完整解压 Windows 版后重试。");
            var powershell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
            var start = new ProcessStartInfo(powershell,
                "-NoProfile -STA -ExecutionPolicy Bypass -File \"" + script + "\" -Launch");
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            start.WorkingDirectory = root;
            using (var setup = Process.Start(start))
            {
                setup.WaitForExit();
                return setup.ExitCode;
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "芥子听课", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
