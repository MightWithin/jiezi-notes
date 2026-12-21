param([switch]$Launch)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.IO.Compression.FileSystem
$Tool = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = if ($env:NOTES_COMPONENT_ROOT) { $env:NOTES_COMPONENT_ROOT } else { Join-Path $env:LOCALAPPDATA 'ZhimaTingke\components\py313-x64' }
$Python = Join-Path $Root 'python\python.exe'
$PythonW = Join-Path $Root 'python\pythonw.exe'
$env:NOTES_TOOL_DIR = $Tool
$env:NOTES_COMPONENT_ROOT = $Root
$env:NOTES_AUTO_EXIT = '1'

function Test-Runtime {
    if (!(Test-Path -LiteralPath $Python) -or !(Test-Path -LiteralPath $PythonW)) { return $false }
    try {
        & $Python -X utf8 -c "import sys,json,ssl;sys.exit(0 if sys.version_info[:2]==(3,13) else 1)" 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    } catch { return $false }
}

function Install-BundledRuntime {
    if (![Environment]::Is64BitOperatingSystem) { throw '此版本需要 64 位 Windows。' }
    $item = $Manifest.packages.python
    $archive = Join-Path (Join-Path $Tool 'runtime') $item.filename
    if (!(Test-Path -LiteralPath $archive)) { throw '随包附带的 Python 文件缺失，请完整解压新版压缩包后重试。' }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash.ToLowerInvariant() -ne $item.sha256) { throw '随包附带的 Python 文件校验失败，请重新解压原始压缩包。' }
    [IO.Directory]::CreateDirectory($Root) | Out-Null
    $stage = Join-Path $Root ('.python-prepare-' + [Guid]::NewGuid().ToString('N'))
    $lock = $null
    try {
        try { $lock = [IO.File]::Open((Join-Path $Root '.components.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None) }
        catch { throw '暂时无法准备运行环境，请确认没有其他窗口正在安装组件，并检查用户目录是否可写。' }
        # Another launcher may have finished preparing the shared runtime.
        if (Test-Runtime) { return }
        [IO.Directory]::CreateDirectory($stage) | Out-Null
        $unpacked = Join-Path $stage 'python'
        [IO.Compression.ZipFile]::ExtractToDirectory($archive, $unpacked)
        $pth = @(Get-ChildItem -LiteralPath $unpacked -Filter 'python*._pth')
        if ($pth.Count -ne 1) { throw '运行环境文件不完整，请重新解压原始压缩包。' }
        $utf8 = New-Object Text.UTF8Encoding($false)
        [IO.File]::WriteAllText($pth[0].FullName, "python313.zip`r`n.`r`nLib\site-packages`r`nimport site`r`n", $utf8)
        $packages = Join-Path $unpacked 'Lib\site-packages'
        [IO.Directory]::CreateDirectory($packages) | Out-Null
        $hook = @'
import os, sys
_tool = os.environ.get('NOTES_TOOL_DIR', '')
if _tool and os.path.isfile(os.path.join(_tool, 'app.py')):
    sys.path.insert(0, _tool)
    try:
        import component_tls
        component_tls.enable()
    except ImportError:
        pass
'@
        [IO.File]::WriteAllText((Join-Path $packages 'sitecustomize.py'), $hook, $utf8)
        & (Join-Path $unpacked 'python.exe') -X utf8 -c "import sys,json,ssl;sys.exit(0 if sys.version_info[:2]==(3,13) else 1)" 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { throw '运行环境无法使用，请确认 Windows 系统完整且为 64 位。' }
        $target = Join-Path $Root 'python'
        $old = $null
        if (Test-Path -LiteralPath $target) {
            $old = Join-Path $Root ('python-backup-' + [Guid]::NewGuid().ToString('N'))
            [IO.Directory]::Move($target, $old)
        }
        try { [IO.Directory]::Move($unpacked, $target) }
        catch { if ($old) { [IO.Directory]::Move($old, $target) }; throw }
        if ($old) { Remove-Item -LiteralPath $old -Recurse -Force }
    } finally {
        if ($lock) { $lock.Dispose() }
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

function Start-Jiezi {
    if (!$Launch) { $env:NOTES_START_PAGE = 'settings' }
    $child = Start-Process -PassThru -FilePath $PythonW -WorkingDirectory $Tool -ArgumentList ('-X utf8 "' + (Join-Path $Tool 'app.py') + '"')
    for ($i=0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 750
        & $Python -X utf8 (Join-Path $Tool 'app.py') --check-running 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return }
        if ($child.HasExited) { break }
    }
    throw '程序没有正常启动，请查看 %LOCALAPPDATA%\JieziTingke\settings\界面日志.txt。'
}

try {
    $manifestFile = Join-Path $Tool 'components-manifest.json'
    if (!(Test-Path -LiteralPath $manifestFile -PathType Leaf)) {
        throw '缺少 components-manifest.json。请完整解压 Windows 版后重试。'
    }
    $Manifest = Get-Content -Raw -Encoding UTF8 -LiteralPath $manifestFile | ConvertFrom-Json
    if ($Manifest.platform -ne 'windows-x64' -or !$Manifest.packages.python.filename) {
        throw 'Windows 组件清单不完整，请重新解压。'
    }
    foreach ($name in 'app.py','app_ui.html','themes.css','component_manager.py','video_results.py') {
        if (!(Test-Path -LiteralPath (Join-Path $Tool $name) -PathType Leaf)) { throw "缺少 $name，请完整解压 Windows 版。" }
    }
    if (!(Test-Runtime)) { Install-BundledRuntime }
    Start-Jiezi
    exit 0
} catch {
    [Windows.Forms.MessageBox]::Show($_.Exception.Message, '芥子听课') | Out-Null
    exit 1
}
