#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课程笔记工具 · 图形界面

双击「课程笔记.command」启动，会在浏览器里打开操作页面。页面只在本机运行，不联网。

这个文件只负责界面背后的调度：真正干活的仍是 board_capture.py（板书 / 幻灯片）、
transcribe.py（语音转写）、make_timeline.py（时间轴）、region_picker.py（手动框区域）。
结果保存的位置、跳过已完成的规则，都和「批量处理.sh」一致，两种方式可以混着用。
"""
import base64, csv, json, mimetypes, os, re, shutil, signal, subprocess, sys, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import secrets, socket, struct, urllib.request

TOOL = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOL)
import component_tls
component_tls.enable()
from component_manager import Components, ROOT as COMPONENT_ROOT
os.environ["NOTES_TOOL_DIR"] = TOOL
CM = Components()
import pku_teaching as teaching
VIDEO_EXT = (".mp4", ".mkv", ".mov", ".m4v", ".avi", ".flv", ".ts")
SETTINGS_FILE = os.path.join(TOOL, "界面设置.json")
OLD_TRANS = os.environ.get("NOTES_OLD_TRANSCRIPTS", "")     # 可选：以前转写结果所在的文件夹（里面是「视频名-xxxx/原始结果.json」），有同名视频时直接复制、不再上传
IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
PY = sys.executable or "python3"
if IS_WIN:
    # 没有控制台窗口（pythonw）时没有标准输出：写到日志文件里，出了问题有处可查
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = open(os.path.join(TOOL, "界面日志.txt"), "a", encoding="utf-8", buffering=1)
    # 子进程一律用带标准输出的 python.exe，并且不弹黑色的控制台窗口
    if os.path.basename(PY).lower() == "pythonw.exe" and os.path.isfile(os.path.join(os.path.dirname(PY), "python.exe")):
        PY = os.path.join(os.path.dirname(PY), "python.exe")
    _Popen = subprocess.Popen
    class _QuietPopen(_Popen):
        def __init__(self, *a, **k):
            k.setdefault("creationflags", 0x08000000)                 # CREATE_NO_WINDOW
            super().__init__(*a, **k)
    subprocess.Popen = _QuietPopen
    # ffmpeg.exe 放在本文件夹（或其中的 ffmpeg\bin）里也能用，不一定要装到系统里
    os.environ["PATH"] = os.pathsep.join([str(COMPONENT_ROOT / "ffmpeg/bin"), TOOL, os.path.join(TOOL, "ffmpeg", "bin"), os.environ.get("PATH", "")])
    os.environ["PYTHONUTF8"] = "1"                                    # 子进程读写文件、打印一律用 UTF-8（否则中文会乱码）
# 启动子进程用的命令开头。Windows 上加 -X utf8：文件夹自带的 Python（python\ 里的免安装版）不读 PYTHONUTF8 这类环境变量
PYX = [PY, "-X", "utf8"] if IS_WIN else [PY]
CAN_REPLAY = os.path.isfile(os.path.join(TOOL, "replay_job.py"))                 # 从北大教学网下载回放（各系统都可用）
NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))           # 访问本机地址不走系统代理


def apath(p):
    """绝对路径，统一用正斜杠（Windows 上也是；网页那边按 / 拆路径）。"""
    p = os.path.abspath(os.path.expanduser(p))
    return p.replace("\\", "/") if IS_WIN else p


PS_CHOOSE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true; $owner.ShowInTaskbar = $false; $owner.Opacity = 0
$owner.StartPosition = 'CenterScreen'; $owner.Width = 1; $owner.Height = 1
$owner.Show(); $owner.Activate()
$names = @()
if ($env:ZM_KIND -eq 'folder') {
    $d = New-Object System.Windows.Forms.FolderBrowserDialog
    $d.Description = $env:ZM_TITLE
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $names = @($d.SelectedPath) }
} else {
    $d = New-Object System.Windows.Forms.OpenFileDialog
    $d.Title = $env:ZM_TITLE
    $d.Filter = $env:ZM_FILTER
    $d.Multiselect = ($env:ZM_KIND -eq 'files')
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $names = @($d.FileNames) }
}
$owner.Close()
[Console]::Out.Write([Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes(($names -join "`n"))))
"""


def choose_tk(kind, title, types=None):
    """用 tkinter 弹选择窗口（装在系统里的 Python 一般带有；文件夹自带的免安装版没有）。"""
    code = ("import sys, json, tkinter as tk\nfrom tkinter import filedialog\n"
            "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
            "kind, title, ft = sys.argv[1], sys.argv[2], [tuple(x) for x in json.loads(sys.argv[3])]\n"
            "kw = dict(title=title, parent=r)\n"
            "if ft: kw['filetypes'] = ft + [('所有文件', '*.*')]\n"
            "out = [filedialog.askdirectory(title=title, parent=r)] if kind == 'folder' else "
            "(list(filedialog.askopenfilenames(**kw)) if kind == 'files' else [filedialog.askopenfilename(**kw)])\n"
            "sys.stdout.buffer.write(json.dumps([x for x in out if x]).encode('utf-8'))\n")
    try:
        r = subprocess.run(PYX + ["-c", code, kind, title, json.dumps(types or [])], capture_output=True, timeout=900,
                           env=dict(os.environ, PYTHONUTF8="1"))
        return json.loads(r.stdout.decode("utf-8") or "[]")
    except Exception:
        return []


def choose(kind, title, types=None):
    """弹出系统的选择窗口：kind 是 folder / file / files，取消时返回空。
    Windows 上用系统自带的 PowerShell 弹（不依赖 Python 的组件）；它运行不了时再试 tkinter。"""
    out = None
    if IS_WIN:
        flt = "|".join(f"{n}|{pat.replace(' ', ';')}" for n, pat in (types or [])) + ("|" if types else "") + "所有文件|*.*"
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass", "-Command", PS_CHOOSE],
                               capture_output=True, timeout=900, env=dict(os.environ, ZM_KIND=kind, ZM_TITLE=title, ZM_FILTER=flt))
            if r.returncode == 0:
                out = [x for x in base64.b64decode(r.stdout.strip() or b"").decode("utf-8").split("\n") if x]
            else:
                print("选择窗口（PowerShell）出错：", r.stderr.decode("utf-8", "replace")[-500:], flush=True)
        except Exception as e:
            print("选择窗口（PowerShell）未能运行：", e, flush=True)
    if out is None: out = choose_tk(kind, title, types)
    return out if kind == "files" else (out[0] if out else None)
TRANSCRIBE = os.environ.get("NOTES_TRANSCRIBE_SCRIPT") or os.path.join(TOOL, "transcribe.py")

LOCK = threading.RLock()
STATE = dict(folders=[], videos={}, jobs={}, order=[], key=None, version=0)
SETTINGS = dict(folders=[], parallel=2, contexts={}, clean_audio=True, course_folders={}, notes={})
REPLAY_BRIDGE_TOKEN = os.environ.get("NOTES_REPLAY_BRIDGE_TOKEN") or secrets.token_urlsafe(32)
LOGIN_HELPER = None
PROCS = {}                      # job id -> Popen
THUMBS = {}


def bump():
    STATE["version"] += 1


CM.on_change = bump


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            SETTINGS.update(json.load(f))
    except Exception:
        pass
    SETTINGS["parallel"] = int(max(1, min(4, SETTINGS.get("parallel", 2))))


def save_settings():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(SETTINGS, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


# ------------------------------------------------------------------ 视频与结果状态
def vid_id(path):
    import hashlib
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:12]


def in_log(name, logf):
    try:
        with open(logf, encoding="utf-8") as f:
            return any(line.rstrip("\n") == name for line in f)
    except Exception:
        return False


def add_log(name, logf):
    if not in_log(name, logf):
        with open(logf, "a", encoding="utf-8") as f:
            f.write(name + "\n")


def probe(path):
    try:
        out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                                      stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        return float(json.loads(out)["format"].get("duration") or 0)
    except Exception:
        return 0.0


def trans_dir(v):
    d = os.path.join(v["folder"], "转写")
    if os.path.isdir(d):
        for n in sorted(os.listdir(d)):
            if n.startswith(v["stem"] + "-") and os.path.isfile(os.path.join(d, n, "原始结果.json")):
                return os.path.join(d, n)
    return None


def old_trans_dir(v):
    """以前已经转写过的同名视频（只在设置了 NOTES_OLD_TRANSCRIPTS 时才找）。"""
    if not OLD_TRANS or not os.path.isdir(OLD_TRANS): return None
    for root, dirs, files in os.walk(OLD_TRANS):
        if root[len(OLD_TRANS):].count(os.sep) > 2: dirs[:] = []; continue
        if os.path.basename(root).startswith(v["stem"] + "-") and "原始结果.json" in files:
            return root
    return None


MARKS_NAME = "核对.json"


def read_marks(bd):
    """看图时做的标记：{文件名: "ok" | "drop"}。只是记号，图片文件不动。"""
    try:
        with open(os.path.join(bd, MARKS_NAME), encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def set_mark(i, name, mark):
    with LOCK:
        v = STATE["videos"].get(i)
        if not v or not v["board"]["done"]: return False
        bd = v["board"]["dir"]; m = read_marks(bd)
        if mark in ("ok", "drop"): m[name] = mark
        else: m.pop(name, None)
        with open(os.path.join(bd, MARKS_NAME), "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
        refresh_video(v); bump()
    threading.Thread(target=maybe_timeline, args=(i,), daemon=True).start()
    return True


def read_segs(v):
    """转写稿里带时间的句子：[[秒, 文字], …]。"""
    td = v["trans"]["dir"]; out = []
    p = os.path.join(td or "", "带时间戳原文.md")
    if not td or not os.path.isfile(p): return out
    with open(p, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"\[(\d+):(\d\d):(\d\d)\]\s*(.*)", line.strip())
            if m and m.group(4):
                out.append([int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)), m.group(4)])
    return out


def clean_audio(folder):
    """转写时会在「转写/视频名-xxxx/」里留下一份提取出来的音频（audio.wav，每节课几百 MB）。
    转写结果已经保存好的，这份音频就没用了，默认删掉；还没转写完的不动（续传要用）。"""
    if not SETTINGS.get("clean_audio", True): return 0
    root = os.path.join(folder, "转写"); freed = 0
    if not os.path.isdir(root): return 0
    for n in os.listdir(root):
        d = os.path.join(root, n)
        if not os.path.isfile(os.path.join(d, "原始结果.json")): continue
        for a in ("audio.wav", "audio.partial.wav"):
            f = os.path.join(d, a)
            try:
                if os.path.isfile(f):
                    size = os.path.getsize(f); os.remove(f); freed += size
            except OSError:
                pass
    if freed: log("清理了转写留下的临时音频：%s，%.1f GB" % (os.path.basename(folder), freed / 1e9))
    return freed


def refresh_video(v):
    """读出这个视频已有的结果。"""
    bd = os.path.join(v["folder"], "板书", v["stem"])
    b = dict(done=False, boards=0, slides=0, dir=bd, timeline=os.path.isfile(os.path.join(bd, "时间轴.md")), review=0)
    idx = os.path.join(bd, "index.json")
    if os.path.isfile(idx):
        try:
            with open(idx, encoding="utf-8") as f: m = json.load(f)
            mk = read_marks(bd)
            bs = [x for x in m.get("boards", []) if mk.get(x["file"]) != "drop"]
            b.update(done=True, boards=len(bs), slides=sum(1 for x in m.get("slides", []) if mk.get(x["file"]) != "drop"),
                     review=sum(1 for x in bs if x.get("visible") is not None and x["visible"] < 0.85 and x["file"] not in mk))
        except Exception:
            pass
    v["board"] = b
    td = trans_dir(v)
    v["trans"] = dict(done=bool(td) or in_log(v["name"], os.path.join(v["folder"], "已转写文件.txt")), dir=td)
    stem_json = os.path.join(v["folder"], v["stem"] + ".区域.json")
    v["regions"] = "video" if os.path.isfile(stem_json) else ("folder" if os.path.isfile(os.path.join(v["folder"], "区域设置.json")) else None)
    v["note"] = note_state(v)


