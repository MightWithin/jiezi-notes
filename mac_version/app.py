#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""芥子听课 · 图形界面

可用 python3 app.py 在浏览器中打开，界面服务只在本机运行。
"""
import secrets
import hashlib
from pathlib import Path
import app_paths
import pku_teaching as teaching
import haoxue_session
import csv, json, mimetypes, os, re, shutil, signal, subprocess, sys, tempfile, threading, time, uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

TOOL = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOL)
import components
import slide_times
import transcribe
import video_results as results
components.activate()                           # 装在应用目录里的组件（设置页的“依赖组件”）：本进程和子进程都能找到
CM = components.Components()
VIDEO_EXT = results.VIDEO_EXT
# 平时放在工具文件夹里。独立版使用个人应用支持目录，避免写入已签名的 App。
DATA = app_paths.settings_dir(TOOL)
if DATA != TOOL: os.makedirs(DATA, exist_ok=True)
SETTINGS_FILE = os.path.join(DATA, "界面设置.json")
OLD_TRANS = os.path.join(TOOL, "..", "lecture-transcriber", "output")
IS_MAC = sys.platform == "darwin"
PY = sys.executable or "python3"
TRANSCRIBE = os.environ.get("NOTES_TRANSCRIBE_SCRIPT") or os.path.join(TOOL, "transcribe.py")

LOCK = threading.RLock()
STATE = dict(folders=[], videos={}, jobs={}, order=[], key=None, version=0)
PARALLEL_LIMIT = 2
HEAT_LIMIT = 90
SETTINGS = dict(folders=[], parallel=PARALLEL_LIMIT, contexts={}, course_folders={},
                ask_drop=True, ask_trans=False,
                fast=False, preset=True, heat_limit=HEAT_LIMIT, ask_board=True)      # 两个确认窗口：删除一张板书 / 幻灯片前（默认开）、提交语音转写前（默认关，用户定的）。都可以在设置页改
REPLAY_BRIDGE_TOKEN = os.environ.get("NOTES_REPLAY_BRIDGE_TOKEN") or secrets.token_urlsafe(32)
LOGIN_HELPER = None
REPLAY_AUTH_REVISION = 0
PROCS = {}                      # job id -> Popen
THUMBS = {}

# 排队、请求刚开始、取消后尚未退出、生成时间轴这几个阶段都不能替换应用。
# 只在进出时持有 LOCK，不在锁内等待回放服务或子进程。
WORK_REQUESTS = frozenset(("/app/start", "/app/replay/start", "/app/replay/day/start",
                           "/app/replay/retry", "/api/try", "/app/components/install", "/app/mark"))
ACTIVE_WORK = set()
UPDATE_OWNER = None
FINISHED_UPDATES = deque(maxlen=32)     # 超时后迟到的预留请求不能重新锁住队列


def update_reservation(owner, release=False):
    global UPDATE_OWNER
    if not isinstance(owner, str) or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", owner):
        return dict(ok=False, error="更新请求无效。")
    with LOCK:
        if UPDATE_OWNER not in (None, owner):
            return dict(ok=False, error="已有更新正在进行。")
        if release:
            UPDATE_OWNER = None
            if owner not in FINISHED_UPDATES: FINISHED_UPDATES.append(owner)
        else:
            if owner in FINISHED_UPDATES:
                return dict(ok=False, error="本次更新已结束。")
            if (ACTIVE_WORK or PROCS or CM.busy or TRY.get("status") == "running"
                    or any(j["status"] in ("queued", "running") for j in STATE["jobs"].values())):
                return dict(ok=False, error="仍有任务未完成，请在任务结束后更新。")
            UPDATE_OWNER = owner
        return dict(ok=True)


def work_thread(fn, *args):
    ticket = object()
    def work():
        try:
            fn(*args)
        finally:
            with LOCK: ACTIVE_WORK.discard(ticket)
    with LOCK:
        ACTIVE_WORK.add(ticket)
        try:
            thread = threading.Thread(target=work, daemon=True)
            thread.start()
            return thread
        except Exception:
            ACTIVE_WORK.discard(ticket)
            raise


def bump():
    STATE["version"] += 1


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            SETTINGS.update(json.load(f))
    except Exception:
        pass
    # 兼容旧设置，不再使用已移除的选项或读取旧接口的密钥文件。
    SETTINGS.pop("notes", None)
    SETTINGS.pop("clean_audio", None)
    # 旧版的多档选项改为勾选框。保留开关状态，开启时使用固定值。
    SETTINGS["heat_limit"] = saved_heat(SETTINGS.get("heat_limit", HEAT_LIMIT))
    SETTINGS["parallel"] = saved_parallel(SETTINGS.get("parallel", PARALLEL_LIMIT))


def saved_parallel(value):
    try: return PARALLEL_LIMIT if int(value) > 1 else 1
    except (TypeError, ValueError, OverflowError): return 1


def saved_heat(value):
    return HEAT_LIMIT if heat_limit_of(value) else 0


def heat_limit_of(v):
    """过热保护的暂停温度：0 = 关闭；否则限制在 80–100°C 之间。"""
    try: v = int(v)
    except Exception: return 100                   # 兼容旧的单次截取参数，持久设置由 saved_heat 统一到 HEAT_LIMIT
    return 0 if v <= 0 else max(80, min(100, v))


BOARD_WHAT = ("auto", "board", "slides")          # 截取什么：自动识别（板书和幻灯片）/ 只截板书 / 只截幻灯片


def board_opts(o=None):
    """一次截取用的选项。o 是界面在确认窗口里临时改的（只对这一次有效）；没给的项用设置里的。"""
    o = o if isinstance(o, dict) else {}
    what = o.get("what") if o.get("what") in BOARD_WHAT else "auto"
    return dict(what=what, fast=bool(o["fast"]) if "fast" in o else bool(SETTINGS.get("fast")),
                preset=bool(o["preset"]) if "preset" in o else SETTINGS.get("preset") is not False,     # 预设布局：默认开
                heat=heat_limit_of(o["heat"]) if "heat" in o else heat_limit_of(SETTINGS.get("heat_limit", HEAT_LIMIT)))


def board_args(o):
    """选项 → (board_capture.py 的参数, 环境变量)。"""
    args = (["--no-ppt"] if o["what"] == "board" else ["--no-board"] if o["what"] == "slides" else []) + (["--fast"] if o["fast"] else []) + (["--preset"] if o.get("preset") else [])
    h = o["heat"]
    env = dict(NOTES_HEAT_GUARD="0") if not h else dict(NOTES_HEAT_GUARD="1", NOTES_HEAT_HARD=str(h), NOTES_HEAT_SOFT=str(h - 8), NOTES_HEAT_RESUME=str(h - 12))
    return args, env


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


def video_path(v):
    return Path(v["folder"]) / v["name"]


def trans_dir(v):
    path = video_path(v)
    return results.matching_dir(path, path.parent / "转写")


def old_trans_dir(v):
    """旧工具（lecture-transcriber）已经转写过的同名视频。"""
    return results.matching_dir(video_path(v), Path(OLD_TRANS), legacy=True)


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
    done = results.complete(td) if td else in_log(v["name"], os.path.join(v["folder"], "已转写文件.txt"))
    v["trans"] = dict(done=done, dir=str(td) if td else None)
    stem_json = os.path.join(v["folder"], v["stem"] + ".区域.json")
    v["regions"] = "video" if os.path.isfile(stem_json) else ("folder" if os.path.isfile(os.path.join(v["folder"], "区域设置.json")) else None)


def scan_folder(folder):
    folder = os.path.abspath(folder)
    names = sorted(n for n in os.listdir(folder) if n.lower().endswith(VIDEO_EXT) and not n.startswith("."))
    by_stem = {}
    for n in names:
        by_stem.setdefault(Path(n).stem.casefold(), []).append(n)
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
        v["siblings"] = by_stem[v["stem"].casefold()]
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
    path = os.path.abspath(os.path.expanduser(path.strip().strip("'\"").replace("\\ ", " ")))
    if os.path.isfile(path): path = os.path.dirname(path)
    if not os.path.isdir(path): return "找不到该文件夹：" + path
    with LOCK:
        n = scan_folder(path)
        if n == 0: return "此文件夹中没有视频文件。"
        if path not in STATE["folders"]: STATE["folders"].append(path)
        SETTINGS["folders"] = list(STATE["folders"]); save_settings(); bump()
    return None


def pick_folder():
    """弹出系统的选择文件夹对话框（macOS）。"""
    if not IS_MAC: return None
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
    """弹出系统的选文件窗口（网页界面用；原生界面自己弹）。"""
    if not IS_MAC: return None
    try:
        r = subprocess.run(["osascript", "-e", 'POSIX path of (choose file with prompt "%s")' % prompt.replace('"', "")],
                           capture_output=True, text=True, timeout=600)
        return r.stdout.strip() or None
    except Exception:
        return None


def set_key_file(path):
    """记住 csv 文件的位置（只记路径）。path 为空就是不再使用文件。"""
    with LOCK:
        if any(j["kind"] == "trans" and not j.get("restore") and j["status"] in ("queued", "running")
               for j in STATE["jobs"].values()):
            return "仍有语音转录任务，请在任务结束后更改密钥。"
        if path:
            path = os.path.abspath(os.path.expanduser(path.strip()))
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
    c = saved_context(folder)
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
    kw.setdefault("title", "")
    kw.setdefault("err_kind", "")
    j = dict(id=uuid.uuid4().hex[:10], vid=vid, kind=kind, status="queued", progress=0.0, msg="排队中",
             created=time.time(), started=None, ended=None, **kw)
    j["batch"] = next((x["batch"] for x in STATE["jobs"].values() if x["status"] in ("queued", "running")), j["id"])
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
    p = dict(board=board, trans=trans, reuse=reuse, skipped=skipped)
    if retries: p["retry"] = retries
    if stamps: p["stamps"] = stamps
    return p


def batch_summary(jobs):
    counts = [("done", "完成"), ("failed", "失败"), ("canceled", "取消")]
    return "，".join(f"{title} {n} 项" for status, title in counts
                    if (n := sum(j["status"] == status for j in jobs)))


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
                batch_from = None
                if js: notify("芥子听课", batch_summary(js))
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
    if j["kind"] == "dl": threading.Thread(target=clean_replay_caches, daemon=True).start()   # 队列里还有下载时它自己会跳过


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
    if low and os.path.isfile("/usr/bin/nice"): cmd = ["/usr/bin/nice", "-n", "10"] + list(cmd)      # 截板书占满处理器时界面会发卡：让它排在界面后面
    log = open(logf, "a", encoding="utf-8")
    log.write("\n===== 本次运行：%s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S")); log.flush()
    try:
        p = _spawn(j, cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=e,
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
        if j.get("redo") and os.path.isfile(os.path.join(d, "index.json")):
            bak = d + "_旧版_" + time.strftime("%m%d_%H%M%S")
            os.rename(d, bak)
            if os.path.isfile(logf): os.rename(logf, bak + "_日志.txt")
        os.makedirs(d, exist_ok=True)
        opts = board_opts(j.get("opts")); extra, henv = board_args(opts)
        p, log = _popen(j, [PY, os.path.join(TOOL, "board_capture.py"), v["path"], "-o", d] + extra, logf, dict(henv, BOARD_PROGRESS="1"), low=True)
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
        if line.startswith("[1/3]"): _set(j, 0.01, "读取幻灯片预览" if opts["what"] == "slides" else "扫描视频，定位黑板")
        elif line.startswith("[2/3]"): _set(j, 0.04, "逐帧分析")
        elif line.startswith("[3/3]"): _set(j, 0.98, "去重并导出图片")
    rc = p.wait(); log.close()
    if j["status"] == "canceled": return False, "已取消"
    if rc == 0:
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
    cmd = [PY, TRANSCRIBE, v["path"], "--output-dir", root, "--context-file", context_path]
    if j.get("retry"): cmd += ["--retry-failed", j["retry"]]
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


def cancel(jid=None):
    with LOCK:
        for j in STATE["jobs"].values():
            if (jid is None or j["id"] == jid) and j["status"] in ("queued", "running"):
                was = j["status"]; j["status"] = "canceled"; j["msg"] = "已取消"; j["ended"] = time.time()
                p = PROCS.get(j["id"])
                if was == "running" and p and p.poll() is None:
                    try:
                        if j["kind"] == "dl":            # 让下载脚本自己收尾（保留续传进度、清掉临时文件），拖太久再强行结束
                            p.send_signal(signal.SIGINT)
                            threading.Thread(target=_kill_later, args=(p, 20), daemon=True).start()
                        else:
                            p.terminate()
                    except Exception: pass
        bump()


def _kill_later(p, seconds):
    try:
        p.wait(timeout=seconds)
    except Exception:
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
        if IS_MAC: subprocess.Popen(["open", "-R", path] if os.path.isfile(path) else ["open", path])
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
            vids += [dict(id=v["id"], name=v["name"], stem=v["stem"], folder=v["folder"], dur=v["dur"], size=v["size"],
                          board={k: v["board"][k] for k in ("done", "boards", "slides", "timeline", "review")},
                          trans=dict(done=v["trans"]["done"], has=bool(v["trans"]["dir"] and v["trans"]["done"])), regions=v["regions"]) for v in vs]
        ctx = {f: saved_context(f) for f in STATE["folders"]}
        last = STATE["jobs"][STATE["order"][-1]].get("batch") if STATE["order"] else None
        summary = batch_summary([j for j in STATE["jobs"].values() if j.get("batch") == last])
        return dict(version=STATE["version"], folders=list(STATE["folders"]), videos=vids,
                    jobs=[{k: j.get(k) for k in ("id", "batch", "vid", "kind", "status", "progress", "msg", "err_kind", "src", "created", "started", "ended", "title")}
                          for j in (STATE["jobs"][i] for i in STATE["order"])],
                    summary=summary,
                    key=dict(ok=bool(key), file=os.path.basename(SETTINGS.get("key_file") or "")), parallel=SETTINGS["parallel"],
                    fast=bool(SETTINGS.get("fast")), preset=SETTINGS.get("preset") is not False, heat_limit=heat_limit_of(SETTINGS.get("heat_limit", HEAT_LIMIT)), ask_board=SETTINGS.get("ask_board") is not False, ask_drop=bool(SETTINGS.get("ask_drop", True)), ask_trans=bool(SETTINGS.get("ask_trans", False)), contexts=ctx, mac=IS_MAC,
                    components_ready=CM.ready_state(("vision", "ffmpeg")), replay_source=replay_source(), replay_script=os.path.basename(SETTINGS.get("replay_script") or "") if replay_source() == "haoxue" else "", now=time.time())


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
        log("无法读取视频信息：%s（%s）" % (x["name"], e))
        x["w"], x["h"] = 1920, 1080
    if not x["dur"]: x["dur"] = 7200
    DIMS[x["path"]] = (x["w"], x["h"], x["dur"])


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def picker_page():
    page = rp.PAGE
    assert PICKER_PATCH in page
    return page.replace(PICKER_PATCH, "const EMBED=true;")


def version_label():
    """网页与构建脚本共用 VERSION，独立于状态轮询的递增序号。"""
    try:
        version = (Path(TOOL) / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""
    return "v" + version if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) else ""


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
        try:
            if u.path == "/":
                with open(os.path.join(TOOL, "app_ui.html"), encoding="utf-8") as f:
                    html = f.read().replace("__TEACHING_BRIDGE_TOKEN__", REPLAY_BRIDGE_TOKEN)
                html = html.replace("<!--APP_VERSION-->", version_label())
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/themes.css":
                self._file(os.path.join(TOOL, "themes.css"))
            elif u.path == "/guide/manual.md":
                self._file(os.path.join(TOOL, "说明", "使用说明.md"))
            elif u.path.startswith("/guide/") and u.path[7:] in GUIDE_FILES:
                self._file(guide_file(u.path[7:]))
            elif u.path == "/LICENSE":
                self._file(os.path.join(os.path.dirname(TOOL), "LICENSE"))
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
        if self.path not in ("/app/update/reserve", "/app/update/release"):
            CM.wait_checked()        # 任务需要先检查组件，更新保护不依赖首检结果
        if self.path in ("/app/update/reserve", "/app/update/release", "/app/replay/session", "/app/replay/haoxue-session", "/app/replay/auth/begin", "/app/replay/auth/cancel", "/app/replay/login", "/app/replay/logout", "/app/replay/source", "/app/replay/script", "/app/components/install", "/app/components/cancel", "/app/components/refresh"):
            if not secrets.compare_digest(self.headers.get("X-Notes-Replay-Token", "").encode("utf-8"), REPLAY_BRIDGE_TOKEN.encode("utf-8")):
                return self._send(403, dict(ok=False, error="登录窗口已失效，请重新打开。"))
            try: length = int(self.headers.get("Content-Length", 0))
            except ValueError: length = -1
            if not 0 <= length <= 262144: return self._send(400, dict(ok=False, error="登录数据格式不正确。"))
        n = int(self.headers.get("Content-Length", 0)); raw = self.rfile.read(n) if n else b"{}"
        ticket = None
        if self.path in WORK_REQUESTS:
            with LOCK:
                if UPDATE_OWNER is None:
                    ticket = object()
                    ACTIVE_WORK.add(ticket)
            if ticket is None:
                return self._send(200, dict(ok=False, error="应用正在更新，请稍后再试。"))
        try:
            if self.path == "/api/save":
                r = rp.save(json.loads(raw.decode("utf-8")))
                with LOCK:
                    for v in STATE["videos"].values(): refresh_video(v)
                    bump()
                return self._send(200, r)
            b = json.loads(raw.decode("utf-8") or "{}")
            if self.path in ("/app/update/reserve", "/app/update/release"):
                return self._send(200, update_reservation(b.get("owner"), self.path.endswith("/release")))
            if self.path == "/app/components/refresh":
                CM.refresh(); return self._send(200, dict(ok=True))
            if self.path == "/app/components/cancel":
                return self._send(200, dict(ok=CM.cancel(b.get("group"))))
            if self.path == "/app/components/install":
                try: started = CM.start(b.get("groups") if "groups" in b else [str(b.get("group") or "")])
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
            if self.path == "/app/replay/source":
                return self._send(200, replay_switch(b.get("source")))
            if self.path == "/app/replay/script":
                if b.get("clear"): return self._send(200, replay_set_script(clear=True))
                path = b.get("path") or (pick_file("选择回放来源脚本") if b.get("pick") else None)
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
                    SETTINGS["folders"] = list(STATE["folders"]); save_settings(); bump()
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
                cancel(b.get("job")); self._send(200, dict(ok=True))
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
                    if "heat_limit" in b: SETTINGS["heat_limit"] = saved_heat(b["heat_limit"])
                    save_settings(); bump()
                self._send(200, dict(ok=True))
            else:
                self._send(404, dict(error="not found"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try: self._send(500, dict(error=str(e)))
            except Exception: pass
        finally:
            if ticket is not None:
                with LOCK: ACTIVE_WORK.discard(ticket)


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
    if LOGIN_HELPER is not None and LOGIN_HELPER.poll() is None:
        try: LOGIN_HELPER.terminate()
        except OSError: pass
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
        r = subprocess.run([PY, os.path.join(TOOL, REPLAY_SOURCES[src][1]), what], input=json.dumps(payload or {}, ensure_ascii=False),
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
    if f and os.path.isdir(f): return f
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
    if f and os.path.isdir(f): return f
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
    path = os.path.abspath(os.path.expanduser(str(path).strip()))
    if not os.path.isdir(path): return dict(ok=False, error="找不到该文件夹：" + path)
    with REPLAY_LOCK:
        ls = REPLAY["days"].get(date)
    if ls is None or not (isinstance(i, int) and 0 <= i < len(ls)): return dict(ok=False, error="当天的课次已更新，请重新打开。")
    with LOCK:
        SETTINGS.setdefault("course_folders", {})[_day_course(ls[i])["label"]] = path; save_settings(); bump()
    return dict(ok=True, folder=path)


def replay_day_start(date, idxs):
    error = CM.missing(("ffmpeg",))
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
    error = CM.missing(("ffmpeg",))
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
    hx = os.path.expanduser("~/Library/Caches/pku-replay-export")
    if os.path.isdir(hx): out.append(hx)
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
    logf = os.path.join(j["folder"], "回放下载_日志.txt")
    p = _spawn(j, [PY, os.path.join(TOOL, REPLAY_SOURCES[src][1]), "download"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=_replay_env(), text=True, encoding="utf-8", errors="replace", bufsize=1)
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
    err = _normalize_replay_error(src, err, auth_gen)
    if err and err.get("kind"):
        with LOCK:
            j["err_kind"] = err["kind"]
    return False, (err or {}).get("msg") or "下载未完成（详见文件夹中的 回放下载_日志.txt）"


def replay_retry(jid):
    with LOCK:
        j = STATE["jobs"].get(jid)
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


def replay_login(port, clear=False):
    global LOGIN_HELPER
    if not clear and LOGIN_HELPER is not None and LOGIN_HELPER.poll() is None:
        return dict(ok=True)
    executable = os.environ.get("NOTES_APP_EXECUTABLE") or os.path.join(TOOL, "芥子听课.app", "Contents", "MacOS", "CourseNotes")
    if not os.path.isfile(executable):
        return dict(ok=True) if clear else dict(ok=False, error="请先运行“构建App.command”，再通过应用登录教学网。")
    try:
        LOGIN_HELPER = subprocess.Popen([executable, "--teaching-logout" if clear else "--replay-login"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        LOGIN_HELPER.communicate(input=json.dumps(dict(base="http://127.0.0.1:%d/" % port,
            token=REPLAY_BRIDGE_TOKEN, source=replay_source())).encode("utf-8"), timeout=0.1)
    except subprocess.TimeoutExpired:
        return dict(ok=True)
    except Exception:
        return dict(ok=False, error="无法打开教学网登录窗口，请从原生应用登录。")
    return dict(ok=True)


def replay_logout(port=None):
    global REPLAY_AUTH_REVISION
    if LOGIN_HELPER is not None and LOGIN_HELPER.poll() is None:
        try: LOGIN_HELPER.terminate()
        except OSError: pass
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
        try: p.terminate()
        except Exception: pass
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
    cmd = [PY, os.path.join(TOOL, "board_capture.py"), v["path"], "-o", out, "--start", f"{t0:.0f}", "--end", f"{t1:.0f}"]
    try_opts = board_opts(); try_extra, try_env = board_args(dict(try_opts, what="auto"))      # 试截：照设置里的快速模式和过热保护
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
        if approved is not None and any(set(p[k]) != set(approved.get(k, [])) for k in ("board", "trans", "reuse")):
            return dict(ok=False, error="待处理的视频已更改，请重新开始。")
        if approved is not None and p.get("stamps", {}) != approved.get("stamps", {}):
            return dict(ok=False, error="录像或转录任务已更改，请核对后重新开始。")
        if p["trans"] and not b.get("confirm_trans"):
            return dict(ok=False, error="请先确认语音转录。")
        if p.get("retry", {}) != (b.get("retry") or {}):
            return dict(ok=False, error="转录任务已更改，请重新确认是否提交，可能再次收费。")
        required = ["ffmpeg", "vision"] if p["board"] else (["ffmpeg"] if p["trans"] else [])
        error = CM.missing(required) if required else None
        if error: return dict(ok=False, error=error, component_missing=True)
        tag = None
        if p["trans"]:
            key, _ = find_key()
            if not key: return dict(ok=False, error="请先在设置中选择有效的转写密钥文件。")
            tag = key_tag(key)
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
    CM.on_change = bump
    CM.refresh()
    load_settings()
    threading.Thread(target=clean_replay_caches, daemon=True).start()        # 启动时顺手清一次下载缓存（已导出的分段、很久没动的残留）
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
    cancel(None); try_stop(); CM.cancel()


def main():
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
    print("芥子听课已启动：", url, flush=True)
    if os.environ.get("NOTES_NO_WINDOW"):
        try:
            while True: time.sleep(3600)
        except KeyboardInterrupt:
            shutdown(); return
    import webbrowser
    webbrowser.open(url + ("#download" if os.environ.get("NOTES_START_PAGE") == "download" else ""))
    print("已在浏览器中打开。如未自动打开，请将上面的地址粘贴到浏览器中。", flush=True)
    print("使用完毕后关闭此终端窗口（或按 Ctrl+C）即可退出；进行中的板书截取会中断。", flush=True)
    try:
        while True: time.sleep(3600)
    except KeyboardInterrupt:
        shutdown()


if __name__ == "__main__":
    main()
