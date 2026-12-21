#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""芥子听课 · 图形界面

可用 python3 app.py 在浏览器中打开，界面服务只在本机运行。
"""
import secrets
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import app_paths
import pku_teaching as teaching
import haoxue_session
import csv, json, mimetypes, os, re, shutil, signal, subprocess, sys, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote
import base64, socket, struct, urllib.request

TOOL = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOL)
import component_tls
component_tls.enable()
from component_manager import Components, ROOT as COMPONENT_ROOT
os.environ["NOTES_TOOL_DIR"] = TOOL
CM = Components()
import slide_times
import transcribe
import video_results as results
VIDEO_EXT = results.VIDEO_EXT
DATA = app_paths.settings_dir(TOOL)
if DATA != TOOL: os.makedirs(DATA, exist_ok=True)
SETTINGS_FILE = os.path.join(DATA, "界面设置.json")
OLD_TRANS = os.environ.get("NOTES_OLD_TRANSCRIPTS", "")     # 可选：以前转写结果所在的文件夹（里面是「视频名-xxxx/原始结果.json」），有同名视频时直接复制、不再上传
IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
PY = sys.executable or "python3"
if IS_WIN:
    # 没有控制台窗口（pythonw）时没有标准输出：写到日志文件里，出了问题有处可查
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = open(os.path.join(DATA, "界面日志.txt"), "a", encoding="utf-8", buffering=1)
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
PARALLEL_LIMIT = 2
SETTINGS = dict(folders=[], parallel=PARALLEL_LIMIT, contexts={}, course_folders={},
                ask_drop=True, ask_trans=True, fast=False, preset=True, ask_board=True)
REPLAY_BRIDGE_TOKEN = os.environ.get("NOTES_REPLAY_BRIDGE_TOKEN") or secrets.token_urlsafe(32)
REPLAY_AUTH_REVISION = 0
PROCS = {}                      # job id -> Popen
THUMBS = {}


SEEN = [time.time()]
INSTANCE = hashlib.sha256(os.path.normcase(TOOL).encode()).hexdigest()[:16]
PORT_FILE = Path(DATA) / ("port-" + INSTANCE)
DEFAULT_PORTS = (8777, 8778, 8779)


def work_thread(fn, *args):
    thread = threading.Thread(target=fn, args=args, daemon=True)
    thread.start()
    return thread


def bump():
    STATE["version"] += 1


def load_settings():
    # 仅迁移旧版的本机设置，不把旧版笔记配置带到新目录。
    source = Path(SETTINGS_FILE)
    if not source.exists(): source = Path(TOOL) / "界面设置.json"
    try:
        saved = json.loads(source.read_text(encoding="utf-8-sig"))
        for k in (*SETTINGS, "key_file", "replay_source", "replay_script"):
            if k not in saved or k.startswith("_"): continue
            if k == "folders":
                if isinstance(saved[k], list): SETTINGS[k] = [f for f in saved[k] if isinstance(f, str)]
            elif k in ("contexts", "course_folders"):
                if isinstance(saved[k], dict): SETTINGS[k] = {a:b for a,b in saved[k].items() if isinstance(b,str)}
            elif k in ("key_file", "replay_source", "replay_script"):
                if isinstance(saved[k], str): SETTINGS[k] = saved[k]
            elif k == "parallel" or isinstance(saved[k], bool): SETTINGS[k] = saved[k]
    except (OSError, ValueError, TypeError):
        pass
    SETTINGS["folders"] = list(dict.fromkeys(apath(f) for f in SETTINGS["folders"] if f))
    SETTINGS["contexts"] = {apath(k): v for k,v in SETTINGS["contexts"].items() if k}
    SETTINGS["course_folders"] = {k: apath(v) for k,v in SETTINGS["course_folders"].items() if v}
    SETTINGS["parallel"] = saved_parallel(SETTINGS.get("parallel"))

def saved_parallel(value):
    try: return PARALLEL_LIMIT if int(value) > 1 else 1
    except (TypeError, ValueError, OverflowError): return 1



def board_opts(o=None):
    o = o if isinstance(o, dict) else {}
    return {k: bool(o.get(k, SETTINGS[k])) for k in ("fast", "preset")}


def board_args(o):
    return (["--fast"] if o["fast"] else []) + (["--preset"] if o["preset"] else []), {"NOTES_HEAT_GUARD": "0"}


def save_settings():
    target = Path(SETTINGS_FILE)
    tmp = target.with_suffix(".tmp-" + uuid.uuid4().hex)
    try:
        tmp.write_text(json.dumps({k:v for k,v in SETTINGS.items() if not k.startswith("_")}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


# ------------------------------------------------------------------ 视频与结果状态
def vid_id(path):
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


DURATION_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="duration")


def probe(path):
    try:
        out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                                      stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        return float(json.loads(out)["format"].get("duration") or 0)
    except Exception:
        return 0.0


def video_path(v):
    return Path(v["folder"]) / v["name"]


def trans_dir(v):
    path = video_path(v)
    return results.matching_dir(path, path.parent / "转写")


def old_trans_dir(v):
    """旧工具（lecture-transcriber）已经转写过的同名视频。"""
    return results.matching_dir(video_path(v), Path(OLD_TRANS), legacy=True) if OLD_TRANS else None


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
    work_thread(maybe_timeline, i)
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


def refresh_video(v):
    """读出这个视频已有的结果。"""
    bd = str(results.board_dir(video_path(v), v.get("siblings")))
    b = dict(done=False, boards=0, slides=0, dir=bd, timeline=False, review=0)
    idx = os.path.join(bd, "index.json")
    if os.path.isfile(idx):
        try:
            with open(idx, encoding="utf-8") as f: m = json.load(f)
            if not results.current_index(video_path(v), m): raise ValueError("索引不完整或录像已更换")
            mk = read_marks(bd)
            bs = [x for x in m.get("boards", []) if mk.get(x["file"]) != "drop"]
            b.update(done=True, timeline=os.path.isfile(os.path.join(bd, "时间轴.md")), boards=len(bs), slides=sum(1 for x in m.get("slides", []) if mk.get(x["file"]) != "drop"),
                     review=sum(1 for x in bs if x.get("visible") is not None and x["visible"] < 0.85 and x["file"] not in mk))
        except Exception:
            pass
    v["board"] = b
    td = trans_dir(v)
    done = bool(td and results.complete(td))
    v["trans"] = dict(done=done, dir=str(td) if td else None)
    stem_json = results.region_file(video_path(v), v.get("siblings"))
    v["regions"] = "video" if os.path.isfile(stem_json) else ("folder" if os.path.isfile(os.path.join(v["folder"], "区域设置.json")) else None)


def scan_folder(folder):
    folder = apath(folder)
    files = _folder_sig(folder)
    names = [item[0] for item in files]
    by_stem = {}
    for n in names:
        by_stem.setdefault(Path(n).stem.casefold(), []).append(n)
    for n, size, modified in files:
        p = apath(os.path.join(folder, n)); i = vid_id(p)
        v = STATE["videos"].get(i)
        if v is None or (v["size"], v.get("modified")) != (size, modified):
            THUMBS.pop(i, None); DIMS.pop(p, None)
            v = STATE["videos"][i] = dict(id=i, path=p, name=n, stem=os.path.splitext(n)[0],
                                        folder=folder, size=size, modified=modified, dur=0.0)
            DURATION_POOL.submit(_fill_dur, i)
        v["siblings"] = by_stem[v["stem"].casefold()]
        refresh_video(v)
    for i in [i for i, v in STATE["videos"].items() if v["folder"] == folder and v["name"] not in names]:
        DIMS.pop(STATE["videos"][i]["path"], None)
        THUMBS.pop(i, None)
        del STATE["videos"][i]
    return len(names)


def _folder_sig(folder):
    out = []
    with os.scandir(folder) as items:
        for item in items:
            if not item.name.lower().endswith(VIDEO_EXT) or item.name.startswith("."): continue
            try:
                if not item.is_file(): continue
                info = item.stat()
                out.append((item.name, info.st_size, info.st_mtime_ns))
            except OSError:
                continue
    return sorted(out)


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
                if sigs.get(f) != sig:
                    try: scan_folder(f)
                    except OSError: continue
                    bump()
                sigs[f] = sig
        if k % 4 == 0:
            with LOCK:
                for v in list(STATE["videos"].values()):
                    old = json.dumps([v.get("board"), v.get("trans"), v.get("regions")], sort_keys=True, ensure_ascii=False)
                    try: refresh_video(v)
                    except Exception: continue
                    if json.dumps([v["board"], v["trans"], v["regions"]], sort_keys=True, ensure_ascii=False) != old: bump()



def _fill_dur(i):
    v = STATE["videos"].get(i)
    if not v: return
    d = probe(v["path"])
    with LOCK:
        if STATE["videos"].get(i) is v: v["dur"] = d; bump()


def remember_folder(path):
    # 启动时其他目录可能尚未完成扫描，也可能在暂时离线的移动硬盘上。
    if path not in STATE["folders"]: STATE["folders"].append(path)
    if path not in SETTINGS["folders"]:
        SETTINGS["folders"].append(path)
        save_settings()


def add_path(path):
    path = apath(path.strip().strip("'\""))
    if os.path.isfile(path): path = apath(os.path.dirname(path))
    if not os.path.isdir(path): return "找不到该文件夹：" + path
    with LOCK:
        n = scan_folder(path)
        if n == 0: return "此文件夹中没有视频文件。"
        remember_folder(path)
        bump()
    return None


def pick_folder():
    return choose("folder", "选择文件夹")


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
    """界面只使用用户选中的文件，移除或失效后不得切换到其他账号。"""
    f = SETTINGS.get("key_file")
    if f:
        k = read_key_file(f)
        if k: return k, os.path.basename(f)
    return None, None


def pick_key_file():
    return pick_file("选择从百炼控制台下载的 CSV 密钥文件")


def key_tag(key):
    # 仅用于本次运行中检查文件内容是否被替换，不写入设置、日志或界面。
    return hashlib.sha256(key.encode()).digest()


def pick_file(prompt):
    types = [("CSV 密钥文件", "*.csv")] if "CSV" in prompt else [("回放来源脚本", "*.py")]
    return choose("file", prompt, types)


def set_key_file(path):
    """记住 csv 文件的位置（只记路径）。path 为空就是不再使用文件。"""
    with LOCK:
        if any(j["kind"] == "trans" and not j.get("restore") and j["status"] in ("queued", "running")
               for j in STATE["jobs"].values()):
            return "仍有语音转录任务，请在任务结束后更改密钥。"
        if path:
            path = apath(path.strip())
            if not os.path.isfile(path): return "找不到该文件。"
            if not read_key_file(path): return "该文件中未找到 apiKey 一行（应有一行 apiKey,sk-…）。"
            SETTINGS["key_file"] = path
        else:
            SETTINGS.pop("key_file", None)
        save_settings(); bump()
    return None


# ------------------------------------------------------------------ 转写的提示词（课程背景）和热词
def _hot_path(folder):
    return os.path.join(folder, "hotwords.txt")


def saved_context(folder):
    c = SETTINGS["contexts"].get(folder)
    if c is None:
        p = os.path.join(folder, "context.txt")
        c = Path(p).read_text(encoding="utf-8-sig").strip().replace("\n", " ") if os.path.isfile(p) else ""
    return c


def get_prompt(folder):
    try:
        c = saved_context(folder)
        hot = ""
        if os.path.isfile(_hot_path(folder)):
            with open(_hot_path(folder), encoding="utf-8-sig") as f: hot = f.read().strip()
    except (OSError, UnicodeError):
        return dict(ok=False, error="无法读取课程提示词或热词，请检查文件权限和 UTF-8 编码。")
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
    kw.setdefault("title", "")
    kw.setdefault("err_kind", "")
    j = dict(id=uuid.uuid4().hex[:10], vid=vid, kind=kind, status="queued", progress=0.0, msg="排队中",
             created=time.time(), started=None, ended=None, **kw)
    j["batch"] = next((x["batch"] for x in STATE["jobs"].values() if (x["kind"] == "dl") == (kind == "dl") and x["status"] in ("queued", "running")), j["id"])
    STATE["jobs"][j["id"]] = j; STATE["order"].append(j["id"]); bump()
    return j


def active(vid, kind):
    return any(j["vid"] == vid and j["kind"] == kind and j["status"] in ("queued", "running") for j in STATE["jobs"].values())


def plan(ids, do_board, do_trans, redo):
    """点「开始」之后先算出要做什么。转写要等确认，所以先只返回清单。"""
    board, trans, reuse, skipped = [], [], [], 0
    retries, stamps = {}, {}
    with LOCK:
        for i in dict.fromkeys(ids):
            v = STATE["videos"].get(i)
            if not v: continue
            refresh_video(v)
            if do_board and not active(i, "board"):
                if redo or not v["board"]["done"]: board.append(i)
                else: skipped += 1
            if do_trans and not active(i, "trans"):
                if v["trans"]["done"]: skipped += 1
                elif v["trans"]["dir"] or old_trans_dir(v): reuse.append(i)
                else:
                    trans.append(i)
                    path = video_path(v)
                    if path.is_file():
                        identity = transcribe.task_identity(path.resolve())
                        folder = path.parent / "转写" / transcribe.task_name(identity)
                        state = results.metadata(folder / "任务.json")
                        stamps[i] = transcribe.task_stamp(identity, state)
                        token = transcribe.failed_task(state)
                        if token: retries[i] = token
                        elif state.get("rejected") or (not state.get("task_id") and (
                                (folder / results.RAW).exists() or in_log(v["name"], os.path.join(v["folder"], "已转写文件.txt")))):
                            retries[i] = "missing-export"
    p = dict(board=board, trans=trans, reuse=reuse, skipped=skipped)
    if retries: p["retry"] = retries
    if stamps: p["stamps"] = stamps
    return p


def batch_summary(jobs):
    counts = [("done", "完成"), ("failed", "失败"), ("canceled", "取消")]
    return "，".join(f"{title} {n} 项" for status, title in counts
                    if (n := sum(j["status"] == status for j in jobs)))


def scheduler():
    while True:
        time.sleep(0.25)
        with LOCK:
            # 进程完全退出前不重用工作目录，也不启动下一节下载。
            if any(STATE["jobs"].get(k, {}).get("status") != "running" for k in PROCS): continue
            run_b = sum(1 for j in STATE["jobs"].values() if j["kind"] == "board" and j["status"] == "running")
            run_t = sum(1 for j in STATE["jobs"].values() if j["kind"] == "trans" and j["status"] == "running")
            run_d = sum(1 for j in STATE["jobs"].values() if j["kind"] == "dl" and j["status"] == "running")
            for jid in STATE["order"]:
                j = STATE["jobs"][jid]
                if j["status"] != "queued": continue
                if j["kind"] == "board" and run_b < SETTINGS["parallel"]:
                    run_b += 1; _launch(j, run_board)
                elif j["kind"] == "trans" and run_t < 2:
                    run_t += 1; _launch(j, run_trans)
                elif j["kind"] == "dl" and run_d < 1:                # 回放一次下一节（脚本自己有一把锁）
                    run_d += 1; _launch(j, run_dl)


def _launch(j, fn):
    j["status"] = "running"; j["started"] = time.time(); j["msg"] = "准备中"; bump()
    work_thread(_guard, j, fn)


def _guard(j, fn):
    try:
        with LOCK:
            if j["status"] == "canceled": return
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
    if j["status"] == "done" and j["kind"] in ("board", "trans"): maybe_timeline(j["vid"])
    if j["kind"] == "dl": threading.Thread(target=clean_replay_caches, args=([str(teaching.NEW_CACHE)],), daemon=True).start()   # 队列里还有下载时它自己会跳过


def _set(j, progress=None, msg=None):
    with LOCK:
        if j["status"] == "canceled": return
        if progress is not None: j["progress"] = max(j["progress"], min(0.99, progress))
        if msg is not None: j["msg"] = msg
        bump()


def _spawn(j, cmd, **kwargs):
    # 检查、创建和登记共同持锁。取消先到则不启动，后到必能找到进程。
    with LOCK:
        if j["status"] == "canceled": raise RuntimeError("已取消")
        p = subprocess.Popen(cmd, **kwargs)
        PROCS[j["id"]] = p
        return p


def _popen(j, cmd, logf, env=None, low=False):
    e = dict(os.environ); e["PYTHONUNBUFFERED"] = "1"; e["PYTHONIOENCODING"] = "utf-8"
    if env: e.update(env)
    flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW if IS_WIN and low else 0
    log = open(logf, "a", encoding="utf-8")
    log.write("\n===== 本次运行：%s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S")); log.flush()
    try:
        p = _spawn(j, cmd, creationflags=flags or (0x08000000 if IS_WIN else 0), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=e,
                   text=True, encoding="utf-8", errors="replace", bufsize=1)
    except Exception:
        log.close()
        raise
    return p, log


def _heat_message(line):
    """正式截取和试截共用。减速时仍在分析，只有暂停等待时才显示降温。"""
    event, _, temp = line.partition(" ")
    if event == "@减速": return "减速分析"
    if event == "@继续": return "逐帧分析"
    if event == "@降温": return "暂停降温" + (f" · {temp}°C" if temp.isdigit() else "")
    return None


def run_board(j):
    v = STATE["videos"][j["vid"]]
    with LOCK:
        if j["status"] == "canceled": raise RuntimeError("已取消")
        d = v["board"]["dir"]; logf = d + "_日志.txt"
        if os.path.isfile(os.path.join(d, "index.json")):
            if not j.get("redo") and results.current_index(video_path(v), results.metadata(Path(d) / "index.json")):
                return True, "已有结果，已跳过"
            bak = d + "_旧版_" + time.strftime("%m%d_%H%M%S") + "_" + j["id"][:4]
            os.rename(d, bak)
            if os.path.isfile(logf): os.rename(logf, bak + "_日志.txt")
        os.makedirs(d, exist_ok=True)
        opts = board_opts(j.get("opts")); extra, henv = board_args(opts)
        p, log = _popen(j, PYX + [os.path.join(TOOL, "board_capture.py"), v["path"], "-o", d] + extra, logf, dict(henv, BOARD_PROGRESS="1"), low=True)
    last = ""; analysis = "逐帧分析"
    for line in p.stdout:
        line = line.rstrip("\n")
        if line.startswith("@进度"):
            try:
                _, t, dur = line.split(); _set(j, 0.04 + 0.93 * float(t) / max(1.0, float(dur)), analysis)
            except Exception:
                pass
            continue
        if msg := _heat_message(line):
            analysis = msg
            _set(j, j.get("progress", 0.04), msg)
            continue
        log.write(line + "\n"); log.flush()
        if line.strip(): last = line.strip()
        if line.startswith("[1/3]"): _set(j, 0.01, "扫描视频，自动识别")
        elif line.startswith("[2/3]"): _set(j, 0.04, "逐帧分析")
        elif line.startswith("[3/3]"): _set(j, 0.98, "去重并导出图片")
    rc = p.wait(); log.close()
    if j["status"] == "canceled": return False, "已取消"
    if rc == 0:
        index = results.metadata(Path(d) / "index.json")
        if not isinstance(index.get("boards"), list) or not isinstance(index.get("slides"), list):
            return False, "未能保存完整的关键帧索引。"
        add_log(v["name"], os.path.join(v["folder"], "已截板书文件.txt"))
        m = re.search(r"完成：(\d+) 张板书，(\d+) 张幻灯片", last)
        return True, (f"{m.group(1)} 张板书，{m.group(2)} 张幻灯片" if m else "完成")
    return False, last[-120:] or "失败（详见日志）"


def trans_log(v):
    name = v["name"] if len(v.get("siblings", [])) > 1 else v["stem"]
    return os.path.join(v["folder"], "转写", name + "_日志.txt")


def run_trans(j):
    v = STATE["videos"][j["vid"]]
    if j.get("restore"):
        source = Path(j["restore"])
        if source != (trans_dir(v) or old_trans_dir(v)):
            return False, "本机转录结果已更改，请重新开始。"
        results.restore(video_path(v), source)
        add_log(v["name"], os.path.join(v["folder"], "已转写文件.txt"))
        return True, "已恢复转写稿"
    key, _ = find_key()
    if not key: return False, "请先在设置中选择有效的转写密钥文件。"
    if j.get("key_tag") != key_tag(key):
        return False, "转录密钥已更改，未提交。请核对密钥后重新开始。"
    root = os.path.join(v["folder"], "转写"); os.makedirs(root, exist_ok=True)
    logf = trans_log(v)
    ctxf = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    try:
        with ctxf: ctxf.write(j.get("context") or "")
        return _transcribe(j, v, root, logf, ctxf.name, key)
    finally:
        Path(ctxf.name).unlink(missing_ok=True)


def _transcribe(j, v, root, logf, context_path, key):
    cmd = PYX + [TRANSCRIBE, v["path"], "--output-dir", root, "--context-file", context_path]
    if j.get("retry") == "missing-export": cmd.append("--confirm-repair")
    elif j.get("retry"): cmd += ["--retry-failed", j["retry"]]
    if j.get("stamp"): cmd += ["--expected-task", j["stamp"]]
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
    if j["status"] == "canceled": return False, "已取消（已提交的云端任务仍会继续，可能计费）"
    if rc == 0:
        td = trans_dir(v)
        if not td or not results.complete(td): return False, "转写结果不完整，请重新开始以补齐。"
        add_log(v["name"], os.path.join(v["folder"], "已转写文件.txt"))
        return True, "完成"
    if "UNKNOWN" in last: last = "云端查不到之前提交的任务（可能已过期）。请先在百炼控制台核实任务状态和费用。"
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


def cancel(jid=None, processing=False):
    with LOCK:
        for j in STATE["jobs"].values():
            if processing and j["kind"] == "dl": continue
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
                            threading.Thread(target=_kill_later, args=(p, 0), daemon=True).start()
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


def clear_finished(kind=None):
    with LOCK:
        for jid in [k for k, j in STATE["jobs"].items() if j["status"] in ("done", "failed", "canceled")
                    and (kind is None or j["kind"] == kind)]:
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


def reveal(path):
    if not path or not os.path.exists(path): return False
    try:
        if IS_WIN:
            if os.path.isfile(path): subprocess.Popen('explorer /select,"%s"' % os.path.normpath(path))
            else: os.startfile(os.path.normpath(path))
        else: subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])
        return True
    except Exception:
        return False


def public_state():
    with LOCK:
        key, _ = find_key()
        vids = []
        for f in STATE["folders"]:
            vs = sorted((v for v in STATE["videos"].values() if v["folder"] == f), key=lambda v: v["name"])
            vids += [dict(id=v["id"], name=v["name"], stem=v["stem"], same_stem=len(v.get("siblings", []))>1, folder=v["folder"], dur=v["dur"], size=v["size"],
                          board={k: v["board"][k] for k in ("done", "boards", "slides", "timeline", "review")},
                          trans=dict(done=v["trans"]["done"], has=bool(v["trans"]["dir"] and v["trans"]["done"])), regions=v["regions"]) for v in vs]
        ctx = {}
        for folder in STATE["folders"]:
            try: ctx[folder] = saved_context(folder)
            except (OSError, UnicodeError): ctx[folder] = ""
        processing = [j for j in STATE["jobs"].values() if j["kind"] != "dl"]
        summary = batch_summary([j for j in processing if j["batch"] == processing[-1]["batch"]])
        return dict(version=STATE["version"], folders=list(STATE["folders"]), videos=vids,
                    jobs=[{k: j.get(k) for k in ("id", "batch", "vid", "kind", "status", "progress", "msg", "err_kind", "src", "created", "started", "ended", "title")}
                          for j in (STATE["jobs"][i] for i in STATE["order"])],
                    summary=summary,
                    key=dict(ok=bool(key), file=os.path.basename(SETTINGS.get("key_file") or "")), parallel=SETTINGS["parallel"],
                    fast=bool(SETTINGS.get("fast")), preset=SETTINGS.get("preset") is not False, ask_board=SETTINGS.get("ask_board") is not False, ask_drop=bool(SETTINGS.get("ask_drop", True)), ask_trans=bool(SETTINGS.get("ask_trans", False)), contexts=ctx, mac=IS_MAC,
                    components_ready=CM.ready_state(("vision", "ffmpeg", "security")), replay_source=replay_source(), replay_script=os.path.basename(SETTINGS.get("replay_script") or "") if replay_source() == "haoxue" else "", now=time.time())


# ------------------------------------------------------------------ HTTP
class _RegionPicker:
    """region_picker 要用 opencv。程序在没装它的时候也要能打开（去设置页安装），所以用到时才载入。"""
    def __getattr__(self, name):
        import importlib
        return getattr(importlib.import_module("region_picker"), name)
rp = _RegionPicker()

PICKER_PATCH = "const EMBED=false;"


DIMS = {}            # 路径 -> (宽, 高, 时长)，读过一次就记住


def _ensure_all(xs):
    with ThreadPoolExecutor(4) as ex: list(ex.map(_ensure_dims, xs))


def _ensure_dims(x):
    if x["w"]: return
    if x["path"] in DIMS:
        x["w"], x["h"], x["dur"] = DIMS[x["path"]]; return
    try:
        x["w"], x["h"], d = rp.probe(x["path"])
        if d: x["dur"] = d
    except Exception as e:
        log("无法读取视频信息：%s（%s）" % (x["name"], e))
        x["w"], x["h"] = 1920, 1080
    if not x["dur"]: x["dur"] = 7200
    DIMS[x["path"]] = (x["w"], x["h"], x["dur"])


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def picker_page():
    page = rp.PAGE
    assert PICKER_PATCH in page
    return page.replace(PICKER_PATCH, "const EMBED=true;setInterval(()=>fetch('/app/ping').catch(()=>{}),20000);")


def version_label():
    """网页与构建脚本共用 VERSION，独立于状态轮询的递增序号。"""
    try:
        version = (Path(TOOL) / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""
    return "v" + version + " Beta" if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) else ""


# 说明页仅提供随应用分发的图文，不开放目录或任意文件路径。
GUIDE_APP_IMAGES = {"download.png", "process.png", "key.png"}
GUIDE_FILES = GUIDE_APP_IMAGES | {"index.html", "bailian-1.png", "bailian-2.png", "bailian-3.png", "bailian-4.png"}


def guide_file(name):
    return os.path.join(TOOL, "说明", "guide", name)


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
        ctype = "text/plain" if os.path.basename(path) == "LICENSE" else mimetypes.guess_type(path)[0] or "application/octet-stream"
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
        t0 = time.time()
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
        SEEN[0] = time.time()
        try:
            if u.path == "/":
                with open(os.path.join(TOOL, "app_ui.html"), encoding="utf-8") as f:
                    html = f.read().replace("__TEACHING_BRIDGE_TOKEN__", REPLAY_BRIDGE_TOKEN)
                html = html.replace("<!--APP_VERSION-->", version_label())
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/app/ping":
                self._send(200, dict(app="jiezi", instance=INSTANCE))
            elif u.path == "/themes.css":
                self._file(os.path.join(TOOL, "themes.css"))
            elif u.path in ("/guide/principles.md", "/guide/terms.md"):
                name = "工作原理.md" if u.path.endswith("principles.md") else "使用条款与开源说明.md"
                self._file(os.path.join(TOOL, "说明", name))
            elif u.path == "/guide/manual.md":
                self._file(os.path.join(TOOL, "说明", "使用说明.md"))
            elif u.path.startswith("/guide/") and u.path[7:] in GUIDE_FILES:
                self._file(guide_file(u.path[7:]))
            elif u.path == "/LICENSE":
                self._file(os.path.join(TOOL if os.path.isfile(os.path.join(TOOL, "LICENSE")) else os.path.dirname(TOOL), "LICENSE"))
            elif u.path == "/app/state":
                # 长轮询：状态没变就最多等 8 秒再回，界面既灵敏又不空转
                since = int(q.get("since", ["-1"])[0]); t0 = time.time()
                while STATE["version"] == since and time.time() - t0 < 8: time.sleep(0.05)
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
                if rel == "index.json" and os.path.isfile(full):
                    # 幻灯片补上时间轴里的位置（t_main）和对应的讲课时段（spans）：旧结果里没有，按 slide_times 近似算
                    try:
                        with open(full, encoding="utf-8") as f: meta = json.load(f)
                        slide_times.annotate(meta.get("slides") or [])
                        return self._send(200, meta)
                    except Exception:
                        pass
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
            elif u.path == "/api/try":
                self._send(200, try_state(q.get("id", [""])[0]))
            elif u.path == "/app/components":
                self._send(200, CM.snapshot())
            elif u.path == "/app/replay/auth":
                self._send(200, replay_auth_status())
            elif u.path == "/app/replay/courses":
                self._send(200, replay_courses(q.get("refresh", ["0"])[0] == "1"))
            elif u.path == "/app/replay/day":
                self._send(200, replay_day(q.get("date", [""])[0], q.get("refresh", ["0"])[0] == "1"))
            elif u.path == "/app/replay/lessons":
                self._send(200, replay_lessons(int(q["c"][0]), q.get("refresh", ["0"])[0] == "1"))
            elif u.path.startswith("/try/"):
                parts = unquote(u.path[5:]).split("/", 1)
                base = os.path.realpath(os.path.join(TRY.get("dir") or "", "out")) if TRY.get("id") == parts[0] and TRY.get("dir") else None
                full = os.path.realpath(os.path.join(base, parts[1])) if base and len(parts) > 1 else ""
                if not base or not full.startswith(base + os.sep): return self._send(404, b"", "text/plain")
                self._file(full)
            elif u.path == "/picker":
                CM.wait_checked()
                error = CM.missing(("ffmpeg", "vision"))
                if error:      # 说明缺什么，并给出返回入口
                    page = ('<!doctype html><meta charset="utf-8"><title>芥子听课</title>'
                            '<link rel="icon" href="data:,"><link rel="stylesheet" href="/themes.css">'
                            '<script>document.documentElement.dataset.theme=new URLSearchParams(location.search).get("theme")||"green"</script>'
                            '<body style="margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:18px;'
                            'font:15px/1.7 -apple-system,sans-serif;color:var(--ink);background:var(--bg)">'
                            '<div>%s</div><a href="/" style="color:var(--accent-ink);background:var(--accent);padding:8px 18px;border-radius:10px;text-decoration:none">返回</a>' % error)
                    return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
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
        if not self._local(): return self._send(403, dict(ok=False, error="不允许此地址访问本地程序。"))

        SEEN[0] = time.time()
        origin = self.headers.get("Origin")
        if origin and origin != "http://" + self.headers.get("Host",""):
            return self._send(403, dict(ok=False, error="仅允许本机界面操作。"))
        if self.path.startswith("/app/"):
            if not secrets.compare_digest(self.headers.get("X-Notes-Replay-Token", "").encode(), REPLAY_BRIDGE_TOKEN.encode()):
                return self._send(403, dict(ok=False, error="窗口已失效，请重新打开。"))
        try: n = int(self.headers.get("Content-Length", 0))
        except ValueError: n = -1
        if not 0 <= n <= 1048576: return self._send(400, dict(ok=False, error="数据格式不正确。"))
        if self.path in ("/app/start", "/app/replay/login", "/app/replay/start", "/app/replay/day/start",
                          "/app/replay/retry", "/api/try", "/app/components/install"): CM.wait_checked()
        raw = self.rfile.read(n) if n else b"{}"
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
                try:
                    with LOCK:
                        if PROCS or TRY.get("status") == "running" or any(j["status"] in ("running","queued") for j in STATE["jobs"].values()):
                            return self._send(200, dict(ok=False, error="请在当前任务结束后安装组件。"))
                        started = CM.start_many(b.get("groups") if "groups" in b else [str(b.get("group") or "")])
                except ValueError as e: return self._send(200, dict(ok=False, error=str(e)))
                return self._send(200, dict(ok=True, started=started))
            if self.path == "/api/try":
                error = CM.missing(("ffmpeg", "vision"))
                if error: return self._send(200, dict(ok=False, error=error, component_missing=True))
                return self._send(200, try_start(b))
            if self.path == "/api/try_stop":
                try_stop(); return self._send(200, dict(ok=True))
            if self.path == "/app/replay/folder":
                path = b.get("path") or (pick_folder() if b.get("pick") else None)
                if not path: return self._send(200, dict(ok=False, canceled=True))
                return self._send(200, replay_set_folder(int(b["c"]), path))
            if self.path == "/app/replay/day/start":
                return self._send(200, replay_day_start(str(b.get("date") or ""), b.get("lessons") or []))
            if self.path == "/app/replay/day/folder":
                path = b.get("path") or (pick_folder() if b.get("pick") else None)
                if not path: return self._send(200, dict(ok=False, canceled=True))
                return self._send(200, replay_day_folder(str(b.get("date") or ""), b.get("i"), path))
            if self.path == "/app/replay/start":
                return self._send(200, replay_start(int(b["c"]), b.get("lessons") or []))
            if self.path == "/app/replay/retry":
                return self._send(200, dict(ok=replay_retry(b.get("job"))))
            if self.path == "/app/replay/auth/begin":
                return self._send(200, replay_auth_change(b.get("source")))
            if self.path == "/app/replay/auth/cancel":
                return self._send(200, replay_auth_change(b.get("source"), b.get("revision"), cancel=True))
            if self.path == "/app/replay/haoxue-session":
                return self._send(200, replay_haoxue_session(b.get("tokens"), b.get("revision")))
            if self.path == "/app/replay/session":
                return self._send(200, replay_session(b.get("cookies"), b.get("revision")))
            if self.path == "/app/replay/login":
                return self._send(200, replay_login(self.server.server_address[1]))
            if self.path == "/app/replay/login/finish":
                return self._send(200, replay_login_finish())
            if self.path == "/app/replay/login/cancel":
                replay_auth_change("teaching", REPLAY_AUTH_REVISION, cancel=True)
                login_browser_close(); return self._send(200, dict(ok=True))
            if self.path == "/app/replay/source":
                return self._send(200, replay_switch(b.get("source")))
            if self.path == "/app/replay/script":
                if b.get("clear"): return self._send(200, replay_set_script(clear=True))
                path = pick_file("选择回放来源脚本") if b.get("pick") else None
                if not path: return self._send(200, dict(ok=False, canceled=True))
                return self._send(200, replay_set_script(path))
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
                    if f in SETTINGS["folders"]: SETTINGS["folders"].remove(f)
                    save_settings(); bump()
                self._send(200, dict(ok=True))
            elif self.path == "/app/rescan":
                with LOCK:
                    for f in list(STATE["folders"]):
                        if os.path.isdir(f): scan_folder(f)
                    bump()
                self._send(200, dict(ok=True))
            elif self.path == "/app/plan":
                with LOCK:
                    p = plan(b.get("videos", []), b.get("board"), b.get("trans"), b.get("redo"))
                    times = [STATE["videos"][i]["dur"] for i in p["trans"]]
                    if times and all(t > 0 for t in times):
                        p["estimate"] = f"{sum(times) * 0.00022:.2f}"
                self._send(200, p)
            elif self.path == "/app/start":
                self._send(200, start_request(b))
            elif self.path == "/app/cancel":
                cancel(b.get("job"), b.get("kind") == "processing"); self._send(200, dict(ok=True))
            elif self.path == "/app/clear":
                clear_finished("dl"); self._send(200, dict(ok=True))
            elif self.path == "/app/open":
                v = STATE["videos"].get(b.get("id")); what = b.get("what")
                target = b.get("folder") if what == "folder" and b.get("folder") else None
                if v:
                    target = {"video": v["path"], "board": v["board"]["dir"], "trans": v["trans"]["dir"],
                              "timeline": os.path.join(v["board"]["dir"], "时间轴.md"),
                              "log": v["board"]["dir"] + "_日志.txt" if b.get("kind") != "trans" else trans_log(v)}.get(what, v["folder"])
                self._send(200, dict(ok=reveal(target)))
            elif self.path == "/app/settings":
                with LOCK:
                    if "parallel" in b: SETTINGS["parallel"] = saved_parallel(b["parallel"])
                    for k in ("ask_drop", "ask_trans", "ask_board", "fast", "preset"):
                        if k in b: SETTINGS[k] = bool(b[k])
                    save_settings(); bump()
                self._send(200, dict(ok=True))
            else:
                self._send(404, dict(error="not found"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try: self._send(500, dict(error=str(e)))
            except Exception: pass
# ------------------------------------------------------------------ 从北大教学网下载回放
REPLAY = dict(courses=None, lessons={}, days={})          # 查到的课程；每门课查到的课次；按日期查到的课次（好学版）
REPLAY_LOCK = threading.RLock()


def _replay_env():
    e = dict(os.environ); e["PYTHONUNBUFFERED"] = "1"; e["PYTHONIOENCODING"] = "utf-8"
    e["NOTES_HAOXUE_SESSION_DIR"] = str(haoxue_session.SESSION_FILE.parent)
    hx = haoxue_script()
    if hx: e["NOTES_HAOXUE_SCRIPT"] = hx
    return e


# 默认使用内置教学网。其他来源由用户在设置中选择兼容脚本。
REPLAY_SOURCES = {"teaching": ("教学网", "replay_job.py"), "haoxue": ("好学", "haoxue_job.py")}


TEACHING_MARK = "芥子听课回放来源: teaching"
PREVIOUS_TEACHING_MARK = app_paths.PREVIOUS_NAME + "回放来源: teaching"
HAOXUE_SIGNS = ("class CourseAPI", "def export_selected", "def group_courses")       # 不再要求脚本里有好学 App 的数据目录（APP_DATA）


def haoxue_script():
    path = SETTINGS.get("replay_script") or ""
    return path if path and os.path.isfile(path) else ""


def _source_ok(s):
    return s == "teaching" or (s == "haoxue" and bool(haoxue_script()) and os.path.isfile(os.path.join(TOOL, REPLAY_SOURCES[s][1])))


def replay_source():
    s = SETTINGS.get("replay_source")
    return s if s in REPLAY_SOURCES and _source_ok(s) else "teaching"


def _dl_busy():
    return any(j["kind"] == "dl" and j["status"] in ("queued", "running") for j in STATE["jobs"].values())


def _source_changed():
    """来源换了之后：关掉登录窗口，丢掉读过的课程和课次。"""
    global REPLAY_AUTH_REVISION
    with LOCK: REPLAY_AUTH_REVISION += 1
    if IS_WIN and not _test_mode(): login_browser_close()
    with REPLAY_LOCK:
        REPLAY["courses"] = None; REPLAY["lessons"] = {}; REPLAY["days"] = {}
    with LOCK: bump()


def replay_set_script(path=None, clear=False):
    """按用户选的脚本文件换来源（见上面的说明）。clear：恢复内置的教学网。"""
    kind = "teaching"
    if not clear:
        try:
            if os.path.getsize(path) > 4 * 1024 * 1024: raise ValueError
            with open(path, encoding="utf-8") as f: text = f.read()
        except Exception:
            return dict(ok=False, error="无法读取该文件，或该文件不是回放来源脚本。")
        if any(mark in text[:2000] for mark in (TEACHING_MARK, PREVIOUS_TEACHING_MARK)): kind = "teaching"
        elif all(x in text for x in HAOXUE_SIGNS): kind = "haoxue"
        else: return dict(ok=False, error="该文件不是可用的回放来源脚本。")
    with LOCK:
        if _dl_busy(): return dict(ok=False, error="有回放正在下载或排队，请待其完成或取消后再切换。")
        if kind == "haoxue":
            if not os.path.isfile(os.path.join(TOOL, REPLAY_SOURCES["haoxue"][1])): return dict(ok=False, error="此版本不支持该来源。")
            SETTINGS["replay_script"] = os.path.abspath(path)
        else:
            SETTINGS.pop("replay_script", None)
        SETTINGS["replay_source"] = kind; save_settings()
    _source_changed()
    return dict(ok=True, source=kind, name=REPLAY_SOURCES[kind][0])


def _dl_key(c, l, i):
    """一节课在下载队列里的标识。教学网用课程编号和课次编号；好学的数据里没有稳定的编号，用课程标签和序号。"""
    if replay_source() == "teaching": return (c["raw"]["course_id"], str(l["raw"]["id"]))
    return ("haoxue", c["label"], i)


def replay_switch(target=None):
    """在教学网和好学两个来源之间切换（target 不给就是换到另一个）。有下载在进行或排队时不切换。"""
    with LOCK:
        if _dl_busy():
            return dict(ok=False, error="有回放正在下载或排队，请待其完成或取消后再切换。")
        new = target if target in REPLAY_SOURCES else ("haoxue" if replay_source() == "teaching" else "teaching")
        if not _source_ok(new):
            return dict(ok=False, error="未找到%s的下载脚本。请在“设置 → 回放来源”中选择脚本。" % REPLAY_SOURCES[new][0])
        SETTINGS["replay_source"] = new; save_settings()
    _source_changed()
    return dict(ok=True, source=new, name=REPLAY_SOURCES[new][0])


def _haoxue_auth_gen():
    with LOCK:
        return (REPLAY_AUTH_REVISION, haoxue_session.session_status().get("updated", 0))


def _expire_haoxue_session(auth_gen):
    cleared = False
    with LOCK:
        cur = (REPLAY_AUTH_REVISION, haoxue_session.session_status().get("updated", 0))
        if replay_source() == "haoxue" and cur == auth_gen:
            haoxue_session.clear_session()
            bump()
            cleared = True
    if cleared:
        _clear_replay_lists()


HAOXUE_LOGIN_FAIL = re.compile("重新登录|登录已失效|登录服务发生重定向|HTTP 40[13]")


def _normalize_replay_error(src, err, auth_gen=None):
    if not err:
        return err
    if src == "haoxue":
        msg = str(err.get("msg") or "")
        # 只把明确的信号当作登录失效：脚本报的登录类错误、课程接口不认登录头的几种说法、媒体地址的 401 / 403。
        # “请检查登录和网络”这类含糊的话不算；haoxue_job.py 核实过登录还在（或核实不了）的会带 keep_session，也不算。
        if err.get("kind") == "login" or (err.get("kind") == "replay" and not err.get("keep_session") and HAOXUE_LOGIN_FAIL.search(msg)):
            if auth_gen is not None:
                _expire_haoxue_session(auth_gen)
            had_session = bool(auth_gen and auth_gen[1])
            expired = had_session or any(w in msg for w in ("失效", "401", "403", "重定向", "无法识别"))
            return dict(kind="login", msg="好学登录已失效，请重新登录。" if expired else "请登录好学后查看课程。")
    return err


def _require_replay_auth():
    src = replay_source()
    st = haoxue_session.session_status() if src == "haoxue" else teaching.session_status()
    if not st.get("logged_in"):
        name = REPLAY_SOURCES[src][0]
        return dict(kind="login", msg=f"{name}登录已失效，请重新登录。")
    return None


def replay_call(what, payload=None, timeout=180):
    """跑一次下载脚本（查课程 / 查课次），返回 (数据, 错误)。错误是 dict(kind, msg)。"""
    src = replay_source()
    auth_gen = _haoxue_auth_gen() if src == "haoxue" else None
    try:
        r = subprocess.run(PYX + [os.path.join(TOOL, REPLAY_SOURCES[src][1]), what], input=json.dumps(payload or {}, ensure_ascii=False),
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
    err = _normalize_replay_error(src, err, auth_gen)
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
    if f and os.path.isdir(f): return apath(f)
    key = _norm_name(course["name"])
    if key:
        for f in STATE["folders"]:
            vs = [v for v in STATE["videos"].values() if v["folder"] == f]
            if vs and sum(1 for v in vs if _norm_name(v["stem"]).startswith(key)) * 2 >= len(vs): return f
    return None


def _norm_term(t):
    """学期名只取到“…学年第 N 学期”为止：教学网有的课后面还带“本研合上”等字样，它们是同一个学期。"""
    t = str(t or "").strip()
    m = re.match(r"(.*?学年\s*第\s*[0-9一二三四]+\s*学期)", t)
    return re.sub(r"\s+", "", m.group(1)) if m else t


def replay_courses(refresh=False):
    err = _require_replay_auth()
    if err:
        src = replay_source()
        if src == "haoxue":
            return dict(ok=False, error=dict(kind="source", msg="当前来源需要有效会话。Windows 版暂不支持好学新登录，可在设置中重置为教学网。"))
        return dict(ok=False, error=dict(kind="login", msg="登录教学网，查看可下载的课程回放。"))
    CM.wait_checked()
    error = CM.missing(("security",))
    if error: return dict(ok=False, error=dict(kind="component",msg=error))
    with REPLAY_LOCK:
        if REPLAY["courses"] is None or refresh:
            data, err = replay_call("courses")
            if err: return dict(ok=False, error=err)
            REPLAY["courses"] = data; REPLAY["lessons"] = {}
        return dict(ok=True, courses=[dict(i=i, label=c["label"], name=c.get("name") or "", teacher=str((c.get("raw") or {}).get("course_teacher") or "").strip(),
                                           term=_norm_term((c.get("raw") or {}).get("course_term")))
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
                lessons=[dict(i=i, title=l["title"], ended=l["ended"], have=have[i], queued=_dl_key(c, l, i) in queued,
                              running=queued.get(_dl_key(c, l, i), {}).get("status") == "running", job=queued.get(_dl_key(c, l, i), {}).get("id"))
                         for i, l in enumerate(ls)])


# ---- 按日期查看（好学版）：某一天的全部课次，跨课程。保存位置按课程记，和按课程下载用同一份记录
def _day_course(l):
    """当天一节课所属的“课程”，形状和课程列表里的一样，好复用找保存位置的办法。"""
    c = l["raw"]["course"]
    label = " · ".join(x for x in (str(c.get("course_name") or ""), str(c.get("course_teacher") or "")) if x)
    return dict(label=label, name=str(c.get("course_name") or ""), raw=c)


def _day_folder(l):
    """这节课存到哪：按日期时记下的 > 按课程下载时记下的（标签以“课程 · 教师”开头）> 已添加的文件夹里视频名以课程名开头的。"""
    c = _day_course(l); cf = SETTINGS.get("course_folders", {})
    f = cf.get(c["label"])
    if f and os.path.isdir(f): return apath(f)
    for k, f in cf.items():
        if k.startswith(c["label"] + " · ") and os.path.isdir(f): return f
    return replay_guess_folder(c)


def _day_key(l):
    return ("haoxue-day", str(l["raw"]["course"].get("course_id")), str(l["raw"]["lesson"].get("id")))


def replay_day(date, refresh=False):
    if replay_source() != "haoxue": return dict(ok=False, error=dict(kind="other", msg="按日期查看仅用于通过好学下载回放。"))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date)): return dict(ok=False, error=dict(kind="other", msg="日期格式不正确。"))
    with REPLAY_LOCK:
        if date not in REPLAY["days"] or refresh:
            data, err = replay_call("day", dict(date=date))
            if err: return dict(ok=False, error=err)
            if len(REPLAY["days"]) > 60: REPLAY["days"].clear()
            REPLAY["days"][date] = data
        ls = REPLAY["days"][date]
    with LOCK:
        folders = [_day_folder(l) for l in ls]
        queued = {j["dl_key"]: j for j in STATE["jobs"].values() if j["kind"] == "dl" and j["status"] in ("queued", "running")}
    out = []
    for i, l in enumerate(ls):
        q = queued.get(_day_key(l), {})
        out.append(dict(i=i, title=l["title"], course=l["course"], teacher=l["teacher"], room=l["room"], begin=l["begin"], end=l["end"],
                        ended=l["ended"], replay=l["replay"], have=replay_have([l], folders[i])[0], folder=folders[i],
                        queued=bool(q), running=q.get("status") == "running", job=q.get("id")))
    return dict(ok=True, date=date, lessons=out)


def replay_day_folder(date, i, path):
    path = apath(str(path).strip())
    if not os.path.isdir(path): return dict(ok=False, error="找不到该文件夹：" + path)
    with REPLAY_LOCK:
        ls = REPLAY["days"].get(date)
    if ls is None or not (isinstance(i, int) and 0 <= i < len(ls)): return dict(ok=False, error="当天的课次已更新，请重新打开。")
    with LOCK:
        SETTINGS.setdefault("course_folders", {})[_day_course(ls[i])["label"]] = path; save_settings(); bump()
    return dict(ok=True, folder=path)


def replay_day_start(date, idxs):
    error = CM.missing(("ffmpeg", "security"))
    if error: return dict(ok=False, error=error, component_missing=True)
    with REPLAY_LOCK, LOCK:
        auth_err = _require_replay_auth()
        if auth_err: return dict(ok=False, error=auth_err)
        ls = REPLAY["days"].get(date)
        if ls is None: return dict(ok=False, error="当天的课次已更新，请重新打开。")
        picked = [i for i in idxs if isinstance(i, int) and 0 <= i < len(ls) and ls[i]["ended"] and ls[i]["replay"]]
        need = []
        for i in picked:                                  # 先看有没有哪门课还不知道存到哪：有就一节都不开始，让界面去问
            if not _day_folder(ls[i]) and ls[i]["course"] not in [x["course"] for x in need]: need.append(dict(i=i, course=ls[i]["course"]))
        if need: return dict(ok=False, error="请先选择保存位置。", need_folder=need)
        n = 0
        for i in picked:
            l = ls[i]; folder = _day_folder(l); key = _day_key(l)
            if replay_have([l], folder)[0]: continue
            if any(j["kind"] == "dl" and j.get("dl_key") == key and j["status"] in ("queued", "running") for j in STATE["jobs"].values()): continue
            new_job(None, "dl", title=l["course"] + " · " + l["title"], folder=folder, dl_key=key, src="haoxue",
                    payload=dict(course=l["raw"]["course"], lesson=l["raw"]["lesson"], out=folder))
            SETTINGS.setdefault("course_folders", {})[_day_course(l)["label"]] = folder
            n += 1
        save_settings(); bump()
    return dict(ok=True, count=n)


def replay_set_folder(ci, path):
    path = apath(path.strip())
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
    error = CM.missing(("ffmpeg", "security"))
    if error: return dict(ok=False, error=error, component_missing=True)
    with REPLAY_LOCK, LOCK:
        auth_err = _require_replay_auth()
        if auth_err: return dict(ok=False, error=auth_err)
        cs = REPLAY["courses"] or []; ls = REPLAY["lessons"].get(ci)
        if not 0 <= ci < len(cs) or ls is None: return dict(ok=False, error="课程列表已更新，请重新打开。")
        c = cs[ci]
        folder = replay_guess_folder(c)
        if not folder: return dict(ok=False, error="请先选择保存位置。")
        have = replay_have(ls, folder); n = 0
        for i in idxs:
            if not (isinstance(i, int) and 0 <= i < len(ls)) or have[i] or not ls[i]["ended"]: continue
            key = _dl_key(c, ls[i], i)
            if any(j["kind"] == "dl" and j.get("dl_key") == key and j["status"] in ("queued", "running") for j in STATE["jobs"].values()): continue
            new_job(None, "dl", title=c["name"] + " · " + ls[i]["title"], folder=folder, dl_key=key, src=replay_source(),
                    payload=dict(course=c["raw"], lesson=ls[i]["raw"], out=folder))
            n += 1
        SETTINGS.setdefault("course_folders", {})[c["label"]] = folder; save_settings(); bump()
    return dict(ok=True, count=n, folder=folder)


# ---- 自动清理下载缓存。下载一节课要先把几百上千个分段存到缓存里再合并，一节一两个 GB；合并导出之后这些分段就没用了。
STALE_CACHE_DAYS = 30


def replay_cache_roots():
    """要清理的缓存目录：教学网版的（每个工具文件夹一份，都看，包括工具搬家后留下的）和好学版的。"""
    env = os.environ.get("NOTES_REPLAY_CACHE")
    if env: return [env]                                # 测试时指到了别处：只看那一处
    out = []
    base = os.path.dirname(str(teaching.NEW_CACHE))
    if os.path.isdir(base): out += [os.path.join(base, n) for n in sorted(os.listdir(base)) if os.path.isdir(os.path.join(base, n))]
    return out


def clean_replay_caches(roots=None, now=None):
    """清理下载缓存，返回腾出的字节数。规则：
    - 已经导出完成的课次（export.json 里 status 为 done）：分段全部删掉，只留 export.json（靠它识别“已导出”）；
    - 没下完的：留着，下次可以续传；超过 30 天没有动过的才整个删掉；
    - 空的文件夹：删掉。
    有下载正在进行或排队时不清理（那些分段正在用）。"""
    with LOCK:
        if any(j["kind"] == "dl" and j["status"] in ("queued", "running") for j in STATE["jobs"].values()): return 0
    now = now or time.time(); freed = 0

    def size(path):
        total = 0
        for root, _, files in os.walk(path):
            for n in files:
                try: total += os.lstat(os.path.join(root, n)).st_size
                except OSError: pass
        return total

    def remove(path):
        nonlocal freed
        try:
            if os.path.isdir(path) and not os.path.islink(path): n = size(path); shutil.rmtree(path, ignore_errors=True)
            else: n = os.lstat(path).st_size; os.remove(path)
            if not os.path.lexists(path): freed += n
        except OSError:
            pass

    for root in (roots if roots is not None else replay_cache_roots()):
        try: names = sorted(os.listdir(root))
        except OSError: continue
        for name in names:
            d = os.path.join(root, name)
            if not os.path.isdir(d) or os.path.islink(d): continue          # 锁文件之类的不动
            try: inside = os.listdir(d)
            except OSError: continue
            status = None
            try:
                with open(os.path.join(d, "export.json"), encoding="utf-8") as f: status = json.load(f).get("status")
            except Exception:
                pass
            if status == "done":
                for n in inside:
                    if n != "export.json": remove(os.path.join(d, n))
                continue
            try: newest = max([os.lstat(d).st_mtime] + [os.lstat(os.path.join(d, n)).st_mtime for n in inside])
            except OSError: continue
            if (not inside and now - newest > 3600) or now - newest > STALE_CACHE_DAYS * 86400: remove(d)
    if freed >= 1e6: log("已清理下载缓存：腾出 %.1f GB" % (freed / 1e9) if freed >= 1e8 else "已清理下载缓存：腾出 %.0f MB" % (freed / 1e6))
    return freed


def run_dl(j):
    """下载一节回放：进度文字来自下载脚本，这里只负责读出来显示。"""
    src = j.get("src") or "teaching"
    auth_gen = _haoxue_auth_gen() if src == "haoxue" else None
    j["folder"] = apath(j["folder"])
    logf = os.path.join(j["folder"], "回放下载_日志.txt")
    cf = _cancel_file(j["id"])
    p = _spawn(j, PYX + [os.path.join(TOOL, REPLAY_SOURCES[src][1]), "download"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=dict(_replay_env(), NOTES_CANCEL_FILE=cf), text=True, encoding="utf-8", errors="replace", bufsize=1)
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
    Path(cf).unlink(missing_ok=True)
    if j["status"] == "canceled": return False, "已取消，下载进度会保留"
    if p.returncode == 0 and result and result.get("status") in ("done", "skipped"):
        folder = apath(j["folder"])
        with LOCK:
            try:
                if not scan_folder(folder): return False, "未找到下载的视频，请检查保存位置。"
                remember_folder(folder)
            except OSError:
                return False, "下载后未能刷新目录，请检查保存位置。"
        return True, "下载完成" if result["status"] == "done" else "之前已经下载过"
    if result and result.get("status") == "unavailable": return False, "该课次暂无可下载的回放"
    err = _normalize_replay_error(src, err, auth_gen)
    if err and err.get("kind"):
        with LOCK:
            j["err_kind"] = err["kind"]
    return False, (err or {}).get("msg") or "下载未完成（详见文件夹中的 回放下载_日志.txt）"


def replay_retry(jid):
    with LOCK:
        j = STATE["jobs"].get(jid)
        if CM.missing(("ffmpeg", "security")): return False
        if not j or j["kind"] != "dl" or j["status"] != "failed": return False
        if j.get("src") != replay_source() or _require_replay_auth(): return False
        if any(x.get("dl_key") == j["dl_key"] and x["status"] in ("running", "queued")
               for x in STATE["jobs"].values()): return False
        new_job(None, "dl", title=j["title"], folder=j["folder"], dl_key=j["dl_key"], src=j.get("src") or "teaching", payload=j["payload"])
        del STATE["jobs"][jid]; STATE["order"].remove(jid); bump()
    return True


def replay_auth_change(source, revision=None, cancel=False):
    global REPLAY_AUTH_REVISION
    with LOCK:
        if source != replay_source():
            return dict(ok=False, error=dict(kind="canceled", msg="下载来源已更改，请重新打开登录页。"))
        if cancel and revision != REPLAY_AUTH_REVISION:
            return dict(ok=True)
        REPLAY_AUTH_REVISION += 1
        return replay_auth_status()


def replay_auth_status():
    status = (haoxue_session.session_status() if replay_source() == "haoxue" else teaching.session_status())
    return dict(status, source=replay_source(), revision=REPLAY_AUTH_REVISION)


def _auth_current(source, revision):
    return replay_source() == source and (revision is None or revision == REPLAY_AUTH_REVISION)


def _clear_replay_lists():
    with REPLAY_LOCK:
        REPLAY["courses"] = None; REPLAY["lessons"] = {}; REPLAY["days"] = {}
    with LOCK: bump()


def reset_downloads():
    """切换登录会话时丢弃旧下载授权和排队项，保留视频、缓存和其他任务。"""
    with LOCK:
        for j in STATE["jobs"].values():
            if j["kind"] == "dl" and j["status"] in ("queued", "running"):
                cancel(j["id"])
        clear_finished("dl")


def replay_session(cookies, revision=None):
    with LOCK:
        if not _auth_current("teaching", revision):
            return dict(ok=False, error=dict(kind="canceled", msg="登录页面已关闭或下载来源已更改，请重新登录。"))
        generation = REPLAY_AUTH_REVISION
    try:
        api = teaching.CourseAPI(cookies=cookies)
        api.courses()
        with REPLAY_LOCK, LOCK:
            if not _auth_current("teaching", generation):
                return dict(ok=False, error=dict(kind="canceled", msg="此登录已取消，请重新登录。"))
            teaching.save_session(cookies)
            reset_downloads()
            _clear_replay_lists()
        return dict(ok=True)
    except (teaching.LoginAccessError, teaching.ReplayError) as e:
        return dict(ok=False, error=dict(kind="login", msg=str(e)))
    except Exception:
        return dict(ok=False, error=dict(kind="other", msg="无法验证教学网登录，请检查网络后重试。"))


def replay_haoxue_session(tokens, revision=None):
    if not isinstance(revision, int) or isinstance(revision, bool):
        return dict(ok=False, error=dict(kind="canceled", msg="登录页面已失效，请重新打开。"))
    with LOCK:
        if not _auth_current("haoxue", revision):
            return dict(ok=False, error=dict(kind="canceled", msg="下载来源已更改，请重新打开好学登录页面。"))
        generation = REPLAY_AUTH_REVISION
    try:
        verified = haoxue_session.verify_tokens(tokens)
        with REPLAY_LOCK, LOCK:
            if not _auth_current("haoxue", generation):
                return dict(ok=False, error=dict(kind="canceled", msg="此登录已取消，请重新登录。"))
            haoxue_session.save_session(verified)
            reset_downloads()
            _clear_replay_lists()
        return dict(ok=True)
    except haoxue_session.LoginError as error:
        return dict(ok=False, error=dict(kind="login", msg=str(error)))
    except Exception:
        return dict(ok=False, error=dict(kind="other", msg="无法保存好学登录状态，请检查文件访问权限后重试。"))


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
    revision = REPLAY_AUTH_REVISION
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
    r = replay_session(rows, revision)
    if r.get("ok"): login_browser_close()
    elif (r.get("error") or {}).get("kind") == "login":
        r["error"]["msg"] = "尚未完成认证。请在登录窗口进入教学网后，再点击“完成登录”。"
    return r



def replay_login(port, clear=False):
    if clear: return login_browser_clear()
    error = CM.missing(("security",))
    if error: return dict(ok=False, error=error, component_missing=True)
    if replay_source() != "teaching":
        return dict(ok=False, error="Windows 暂不支持该来源的新登录。请在设置中重置为教学网。")
    component_tls.enable()
    return login_browser_open()


def replay_logout(port=None):
    global REPLAY_AUTH_REVISION
    if IS_WIN and not _test_mode(): login_browser_close()
    with REPLAY_LOCK, LOCK:
        REPLAY_AUTH_REVISION += 1
        source = replay_source()
        if source == "haoxue": haoxue_session.clear_session()
        else: teaching.clear_session()
        reset_downloads()
        _clear_replay_lists()
    if source == "teaching" and port and not os.environ.get("NOTES_TEACHING_TEST"):
        replay_login(port, clear=True)
    return dict(ok=True)


# ------------------------------------------------------------------ 框选区域时试截一小段
TRY = {}


def try_stop():
    p = TRY.get("proc")
    if p and p.poll() is None:
        _kill_later(p, 0)
    d = TRY.get("dir")
    TRY.clear()
    if d and os.path.basename(d).startswith("芥子听课试截_"): shutil.rmtree(d, ignore_errors=True)


def try_start(b):
    """用页面上还没保存的框，从 t 秒起试截一小段，结果放在临时文件夹里。"""
    try_stop()
    vi = int(b["v"]); v = rp.VIDEOS[vi]; _ensure_dims(v)
    t0 = max(0.0, float(b.get("t", 0))); n = max(60.0, min(1200.0, float(b.get("len", 180))))
    t1 = min(v["dur"], t0 + n)
    if t1 - t0 < 30: t0 = max(0.0, t1 - n)
    d = tempfile.mkdtemp(prefix="芥子听课试截_"); out = os.path.join(d, "out"); os.makedirs(out)
    cmd = PYX + [os.path.join(TOOL, "board_capture.py"), v["path"], "-o", out, "--start", f"{t0:.0f}", "--end", f"{t1:.0f}"]
    try_extra, try_env = board_args(board_opts())
    cmd += try_extra
    layouts = rp.build_layouts(b.get("layouts") or [])
    if layouts:
        rf = os.path.join(d, "区域.json")
        with open(rf, "w", encoding="utf-8") as f: json.dump(dict(version=1, layouts=layouts), f, ensure_ascii=False)
        cmd += ["--regions", rf]
    else:
        cmd += ["--no-regions"]
    e = dict(os.environ); e.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", BOARD_PROGRESS="1"); e.update(try_env)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=e,
                         text=True, encoding="utf-8", errors="replace", bufsize=1)
    tid = uuid.uuid4().hex[:8]
    TRY.update(id=tid, dir=d, proc=p, status="running", progress=0.0, msg="扫描视频", t0=t0, t1=t1, last="", manual=bool(layouts))
    work_thread(_try_watch, tid, p, t0, t1)
    return dict(id=tid, t0=t0, t1=t1)


def _try_watch(tid, p, t0, t1):
    last = ""; analysis = "逐帧分析"
    for line in p.stdout:
        line = line.strip()
        if TRY.get("id") != tid: continue
        if line.startswith("@进度"):
            try: TRY["progress"] = max(TRY["progress"], min(0.97, 0.1 + 0.87 * (float(line.split()[1]) - t0) / max(1.0, t1 - t0)))
            except Exception: pass
            TRY["msg"] = analysis
        elif msg := _heat_message(line):
            analysis = TRY["msg"] = msg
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
    if TRY["status"] == "failed": r["error"] = TRY["last"][-200:] or "试截未成功"
    if TRY["status"] == "done":
        try:
            with open(os.path.join(TRY["dir"], "out", "index.json"), encoding="utf-8") as f: m = json.load(f)
        except Exception:
            m = {}
        r["boards"] = [dict(file=x["file"], panel=x.get("panel", ""), t=x.get("t_half", x.get("t", 0))) for x in m.get("boards", [])]
        r["slides"] = [dict(file=x["file"], t=x.get("t", 0), source=x.get("source", "")) for x in m.get("slides", [])]
        r["roi"] = os.path.isfile(os.path.join(TRY["dir"], "out", "roi_preview.jpg"))
    return r


def start_request(b):
    # 确认到入队之间结果可能变化。锁内重新核对范围，尤其不能把本地恢复变成上传。
    with LOCK:
        p = plan(b.get("videos", []), b.get("board"), b.get("trans"), b.get("redo"))
        approved = b.get("planned")
        if p["trans"] and approved is None: return dict(ok=False, error="请核对转录清单后重新开始。")
        if approved is not None and any(set(p[k]) != set(approved.get(k, [])) for k in ("board", "trans", "reuse")):
            return dict(ok=False, error="待处理的视频已更改，请重新开始。")
        if approved is not None and p.get("stamps", {}) != approved.get("stamps", {}):
            return dict(ok=False, error="录像或转录任务已更改，请核对后重新开始。")
        if p["trans"] and not b.get("confirm_trans"):
            return dict(ok=False, error="请先确认语音转录。")
        if p.get("retry", {}) != (b.get("retry") or {}):
            return dict(ok=False, error="转录任务已更改，请重新确认是否提交，可能再次收费。")
        required = ["ffmpeg", "vision"] if p["board"] else (["ffmpeg"] if p["trans"] else [])
        if p["trans"]: required.append("security")
        error = CM.missing(required) if required else None
        if error: return dict(ok=False, error=error, component_missing=True)
        tag = None
        if p["trans"]:
            key, _ = find_key()
            if not key: return dict(ok=False, error="请先在设置中选择有效的转写密钥文件。")
            tag = key_tag(key)
        for folder in {STATE["videos"][i]["folder"] for i in p["trans"]}:
            prompt = get_prompt(folder)
            if not prompt["ok"]: return prompt
        contexts = b.get("context_folder") or {}
        if contexts:
            SETTINGS["contexts"].update(contexts); save_settings()
        prompts = {i: saved_context(STATE["videos"][i]["folder"]) for i in p["trans"]}
        restores = {}
        for i in p["reuse"]:
            v = STATE["videos"][i]
            src = v["trans"]["dir"] or old_trans_dir(v)
            if not src: return dict(ok=False, error="本机转录结果已更改，请重新开始。")
            restores[i] = str(src)
        for i, source in restores.items():
            new_job(i, "trans", restore=source)
        for i in p["board"]:
            new_job(i, "board", redo=bool(b.get("redo")), opts=board_opts(b.get("board_opts")))
        for i in p["trans"]:
            new_job(i, "trans", context=prompts[i].strip()[:400], key_tag=tag,
                    retry=p.get("retry", {}).get(i), stamp=p.get("stamps", {}).get(i))
        return dict(ok=True, plan=p)


def serve(port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    CM.on_change = bump
    CM.refresh()
    load_settings()
    threading.Thread(target=clean_replay_caches, args=([str(teaching.NEW_CACHE)],), daemon=True).start()        # 启动时顺手清一次下载缓存（已导出的分段、很久没动的残留）
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    def restore_folders():
        for f in list(SETTINGS.get("folders", [])):
            try:
                if not os.path.isdir(f): continue
                with LOCK:
                    if f in SETTINGS["folders"] and f not in STATE["folders"] and scan_folder(f):
                        STATE["folders"].append(f)
                        bump()
            except OSError:
                continue
        watcher()
    threading.Thread(target=restore_folders, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"


def shutdown():
    cancel(None); try_stop(); CM.cancel()


def running_instance():
    """已经有一个在运行（同一个文件夹里的）就不再起第二个：返回它的地址。"""
    import urllib.request
    try: previous = int(PORT_FILE.read_text(encoding="ascii"))
    except (OSError, ValueError): previous = 0
    for port in dict.fromkeys([previous, *DEFAULT_PORTS]):
        if not 0 < port <= 65535: continue
        try:
            with NOPROXY.open("http://127.0.0.1:%d/app/ping" % port, timeout=0.6) as r:
                d = json.loads(r.read().decode("utf-8"))
            if d.get("app") == "jiezi" and d.get("instance") == INSTANCE: return "http://127.0.0.1:%d/" % port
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

    ports = os.environ.get("NOTES_PORTS") or os.environ.get("NOTES_PORT")
    for port in ([int(x) for x in ports.split(",")] if ports else [*DEFAULT_PORTS, 0]):
        try:
            srv, url = serve(port); break
        except OSError:
            continue
    if not srv: raise RuntimeError("无法启动本地界面，请检查可用端口。")
    for arg in SETTINGS.pop("_argv", []): add_path(arg)
    if not ports:
        PORT_FILE.write_text(str(srv.server_port), encoding="ascii")
    print("芥子听课已启动：", url, flush=True)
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