def scan_folder(folder):
    folder = apath(folder)
    names = sorted(n for n in os.listdir(folder) if n.lower().endswith(VIDEO_EXT) and not n.startswith("."))
    for n in names:
        p = os.path.join(folder, n); i = vid_id(p)
        v = STATE["videos"].get(i)
        try: size = os.path.getsize(p)
        except OSError: size = 0
        if v is None:
            v = STATE["videos"][i] = dict(id=i, path=p, name=n, stem=os.path.splitext(n)[0], folder=folder, size=size, dur=0.0)
            threading.Thread(target=_fill_dur, args=(i,), daemon=True).start()
        elif v["size"] != size:                         # 文件还在拷贝，或者被换过：重新读时长和缩略图
            v["size"] = size; THUMBS.pop(i, None); DIMS.pop(p, None)
            threading.Thread(target=_fill_dur, args=(i,), daemon=True).start()
        refresh_video(v)
    for i in [i for i, v in STATE["videos"].items() if v["folder"] == folder and v["name"] not in names]:
        del STATE["videos"][i]
    return len(names)


def _folder_sig(folder):
    out = []
    for n in sorted(os.listdir(folder)):
        if n.lower().endswith(VIDEO_EXT) and not n.startswith("."):
            try: out.append((n, os.path.getsize(os.path.join(folder, n))))
            except OSError: pass
    return out


def watcher():
    """每隔几秒看一眼文件夹：有新视频、视频被删、或者别处（比如批量脚本）做出了新结果，列表自动更新。"""
    sigs = {}; k = 0
    while True:
        time.sleep(4); k += 1
        for f in list(STATE["folders"]):
            try:
                sig = _folder_sig(f)
            except OSError:
                continue                                 # 文件夹暂时读不到（比如移动硬盘拔了）：保持原样
            with LOCK:
                if f not in STATE["folders"]: continue
                if sigs.get(f) is not None and sigs[f] != sig:
                    scan_folder(f); bump()
                sigs[f] = sig
        if k % 4 == 0:
            with LOCK:
                for v in list(STATE["videos"].values()):
                    old = json.dumps([v.get("board"), v.get("trans"), v.get("regions")], sort_keys=True, ensure_ascii=False)
                    try: refresh_video(v)
                    except Exception: continue
                    if json.dumps([v["board"], v["trans"], v["regions"]], sort_keys=True, ensure_ascii=False) != old: bump()


def notify(title, text):
    """全部做完时发一条系统通知（macOS）。"""
    if not IS_MAC: return
    q = lambda x: x.replace("\\", "").replace('"', "'")
    try:
        subprocess.Popen(["osascript", "-e", f'display notification "{q(text)}" with title "{q(title)}" sound name "Glass"'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _fill_dur(i):
    v = STATE["videos"].get(i)
    if not v: return
    d = probe(v["path"])
    with LOCK:
        if i in STATE["videos"]: STATE["videos"][i]["dur"] = d; bump()


def add_path(path):
    path = path.strip().strip("'\"")
    path = apath(path if IS_WIN else path.replace("\\ ", " "))
    if os.path.isfile(path): path = os.path.dirname(path)
    if not os.path.isdir(path): return "找不到该文件夹：" + path
    with LOCK:
        n = scan_folder(path)
        if n == 0: return "此文件夹中没有视频文件。"
        if path not in STATE["folders"]: STATE["folders"].append(path)
        SETTINGS["folders"] = list(STATE["folders"]); save_settings(); bump()
    threading.Thread(target=clean_audio, args=(path,), daemon=True).start()
    return None


def pick_folder():
    """弹出系统的选择文件夹对话框。"""
    if not IS_MAC: return choose("folder", "选择存放课程录像的文件夹")
    try:
        r = subprocess.run(["osascript", "-e", 'POSIX path of (choose folder with prompt "选择放课程录像的文件夹")'],
                           capture_output=True, text=True, timeout=600)
        return r.stdout.strip() or None
    except Exception:
        return None


def read_key_file(path):
    """从百炼控制台下载的 csv 里读出 key（有一行 apiKey,sk-…）。读不出来返回 None。"""
    try:
        with open(path, encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                if len(row) >= 2 and row[0].strip().lower() == "apikey" and row[1].strip():
                    return row[1].strip()
    except Exception:
        pass
    return None


def find_key():
    """API Key：界面不会自己去找。来源只有：设置页里选的 csv 文件（只记路径，不记内容）>
    环境变量 DASHSCOPE_API_KEY。返回 (key, 来源)。"""
    f = SETTINGS.get("key_file")
    if f:
        k = read_key_file(f)
        if k: return k, os.path.basename(f)
    if os.environ.get("DASHSCOPE_API_KEY"): return os.environ["DASHSCOPE_API_KEY"], "环境变量"
    return None, None


def pick_key_file():
    if not IS_MAC: return choose("file", "选择百炼控制台下载的 apiKey csv 文件", [("csv 文件", "*.csv")])
    try:
        r = subprocess.run(["osascript", "-e", 'POSIX path of (choose file with prompt "选择百炼控制台下载的 apiKey csv 文件")'],
                           capture_output=True, text=True, timeout=600)
        return r.stdout.strip() or None
    except Exception:
        return None


def set_key_file(path):
    """记住 csv 文件的位置（只记路径）。path 为空就是不再使用文件。"""
    if not path:
        with LOCK: SETTINGS.pop("key_file", None); save_settings(); bump()
        return None
    path = os.path.abspath(os.path.expanduser(path.strip()))
    if not os.path.isfile(path): return "找不到这个文件。"
    if not read_key_file(path): return "这个文件里没有找到 apiKey 那一行（应该有一行 apiKey,sk-…）。"
    with LOCK: SETTINGS["key_file"] = path; save_settings(); bump()
    return None


# ------------------------------------------------------------------ 转写的提示词（课程背景）和热词
def _hot_path(folder):
    return os.path.join(folder, "hotwords.txt")


def get_prompt(folder):
    c = SETTINGS["contexts"].get(folder)
    if c is None:
        p = os.path.join(folder, "context.txt")
        c = open(p, encoding="utf-8-sig").read().strip().replace("\n", " ") if os.path.isfile(p) else ""
    hot = ""
    if os.path.isfile(_hot_path(folder)):
        with open(_hot_path(folder), encoding="utf-8-sig") as f: hot = f.read().strip()
    return dict(ok=True, context=c, hotwords=hot)


def set_prompt(folder, context, hotwords):
    """课程背景记在界面设置里；热词写进视频文件夹的 hotwords.txt（命令行方式读的也是它），每行一个。"""
    if folder not in STATE["folders"]: return "找不到该文件夹。"
    words = [w.strip() for w in str(hotwords or "").replace("，", "\n").replace(",", "\n").splitlines() if w.strip()]
    words = list(dict.fromkeys(words))
    if len(words) > 2000: return "热词太多了，最多 2000 个。"
    with LOCK:
        SETTINGS["contexts"][folder] = str(context or "").strip().replace("\n", " ")[:300]; save_settings()
        if words or os.path.isfile(_hot_path(folder)):          # 本来没有这个文件、现在也没填，就不新建
            with open(_hot_path(folder), "w", encoding="utf-8") as f: f.write("\n".join(words) + ("\n" if words else ""))
        bump()
    return None


# ------------------------------------------------------------------ 任务
def new_job(vid, kind, **kw):
    if CM.busy: raise RuntimeError("正在安装组件，请完成后再开始任务。")
    kw.setdefault("title", "")
    j = dict(id=uuid.uuid4().hex[:10], vid=vid, kind=kind, status="queued", progress=0.0, msg="排队中",
             created=time.time(), started=None, ended=None, **kw)
    STATE["jobs"][j["id"]] = j; STATE["order"].append(j["id"]); bump()
    return j


def active(vid, kind):
    return any(j["vid"] == vid and j["kind"] == kind and j["status"] in ("queued", "running") for j in STATE["jobs"].values())


def plan(ids, do_board, do_trans, redo):
    """点「开始」之后先算出要做什么。转写要等确认，所以先只返回清单。"""
    board, trans, reuse, skipped = [], [], [], 0
    with LOCK:
        for i in ids:
            v = STATE["videos"].get(i)
            if not v: continue
            refresh_video(v)
            if do_board and not active(i, "board"):
                if redo or not v["board"]["done"]: board.append(i)
                else: skipped += 1
            if do_trans and not active(i, "trans"):
                if v["trans"]["done"]: skipped += 1
                elif old_trans_dir(v): reuse.append(i)
                else: trans.append(i)
    return dict(board=board, trans=trans, reuse=reuse, skipped=skipped)


def scheduler():
    batch_from = None
    while True:
        time.sleep(0.25)
        with LOCK:
            livej = [j for j in STATE["jobs"].values() if j["status"] in ("queued", "running")]
            if livej and batch_from is None:
                batch_from = min(j["created"] for j in livej)
            elif not livej and batch_from is not None:
                js = [j for j in STATE["jobs"].values() if j["created"] >= batch_from]
                ok = sum(1 for j in js if j["status"] == "done"); bad = sum(1 for j in js if j["status"] == "failed")
                batch_from = None
                if ok or bad:
                    notify("芝麻听课", f"全部做完了：完成 {ok} 项" + (f"，失败 {bad} 项" if bad else ""))
            run_b = sum(1 for j in STATE["jobs"].values() if j["kind"] == "board" and j["status"] == "running")
            run_t = sum(1 for j in STATE["jobs"].values() if j["kind"] == "trans" and j["status"] == "running")
            run_d = sum(1 for j in STATE["jobs"].values() if j["kind"] == "dl" and j["status"] == "running")
            run_n = sum(1 for j in STATE["jobs"].values() if j["kind"] == "note" and j["status"] == "running")
            for jid in STATE["order"]:
                j = STATE["jobs"][jid]
                if j["status"] != "queued": continue
                if j["kind"] == "board" and run_b < SETTINGS["parallel"]:
                    run_b += 1; _launch(j, run_board)
                elif j["kind"] == "trans" and run_t < 2:
                    run_t += 1; _launch(j, run_trans)
                elif j["kind"] == "dl" and run_d < 1:                # 回放一次下一节（脚本自己有一把锁）
                    run_d += 1; _launch(j, run_dl)
                elif j["kind"] == "note":                            # 生成讲义一次做一讲（要编译同一个 main.tex）
                    ready = note_ready(j)                            # 和板书、转写一起提交的：等这个视频的那两步做完
                    if ready is None:
                        if j["msg"] != NOTE_WAITING: j["msg"] = NOTE_WAITING; bump()
                    elif not ready:
                        j["status"] = "failed"; j["msg"] = "板书或转写未完成，未生成笔记"; j["ended"] = time.time(); bump()
                    elif run_n < 1:
                        run_n += 1; _launch(j, run_note)
                    elif j["msg"] == NOTE_WAITING:
                        j["msg"] = "排队中"; bump()


def _launch(j, fn):
    j["status"] = "running"; j["started"] = time.time(); j["msg"] = "准备中"; bump()
    threading.Thread(target=_guard, args=(j, fn), daemon=True).start()


def _guard(j, fn):
    try:
        ok, msg = fn(j)
    except Exception as e:
        ok, msg = False, "出错：" + str(e)
    with LOCK:
        PROCS.pop(j["id"], None)
        if j["status"] != "canceled":
            j["status"] = "done" if ok else "failed"; j["msg"] = msg
            if ok: j["progress"] = 1.0
        j["ended"] = time.time()
        v = STATE["videos"].get(j["vid"])
        if v: refresh_video(v)
        bump()
    if ok and j["kind"] not in ("dl", "note"): maybe_timeline(j["vid"])


def _set(j, progress=None, msg=None):
    with LOCK:
        if progress is not None: j["progress"] = max(j["progress"], min(0.99, progress))
        if msg is not None: j["msg"] = msg
        bump()


def _popen(j, cmd, logf, env=None):
    e = dict(os.environ); e["PYTHONUNBUFFERED"] = "1"; e["PYTHONIOENCODING"] = "utf-8"
    if env: e.update(env)
    log = open(logf, "a", encoding="utf-8")
    log.write("\n===== 本次运行：%s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S")); log.flush()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=e,
                         text=True, encoding="utf-8", errors="replace", bufsize=1)
    with LOCK: PROCS[j["id"]] = p
    return p, log


def run_board(j):
    v = STATE["videos"][j["vid"]]
    root = os.path.join(v["folder"], "板书"); d = os.path.join(root, v["stem"]); logf = os.path.join(root, v["stem"] + "_日志.txt")
    os.makedirs(root, exist_ok=True)
    if j.get("redo") and os.path.isfile(os.path.join(d, "index.json")):
        bak = d + "_旧版_" + time.strftime("%m%d_%H%M%S")
        os.rename(d, bak)
        if os.path.isfile(logf): os.rename(logf, bak + "_日志.txt")
    os.makedirs(d, exist_ok=True)
    p, log = _popen(j, PYX + [os.path.join(TOOL, "board_capture.py"), v["path"], "-o", d], logf, {"BOARD_PROGRESS": "1"})
    last = ""
    for line in p.stdout:
        line = line.rstrip("\n")
        if line.startswith("@进度"):
            try:
                _, t, dur = line.split(); _set(j, 0.04 + 0.93 * float(t) / max(1.0, float(dur)), "逐帧分析")
            except Exception:
                pass
            continue
        log.write(line + "\n"); log.flush()
        if line.strip(): last = line.strip()
        if line.startswith("[1/3]"): _set(j, 0.01, "扫描视频，定位黑板")
        elif line.startswith("[2/3]"): _set(j, 0.04, "逐帧分析")
        elif line.startswith("[3/3]"): _set(j, 0.98, "去重并导出图片")
    rc = p.wait(); log.close()
    if j["status"] == "canceled": return False, "已取消"
    if rc == 0:
        add_log(v["name"], os.path.join(v["folder"], "已截板书文件.txt"))
        m = re.search(r"完成：(\d+) 张板书，(\d+) 张幻灯片", last)
        return True, (f"{m.group(1)} 张板书，{m.group(2)} 张幻灯片" if m else "完成")
    return False, last[-120:] or "失败（详见日志）"


def run_trans(j):
    v = STATE["videos"][j["vid"]]
    key, _ = find_key()
    if not key: return False, "没有 API Key"
    root = os.path.join(v["folder"], "转写"); os.makedirs(root, exist_ok=True)
    logf = os.path.join(root, v["stem"] + "_日志.txt")
    ctxf = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    ctxf.write(j.get("context") or ""); ctxf.close()
    cmd = PYX + [TRANSCRIBE, v["path"], "--output-dir", root, "--context-file", ctxf.name]
    hot = os.path.join(v["folder"], "hotwords.txt")
    if os.path.isfile(hot): cmd += ["--hotwords-file", hot]
    p, log = _popen(j, cmd, logf, {"DASHSCOPE_API_KEY": key})
    last = ""; polls = 0
    for line in p.stdout:
        line = line.rstrip("\n"); log.write(line + "\n"); log.flush()
        if line.strip(): last = line.strip()
        if "生成 16 kHz" in line: _set(j, 0.05, "提取音频")
        elif "正在上传" in line: _set(j, 0.15, "上传音频")
        elif "提交转写任务" in line: _set(j, 0.35, "提交任务")
        elif "先查询已保存的任务" in line: _set(j, 0.4, "查询此前提交的任务")
        elif "状态：" in line:
            polls += 1; _set(j, 0.4 + 0.55 * (1 - 0.92 ** polls), "云端转写中")
        elif "已有结果" in line or line.startswith("完成"): _set(j, 0.98, "保存结果")
    rc = p.wait(); log.close()
    try: os.unlink(ctxf.name)
    except Exception: pass
    if j["status"] == "canceled": return False, "已取消（已提交的云端任务仍会继续，可能计费）"
    if rc == 0:
        add_log(v["name"], os.path.join(v["folder"], "已转写文件.txt"))
        clean_audio(v["folder"])
        return True, "完成"
    if "UNKNOWN" in last: last = "云端查不到之前提交的任务（可能已过期）。可用「批量处理.sh --重建失效任务」处理。"
    return False, last[-160:] or "失败（详见日志）"


def maybe_timeline(i):
    """板书和转写都有了，就生成 / 更新时间轴。"""
    try:
        with LOCK:
            v = STATE["videos"].get(i)
            if not v: return
            refresh_video(v)
            bd, td = v["board"], v["trans"]["dir"]
            if not (bd["done"] and td): return
            tr = os.path.join(td, "带时间戳原文.md"); out = os.path.join(bd["dir"], "时间轴.md")
            if not os.path.isfile(tr): return
            idx = os.path.join(bd["dir"], "index.json")
            mk = os.path.join(bd["dir"], MARKS_NAME)
            newest = max(os.path.getmtime(idx), os.path.getmtime(tr), os.path.getmtime(mk) if os.path.isfile(mk) else 0)
            if os.path.isfile(out) and os.path.getmtime(out) >= newest: return
        import make_timeline
        make_timeline.build(bd["dir"], tr)
        with LOCK:
            refresh_video(v); bump()
    except Exception:
        pass


def cancel(jid=None):
    with LOCK:
        for j in STATE["jobs"].values():
            if (jid is None or j["id"] == jid) and j["status"] in ("queued", "running"):
                was = j["status"]; j["status"] = "canceled"; j["msg"] = "已取消"; j["ended"] = time.time()
                p = PROCS.get(j["id"])
                if was == "running" and p and p.poll() is None:
                    try:
                        if j["kind"] == "dl":            # 让下载脚本自己收尾（保留续传进度、清掉临时密钥），拖太久再强行结束
                            if CANCEL_BY_FILE:           # Windows 上没有可靠的办法给没有控制台的子进程发中断信号：写一个标记文件，下载脚本看到就停
                                open(_cancel_file(j["id"]), "w").close()
                            else:
                                p.send_signal(signal.SIGINT)
                            threading.Thread(target=_kill_later, args=(p, 20), daemon=True).start()
                        else:
                            p.terminate()
                    except Exception: pass
        bump()


CANCEL_BY_FILE = IS_WIN or os.environ.get("NOTES_CANCEL_BY_FILE") == "1"


def _cancel_file(jid):
    return os.path.join(tempfile.gettempdir(), "zhima-cancel-%s-%d" % (jid, os.getpid()))


def _kill_later(p, seconds):
    try:
        p.wait(timeout=seconds)
    except Exception:
        try:
            if IS_WIN: subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, timeout=15)      # 连同它启动的 ffmpeg 一起结束
        except Exception: pass
        try: p.terminate()
        except Exception: pass


