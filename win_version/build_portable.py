"""只从审核过的文件列表构建本地 EXE 或测试 ZIP。无网络操作，不读取设置或课程。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parent
PYTHON = "python-3.13.17-embed-amd64.zip"
SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
MODULES = """app app_paths board_capture board_shadow component_manager component_tls
             fcntl haoxue_job haoxue_session make_timeline pku_media pku_teaching region_picker
             replay_job result_io slide_capture slide_times transcribe video_results"""
RESOURCES = [name + ".py" for name in MODULES.split()] + [
    "VERSION", "app_ui.html", "themes.css", "components-setup.ps1", "components-manifest.json",
    "download-component.ps1", "runtime/" + PYTHON, "回放来源脚本/教学网回放来源.py",
    "说明/使用条款与开源说明.md", "说明/使用说明.md", "说明/工作原理.md", "说明/guide/index.html",
] + ["说明/guide/" + name + ".png" for name in
     ("bailian-1", "bailian-2", "bailian-3", "bailian-4", "key", "download", "process")]


def build(out, bat=False, exe=False):
    if bat and exe: raise ValueError("不能同时选择 EXE 和 BAT")
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("VERSION 必须为三段数字")
    manifest = json.loads((ROOT / "components-manifest.json").read_text(encoding="utf-8"))
    runtime = ROOT / "runtime" / PYTHON
    if manifest["packages"]["python"]["sha256"] != SHA256 or hashlib.sha256(runtime.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Python 包校验失败")
    with zipfile.ZipFile(runtime) as bundle:
        if not {"python.exe", "pythonw.exe", "python313.zip", "python313._pth"} <= set(bundle.namelist()) or bundle.testzip():
            raise ValueError("Python 包不完整")
    out.mkdir(parents=True, exist_ok=True)
    name = f"JieziTingke-{version}-beta-windows-x64" + ("-bat" if bat else "")
    target = out / (name + (".exe" if exe else ".zip"))
    if target.exists():
        raise FileExistsError("已有同名包，请更换输出目录。")
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        files = {name: ROOT / name for name in RESOURCES}
        files["LICENSE"] = ROOT.parent / "LICENSE"
        if bat:
            files.update({n: ROOT / n for n in ("芥子听课.bat", "组件设置.bat")})
        for name, path in files.items():
            if not path.is_file() or path.is_symlink() or path.resolve() != path.absolute():
                raise ValueError("文件缺失或路径不安全：" + name)
        if exe:
            from build_exe import compile_exe
            return compile_exe(stage, files, version, target)
        prefix = "芥子听课/"
        if not bat:
            if os.name != "nt":
                raise RuntimeError("生成 EXE 需要 Windows x64。在其他平台可使用 --bat 检查资源和制作测试包。")
            compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
            launcher = stage / "芥子听课.exe"
            subprocess.run([str(compiler), "/nologo", "/target:winexe", "/platform:x64", "/codepage:65001",
                            "/reference:System.Windows.Forms.dll", "/out:" + str(launcher), str(ROOT / "Launcher.cs")],
                           check=True)
            files = {"resources/" + k: v for k,v in files.items()}
            files[launcher.name] = launcher
        archive = stage / target.name
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as package:
            for name, path in files.items():
                package.write(path, prefix + name)
        with zipfile.ZipFile(archive) as package:
            if package.testzip() or set(package.namelist()) != {prefix + name for name in files}:
                raise ValueError("ZIP 内容检查失败")
        archive.rename(target)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--exe", action="store_true", help="使用 Zig 编译 Windows x64 单文件 EXE")
    output.add_argument("--bat", action="store_true", help="只生成使用 BAT 启动的跨平台测试包")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    print(build(args.out.resolve(), args.bat, args.exe))
