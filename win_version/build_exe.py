"""Compile a Windows x64 GUI launcher with the complete portable runtime as PE resources."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess

MANIFEST = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <assemblyIdentity version="{version}.0" processorArchitecture="amd64" name="MightWithin.JieziTingke" type="win32"/>
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">
    <security><requestedPrivileges><requestedExecutionLevel level="asInvoker" uiAccess="false"/></requestedPrivileges></security>
  </trustInfo>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1">
    <application><supportedOS Id="{{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}}"/></application>
  </compatibility>
</assembly>
'''

VERSION_INFO = r'''// Windows resources
#pragma code_page(65001)
1 ICON "App.ico"
1 24 "app.manifest"
1 VERSIONINFO
 FILEVERSION {numbers},0
 PRODUCTVERSION {numbers},0
 FILEFLAGSMASK 0x3fL
 FILEFLAGS 0x02L
 FILEOS 0x40004L
 FILETYPE 0x1L
BEGIN
 BLOCK "StringFileInfo"
 BEGIN
  BLOCK "080404B0"
  BEGIN
   VALUE "CompanyName", "MightWithin\0"
   VALUE "FileDescription", "芥子听课\0"
   VALUE "FileVersion", "{version}.0\0"
   VALUE "ProductName", "芥子听课\0"
   VALUE "ProductVersion", "{version} Beta\0"
   VALUE "OriginalFilename", "{filename}\0"
   VALUE "LegalCopyright", "Copyright (c) MightWithin\0"
  END
 END
 BLOCK "VarFileInfo"
 BEGIN
  VALUE "Translation", 0x0804, 1200
 END
END
'''


def prepare(stage, files, version, name):
    resource = VERSION_INFO.format(numbers=version.replace(".", ","), version=version, filename=name)
    header = "static const struct { WORD id; DWORD length; LPCWSTR name; } files[] = {\n"
    digest = hashlib.sha256()
    for i, (path, source) in enumerate(files.items(), start=100):
        if any(p in ("", ".", "..") for p in path.split("/")) or ":" in path or "\\" in path:
            raise ValueError("无效的 Windows 资源路径")
        data = source.read_bytes()
        digest.update(path.encode() + b"\0" + hashlib.sha256(data).digest())
        # ASCII filenames let the resource compiler build from a Chinese project path.
        (stage / f"{i}.bin").write_bytes(data)
        resource += f'{i} RCDATA "{i}.bin"\n'
        quoted = json.dumps(path.replace("/", "\\"), ensure_ascii=True)
        header += f"    {{{i}, {len(data)}, L{quoted}}},\n"
    subdir = "app-" + version + "-" + digest.hexdigest()[:16]
    header += '};\nstatic const WCHAR build_dir[] = L"' + subdir + '";\n'
    (stage / "payload.h").write_text(header, encoding="ascii")
    (stage / "app.manifest").write_text(MANIFEST.format(version=version), encoding="utf-8")
    (stage / "app.rc").write_text(resource, encoding="utf-8")


def resources(image):
    """Read PE32+ resource IDs through the same directory paths used by FindResourceW."""
    if image[:2] != b"MZ":
        raise ValueError("缺少 EXE 文件头")
    pe = struct.unpack_from("<I", image, 60)[0]
    opt = pe + 24
    if (image[pe:pe + 6] != b"PE\0\0\x64\x86" or
            struct.unpack_from("<H", image, opt)[0] != 0x20B or
            struct.unpack_from("<H", image, opt + 68)[0] != 2):
        raise ValueError("文件不是 Windows x64 图形程序")
    count = struct.unpack_from("<H", image, pe + 6)[0]
    table = opt + struct.unpack_from("<H", image, pe + 20)[0]
    rva, size = struct.unpack_from("<II", image, opt + 112 + 2 * 8)
    for i in range(count):
        addr, length, pos = struct.unpack_from("<III", image, table + 40 * i + 12)
        if addr <= rva and rva + size <= addr + length:
            start = pos + rva - addr
            break
    else:
        raise ValueError("缺少 PE 资源段")
    data = memoryview(image)[start:start + size]
    result = {}

    def read(offset, ids):
        strings, numbers = struct.unpack_from("<HH", data, offset + 12)
        if strings:
            raise ValueError("发现未预期的命名资源")
        for i in range(numbers):
            key, child = struct.unpack_from("<II", data, offset + 16 + 8 * i)
            if len(ids) < 2 and child & 0x80000000:
                read(child & 0x7fffffff, ids + (key,))
            elif len(ids) == 2 and not child & 0x80000000 and ids not in result:
                address, n = struct.unpack_from("<II", data, child)
                if not (rva <= address and address + n <= rva + len(data)):
                    raise ValueError("EXE 资源不完整")
                result[ids] = data[address - rva:address - rva + n]
            else:
                raise ValueError("EXE 资源目录结构异常")

    read(0, ())
    return result


def verify(image, files):
    items = resources(image)
    # RT_ICON, RT_GROUP_ICON, RT_VERSION and RT_MANIFEST.
    if not {3, 14, 16, 24} <= {kind for kind, _ in items}:
        raise ValueError("图标、版本或应用清单缺失")
    if {i for kind, i in items if kind == 10} != set(range(100, 100 + len(files))):
        raise ValueError("单文件版资源清单不一致")
    for i, (name, path) in enumerate(files.items(), start=100):
        if items[10, i] != path.read_bytes():
            raise ValueError("EXE 中的资源不一致：" + name)


def compile_exe(stage, files, version, target):
    root = Path(__file__).resolve().parent
    zig = shutil.which(os.environ.get("ZIG", "zig"))
    if not zig:
        raise RuntimeError("构建单文件 EXE 需要 Zig，请将 zig 加入 PATH 或设置 ZIG。")
    zig = str(Path(zig).resolve())
    for item in ("Standalone.c", "App.ico"):
        source = root / item
        if source.is_symlink() or not source.is_file():
            raise ValueError("缺少启动器文件：" + item)
        shutil.copyfile(source, stage / item)
    prepare(stage, files, version, target.name)
    subprocess.run([zig, "rc", "/fo", "app.res", "app.rc"], cwd=stage, check=True)
    subprocess.run([zig, "cc", "-target", "x86_64-windows-gnu", "-Os", "-s",
                    "-Wl,--subsystem,windows", "-Wall", "-Wextra", "-Werror", "Standalone.c", "app.res",
                    "-luser32", "-o", "app.exe"], cwd=stage, check=True)
    binary = stage / "app.exe"
    verify(binary.read_bytes(), files)
    binary.rename(target)
    return target