def clear_finished():
    with LOCK:
        for jid in [k for k, j in STATE["jobs"].items() if j["status"] in ("done", "failed", "canceled")]:
            del STATE["jobs"][jid]; STATE["order"].remove(jid)
        bump()


THUMB_SEM = threading.Semaphore(2)

def thumb(i):
    if i in THUMBS: return THUMBS[i]
    with THUMB_SEM:
        return _thumb(i)

def _thumb(i):
    if i in THUMBS: return THUMBS[i]
    v = STATE["videos"].get(i)
    if not v: return b""
    t = max(5.0, (v.get("dur") or 600) * 0.12)
    try:
        data = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{t:.1f}", "-i", v["path"], "-frames:v", "1",
                               "-vf", "scale=320:-2", "-q:v", "5", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                              stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).stdout
    except Exception:
        data = b""
    if data: THUMBS[i] = data
    return data


def open_file(path):
    """用系统默认的程序打开一个文件。"""
    try:
        if IS_WIN: os.startfile(os.path.normpath(path))
        else: subprocess.Popen(["open" if IS_MAC else "xdg-open", path])
        return True
    except Exception:
        return False


def reveal(path):
    if not path or not os.path.exists(path): return False
    try:
        if IS_MAC: subprocess.Popen(["open", "-R", path] if os.path.isfile(path) else ["open", path])
        elif IS_WIN:
            if os.path.isfile(path): subprocess.Popen('explorer /select,"%s"' % os.path.normpath(path))
            else: os.startfile(os.path.normpath(path))
        else: subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])
        return True
    except Exception:
        return False


def public_state():
    with LOCK:
        key, src = find_key()
        vids = []
        for f in STATE["folders"]:
            vs = sorted((v for v in STATE["videos"].values() if v["folder"] == f), key=lambda v: v["name"])
            vids += [dict(id=v["id"], name=v["name"], stem=v["stem"], folder=v["folder"], dur=v["dur"], size=v["size"],
                          board={k: v["board"][k] for k in ("done", "boards", "slides", "timeline", "review")},
                          trans=dict(done=v["trans"]["done"], has=bool(v["trans"]["dir"])), regions=v["regions"], note=v.get("note") or dict(done=False, lec=0, pdf=False)) for v in vs]
        ctx = {}
        for f in STATE["folders"]:
            c = SETTINGS["contexts"].get(f)
            if c is None:
                p = os.path.join(f, "context.txt")
                c = open(p, encoding="utf-8-sig").read().strip().replace("\n", " ") if os.path.isfile(p) else ""
            ctx[f] = c
        return dict(version=STATE["version"], folders=list(STATE["folders"]), videos=vids,
                    jobs=[{k: j[k] for k in ("id", "vid", "kind", "status", "progress", "msg", "created", "started", "ended", "title")}
                          for j in (STATE["jobs"][i] for i in STATE["order"])],
                    key=dict(ok=bool(key), source=src, file=os.path.basename(SETTINGS.get("key_file") or "")), notes=notes_cfg(), parallel=SETTINGS["parallel"], clean_audio=bool(SETTINGS.get("clean_audio", True)), contexts=ctx, mac=True, win=IS_WIN, replay=CAN_REPLAY,
                    components_ready=not bool(CM.missing(("security", "ffmpeg"))), now=time.time())


# ------------------------------------------------------------------ HTTP
# Settings must start before optional image packages have been downloaded.
class _RegionPicker:
    def __getattr__(self, name):
        import importlib
        return getattr(importlib.import_module("region_picker"), name)
rp = _RegionPicker()

PICKER_PATCH = "const EMBED=false;"


DIMS = {}            # 路径 -> (宽, 高, 时长)，读过一次就记住


def _ensure_all(xs):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(4) as ex: list(ex.map(_ensure_dims, xs))


def _ensure_dims(x):
    if x["w"]: return
    if x["path"] in DIMS:
        x["w"], x["h"], x["dur"] = DIMS[x["path"]]; return
    try:
        x["w"], x["h"], d = rp.probe(x["path"])
        if d: x["dur"] = d
    except Exception as e:
        log("读不了视频信息：%s（%s）" % (x["name"], e))
        x["w"], x["h"] = 1920, 1080
    if not x["dur"]: x["dur"] = 7200
    DIMS[x["path"]] = (x["w"], x["h"], x["dur"])


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def picker_page():
    page = rp.PAGE
    assert PICKER_PATCH in page
    return page.replace(PICKER_PATCH, "const EMBED=true;setInterval(()=>fetch('/app/ping').catch(()=>{}),20000);")


SEEN = [time.time()]            # 最近一次有页面来请求的时间


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)): body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(body)

    def _file(self, path):
        if not os.path.isfile(path): return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or path.endswith(".md"): ctype = (ctype if not path.endswith(".md") else "text/plain") + "; charset=utf-8"
        with open(path, "rb") as f: data = f.read()
        self._send(200, data, ctype)

    def _video(self, path):
        """给浏览器放原视频用：支持从任意位置读（Range）。"""
        size = os.path.getsize(path); start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1)); end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.send_header("Content-Length", "0")
                return self.end_headers()
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "video/mp4")
        self.send_header("Accept-Ranges", "bytes"); self.send_header("Content-Length", str(end - start + 1))
        if code == 206: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start); left = end - start + 1
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk: break
                self.wfile.write(chunk); left -= len(chunk)

    def do_GET(self):
        t0 = time.time(); SEEN[0] = t0
        try:
            self._get()
        finally:
            dt = time.time() - t0
            if dt > 3 and not self.path.startswith(("/app/state", "/app/video", "/app/replay")): log("慢请求 %.1f 秒：%s" % (dt, unquote(self.path)[:120]))

    def _local(self):
        return self.headers.get("Host") in {"127.0.0.1:%d" % self.server.server_address[1], "localhost:%d" % self.server.server_address[1]}

    def _get(self):
        if not self._local(): return self._send(403, dict(ok=False, error="不允许此地址访问本地程序。"))
        u = urlparse(self.path); q = parse_qs(u.query)
        try:
            if u.path == "/":
                with open(os.path.join(TOOL, "app_ui.html"), encoding="utf-8") as f:
                    html = f.read().replace("__TEACHING_BRIDGE_TOKEN__", REPLAY_BRIDGE_TOKEN)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/app/components":
                self._send(200, CM.snapshot())
            elif u.path == "/app/state":
                # 长轮询：状态没变就最多等 8 秒再回，界面既灵敏又不空转
                since = int(q.get("since", ["-1"])[0]); t0 = time.time()
                while STATE["version"] == since and time.time() - t0 < 8: time.sleep(0.05)
                SEEN[0] = time.time()
                self._send(200, public_state())
            elif u.path == "/app/thumb":
                self._send(200, thumb(q["id"][0]), "image/jpeg")
            elif u.path.startswith("/view/"):
                parts = unquote(u.path[6:]).split("/", 1)
                v = STATE["videos"].get(parts[0])
                rel = parts[1] if len(parts) > 1 and parts[1] else "index.html"
                base = os.path.realpath(v["board"]["dir"]) if v else None
                full = os.path.realpath(os.path.join(base, rel)) if base else ""
                if not base or not full.startswith(base + os.sep): return self._send(404, b"", "text/plain")
                self._file(full)
            elif u.path == "/app/text":
                v = STATE["videos"].get(q["id"][0]); what = q.get("what", ["timeline"])[0]
                p = os.path.join(v["board"]["dir"], "时间轴.md") if what == "timeline" else os.path.join(v["trans"]["dir"] or "", "带时间戳原文.md")
                self._file(p)
            elif u.path == "/app/marks":
                v = STATE["videos"].get(q["id"][0])
                self._send(200, read_marks(v["board"]["dir"]) if v else {})
            elif u.path == "/app/segs":
                v = STATE["videos"].get(q["id"][0])
                self._send(200, read_segs(v) if v else [])
            elif u.path == "/app/video":
                v = STATE["videos"].get(q["id"][0])
                if not v: return self._send(404, b"", "text/plain")
                self._video(v["path"])
            elif u.path == "/app/prompt":
                f = q["folder"][0]
                self._send(200, get_prompt(f) if f in STATE["folders"] else dict(ok=False))
            elif u.path == "/app/notes/plan":
                self._send(200, notes_plan([x for x in q.get("ids", [""])[0].split(",") if x]))
            elif u.path == "/api/try":
                self._send(200, try_state(q.get("id", [""])[0]))
            elif u.path == "/app/ping":
                self._send(200, dict(app="zhima", tool=TOOL))
            elif u.path == "/app/doc":
                name = os.path.basename(q.get("name", [""])[0])
                self._file(os.path.join(TOOL, "说明", name + ".md"))
            elif u.path == "/app/replay/auth":
                self._send(200, teaching.session_status())
            elif u.path == "/app/replay/courses":
                self._send(200, replay_courses(q.get("refresh", ["0"])[0] == "1"))
            elif u.path == "/app/replay/lessons":
                self._send(200, replay_lessons(int(q["c"][0]), q.get("refresh", ["0"])[0] == "1"))
            elif u.path.startswith("/try/"):
                parts = unquote(u.path[5:]).split("/", 1)
                base = os.path.realpath(os.path.join(TRY.get("dir") or "", "out")) if TRY.get("id") == parts[0] and TRY.get("dir") else None
                full = os.path.realpath(os.path.join(base, parts[1])) if base and len(parts) > 1 else ""
                if not base or not full.startswith(base + os.sep): return self._send(404, b"", "text/plain")
                self._file(full)
            elif u.path == "/picker":
                error = CM.missing(("ffmpeg", "vision"))
                if error: return self._send(200, ("<p>" + error + "</p>").encode("utf-8"), "text/html; charset=utf-8")
                f = q["folder"][0]
                vs = sorted((v for v in STATE["videos"].values() if v["folder"] == f), key=lambda v: v["name"])
                first = q.get("id", [None])[0]
                if first: vs.sort(key=lambda v: v["id"] != first)
                # 先用已知的信息立刻把页面打开；分辨率在第一次要用时再读（一个视频一次）
                rp.VIDEOS[:] = [dict(path=v["path"], name=v["name"], w=0, h=0, dur=v.get("dur") or 0) for v in vs]
                rp.CACHE.clear(); try_stop()
                threading.Thread(target=_ensure_all, args=(list(rp.VIDEOS),), daemon=True).start()
                self._send(200, picker_page().encode("utf-8"), "text/html; charset=utf-8")
            elif u.path in ("/api/videos", "/api/frame", "/api/settings"):
                if u.path == "/api/videos":
                    _ensure_all(list(rp.VIDEOS))
                else:
                    k = int(q.get("v", ["0"])[0])
                    if 0 <= k < len(rp.VIDEOS): _ensure_dims(rp.VIDEOS[k])
                rp.Handler.do_GET(self)
            else:
                self._send(404, dict(error="not found"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try: self._send(500, dict(error=str(e)))
            except Exception: pass

    def do_POST(self):
        SEEN[0] = time.time()
        if not self._local(): return self._send(403, dict(ok=False, error="不允许此地址访问本地程序。"))
        if self.path in ("/app/replay/session", "/app/replay/login", "/app/replay/login/finish", "/app/replay/login/cancel", "/app/replay/logout", "/app/components/install", "/app/components/cancel", "/app/components/refresh"):
            if not secrets.compare_digest(self.headers.get("X-Notes-Replay-Token", "").encode("utf-8"), REPLAY_BRIDGE_TOKEN.encode("utf-8")):
                return self._send(403, dict(ok=False, error="页面已失效，请重新打开芝麻听课。"))
            try: length = int(self.headers.get("Content-Length", 0))
            except ValueError: length = -1
            if not 0 <= length <= 262144: return self._send(400, dict(ok=False, error="登录数据格式不正确。"))
        n = int(self.headers.get("Content-Length", 0)); raw = self.rfile.read(n) if n else b"{}"
        try:
            if self.path == "/api/save":
                r = rp.save(json.loads(raw.decode("utf-8")))
                with LOCK:
                    for v in STATE["videos"].values(): refresh_video(v)
                    bump()
                return self._send(200, r)
            b = json.loads(raw.decode("utf-8") or "{}")
            if self.path == "/app/components/refresh":
                CM.refresh(); return self._send(200, dict(ok=True))
            if self.path == "/app/components/cancel":
                return self._send(200, dict(ok=CM.cancel(b.get("group"))))
            if self.path == "/app/components/install":
                with LOCK:
                    if any(j["status"] in ("queued", "running") for j in STATE["jobs"].values()) or TRY.get("status") == "running":
                        return self._send(200, dict(ok=False, error="请等当前任务完成后再安装组件。"))
                    try:
                        started = CM.start_many(b["groups"]) if "groups" in b else CM.start(str(b.get("group") or ""))
                    except ValueError as e: return self._send(200, dict(ok=False, error=str(e)))
                return self._send(200, dict(ok=True, started=started))
            if self.path == "/api/try":
                return self._send(200, try_start(b))
            if self.path == "/api/try_stop":
                try_stop(); return self._send(200, dict(ok=True))
            if self.path == "/app/replay/folder":
                path = b.get("path") or (pick_folder() if b.get("pick") else None)
                if not path: return self._send(200, dict(ok=False, canceled=True))
                return self._send(200, replay_set_folder(int(b["c"]), path))
            if self.path == "/app/replay/start":
                return self._send(200, replay_start(int(b["c"]), b.get("lessons") or []))
            if self.path == "/app/replay/retry":
                return self._send(200, dict(ok=replay_retry(b.get("job"))))
            if self.path == "/app/replay/session":
                return self._send(200, replay_session(b.get("cookies")))
            if self.path == "/app/replay/login":
                return self._send(200, replay_login(self.server.server_address[1]))
            if self.path == "/app/replay/login/finish":
                return self._send(200, replay_login_finish())
            if self.path == "/app/replay/login/cancel":
                login_browser_close(); return self._send(200, dict(ok=True))
            if self.path == "/app/replay/logout":
                return self._send(200, replay_logout(self.server.server_address[1]))
            if self.path == "/app/keyfile":
                path = None if b.get("clear") else (b.get("path") or (pick_key_file() if b.get("pick") else None))
                if not path and not b.get("clear"): return self._send(200, dict(ok=False, canceled=True))
                err = set_key_file(path)
                return self._send(200, dict(ok=not err, error=err))
            if self.path == "/app/prompt":
                err = set_prompt(b.get("folder"), b.get("context"), b.get("hotwords"))
                return self._send(200, dict(ok=not err, error=err))
            if self.path == "/app/notes/config":
                if b.get("pick") in ("key", "prompt"):            # 网页界面：由这边弹出选择窗口
                    p = choose("file", "选择包含密钥的文件" if b["pick"] == "key" else "选择提示词文件（Markdown 或纯文本）")
                    if not p: return self._send(200, dict(ok=False, canceled=True))
                    b = {"key_path" if b["pick"] == "key" else "prompt_path": p}
                err = notes_set_config(b)
                return self._send(200, dict(ok=not err, error=err))
            if self.path == "/app/notes/start":
                r = notes_start(b.get("items") or [])
                return self._send(200, r)
            if self.path == "/app/materials/import":
                paths = b.get("paths") or []
                if b.get("pick"):
                    paths = choose("files", "选择课件等课程材料", [("课程材料", " ".join("*" + e for e in MATERIAL_EXT))])
                    if not paths: return self._send(200, dict(ok=False, canceled=True))
                return self._send(200, import_materials(b.get("folder"), paths))
            if self.path == "/app/mark":
                return self._send(200, dict(ok=set_mark(b.get("id"), str(b.get("file") or ""), b.get("mark"))))
            if self.path == "/app/add":
                path = b.get("path") or (pick_folder() if b.get("pick") else None)
                if not path: return self._send(200, dict(ok=False, canceled=True))
                err = add_path(path)
                self._send(200, dict(ok=not err, error=err))
            elif self.path == "/app/remove":
                with LOCK:
                    f = b["folder"]
                    if any(j["status"] in ("queued", "running") and (STATE["videos"].get(j["vid"], {}).get("folder") == f or j.get("folder") == f)
                           for j in STATE["jobs"].values()):
                        return self._send(200, dict(ok=False, error="此文件夹中仍有任务在进行。"))
                    if f in STATE["folders"]: STATE["folders"].remove(f)
                    for i in [i for i, v in STATE["videos"].items() if v["folder"] == f]: del STATE["videos"][i]
                    SETTINGS["folders"] = list(STATE["folders"]); save_settings(); bump()
                self._send(200, dict(ok=True))
            elif self.path == "/app/rescan":
                with LOCK:
                    for f in list(STATE["folders"]):
                        if os.path.isdir(f): scan_folder(f)
                    bump()
                self._send(200, dict(ok=True))
            elif self.path == "/app/plan":
                needed = ["ffmpeg"]
                if b.get("board"): needed.append("vision")
                if b.get("trans"): needed.append("security")
                error = CM.missing(needed)
                if error: return self._send(200, dict(ok=False, error=error, component_missing=True))
                self._send(200, plan(b.get("videos", []), b.get("board"), b.get("trans"), b.get("redo")))
            elif self.path == "/app/start":
                needed = ["ffmpeg"]
                if b.get("board"): needed.append("vision")
                if b.get("trans"): needed.append("security")
                error = CM.missing(needed)
                if error: return self._send(200, dict(ok=False, error=error, component_missing=True))
                p = plan(b.get("videos", []), b.get("board"), b.get("trans"), b.get("redo"))
                if p["trans"] and not b.get("confirm_trans"): p["trans"] = []        # 转写必须明确确认过
                if p["trans"] and not find_key()[0]: return self._send(200, dict(ok=False, error="尚未设置 API Key。"))
                if b.get("context_folder") is not None:
                    with LOCK:
                        SETTINGS["contexts"].update(b.get("context_folder") or {}); save_settings()
                with LOCK:
                    commons = {i: (b.get("context_folder") or {}).get(STATE["videos"][i]["folder"], "") for i in p["trans"]}
                # 每个视频的背景 = 所在文件夹的提示词（不再有单节主题）
                start_grouped(p, commons, {}, b.get("redo"))
                self._send(200, dict(ok=True, plan=p))
            elif self.path == "/app/cancel":
                cancel(b.get("job")); self._send(200, dict(ok=True))
            elif self.path == "/app/clear":
                clear_finished(); self._send(200, dict(ok=True))
            elif self.path == "/app/open":
                v = STATE["videos"].get(b.get("id")); what = b.get("what")
                target = b.get("folder") if what == "folder" and b.get("folder") else None
                if v:
                    target = {"video": v["path"], "board": v["board"]["dir"], "trans": v["trans"]["dir"],
                              "timeline": os.path.join(v["board"]["dir"], "时间轴.md"),
                              "log": os.path.join(v["folder"], "板书" if b.get("kind") != "trans" else "转写", v["stem"] + "_日志.txt")}.get(what, v["folder"])
                if what == "noteprompt":                          # 用默认的编辑器打开正在用的提示词
                    return self._send(200, dict(ok=open_file(notes_prompt_file())))
                if v and what == "notepdf":                       # 讲义：直接用默认应用打开 PDF；没编译出来就在访达里显示讲义文件夹
                    pdf = os.path.join(notes_dir(v["folder"]), "main.pdf")
                    if os.path.isfile(pdf):
                        return self._send(200, dict(ok=open_file(pdf)))
                    target = notes_dir(v["folder"])
                elif v and what == "notelog":
                    target = os.path.join(notes_dir(v["folder"]), "整理说明", "lec%02d_日志.txt" % (v.get("note") or {}).get("lec", 0))
                elif what == "materials" and b.get("folder"):
                    target = os.path.join(b["folder"], MATERIALS_DIR)
                self._send(200, dict(ok=reveal(target)))
            elif self.path == "/app/settings":
                with LOCK:
                    if "parallel" in b: SETTINGS["parallel"] = int(max(1, min(4, b["parallel"])))
                    if "clean_audio" in b:
                        SETTINGS["clean_audio"] = bool(b["clean_audio"])
                        if SETTINGS["clean_audio"]:
                            for f in list(STATE["folders"]): threading.Thread(target=clean_audio, args=(f,), daemon=True).start()
                    save_settings(); bump()
                self._send(200, dict(ok=True))
            else:
                self._send(404, dict(error="not found"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try: self._send(500, dict(error=str(e)))
            except Exception: pass


# ------------------------------------------------------------------ 生成讲义（LaTeX 笔记）和课程材料
NOTES_DIR, MATERIALS_DIR = "讲义", "课程材料"
MATERIAL_EXT = (".pdf", ".pptx", ".txt", ".md", ".tex")


def notes_dir(folder):
    return os.path.join(folder, NOTES_DIR)


def read_lecs(folder):
    """讲义/讲次.json：哪个视频是第几讲。"""
    try:
        with open(os.path.join(notes_dir(folder), "讲次.json"), encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def note_state(v):
    n = read_lecs(v["folder"]).get(v["name"]) or 0
    nd = notes_dir(v["folder"])
    return dict(done=bool(n) and os.path.isfile(os.path.join(nd, "chapters", "lec%02d.tex" % n)), lec=n, pdf=os.path.isfile(os.path.join(nd, "main.pdf")))


def notes_cfg():
    """给界面看的接口设置：不含密钥本身。"""
    c = SETTINGS.get("notes") or {}
    f = c.get("key_file") or ""
    has_key = (bool(f) and os.path.isfile(f)) or bool(os.environ.get("OPENAI_API_KEY"))
    pf = notes_prompt_file()
    return dict(base_url=c.get("base_url") or "", model=c.get("model") or "", file=os.path.basename(f),
                ok=bool(c.get("base_url") and c.get("model") and has_key),
                prompt=os.path.basename(pf), prompt_custom=pf != DEFAULT_PROMPT)


DEFAULT_PROMPT = os.path.join(TOOL, "笔记模板", "整理提示词_App版.md")


def notes_prompt_file():
    """正在用的提示词文件：用户在设置里选的（文件还在的话），否则是自带的那份。"""
    f = (SETTINGS.get("notes") or {}).get("prompt_file") or ""
    return f if f and os.path.isfile(f) else DEFAULT_PROMPT


def notes_set_config(b):
    c = dict(SETTINGS.get("notes") or {})
    if "base_url" in b: c["base_url"] = str(b["base_url"] or "").strip().rstrip("/")
    if "model" in b: c["model"] = str(b["model"] or "").strip()
    if b.get("clear_key"): c.pop("key_file", None)
    if b.get("clear_prompt"): c.pop("prompt_file", None)
    if b.get("prompt_path"):
        path = os.path.abspath(os.path.expanduser(str(b["prompt_path"]).strip()))
        if not os.path.isfile(path): return "找不到这个文件。"
        import make_notes
        try:
            with open(path, encoding="utf-8") as f: text = f.read()
        except Exception:
            return "这个文件读不了（要是 UTF-8 编码的文本文件）。"
        if not all(m in text for m in make_notes.MARKS):         # 没有这四行，程序拆不出讲义和整理说明
            return "该提示词缺少「输出格式」一节要求的标记行（%%%% BEGIN TEX 等四行）。可从内置提示词中复制该节。"
        c["prompt_file"] = path
    if b.get("key_path"):
        path = os.path.abspath(os.path.expanduser(str(b["key_path"]).strip()))
        if not os.path.isfile(path): return "找不到这个文件。"
        import make_notes
        try:
            if not make_notes.read_key(path): return "未能从该文件中读取密钥（文件中应包含 sk-… 形式的密钥）。"
        except Exception:
            return "这个文件读不了。"
        c["key_file"] = path                                  # 只记位置，不记内容
    if c.get("base_url") and not re.match(r"https?://", c["base_url"]): return "接口地址要以 http:// 或 https:// 开头，例如 https://api.openai.com/v1"
    with LOCK: SETTINGS["notes"] = c; save_settings(); bump()
    return None


def list_materials(folder):
    d = os.path.join(folder, MATERIALS_DIR)
    return sorted(n for n in os.listdir(d) if n.lower().endswith(MATERIAL_EXT) and not n.startswith(".")) if os.path.isdir(d) else []


def import_materials(folder, paths):
    """把选中的课件等文件拷进「课程材料」文件夹（没有就新建）。原文件不动；同名的不覆盖。"""
    if folder not in STATE["folders"]: return dict(ok=False, error="找不到该文件夹。")
    d = os.path.join(folder, MATERIALS_DIR); os.makedirs(d, exist_ok=True)
    added, skipped, bad = 0, 0, 0
    for p in paths:
        p = os.path.abspath(os.path.expanduser(str(p)))
        if not os.path.isfile(p) or not p.lower().endswith(MATERIAL_EXT): bad += 1; continue
        dst = os.path.join(d, os.path.basename(p))
        if os.path.exists(dst): skipped += 1; continue
        shutil.copy2(p, dst); added += 1
    with LOCK: bump()
    return dict(ok=True, added=added, skipped=skipped, bad=bad, folder=d)


def guess_materials(v, files, lec):
    """这节课对应哪些课件（可以是几份，也可以没有）：
    文件名里带这节课日期的（10-27、1027、10.27、10月27日 这类写法），或者写明了讲次且和这一讲对得上的
    （第3讲、第03讲、lec3、lec03、lecture3、L03）。猜不到就一份都不选，由用户自己勾。"""
    keys = set()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", v["stem"])
    if m:
        mm, dd = m.group(2), m.group(3)
        keys = {mm + "-" + dd, mm + dd, mm + "." + dd, mm + "_" + dd, "%d.%d" % (int(mm), int(dd)), "%d月%d日" % (int(mm), int(dd))}
    num = re.compile(r"(?:第\s*0*%d\s*[讲章次课]|(?:lec|lecture|lect|L)[\s_\-]*0*%d)(?!\d)" % (lec, lec), re.I)
    out = []
    for f in files:
        stem = os.path.splitext(f)[0]
        if any(k in stem for k in keys) or num.search(stem): out.append(f)
    return out


NOTE_WAITING = "等待板书和转写完成"


def note_ready(j):
    """这一讲的笔记能不能开始：None = 板书或转写还在做，再等；False = 那两步没做成，做不了；True = 可以开始。"""
    v = STATE["videos"].get(j["vid"])
    if not v: return False
    if active(v["id"], "board") or active(v["id"], "trans"): return None
    refresh_video(v)
    td = v["trans"]["dir"]
    return bool(v["board"]["done"] and td and os.path.isfile(os.path.join(td, "带时间戳原文.md")))


def notes_plan(ids):
    """点了「生成 LaTeX 笔记」之后先算清楚：哪些视频能做、是第几讲、要发多少内容。"""
    import make_notes
    items, skipped = [], 0
    with LOCK:
        vs = [STATE["videos"][i] for i in ids if i in STATE["videos"]]
        for v in vs: refresh_video(v)
    for v in vs:
        td = v["trans"]["dir"]; tr = os.path.join(td or "", "带时间戳原文.md")
        have = bool(v["board"]["done"] and td and os.path.isfile(tr))
        # 还没有板书或转写稿、但这两步已经在队列里的：也可以一起提交，等它们做完再生成
        coming = (v["board"]["done"] or active(v["id"], "board")) and (bool(td) or active(v["id"], "trans"))
        if not (have or coming) or active(v["id"], "note"): skipped += 1; continue
        folder_videos = sorted(x["name"] for x in STATE["videos"].values() if x["folder"] == v["folder"])
        lec = read_lecs(v["folder"]).get(v["name"]) or (folder_videos.index(v["name"]) + 1)        # 默认按日期先后编号
        chars = images = 0
        if have and (active(v["id"], "board") or active(v["id"], "trans")): have = False       # 正在重做：以做完之后的结果为准
        if have:
            try:
                timeline, imgs = make_notes.load_materials(v["board"]["dir"], tr); chars, images = len(timeline), len(imgs)
            except Exception:
                skipped += 1; continue
        files = list_materials(v["folder"])
        items.append(dict(id=v["id"], name=v["name"], stem=v["stem"], folder=v["folder"], lec=lec, chars=chars, images=images, pending=not have,
                          exists=v["note"]["done"], materials=files, selected=guess_materials(v, files, lec)))
    return dict(ok=True, items=items, skipped=skipped, cfg=notes_cfg())


def notes_start(items):
    needed = ["security"]
    if any(str(name).lower().endswith(".pdf") for item in items for name in (item.get("selected") or [])): needed.append("pdf")
    error = CM.missing(needed)
    if error: return dict(ok=False, error=error, component_missing=True)
    if not notes_cfg()["ok"]: return dict(ok=False, error="尚未完成生成笔记的接口设置。")
    n = 0
    with LOCK:
        for it in items:
            v = STATE["videos"].get(it.get("id"))
            if not v or active(v["id"], "note"): continue
            try: lec = int(it.get("lec") or 0)
            except (TypeError, ValueError): lec = 0
            if not 1 <= lec <= 99: continue
            nd = notes_dir(v["folder"]); os.makedirs(nd, exist_ok=True)
            m = read_lecs(v["folder"]); m[v["name"]] = lec
            with open(os.path.join(nd, "讲次.json"), "w", encoding="utf-8") as f: json.dump(m, f, ensure_ascii=False, indent=1)
            have = list_materials(v["folder"])
            mats = [str(x) for x in (it.get("selected") or []) if str(x) in have]         # 可以是几份，也可以一份都没有
            new_job(v["id"], "note", lec=lec, materials=mats)
            n += 1
        bump()
    return dict(ok=True, count=n)


def run_note(j):
    """生成一讲讲义：调用 make_notes.py，读它的进度。"""
    v = STATE["videos"][j["vid"]]; c = SETTINGS.get("notes") or {}
    with LOCK: refresh_video(v)                      # 板书、转写可能是刚做完的
    nd = notes_dir(v["folder"]); os.makedirs(os.path.join(nd, "整理说明"), exist_ok=True)
    m = re.match(r"^(.*?)[_ ](\d{4}-\d{2}-\d{2})[_ ]?(.*)$", v["stem"])
    prev = os.path.join(nd, "chapters", "lec%02d.tex" % (j["lec"] - 1))
    cmd = PYX + [os.path.join(TOOL, "make_notes.py"), "--board-dir", v["board"]["dir"], "--transcript", os.path.join(v["trans"]["dir"] or "", "带时间戳原文.md"),
           "--out", nd, "--lec", str(j["lec"]), "--course", (m.group(1) if m else v["stem"]), "--date", (m.group(2) if m else ""), "--session", (m.group(3) if m else ""),
           "--context", (SETTINGS["contexts"].get(v["folder"]) or ""), "--base-url", c.get("base_url") or "", "--model", c.get("model") or ""]
    if c.get("key_file"): cmd += ["--key-file", c["key_file"]]
    cmd += ["--prompt", notes_prompt_file()]
    for name in j.get("materials") or []: cmd += ["--material", os.path.join(v["folder"], MATERIALS_DIR, name)]
    if os.path.isfile(prev) and c.get("send_prev"): cmd += ["--prev", prev]
    p, log_ = _popen(j, cmd, os.path.join(nd, "整理说明", "lec%02d_日志.txt" % j["lec"]))
    result = err = None; _set(j, 0.03, "已提交，等待模型返回")
    for line in p.stdout:
        line = line.rstrip("\n")
        try:
            if line.startswith("@进度 "):
                n = json.loads(line[4:]).get("chars", 0); _set(j, 0.05 + 0.8 * (1 - 0.9997 ** n), "已生成 %d 字" % n); continue
            if line.startswith("@结果 "): result = json.loads(line[4:]); log_.write(line + "\n"); continue
            if line.startswith("@错误 "): err = json.loads(line[4:]); log_.write(line + "\n"); continue
        except ValueError:
            pass
        log_.write(line + "\n"); log_.flush()
    p.wait(); log_.close()
    if j["status"] == "canceled": return False, "已取消（已发送至模型的请求仍可能计费）"
    if result and result.get("status") == "done":
        if not result.get("compiled"): return False, "讲义已保存，但编译未通过：" + (result.get("compile_error") or "")[:300]
        return True, "第 %d 讲" % j["lec"]
    return False, (err or {}).get("msg") or "生成失败（详见日志）"


# ------------------------------------------------------------------ 从北大教学网下载回放
REPLAY = dict(courses=None, lessons={})          # 查到的课程；每门课查到的课次
REPLAY_LOCK = threading.Lock()


def _replay_env():
    e = dict(os.environ); e["PYTHONUNBUFFERED"] = "1"; e["PYTHONIOENCODING"] = "utf-8"
    return e


def replay_call(what, payload=None, timeout=180):
    """跑一次 replay_job.py（查课程 / 查课次），返回 (数据, 错误)。错误是 dict(kind, msg)。"""
    try:
        r = subprocess.run(PYX + [os.path.join(TOOL, "replay_job.py"), what], input=json.dumps(payload or {}, ensure_ascii=False),
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=_replay_env())
    except subprocess.TimeoutExpired:
        return None, dict(kind="other", msg="等待超时，请检查网络后重试。")
    except Exception as e:
        return None, dict(kind="other", msg="无法启动下载脚本：%s" % e)
    data = err = None
    for line in r.stdout.splitlines():
        try:
            if line.startswith("@json "): data = json.loads(line[6:])
            elif line.startswith("@错误 "): err = json.loads(line[4:])
        except ValueError:
            pass
    if err: return None, err
    if data is None: return None, dict(kind="other", msg="下载脚本未返回结果。" + (r.stderr.strip().splitlines() or [""])[-1][:200])
    return data, None


def _norm_name(x):
    """文件名归一化后再比较：日期补零，去掉空格和标点。"""
    x = re.sub(r"(\d{4})-(\d{1,2})-(\d{1,2})", lambda m: "%04d%02d%02d" % (int(m[1]), int(m[2]), int(m[3])), str(x))
    return re.sub(r"[\W_]+", "", x).casefold()


def replay_have(lessons, folder):
    """这门课的每一节，在文件夹里是不是已经有了。"""
    names = set()
    if folder and os.path.isdir(folder):
        for n in os.listdir(folder):
            if n.lower().endswith(VIDEO_EXT) and not n.startswith("."): names.add(_norm_name(os.path.splitext(n)[0]))
    return [any(_norm_name(n) in names for n in l["names"]) for l in lessons]


def replay_guess_folder(course):
    """这门课以前存在哪：记住的 > 已添加的文件夹里，视频名以课程名开头的那个。"""
    cf = SETTINGS.get("course_folders", {}); raw = course.get("raw") or {}
    old = " · ".join(str(raw.get(k) or "") for k in ("course_name", "course_teacher", "course_term")).strip(" ·")      # 早先的标签写法（教师为空时中间多一个分隔符）
    f = cf.get(course["label"]) or cf.get(old)
    if f and os.path.isdir(f): return f
    key = _norm_name(course["name"])
    if key:
        for f in STATE["folders"]:
            vs = [v for v in STATE["videos"].values() if v["folder"] == f]
            if vs and sum(1 for v in vs if _norm_name(v["stem"]).startswith(key)) * 2 >= len(vs): return f
    return None


def replay_courses(refresh=False):
    with REPLAY_LOCK:
        if REPLAY["courses"] is None or refresh:
            data, err = replay_call("courses")
            if err: return dict(ok=False, error=err)
            REPLAY["courses"] = data; REPLAY["lessons"] = {}
        return dict(ok=True, courses=[dict(i=i, label=c["label"], name=c.get("name") or "", teacher=str((c.get("raw") or {}).get("course_teacher") or "").strip(),
                                           term=str((c.get("raw") or {}).get("course_term") or "").strip())
                                      for i, c in enumerate(REPLAY["courses"])])


def replay_lessons(ci, refresh=False):
    with REPLAY_LOCK:
        cs = REPLAY["courses"] or []
        if not 0 <= ci < len(cs): return dict(ok=False, error=dict(kind="other", msg="课程列表已更新，请重新打开。"))
        c = cs[ci]
        if ci not in REPLAY["lessons"] or refresh:
            data, err = replay_call("lessons", c["raw"])
            if err: return dict(ok=False, error=err)
            REPLAY["lessons"][ci] = data
        ls = REPLAY["lessons"][ci]
    with LOCK:
        folder = replay_guess_folder(c)
        queued = {j["dl_key"]: j for j in STATE["jobs"].values() if j["kind"] == "dl" and j["status"] in ("queued", "running")}        # 在下载队列里的课次
    have = replay_have(ls, folder)
    return dict(ok=True, label=c["label"], folder=folder,
                lessons=[dict(i=i, title=l["title"], ended=l["ended"], have=have[i], queued=(c["raw"]["course_id"], str(l["raw"]["id"])) in queued,
                              running=queued.get((c["raw"]["course_id"], str(l["raw"]["id"])), {}).get("status") == "running", job=queued.get((c["raw"]["course_id"], str(l["raw"]["id"])), {}).get("id"))
                         for i, l in enumerate(ls)])


def replay_set_folder(ci, path):
    path = os.path.abspath(os.path.expanduser(path.strip()))
    if not os.path.isdir(path): return dict(ok=False, error="找不到该文件夹：" + path)
    with REPLAY_LOCK:
        cs = REPLAY["courses"] or []
        if not 0 <= ci < len(cs): return dict(ok=False, error="课程列表已更新，请重新读取。")
        c = cs[ci]; ls = REPLAY["lessons"].get(ci)
    if c is None or ls is None: return dict(ok=False, error="课程列表已更新，请重新打开。")
    with LOCK:
        SETTINGS.setdefault("course_folders", {})[c["label"]] = path; save_settings()
    return dict(ok=True, folder=path, have=replay_have(ls, path))


def replay_start(ci, idxs):
    error = CM.missing(("security", "ffmpeg"))
    if error: return dict(ok=False, error=error, component_missing=True)
    with REPLAY_LOCK:
        cs = REPLAY["courses"] or []; ls = REPLAY["lessons"].get(ci)
        if not 0 <= ci < len(cs) or ls is None: return dict(ok=False, error="课程列表已更新，请重新打开。")
        c = cs[ci]
    with LOCK:
        folder = replay_guess_folder(c)
        if not folder: return dict(ok=False, error="请先选择保存位置。")
        have = replay_have(ls, folder); n = 0
        for i in idxs:
            if not (isinstance(i, int) and 0 <= i < len(ls)) or have[i] or not ls[i]["ended"]: continue
            key = (c["raw"]["course_id"], str(ls[i]["raw"]["id"]))
            if any(j["kind"] == "dl" and j.get("dl_key") == key and j["status"] in ("queued", "running") for j in STATE["jobs"].values()): continue
            new_job(None, "dl", title=c["name"] + " · " + ls[i]["title"], folder=folder, dl_key=key,
                    payload=dict(course=c["raw"], lesson=ls[i]["raw"], out=folder))
            n += 1
        SETTINGS.setdefault("course_folders", {})[c["label"]] = folder; save_settings(); bump()
    return dict(ok=True, count=n, folder=folder)


def run_dl(j):
    """下载一节回放：进度文字来自下载脚本，这里只负责读出来显示。"""
    logf = os.path.join(j["folder"], "回放下载_日志.txt")
    cf = _cancel_file(j["id"])
    try: os.remove(cf)
    except OSError: pass
    p = subprocess.Popen(PYX + [os.path.join(TOOL, "replay_job.py"), "download"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=dict(_replay_env(), NOTES_CANCEL_FILE=cf), text=True, encoding="utf-8", errors="replace", bufsize=1)
    with LOCK: PROCS[j["id"]] = p
    try:
        p.stdin.write(json.dumps(j["payload"], ensure_ascii=False)); p.stdin.close()
    except Exception:
        pass
    result = err = None
    with open(logf, "a", encoding="utf-8") as log_:
        log_.write("\n===== %s：%s =====\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), j["title"]))
        for line in p.stdout:
            line = line.rstrip("\n")
            if line.startswith("@结果 ") or line.startswith("@错误 "):
                try:
                    if line[1] == "结": result = json.loads(line[4:])
                    else: err = json.loads(line[4:])
                except ValueError:
                    pass
                continue
            log_.write(line + "\n"); log_.flush()
            m = re.search(r"整节缓存总进度：(\d+)/(\d+) 个分片", line)
            if m:
                a, b = int(m.group(1)), max(1, int(m.group(2)))
                r = re.search(r"预计剩余 (约 \d+ (?:分钟|秒))", line)
                _set(j, 0.03 + 0.9 * a / b, "下载中 %d%%" % round(100 * a / b) + ("，还剩" + r.group(1) if r else ""))
                continue
            m = re.search(r"视频下载总进度：([\d.]+)%", line)
            if m: _set(j, 0.03 + 0.9 * float(m.group(1)) / 100, "下载中 %d%%" % round(float(m.group(1)))); continue
            if "开始下载：" in line: _set(j, 0.02, "开始下载")
            elif "正在校验并导出" in line: _set(j, 0.95, "合并成视频文件")
            elif "下载重试" in line: _set(j, None, "网络不稳定，正在重试")
            elif "尝试同一课次的其他入口" in line: _set(j, None, "尝试其他入口")
    p.wait()
    try: os.remove(cf)
    except OSError: pass
    if j["status"] == "canceled": return False, "已取消，下载进度会保留"
    if result and result.get("status") in ("done", "skipped"):
        folder = j["folder"]
        with LOCK:
            try:
                scan_folder(folder)
                if folder not in STATE["folders"]:
                    STATE["folders"].append(folder); SETTINGS["folders"] = list(STATE["folders"]); save_settings()
            except Exception:
                pass
        return True, "下载完成" if result["status"] == "done" else "之前已经下载过"
    if result and result.get("status") == "unavailable": return False, "该课次暂无可下载的回放"
    return False, (err or {}).get("msg") or "下载未完成（详见文件夹中的 回放下载_日志.txt）"


def replay_retry(jid):
    if CM.missing(("security", "ffmpeg")): return False
    with LOCK:
        j = STATE["jobs"].get(jid)
        if not j or j["kind"] != "dl" or j["status"] in ("queued", "running"): return False
        new_job(None, "dl", title=j["title"], folder=j["folder"], dl_key=j["dl_key"], payload=j["payload"])
        del STATE["jobs"][jid]; STATE["order"].remove(jid); bump()
    return True


def replay_session(cookies):
    try:
        api = teaching.CourseAPI(cookies=cookies)
        courses = api.courses()       # 认证页面或未登录 Cookie 不能被误认作登录成功
        teaching.save_session(cookies)
        with REPLAY_LOCK:
            REPLAY["courses"] = [dict(label=teaching.course_label(c), name=c["course_name"], raw=c) for c in courses]
            REPLAY["lessons"] = {}
        with LOCK: bump()
        return dict(ok=True)
    except teaching.LoginAccessError as e:
        return dict(ok=False, error=dict(kind="login", msg=str(e)))
    except teaching.ReplayError as e:
        return dict(ok=False, error=dict(kind="replay", msg=str(e)))
    except Exception:
        return dict(ok=False, error=dict(kind="other", msg="无法验证教学网登录，请检查网络后重试。"))


# ---- 登录窗口（没有原生登录窗口的系统，即 Windows）：用 Edge 打开北大官方认证页，一个独立的浏览器资料夹，
#      不读取密码输入框；用户点“完成登录”后，经浏览器的本机调试接口取回北大站点的会话，验证通过才保存。
def _test_mode():
    return os.environ.get("NOTES_TEACHING_TEST") == "1"


def login_browser_exe():
    p = os.environ.get("NOTES_LOGIN_BROWSER")
    if p: return p if os.path.isfile(p) else None
    if IS_WIN:
        for sub in (("Microsoft", "Edge", "Application", "msedge.exe"), ("Google", "Chrome", "Application", "chrome.exe")):
            for k in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"):
                exe = os.path.join(os.environ.get(k) or "", *sub)
                if os.path.isfile(exe): return exe
    return None


def login_profile():
    return os.path.join(str(teaching.SESSION_DIR), "browser")


def login_endpoint():
    """登录窗口的调试地址 (端口, 路径)；窗口已经不在了就返回 None。"""
    try:
        with open(os.path.join(login_profile(), "DevToolsActivePort"), encoding="utf-8") as f:
            lines = f.read().split()
        port, path = int(lines[0]), lines[1]
        if not path.startswith("/devtools/"): return None
        with NOPROXY.open("http://127.0.0.1:%d/json/version" % port, timeout=1.5) as r: r.read()
        return port, path
    except Exception:
        return None


def cdp(port, path, method, params=None, timeout=10):
    """向登录窗口的浏览器发一条调试命令并取回结果。这是一个只用标准库的极简 WebSocket 客户端。"""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        s.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, port, key)).encode("ascii"))
        buf = [b""]

        def need(n):
            while len(buf[0]) < n:
                chunk = s.recv(65536)
                if not chunk: raise OSError("连接已关闭")
                buf[0] += chunk
            out, buf[0] = buf[0][:n], buf[0][n:]
            return out

        while b"\r\n\r\n" not in buf[0]:
            chunk = s.recv(4096)
            if not chunk or len(buf[0]) > 65536: raise OSError("握手失败")
            buf[0] += chunk
        head, buf[0] = buf[0].split(b"\r\n\r\n", 1)
        if b" 101" not in head.split(b"\r\n", 1)[0]: raise OSError("握手失败")

        def send(op, data):
            n = len(data); mask = os.urandom(4)
            if n < 126: h = bytes([0x80 | op, 0x80 | n])
            elif n < 65536: h = bytes([0x80 | op, 0x80 | 126]) + struct.pack(">H", n)
            else: h = bytes([0x80 | op, 0x80 | 127]) + struct.pack(">Q", n)
            s.sendall(h + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

        send(1, json.dumps(dict(id=1, method=method, params=params or {})).encode("utf-8"))
        msg = b""
        while True:
            b0, b1 = need(2); op, n = b0 & 15, b1 & 127
            if n == 126: n = struct.unpack(">H", need(2))[0]
            elif n == 127: n = struct.unpack(">Q", need(8))[0]
            if n > 16 * 1024 * 1024: raise OSError("数据过大")
            mask = need(4) if b1 & 0x80 else None
            data = need(n)
            if mask: data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 8: raise OSError("连接已关闭")
            if op == 9: send(10, data); continue
            if op not in (0, 1, 2): continue
            msg += data
            if not b0 & 0x80: continue
            try: obj = json.loads(msg.decode("utf-8"))
            except ValueError: obj = {}
            msg = b""
            if obj.get("id") == 1:
                if "error" in obj: raise OSError("调试命令未成功")
                return obj.get("result") or {}
    finally:
        s.close()


def login_browser_open():
    if login_endpoint(): return dict(ok=True, finish=True)          # 登录窗口已经开着
    exe = login_browser_exe()
    if not exe: return dict(ok=False, error="未找到 Microsoft Edge 或 Chrome，无法打开教学网登录窗口。")
    prof = login_profile()
    url = teaching.LOGIN_URL
    if _test_mode() and os.environ.get("NOTES_TEACHING_COURSE_ROOT"):
        url = os.environ["NOTES_TEACHING_COURSE_ROOT"] + teaching.LOGIN_URL[len(teaching.COURSE_ROOT):]
    try:
        os.makedirs(prof, exist_ok=True)
        try: os.remove(os.path.join(prof, "DevToolsActivePort"))
        except OSError: pass
        subprocess.Popen([exe, "--user-data-dir=" + prof, "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check",
                          "--window-size=1000,760"] + (os.environ.get("NOTES_LOGIN_BROWSER_ARGS") or "").split() + ["--app=" + url],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        return dict(ok=False, error="无法打开教学网登录窗口。")
    for _ in range(60):
        if login_endpoint(): return dict(ok=True, finish=True)
        time.sleep(0.25)
    return dict(ok=False, error="教学网登录窗口未能打开，请重试。")


def login_browser_close():
    ep = login_endpoint()
    if not ep: return
    try: cdp(ep[0], ep[1], "Browser.close", timeout=3)
    except Exception: pass


def login_browser_clear():
    """退出登录：关掉登录窗口，并删除它的浏览器资料夹（里面有北大站点的登录状态）。"""
    login_browser_close()
    prof = login_profile()
    for _ in range(12):
        if not os.path.isdir(prof): break
        shutil.rmtree(prof, ignore_errors=True)
        if os.path.isdir(prof): time.sleep(0.25)                    # 浏览器刚退出时文件可能还被占用
    return dict(ok=True)


def replay_login_finish():
    ep = login_endpoint()
    if not ep: return dict(ok=False, error=dict(kind="other", msg="登录窗口已关闭，请重新点击“登录教学网”。"))
    try:
        cookies = cdp(ep[0], ep[1], "Storage.getCookies").get("cookies") or []
    except Exception:
        return dict(ok=False, error=dict(kind="other", msg="未能从登录窗口取得登录状态，请关闭该窗口后重试。"))
    rows = []
    for c in cookies:
        domain = str(c.get("domain") or "").lower(); host = domain.lstrip(".")
        if not (host == "pku.edu.cn" or host.endswith(".pku.edu.cn") or (_test_mode() and host in ("127.0.0.1", "localhost"))): continue
        e = c.get("expires")
        rows.append(dict(name=c.get("name"), value=c.get("value"), domain=domain, path=c.get("path") or "/", secure=bool(c.get("secure")),
                         expires=int(e) if isinstance(e, (int, float)) and e > 0 else None))        # 调试接口用 -1 表示“关闭浏览器即失效”
    r = replay_session(rows)
    if r.get("ok"): login_browser_close()
    elif (r.get("error") or {}).get("kind") == "login":
        r["error"]["msg"] = "尚未完成认证。请在登录窗口进入教学网后，再点击“完成登录”。"
    return r


def replay_login(port, clear=False):
    if not clear:
        error = CM.missing(("security",))
        if error: return dict(ok=False, error=error, component_missing=True)
    global LOGIN_HELPER
    if not IS_MAC or os.environ.get("NOTES_LOGIN_BROWSER"):
        return login_browser_clear() if clear else login_browser_open()
    if not clear and LOGIN_HELPER is not None and LOGIN_HELPER.poll() is None:
        return dict(ok=True)
    executable = os.environ.get("NOTES_APP_EXECUTABLE") or os.path.join(TOOL, "芝麻听课.app", "Contents", "MacOS", "CourseNotes")
    if not os.path.isfile(executable):
        return dict(ok=True) if clear else dict(ok=False, error="请先运行“构建App.command”，再通过应用登录教学网。")
    try:
        LOGIN_HELPER = subprocess.Popen([executable, "--teaching-logout" if clear else "--teaching-login"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        LOGIN_HELPER.communicate(input=json.dumps(dict(base="http://127.0.0.1:%d/" % port,
            token=REPLAY_BRIDGE_TOKEN)).encode("utf-8"), timeout=0.1)
    except subprocess.TimeoutExpired:
        return dict(ok=True)
    except Exception:
        return dict(ok=False, error="无法打开教学网登录窗口，请从原生应用登录。")
    return dict(ok=True)


def replay_logout(port=None):
    if LOGIN_HELPER is not None and LOGIN_HELPER.poll() is None:
        try: LOGIN_HELPER.terminate()
        except OSError: pass
    with LOCK:
        ids = [j["id"] for j in STATE["jobs"].values() if j["kind"] == "dl" and j["status"] in ("queued", "running")]
    for jid in ids: cancel(jid)
    teaching.clear_session()
    if port and (not _test_mode() or os.environ.get("NOTES_LOGIN_BROWSER")):
        replay_login(port, clear=True)
    with REPLAY_LOCK:
        REPLAY["courses"] = None; REPLAY["lessons"] = {}
    with LOCK: bump()
    return dict(ok=True)


# ------------------------------------------------------------------ 框选区域时试截一小段
TRY = {}


def try_stop():
    p = TRY.get("proc")
    if p and p.poll() is None:
        try: p.terminate()
        except Exception: pass
    d = TRY.get("dir")
    TRY.clear()
    if d and os.path.basename(d).startswith("课程笔记试截_"): shutil.rmtree(d, ignore_errors=True)


def try_start(b):
    error = CM.missing(("ffmpeg", "vision"))
    if error: return dict(ok=False, error=error, component_missing=True)
    """用页面上还没保存的框，从 t 秒起试截一小段，结果放在临时文件夹里。"""
    try_stop()
    vi = int(b["v"]); v = rp.VIDEOS[vi]; _ensure_dims(v)
    t0 = max(0.0, float(b.get("t", 0))); n = max(60.0, min(1200.0, float(b.get("len", 180))))
    t1 = min(v["dur"], t0 + n)
    if t1 - t0 < 30: t0 = max(0.0, t1 - n)
    d = tempfile.mkdtemp(prefix="课程笔记试截_"); out = os.path.join(d, "out"); os.makedirs(out)
    cmd = PYX + [os.path.join(TOOL, "board_capture.py"), v["path"], "-o", out, "--start", f"{t0:.0f}", "--end", f"{t1:.0f}"]
    layouts = rp.build_layouts(b.get("layouts") or [])
    if layouts:
        rf = os.path.join(d, "区域.json")
        with open(rf, "w", encoding="utf-8") as f: json.dump(dict(version=1, layouts=layouts), f, ensure_ascii=False)
        cmd += ["--regions", rf]
    else:
        cmd += ["--no-regions"]
    e = dict(os.environ); e.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", BOARD_PROGRESS="1")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=e,
                         text=True, encoding="utf-8", errors="replace", bufsize=1)
    tid = uuid.uuid4().hex[:8]
    TRY.update(id=tid, dir=d, proc=p, status="running", progress=0.0, msg="扫描视频", t0=t0, t1=t1, last="", manual=bool(layouts))
    threading.Thread(target=_try_watch, args=(tid, p, t0, t1), daemon=True).start()
    return dict(id=tid, t0=t0, t1=t1)


def _try_watch(tid, p, t0, t1):
    last = ""
    for line in p.stdout:
        line = line.strip()
        if TRY.get("id") != tid: continue
        if line.startswith("@进度"):
            try: TRY["progress"] = max(TRY["progress"], min(0.97, 0.1 + 0.87 * (float(line.split()[1]) - t0) / max(1.0, t1 - t0)))
            except Exception: pass
            TRY["msg"] = "逐帧分析"
        elif line:
            last = line
            if line.startswith("[2/3]"): TRY["progress"] = max(TRY["progress"], 0.1); TRY["msg"] = "逐帧分析"
            elif line.startswith("[3/3]"): TRY["progress"] = 0.98; TRY["msg"] = "导出图片"
    rc = p.wait()
    if TRY.get("id") != tid: return
    TRY["last"] = last
    TRY["status"] = "done" if rc == 0 else "failed"


def try_state(tid):
    if TRY.get("id") != tid: return dict(status="gone")
    r = dict(status=TRY["status"], progress=TRY["progress"], msg=TRY["msg"], t0=TRY["t0"], t1=TRY["t1"], manual=TRY["manual"])
    if TRY["status"] == "failed": r["error"] = TRY["last"][-200:] or "没有成功"
    if TRY["status"] == "done":
        try:
            with open(os.path.join(TRY["dir"], "out", "index.json"), encoding="utf-8") as f: m = json.load(f)
        except Exception:
            m = {}
        r["boards"] = [dict(file=x["file"], panel=x.get("panel", ""), t=x.get("t_half", x.get("t", 0))) for x in m.get("boards", [])]
        r["slides"] = [dict(file=x["file"], t=x.get("t", 0), source=x.get("source", "")) for x in m.get("slides", [])]
        r["roi"] = os.path.isfile(os.path.join(TRY["dir"], "out", "roi_preview.jpg"))
    return r


def start_grouped(p, commons, topics, redo):
    with LOCK:
        for i in p["reuse"]:
            v = STATE["videos"][i]; src = old_trans_dir(v)
            if src:
                dst = os.path.join(v["folder"], "转写", os.path.basename(src)); os.makedirs(dst, exist_ok=True)
                for n in ("完整原文.txt", "带时间戳原文.md", "课程字幕.srt", "课程字幕.vtt", "原始结果.json", "输入信息.json", "任务.json"):
                    if os.path.isfile(os.path.join(src, n)): shutil.copy2(os.path.join(src, n), os.path.join(dst, n))
                add_log(v["name"], os.path.join(v["folder"], "已转写文件.txt")); refresh_video(v)
        for i in p["board"]:
            new_job(i, "board", redo=bool(redo))
        for i in p["trans"]:
            c = (commons.get(i) or "").strip(); t = (topics.get(i) or "").strip()
            new_job(i, "trans", context=((c + " " + t).strip() if t else c)[:400])
        bump()
    for i in p["reuse"]: threading.Thread(target=maybe_timeline, args=(i,), daemon=True).start()


def serve(port=0):
    CM.refresh()
    load_settings()
    for f in list(SETTINGS.get("folders", [])):
        if os.path.isdir(f):
            try:
                if scan_folder(f) and f not in STATE["folders"]: STATE["folders"].append(f)      # 第一个端口被占、换端口再来一遍时不要重复加
            except Exception:
                pass
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=lambda: [clean_audio(f) for f in list(STATE["folders"])], daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"


def _follow_parent(pid):
    """由原生窗口启动时：窗口没了（包括异常退出），这边也跟着收尾退出，不留后台进程。"""
    while True:
        time.sleep(2)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            shutdown(); os._exit(0)
        except Exception:
            pass
        if os.getppid() != pid:
            shutdown(); os._exit(0)


def shutdown():
    CM.cancel()
    cancel(None); try_stop()


def running_instance():
    """已经有一个在运行（同一个文件夹里的）就不再起第二个：返回它的地址。"""
    import urllib.request
    for port in (8777, 8778, 8779):
        try:
            with NOPROXY.open("http://127.0.0.1:%d/app/ping" % port, timeout=0.6) as r:
                d = json.loads(r.read().decode("utf-8"))
            if d.get("app") == "zhima" and os.path.normcase(d.get("tool") or "") == os.path.normcase(TOOL): return "http://127.0.0.1:%d/" % port
        except Exception:
            continue
    return None


def open_window(url):
    """打开界面。Windows 上优先用 Edge 的独立窗口（没有地址栏和标签页，像一个普通程序），没有 Edge 就用默认浏览器。"""
    if IS_WIN:
        for k in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"):
            exe = os.path.join(os.environ.get(k) or "", "Microsoft", "Edge", "Application", "msedge.exe")
            if os.path.isfile(exe):
                try:
                    subprocess.Popen([exe, "--app=" + url, "--window-size=1240,820"]); return
                except Exception:
                    break
    import webbrowser
    webbrowser.open(url)


def quit_when_closed(idle=180):
    """没有控制台窗口时：界面窗口关掉、也没有任务在做，过几分钟就自己退出，不留后台进程。"""
    last = time.time()
    while True:
        time.sleep(5); now = time.time()
        if now - last > 30: SEEN[0] = now               # 电脑刚从睡眠中醒来：重新计时
        last = now
        with LOCK: busy = any(j["status"] in ("queued", "running") for j in STATE["jobs"].values())
        if busy or CM.busy or TRY.get("status") == "running": SEEN[0] = now; continue
        if now - SEEN[0] > idle:
            shutdown(); os._exit(0)


def main():
    if "--check-running" in sys.argv: sys.exit(0 if running_instance() else 1)
    if IS_WIN and not os.environ.get("NOTES_NO_WINDOW") and not os.environ.get("NOTES_PORT"):
        old = running_instance()
        if old: open_window(old + ("#settings" if os.environ.get("NOTES_START_PAGE") == "settings" else "")); return
    for a in sys.argv[1:]:
        if os.path.exists(a): SETTINGS.setdefault("_argv", []).append(a)
    srv = url = None
    signal.signal(signal.SIGTERM, lambda *a: (shutdown(), os._exit(0)))
    parent = int(os.environ.get("NOTES_PARENT") or 0)
    if parent: threading.Thread(target=_follow_parent, args=(parent,), daemon=True).start()
    ports = [int(x) for x in os.environ["NOTES_PORTS"].split(",")] if os.environ.get("NOTES_PORTS") else None
    for port in ports or ([int(os.environ["NOTES_PORT"])] if os.environ.get("NOTES_PORT") else [8777, 8778, 8779, 0]):
        try:
            srv, url = serve(port); break
        except OSError:
            continue
    for a in SETTINGS.pop("_argv", []): add_path(a)
    if not parent:                       # 从终端启动成功，说明这个 Python 和 PATH 是好用的：记下来给原生 App 用
        try:
            with open(os.path.join(TOOL, "启动环境.json"), "w", encoding="utf-8") as f:
                json.dump(dict(python=sys.executable, path=os.environ.get("PATH", "")), f, ensure_ascii=False, indent=1)
        except Exception:
            pass
    print("课程笔记工具已启动：", url, flush=True)
    if os.environ.get("NOTES_NO_WINDOW"):
        try:
            while True: time.sleep(3600)
        except KeyboardInterrupt:
            shutdown(); return
    open_window(url + ("#settings" if os.environ.get("NOTES_START_PAGE") == "settings" else ""))
    if os.environ.get("NOTES_AUTO_EXIT"): threading.Thread(target=quit_when_closed, daemon=True).start()
    print("已在浏览器里打开。如果没有自动打开，把上面的地址粘贴到浏览器里。", flush=True)
    print("用完后关掉这个终端窗口（或按 Ctrl+C）就是退出；正在进行的板书截图会中断。", flush=True)
    try:
        while True: time.sleep(3600)
    except KeyboardInterrupt:
        shutdown()


if __name__ == "__main__":
    main()
