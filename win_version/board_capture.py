#!/usr/bin/env python3
"""
board_capture.py — 从固定机位的板书课视频里，在擦黑板之前自动截取完整、去掉老师遮挡的板书；
PPT 画面另存为幻灯片。支持多块、可上下推拉的黑板。

用法:
    python board_capture.py 课程.mp4                       # 输出到 “课程_板书/”
    python board_capture.py 课程.mp4 -o 输出文件夹 --debug   # 额外输出调试视频
    python board_capture.py 课程.mp4 --start 600 --end 1800 # 只处理 10:00–30:00

原理（每块黑板独立处理）:
  1. 第一遍快速扫描：找出画面里的黑板（绿色/深色大矩形），确定每块板的左右范围和高度。
  2. 逐帧跟踪每块板的上下位置（推拉黑板），把板子"摆正"到它自己的坐标系里。
  3. 虚拟黑板：每个像素只在没被挡住（老师、投影仪等）时才更新，取最近 3 次可见观测的中值，
     所以虚拟黑板上没有人，被挡住的字也不会丢。
  4. 在虚拟黑板上提取粉笔字迹；已有字迹大面积消失（擦黑板）时，保存消失之前内容最满的那一帧。
  5. 去重：一张截图的内容几乎完全包含在同一块板的另一张截图里，就删掉它。
  6. 输出原图（去人）、增强版、白底打印版、PPT 幻灯片，以及 index.html 预览。
"""
import argparse, copy, functools, itertools, json, os, pickle, shutil, subprocess, sys, time, html
import queue, threading
from collections import deque
import numpy as np
import cv2
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from result_io import publish, read_image, write_image
import slide_capture
import video_results as results
try:
    import thermal                     # 过热保护：处理器太热时放慢或暂停（读不到温度时不起作用）
except Exception:
    thermal = None

# ============================================================================ 工具函数

DENSE = 4          # 拖拉黑板时的取帧间隔是平时的几分之一
MARGIN = 0.05      # 导出的板书图片四周比板面多留的比例。只影响存下来的图，不影响分析
FAST = False       # 快速模式（--fast）：每 3 秒分析一帧（平时 2 秒），并省掉几处费时的精细步骤；结果可能与标准模式略有出入

def nfr(seconds, fps, minimum=1):
    """把"秒"换算成"帧数"（分析帧率可调，所有时间相关的阈值都按秒定义）。"""
    return max(minimum, int(round(seconds * fps)))

def odd(x):
    x = max(3, int(round(x)))
    return x if x % 2 else x + 1

def ell(k):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))

def fmt_t(t):
    t = int(round(t)); return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"

def fmt_tf(t):
    return fmt_t(t).replace(":", "-")

def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,r_frame_rate:stream_side_data=rotation:stream_tags=rotate:format=duration",
                        "-of", "json", path], capture_output=True, text=True)
    if r.returncode != 0:      # 不同版本的 ffprobe 参数不一样
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,r_frame_rate:stream_tags=rotate:format=duration",
                            "-of", "json", path], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"无法读取视频：{r.stderr.strip()}")
    j = json.loads(r.stdout); s = j["streams"][0]
    w, h = int(s["width"]), int(s["height"])
    rot = 0
    for sd in s.get("side_data_list", []) or []:
        if "rotation" in sd: rot = int(float(sd["rotation"]))
    if "tags" in s and "rotate" in s["tags"]: rot = int(s["tags"]["rotate"])
    if abs(rot) % 180 == 90: w, h = h, w
    n, d = s["r_frame_rate"].split("/")
    return dict(w=w, h=h, fps=float(n) / max(1.0, float(d)), dur=float(j["format"].get("duration", 0) or 0))

# 默认用软件解码。--hwaccel 改用 Mac 的硬件解码（VideoToolbox），做法见 _read_frames_hw。
# 硬件解码按时间分段。颜色转换使用单线程以避免多次运行时的像素差异。
USE_HWACCEL = False
HW_STREAMS = 4          # 硬件解码同时解几段（实测 1→2→3→4 路：31、14、10、9 秒，再多不再变快）
HW_SEG = 8.0            # 每段多少秒（还要按关键帧间隔放长）。提前解好的段放在内存里：全高清每段约 100 MB，最多 3 段
_SWV = getattr(np.lib.stride_tricks, "sliding_window_view", None)    # numpy 1.20 起才有；没有时 Track.register 逐个错位算
VSYNC = None        # 只取关键帧时让 ffmpeg 不补帧的参数：新版叫 -fps_mode，旧版叫 -vsync（新版已删掉）；用到时再试出来

def read_frames(path, info, fps=None, width=None, keyframes=False, start=0.0, end=None):
    """用 ffmpeg 解码，逐帧产出 (t, BGR 图像)。开了硬件解码时先试它，一帧都解不出来就自动退回软件解码。"""
    global USE_HWACCEL, VSYNC
    got = False
    if keyframes and VSYNC is None:
        # 原来固定写 -vsync vfr：新版 ffmpeg 不认这个参数，直接报错退出、一帧都不出，
        # 开头的快速扫描于是每次都退回“把整段录像解一遍”的慢办法（两小时的课要多花一两分钟）。
        for opt in ("-fps_mode", "-vsync"):
            VSYNC = opt
            for item in _read_frames(path, info, fps, width, keyframes, start, end, hw=False):
                got = True
                yield item
            if got: return
        VSYNC = "-fps_mode"
        return
    if USE_HWACCEL and fps and not keyframes and not (width and width < info["w"]):
        yield from _read_frames_hw(path, info, fps, start, end)
        return
    if USE_HWACCEL:
        for item in _read_frames(path, info, fps, width, keyframes, start, end, hw=True):
            got = True
            yield item
        if got: return
        USE_HWACCEL = False
    yield from _read_frames(path, info, fps, width, keyframes, start, end, hw=False)

def _ff_chunk(path, cs, fps, n, t, hw):
    """一段的 ffmpeg 命令：从 cs 起取帧，n 帧为止（n 为 None 时按时长 t，t 也为 None 就到结尾）。
    hw=False 时和 _read_frames 的软件解码得到同样的画面，段落出错时用它补。"""
    a = ["ffmpeg", "-v", "error", "-nostdin"]
    if hw: a += ["-hwaccel", "videotoolbox", "-hwaccel_output_format", "videotoolbox_vld"]
    a += ["-ss", f"{cs:.3f}", "-i", path]
    if n is not None: a += ["-frames:v", str(n)]
    elif t is not None: a += ["-t", f"{t:.3f}"]
    if hw: a += ["-filter_threads", "1", "-vf", f"fps={fps},hwdownload,format=nv12,format=bgr24"]
    else: a += ["-vf", f"fps={fps}"]
    return a + ["-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]

def hw_plan(start, end, dur, fps, per):
    """分段：[(这一段第一帧的序号, 起点, 帧数, 时长)]。中间的段按帧数截（per 帧）；最后一段和软件解码一样
    按结束时间截（没给结束时间就解到结尾），这样最后几帧的取舍和软件解码完全一致。录像长度不明时只有一段。"""
    limit = end if end else (dur or 0)
    plan, i = [], 0
    while True:
        cs = start + i / fps
        if start + (i + per) / fps >= limit:
            plan.append((i, cs, None, (end - cs) if end else None)); return plan
        plan.append((i, cs, per, None)); i += per

def _read_frames_hw(path, info, fps, start, end):
    """硬件解码：把录像切成若干段，同时解 HW_STREAMS 段，按次序交出帧。时间、画面都和软件解码那条路一样
    （t = start + 第几帧 / fps；每段从 start + 第 i 帧 / fps 起，所以段与段之间不多不少）。
    - 正在用的那段边解边交；后面几段解好的帧先放在内存里。这边停下来（过热保护在歇）时，后面的段解完就不再开新段。
    - 某段硬件没解完（出错、不支持这种视频），这一段用软件解码重解，跳过已经交出的帧接着交；
      第一段一帧都没解出来就认为硬件不能用，余下的全部改走软件解码。"""
    global USE_HWACCEL
    w, h = info["w"], info["h"]; size = w * h * 3
    seg = HW_SEG
    gop = keyframe_interval(path, start)                  # 每段从关键帧开始解：关键帧稀的录像段要长一些，免得白解太多
    if gop: seg = min(120.0, max(seg, 4 * gop))
    per = max(1, int(round(seg * fps)))
    plan = hw_plan(start, end, info["dur"], fps, per)

    class Seg:
        def __init__(self, k):
            self.k = k; self.q = queue.Queue(); self.p = None
            i0, cs, n, t = plan[k]
            self.p = subprocess.Popen(_ff_chunk(path, cs, fps, n, t, True), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      bufsize=size)
            self.th = threading.Thread(target=self.pump, daemon=True); self.th.start()

        def pump(self):
            try:
                while True:
                    buf = self.p.stdout.read(size)
                    if len(buf) < size: break
                    self.q.put(buf)
            except Exception:
                pass
            finally:
                try: self.p.wait()
                except Exception: pass
                self.q.put(None)

        def close(self):
            try: self.p.kill()
            except Exception: pass
            try: self.p.stdout.close()
            except Exception: pass
            self.th.join(timeout=2)

    running = {}
    nxt = 0

    def fill(k):
        nonlocal nxt
        while nxt < len(plan) and nxt < k + HW_STREAMS:
            running[nxt] = Seg(nxt); nxt += 1

    try:
        for k, (i0, cs, n, t) in enumerate(plan):
            fill(k)
            s = running.pop(k)
            got = 0
            while True:
                buf = s.q.get()
                if buf is None: break
                yield start + (i0 + got) / fps, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
                got += 1
            s.close()
            ok = s.p.returncode == 0 and (n is None or got >= n)
            if ok: continue
            # 硬件没解完：这一段用软件重解，跳过已经交出的帧
            if k == 0 and got == 0:
                for r in running.values(): r.close()
                running.clear(); nxt = len(plan)
                USE_HWACCEL = False
                print("    硬件解码不可用，改用软件解码", flush=True)
                yield from _read_frames(path, info, fps, None, False, start, end, hw=False)
                return
            p = subprocess.Popen(_ff_chunk(path, cs, fps, n, t, False), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=size)
            try:
                j = 0
                while True:
                    buf = p.stdout.read(size)
                    if len(buf) < size: break
                    if j >= got:
                        yield start + (i0 + j) / fps, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
                    j += 1
            finally:
                p.kill(); p.stdout.close(); p.wait()
    finally:
        for r in running.values(): r.close()

def _read_frames(path, info, fps, width, keyframes, start, end, hw):
    args = ["ffmpeg", "-v", "error", "-nostdin"]
    if hw: args += ["-hwaccel", "videotoolbox"]
    if keyframes: args += ["-skip_frame", "nokey"]
    if start: args += ["-ss", f"{start:.3f}"]
    args += ["-i", path]
    if end: args += ["-t", f"{end - start:.3f}"]
    ow, oh = info["w"], info["h"]
    vf = []
    if fps: vf.append(f"fps={fps}")
    if width and width < ow:
        oh = int(round(info["h"] * width / info["w"] / 2)) * 2; ow = width
        vf.append(f"scale={ow}:{oh}:flags=area")
    if vf: args += ["-vf", ",".join(vf)]
    if keyframes: args += [VSYNC or "-fps_mode", "vfr"]
    args += ["-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=ow * oh * 3 * 4)
    n = ow * oh * 3; i = 0
    # 预读：另开一个线程不停地从 ffmpeg 读，提前备好最多 3 帧。
    # 管道只有几十 KB，ffmpeg 写一帧（全高清 6 MB）要等这边读走才写得完，写不完就不往下解——
    # 结果“解码”和“分析”是交替进行的：这边分析一帧时 ffmpeg 在空等，这边来读时才开始解下一帧。
    # 有了预读，分析当前帧的同时 ffmpeg 在解后面的帧。画面内容和顺序完全不变。
    # 这边停下来（过热保护在歇）时，队列满了线程就不读，ffmpeg 也跟着停。
    q = queue.Queue(maxsize=3); stop = threading.Event()
    errors = []

    def pump():
        try:
            while not stop.is_set():
                buf = p.stdout.read(n)
                if not buf: break
                if len(buf) != n: raise OSError("视频帧数据不完整")
                while not stop.is_set():
                    try: q.put(buf, timeout=0.2); break
                    except queue.Full: pass
        except Exception as e:
            errors.append(e)
        finally:
            while not stop.is_set():
                try: q.put(None, timeout=0.2); break
                except queue.Full: pass

    th = threading.Thread(target=pump, daemon=True); th.start()
    try:
        while True:
            buf = q.get()
            if buf is None: break
            t = start + (i / fps if fps else 0.0)
            yield t, np.frombuffer(buf, np.uint8).reshape(oh, ow, 3)
            i += 1
        if errors: raise errors[0]
        # 探测不支持的参数时允许换用旧版 FFmpeg；已经开始读帧后，异常退出必须报告。
        if p.wait() and (i or not (hw or keyframes)):
            raise RuntimeError("FFmpeg 解码中断，请检查视频文件。")
    finally:
        stop.set()
        if p.poll() is None: p.kill()
        try: p.stdout.close()
        except Exception: pass
        p.wait(); th.join(timeout=2)

# ------------------------------------------------------------------ 快速模式：只解关键帧
# 课程录像每 2.92 秒有一个关键帧（9 节测试录像都是），和快速模式“每 3 秒分析一帧”几乎一样。原来 ffmpeg 要把每秒 25 帧全部解出来，
# 再丢掉用不着的；快速模式的用时有一大半花在等解码上（10 分钟的片段：解全部帧约 20 秒，只解关键帧约 4 秒）。
# 现在快速模式平时只解关键帧；两个关键帧之间有事（板在推拉、电脑画面翻页、镜头切换）时，回到前一个关键帧，
# 把这一段按每 0.5 秒一帧解出来补上——和原来的加密帧一样。关键帧间隔不合适（太长或太短）、读不到时，照旧按原来的办法解码。
KEY_MIN, KEY_MAX = 1.5, 4.5      # 关键帧间隔在这个范围里才用“只解关键帧”

def keyframe_times(path, start=0.0, end=None):
    """关键帧的时间（只读包的信息，不解码；两小时的课一两秒）。读不到时返回 []。"""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,flags",
                            "-of", "csv=p=0", path], capture_output=True, text=True, timeout=300)
    except Exception:
        return []
    ts = []
    for line in r.stdout.splitlines():
        a = line.strip().split(",")
        if len(a) >= 2 and "K" in a[1]:
            try: ts.append(float(a[0]))
            except ValueError: pass
    ts.sort()
    return [t for t in ts if t >= start - 1e-3 and (end is None or t < end)]

def _keyframe_stream(path, info, start, end):
    """按顺序产出 (t, 图像)：只解关键帧。时间取自 ffmpeg 的 showinfo（每帧一行），不靠数数，不会错位。"""
    global VSYNC
    import re
    for opt in ([VSYNC] if VSYNC else ["-fps_mode", "-vsync"]):
        args = ["ffmpeg", "-nostdin", "-hide_banner", "-skip_frame", "nokey"]
        if start: args += ["-ss", f"{start:.3f}"]
        args += ["-i", path, "-vf", "showinfo", opt, "passthrough", "-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        ow, oh = info["w"], info["h"]; n = ow * oh * 3
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=n * 2)
        tq = queue.Queue(); fq = queue.Queue(maxsize=3); stop = threading.Event()

        errors = []

        def errs():
            for line in iter(p.stderr.readline, b""):
                m = re.search(rb"Parsed_showinfo.*?\bpts_time:\s*(-?[0-9.]+)", line)
                if m: tq.put(float(m.group(1)))
            tq.put(None)

        def pump():
            try:
                while not stop.is_set():
                    buf = p.stdout.read(n)
                    if not buf: break
                    if len(buf) != n: raise OSError("视频帧数据不完整")
                    while not stop.is_set():
                        try: fq.put(buf, timeout=0.2); break
                        except queue.Full: pass
            except Exception as e:
                errors.append(e)
            finally:
                while not stop.is_set():
                    try: fq.put(None, timeout=0.2); break
                    except queue.Full: pass

        te = threading.Thread(target=errs, daemon=True); tp = threading.Thread(target=pump, daemon=True)
        te.start(); tp.start(); got = 0
        try:
            while True:
                buf = fq.get()
                if buf is None:
                    if errors: raise errors[0]
                    if p.wait() and (got or VSYNC or opt == "-vsync"):
                        raise RuntimeError("FFmpeg 关键帧解码中断，请检查视频文件。")
                    break
                try: pt = tq.get(timeout=30)
                except queue.Empty: pt = None
                if pt is None: raise RuntimeError("未能读取关键帧时间戳。")
                t = (start or 0.0) + pt
                if end is not None and t >= end: break
                got += 1
                yield t, np.frombuffer(buf, np.uint8).reshape(oh, ow, 3)
        finally:
            stop.set()
            if p.poll() is None: p.kill()
            for f in (p.stdout, p.stderr):
                try: f.close()
                except Exception: pass
            p.wait(); tp.join(timeout=2); te.join(timeout=2)
        if got:
            VSYNC = opt; return

def keyframe_frames(path, info, start, end, look, fps=2.0):
    """快速模式的取帧：平时只产出关键帧；每拿到一个新的关键帧，先问 look(t0, 图0, t1, 图1) 这两个关键帧之间要不要加密，
    要就回到上一个关键帧，把这一段按每 0.5 秒一帧解出来先产出（不含两头），再产出新的关键帧。
    产出 (t, 图像, 是否关键帧)。"""
    # 连着几段都要补时（翻页、推拉常常持续好几秒），沿用同一个 ffmpeg 接着往下解，不每段重新开一个（开一个要几十毫秒，还要重新定位）
    prev = None; dense = None; nxt = None
    try:
        for t, frame in _keyframe_stream(path, info, start, end):
            if prev is not None and look(prev[0], prev[1], t, frame):
                if dense is None or nxt is None or nxt[0] > prev[0] + 0.75:
                    if dense is not None: dense.close()
                    dense = _read_frames(path, info, fps, None, False, prev[0], end, hw=False); nxt = None
                while True:
                    if nxt is None: nxt = next(dense, None)
                    if nxt is None or nxt[0] >= t - 0.25: break
                    if nxt[0] > prev[0] + 0.25: yield nxt[0], nxt[1], False
                    nxt = None
            elif dense is not None:
                dense.close(); dense = None; nxt = None
            yield t, frame, True
            prev = (t, frame)
    finally:
        if dense is not None: dense.close()

def sample_frames(path, info, times, width):
    """在给定的若干时间点各取一帧小图（跳到该时间点之前最近的关键帧，只解那一帧）。返回按时间排好的图像列表。
    开头的快速扫描只要一百多张样本。原来的做法是把这段录像的关键帧全解出来再挑：有的录像每半秒一个关键帧，
    两小时就是一万四千个，要解一百秒；这样取，用时只和样本数有关（150 张约两三秒）。"""
    ow = width if width and width < info["w"] else info["w"]
    oh = int(round(info["h"] * ow / info["w"] / 2)) * 2
    n = ow * oh * 3

    def one(t):
        try:
            r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-noaccurate_seek", "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1",
                                "-vf", f"scale={ow}:{oh}:flags=area", "-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
            if len(r.stdout) >= n: return np.frombuffer(r.stdout[:n], np.uint8).reshape(oh, ow, 3).copy()
        except Exception:
            pass
        return None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:              # 每个只解一帧，几秒钟就结束
        return [f for f in pool.map(one, times) if f is not None]

def keyframe_interval(path, start=0.0):
    """视频的关键帧间隔（秒）。只看开头 60 秒。"""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                        "-show_entries", "frame=best_effort_timestamp_time", "-of", "csv=p=0",   # 新旧版 ffprobe 都有这个字段
                        "-read_intervals", f"{start:.3f}%+60", path], capture_output=True, text=True)
    ts = []
    for line in r.stdout.split():
        try: ts.append(float(line.strip(",").split(",")[0]))
        except ValueError: pass
    if len(ts) < 3: return None
    return float(np.median(np.diff(ts)))

def _pack(m):
    return np.packbits(m.astype(bool), axis=None)

def _unpack(b, shape):
    return np.unpackbits(b, count=shape[0] * shape[1]).reshape(shape).astype(bool)

def lab_f(img):
    return cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)

def vmax(img):
    b, g, r = cv2.split(img)
    return cv2.max(cv2.max(b, g), r)

def med3(a, b, c):
    return np.maximum(np.minimum(a, b), np.minimum(np.maximum(a, b), c))

def remove_small(mask, min_area):
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    if n <= 1: return mask.astype(bool)
    keep = st[:, cv2.CC_STAT_AREA] >= min_area; keep[0] = False
    return keep[lab]

def text_like(mask):
    """只保留像字的笔画：去掉很小的噪点、很长的横线（板框边缘）和很长的竖线（擦痕、板边）。"""
    H, W = mask.shape
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    if n <= 1: return mask.astype(bool)
    w, h, a = st[:, 2], st[:, 3], st[:, 4]
    keep = (a >= 8) & (w < 0.3 * W) & (h < 0.45 * H) & ~((w > 0.1 * W) & (w > 6 * h))
    keep[0] = False
    return keep[lab]

def containment(a, b_dil):
    na = int(a.sum())
    return 1.0 if na == 0 else float((a & b_dil).sum()) / na

# ============================================================================ 黑板颜色模型

class BoardColor:
    """判断像素是否"黑板色"。绿板用 Lab 的 a 通道（偏绿），黑板用亮度。"""
    def __init__(self, mode, a_thr=120.0, L_thr=90.0):
        self.mode, self.a_thr, self.L_thr = mode, a_thr, L_thr

    def mask(self, lab, loose=False):
        if self.mode == "green":
            thr = getattr(self, "a_loose", self.a_thr) if loose else self.a_thr
            return (lab[..., 1] < thr) & (lab[..., 0] > 25) & (lab[..., 0] < 175)
        return lab[..., 0] < self.L_thr

    @staticmethod
    def estimate(labs):
        a = np.concatenate([l[..., 1].ravel()[::7] for l in labs])
        L = np.concatenate([l[..., 0].ravel()[::7] for l in labs])
        green = a < 121
        if green.mean() > 0.06:
            ab = float(np.median(a[green]))
            bc = BoardColor("green", a_thr=float(np.clip((ab + 128) / 2, 112, 124)))
            bc.a_loose = float(np.clip(128 - 0.2 * (128 - ab), 118, 126))   # 板边偏灰时用的宽松阈值
            return bc
        t, _ = cv2.threshold(L.astype(np.uint8).reshape(-1, 1), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return BoardColor("dark", L_thr=float(min(t, 110)))

def board_color_from(crops):
    """手动框出了黑板时，直接用框里的像素确定板面颜色（有的摄像头颜色很淡，绿板只比灰墙偏绿一点点）。"""
    px = np.concatenate([c.reshape(-1, 3)[::5] for c in crops])
    L, a = px[:, 0], px[:, 1]
    core = px[(L > np.percentile(L, 10)) & (L < np.percentile(L, 70))]      # 去掉粉笔字和反光
    a0 = float(np.median(core[:, 1])); L90 = float(np.percentile(core[:, 0], 90))
    if a0 < 126.5:
        bc = BoardColor("green", a_thr=float(min(127.0, a0 + max(2.5, 0.5 * (128 - a0)))))
        bc.a_loose = float(min(127.5, bc.a_thr + max(1.0, 0.2 * (128 - a0))))
        return bc
    return BoardColor("dark", L_thr=float(min(L90 + 20, 140)))

def fit_bg(lab_img, size=160, init_mask=None):
    """鲁棒二次曲面拟合板面底色（Lab）。粉笔、人、投影仪都作为离群点剔除。"""
    H, W = lab_img.shape[:2]
    h = max(8, int(round(H * size / W)))
    s = cv2.resize(lab_img, (size, h), interpolation=cv2.INTER_AREA).reshape(-1, 3)
    ys, xs = np.mgrid[0:h, 0:size].astype(np.float32)
    xs = (xs / size * 2 - 1).ravel(); ys = (ys / h * 2 - 1).ravel()
    A = np.stack([np.ones_like(xs), xs, ys, xs * xs, xs * ys, ys * ys], 1)
    Ls = s[:, 0]
    if init_mask is not None:            # 用"黑板色"像素做初始内点（深色衣服不会被当成黑板）
        mask = cv2.resize(init_mask.astype(np.uint8), (size, h), interpolation=cv2.INTER_NEAREST).ravel() > 0
        if mask.mean() < 0.2: mask = Ls <= np.percentile(Ls, 70)
    else:
        mask = Ls <= np.percentile(Ls, 70)
    coef = None
    for _ in range(4):
        if mask.sum() < 30: break
        coef, *_ = np.linalg.lstsq(A[mask], s[mask], rcond=None)
        res = np.linalg.norm(s - A @ coef, axis=1)
        sig = 1.4826 * np.median(res[mask]) + 1e-3
        mask = res < max(2.5 * sig, 6.0)
    if coef is None:
        coef, *_ = np.linalg.lstsq(A, s, rcond=None)
    pred = (A @ coef).reshape(h, size, 3).astype(np.float32)
    return cv2.resize(pred, (W, H), interpolation=cv2.INTER_LINEAR)

# ============================================================================ 黑板矩形检测

DET_W = 960   # 检测用的缩小宽度

def detection_frame(frame):
    """板书和幻灯片需要同一尺寸时，共用一次缩放。其他分辨率保留各自的取整方式。"""
    h, w = frame.shape[:2]
    size = (DET_W, int(round(h * DET_W / w)))
    if FAST and size == (w // 2, h // 2):
        return slide_capture.half(frame)
    return cv2.resize(frame, size, interpolation=cv2.INTER_AREA)

def find_rects(lab, bc, min_w=0.15, min_h=0.08, m=None):
    """在缩小图里找"黑板色"的大矩形（每块板一个）。被老师挡成两半的同一块板会被合并。
    min_w / min_h：板最小的宽 / 高（占画面的比例）；手动框了比较小的板时会调小。"""
    H, W = lab.shape[:2]
    m = (bc.mask(lab) if m is None else m).astype(np.uint8)       # m：调用方已经算好的“黑板色”掩膜（同一张图），省一次
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, ell(3))
    m = cv2.erode(m, ell(5))                               # 切断相邻板块之间的细边框
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rects = []
    for c in cnts:
        x, y, w, h = cv2.boundingRect(c)
        if w < 0.4 * min_w * W or h < min_h * H: continue
        filled = np.zeros((h, w), np.uint8); cv2.drawContours(filled, [c - [x, y]], -1, 1, -1)
        if filled.mean() < 0.7: continue
        rects.append([x - 2, y - 2, w + 4, h + 4])
    # 合并同一行、上下边对齐、左右相邻的矩形（老师站在板前把板切成两半）
    rects.sort(key=lambda r: r[0])
    merged = []
    for r in rects:
        for q in merged:
            if abs(q[1] - r[1]) <= 4 and abs(q[3] - r[3]) <= 5 and r[0] - (q[0] + q[2]) < 0.12 * W:
                x0 = min(q[0], r[0]); x1 = max(q[0] + q[2], r[0] + r[2])
                q[0], q[2] = x0, x1 - x0; q[1] = min(q[1], r[1]); break
        else:
            merged.append(list(r))
    return [tuple(r) for r in merged if r[2] >= min_w * W]

def rect_limits(cinfo, info):
    """找板时用的最小宽 / 高：比最小的那块板再小一些。自动识别的板都比默认值大，结果不变。"""
    if not cinfo: return 0.15, 0.08
    mw = min((c["x1"] - c["x0"]) for c in cinfo) / info["w"]
    mh = min(min(c["heights"]) for c in cinfo) / info["h"]
    return min(0.15, 0.6 * mw), min(0.08, 0.5 * mh)

def manual_columns(settings, frames, labs, info):
    """把手动框的黑板变成"列"。返回 (列, 板面颜色)；框选时的画面在这个视频里找不到时返回 None（改用自动识别）。
    手动框的位置不用很准：会用同一位置自动找到的板边来校正左右边界和板高。"""
    s = info["w"] / DET_W
    layouts = settings["layouts"]
    matcher = slide_capture.LayoutMatcher(settings, info["w"], info["h"])
    with_boards = {i for i, L in enumerate(layouts) if L["boards"]}
    hit = [i for i, f in enumerate(frames) if matcher.match(f)[0] in with_boards]
    if len(hit) < max(2, 0.03 * len(frames)):
        print("    手动框的黑板位置和这个视频的画面对不上（换了教室或机位？），改为自动找黑板。")
        return None
    boards = [b for L in layouts for b in L["boards"]]
    crops = []
    for i in hit[:60]:
        for b in boards:
            c = labs[i][int(b["y"] / s):int((b["y"] + b["h"]) / s), int(b["x"] / s):int((b["x"] + b["w"]) / s)]
            if c.size: crops.append(c)
    bc = board_color_from(crops)
    W, H = info["w"] / s, info["h"] / s
    mw = min(0.15, 0.6 * min(b["w"] for b in boards) / info["w"]); mh = min(0.08, 0.5 * min(b["h"] for b in boards) / info["h"])
    per_frame = [find_rects(labs[i], bc, mw, mh) for i in hit]
    out = []
    for b in boards:
        x0, x1, y, h = b["x"], b["x"] + b["w"], b["y"], b["h"]
        got = []
        for rs in per_frame:
            for (rx, ry, rw, rh) in rs:
                RX0, RX1, RY, RH = rx * s, (rx + rw) * s, ry * s, rh * s
                if min(RX1, x1) - max(RX0, x0) < 0.7 * (x1 - x0): continue
                if abs((RX1 - RX0) - (x1 - x0)) > 0.25 * (x1 - x0) or abs(RH - h) > 0.2 * h: continue
                if not b["movable"] and abs(RY - y) > 0.15 * h: continue
                got.append((RX0, RX1, RY, RH))
        refined = len(got) >= 3
        if refined:
            g = np.median(np.array(got), axis=0)
            x0, x1, h = int(g[0]), int(g[1]), float(g[3])
            if not b["movable"]: y = int(round(g[2]))
        out.append(dict(x0=int(max(0, x0)), x1=int(min(info["w"], x1)), heights=[float(h)],
                        fixed_y=None if b["movable"] else int(y),
                        max_tracks=int(b["count"]) if b["movable"] else 1, seen=len(hit) / len(frames),
                        manual=True, h_tol=0.04 if refined else 0.12, _name=b["name"], _y=y))
    # 命名：按左右顺序；同一左右位置上下有几块固定板时再加"上/下"
    out.sort(key=lambda c: (c["x0"], c["_y"]))
    groups = []
    for c in out:
        for g in groups:
            if min(c["x1"], g[0]["x1"]) - max(c["x0"], g[0]["x0"]) > 0.5 * min(c["x1"] - c["x0"], g[0]["x1"] - g[0]["x0"]):
                g.append(c); break
        else:
            groups.append([c])
    base = {1: ["板"], 2: ["左", "右"], 3: ["左", "中", "右"]}.get(len(groups), [f"第{i + 1}列" for i in range(len(groups))])
    used = set()
    for gi, g in enumerate(groups):
        g.sort(key=lambda c: c["_y"])
        sub = [""] if len(g) == 1 else ({2: ["上", "下"], 3: ["上", "中", "下"]}.get(len(g)) or [str(k + 1) for k in range(len(g))])
        for c, sfx in zip(g, sub):
            nm = c.pop("_name") or (base[gi] + sfx)
            nm = "".join(ch for ch in nm if ch not in '\\/:*?"<>| ')[:8] or (base[gi] + sfx)
            while nm in used: nm += "'"
            used.add(nm); c["name"] = nm; c.pop("_y")
    out = [c for g in groups for c in g]
    for c in out:
        kind = "固定" if c["fixed_y"] is not None else f"可推拉，{c['max_tracks']} 块"
        print(f"    {c['name']}（手动，{kind}）: x={c['x0']}–{c['x1']}，板高 {int(c['heights'][0])}")
    return out, bc

def pass1(path, info, args, settings=None):
    slides_only = getattr(args, "no_board", False)
    print("[1/3] 读取幻灯片预览 ..." if slides_only else "[1/3] 快速扫描视频，寻找黑板 ...", flush=True)
    s = info["w"] / DET_W
    frames = []
    start, end = args.start, args.end
    span = (end or info["dur"]) - start
    # 只解码关键帧来取样（不用把整个视频解码一遍）；关键帧太稀疏时才退回按时间间隔取样
    # 直接跳到各个时间点取帧，不再先探测关键帧间隔（那一步要一秒，而这种取法不管关键帧多密多稀都一样快）
    if span > 0:
        k = int(max(20, min(60 if FAST else 150, span / 2.0)))                 # 样本数：最多 150 张（快速模式 60 张），录像很短时少取
        times = [start + span * (i + 0.5) / k for i in range(k)]
        if slides_only:
            # 只取原本用作预览的中间样本。该时间点解码失败时仍按原方法取样。
            preview = sample_frames(path, info, [times[k // 2]], DET_W)
            if preview: return [], None, preview
        frames = sample_frames(path, info, times, DET_W)
    if len(frames) < 20:
        frames = []
        heat = thermal.Guard() if thermal is not None else None      # 过热保护：开头的快速扫描也受它管
        for t, f in read_frames(path, info, width=DET_W, fps=max(0.02, min(1.0, 150.0 / max(span, 1))), start=start, end=end):
            if heat is not None: heat.check()
            frames.append(f.copy())
            if len(frames) >= 150: break
    frames = frames[:200]
    if not frames: sys.exit("视频解码失败。")
    if slides_only: return [], None, frames
    labs = [lab_f(f) for f in frames]
    bc = BoardColor.estimate(labs)
    if args.roi:
        x, y, w, h = args.roi
        return [dict(name="板", x0=x, x1=x + w, heights=[h], fixed_y=y, max_tracks=1, seen=1.0)], bc, frames
    if settings and any(L["boards"] for L in settings["layouts"]):
        mc = manual_columns(settings, frames, labs, info)
        if mc is not None:
            return mc[0], mc[1], frames
    per_frame = [find_rects(l, bc) for l in labs]
    # 按左右范围聚类成"列"
    cols = []
    for i, rs in enumerate(per_frame):
        for (x, y, w, h) in rs:
            for c in cols:
                cx0, cx1 = np.median(c["x0"]), np.median(c["x1"])
                inter = max(0, min(cx1, x + w) - max(cx0, x)); uni = max(cx1, x + w) - min(cx0, x)
                if inter / uni > 0.7:
                    c["x0"].append(x); c["x1"].append(x + w); c["h"].append(h); c["y"].append(y); c["f"].append(i); break
            else:
                cols.append(dict(x0=[x], x1=[x + w], h=[h], y=[y], f=[i]))
    nfr = len(frames)
    # 黑板只在一小部分时间里出现（大部分时间是电脑画面）也要找到：出现在 4% 以上的取样画面里就算
    cols = [c for c in cols if len(set(c["f"])) >= max(4, 0.04 * nfr)]
    cols.sort(key=lambda c: -len(c["f"]))
    out = []
    for c in cols:
        xs0, xs1 = sorted(c["x0"]), sorted(c["x1"])
        k = min(2, len(xs0) - 1)
        x0, x1 = float(xs0[k]), float(xs1[-1 - k])            # 光斑、老师会让检测偏窄，取接近最宽的
        if any(min(x1, o["x1"] / s) - max(x0, o["x0"] / s) > 0.3 * (x1 - x0) for o in out): continue
        # 高度可能有几种（比如大小不同的板），聚类后保留常见的
        hs = sorted(c["h"]); classes = []
        for h in hs:
            if classes and h - classes[-1][-1] <= max(3, 0.03 * h): classes[-1].append(h)
            else: classes.append([h])
        heights = [float(np.median(k)) * s for k in classes if len(k) >= max(3, 0.1 * len(hs))]
        if not heights: continue
        heights = [h for h in heights if h >= 0.85 * max(heights)]    # 被挡住一半的板不算一种"板高"
        # 用"黑板色"列剖面把左右边界往外扩到真正的板边（板边常有阴影、光斑，检测框会偏窄）
        X0, X1 = int(x0), int(x1)
        prof = []
        for (fi, yy, hh) in zip(c["f"], c["y"], c["h"]):
            band = bc.mask(labs[fi][int(yy + 0.15 * hh):int(yy + 0.85 * hh)], loose=True)
            prof.append(band.mean(axis=0))
        if prof:
            pf = np.median(np.stack(prof[:60]), axis=0)
            lim = int(0.05 * (X1 - X0))
            L0, L1 = X0, X1
            while X0 > 0 and L0 - X0 < lim and pf[X0 - 1] >= 0.5: X0 -= 1
            while X1 < len(pf) and X1 - L1 < lim and pf[X1] >= 0.5: X1 += 1
            x0, x1 = float(X0), float(X1)
        cnt = np.bincount(c["f"]).max()
        out.append(dict(x0=int(max(0, x0 * s)), x1=int(min(info["w"], x1 * s)), heights=heights, fixed_y=None,
                        max_tracks=int(min(6, cnt)), seen=len(set(c["f"])) / nfr))
    if not out:
        print("    没有找到黑板：只截幻灯片 / 投影画面。如果其实有黑板，可以运行「选择区域」手动框出来。")
        return [], bc, frames
    out.sort(key=lambda c: c["x0"])
    names = {1: ["板"], 2: ["左", "右"], 3: ["左", "中", "右"]}.get(len(out), [f"第{i + 1}列" for i in range(len(out))])
    for i, c in enumerate(out):
        c["name"] = names[i]
        print(f"    {c['name']}: x={c['x0']}–{c['x1']}，板高 {', '.join(str(int(h)) for h in c['heights'])}，"
              f"识别出 {c['max_tracks']} 块，出现在 {c['seen']:.0%} 的画面中")
    return out, bc, frames

# ============================================================================ 板块：定位 + 虚拟黑板 + 擦除检测

class Canvas:
    """板块坐标系里的"去人"黑板：每个像素 = 最近 3 次可见观测的中值。
    从没被看见过的像素（一直被挡着）用板面底色填充，并且不参与字迹判断。"""
    def __init__(self, shape):
        z = np.zeros(shape, np.uint8)
        self.o0, self.o1, self.o2, self.img = z.copy(), z.copy(), z.copy(), z.copy()
        self.seen = np.zeros(shape[:2], bool); self.n = 0

    def update(self, frame, vis, bg_bgr):
        first = vis & ~self.seen
        m = np.repeat(vis[..., None], 3, axis=2)
        np.copyto(self.o2, self.o1, where=m)
        np.copyto(self.o1, self.o0, where=m)
        np.copyto(self.o0, frame, where=m)
        if first.any():
            f = np.repeat(first[..., None], 3, axis=2)
            np.copyto(self.o1, frame, where=f); np.copyto(self.o2, frame, where=f)
        self.seen |= vis
        self.img = med3(self.o0, self.o1, self.o2)
        if not self.seen.all():
            self.img = np.where(self.seen[..., None], self.img, bg_bgr)
        self.n += 1

class Segmenter:
    """擦除检测状态机：维护本段内容最满的状态 best。
    已有字迹消失超过 erase_frac（默认 20%）并持续 1.5 秒 → 判定擦黑板，输出 best。
    消失得比这少（擦掉一部分改写）一律当作正常修改，没有时间限制。"""
    def __init__(self, area, args, sink):
        self.lam = args.erase_frac
        self.eps_abs = max(60, int(area * 0.0002))
        self.theta_abs = max(300, int(area * args.erase_min_area))
        self.hist_len = nfr(12, args.fps, 6)          # 保留最近约 12 秒的状态
        self.persist = nfr(1.5, args.fps, 2)          # 字迹消失要持续约 1.5 秒（至少 2 帧）才算擦除
        self.sink = sink
        self.first_t = None                           # 每个笔画像素在本段第一次出现的时间（用来算"写到一半"的时间）
        self.reset()

    def reset(self):
        self.best = None; self.cool = False; self.above = 0
        self.streak = None; self.hist = deque(maxlen=self.hist_len); self.prev_ink = None; self.last_loss = 0
        self.seg_start = None; self.cool_since = 0
        # first_t 不在这里清空：切 PPT、推走再推回来之后，板上的字还是原来那些时间写的

    def _mark(self, t, ink):
        if self.first_t is None or self.first_t.shape != ink.shape:
            self.first_t = np.full(ink.shape, np.inf, np.float32)
        new = ink & np.isinf(self.first_t)
        if new.any(): self.first_t[new] = t

    def t_half(self, rec):
        """这张截图上的字大约写到一半的时间 = 笔画像素第一次出现时间的中位数。"""
        if self.first_t is None or self.first_t.shape != rec["ink"].shape: return rec["t"]
        v = self.first_t[rec["ink"]]
        v = v[np.isfinite(v)]
        return float(np.median(v)) if v.size else rec["t"]

    def _set_best(self, cur):
        """更新"最满"的状态。t_done = 板面最后一次有明显新字的时间。"""
        b = self.best
        if b is None:
            cur["t_done"] = cur["t"]
        else:
            new = int((cur["ink"] & ~cv2.dilate(b["ink"].astype(np.uint8), ell(5)).astype(bool)).sum())
            cur["t_done"] = cur["t"] if new > max(40, 0.004 * b["n"]) else b.get("t_done", b["t"])
        self.best = cur

    def _out(self, rec, reason):
        rec.setdefault("t_done", rec["t"])
        rec["t_half"] = min(self.t_half(rec), rec["t_done"])
        self.sink(rec, self.seg_start, reason)

    def step(self, t, S, ink, img, known=None, extra=None):
        """known：虚拟黑板上"确实看见过"的区域。没看见的地方（一直被挡、或刚被判为老师残影）
        没有字不代表字被擦了，不能算作"消失"。"""
        cur = dict(t=t, S=S, ink=ink, img=img, n=int(ink.sum()))
        if extra: cur.update(extra)
        self.hist.append(cur)
        self._mark(t, ink)
        if self.best is None:
            self._set_best(cur); self.seg_start = t; self.prev_ink = ink
            return 0, 0
        Smax = cv2.dilate(S, ell(7))
        if self.cool:
            lm = self.prev_ink & (Smax < 1)
            if known is not None: lm &= known
            lost_prev = int(lm.sum())
            self.prev_ink = ink
            if lost_prev > self.eps_abs: self.last_loss = t
            if t - self.last_loss >= 3.0 or t - self.cool_since > 90:
                self.cool = False; self._set_best(cur); self.seg_start = t; self.streak = None
                # 擦掉的地方重新计时；没擦的字保留原来的书写时间
                if self.first_t is not None and self.first_t.shape == ink.shape:
                    self.first_t[~cv2.dilate(ink.astype(np.uint8), ell(5)).astype(bool)] = np.inf
            return 0, 0
        self.prev_ink = ink
        b = self.best
        lm = b["ink"] & (Smax < 0.5 * b["S"])
        if known is not None: lm &= known
        lost = int(lm.sum())
        eps = max(self.eps_abs, 0.008 * b["n"])
        theta = max(self.theta_abs, self.lam * b["n"])
        if lost < theta:
            # 没擦，或者只擦了一小部分（改写、擦掉一个圈）：正常内容。
            # best 只在字不比它少时更新，所以慢慢擦也会累积到阈值，不会被"小修改"一点点吃掉。
            self.above = 0; self.streak = None
            if cur["n"] >= b["n"] - eps: self._set_best(cur)
        else:
            if self.streak is None: self.streak = t
            self.above += 1
            if self.above >= self.persist:
                self.emit("擦除前", self.streak)
                self.cool = True; self.cool_since = t; self.last_loss = t
        return lost, theta

    def emit(self, reason, before=None):
        b = self.best
        if b is None: return
        self._out(b, reason)
        pool = [h for h in self.hist if (before is None or h["t"] < before) and h["t"] > b["t"]]
        if pool:
            h = max(pool, key=lambda z: z["n"])
            if h["n"] > b["n"]:
                self._out(h, reason)

    def flush(self, reason):
        if self.best is not None and not self.cool:
            self.emit(reason)
            if self.hist and self.hist[-1]["t"] != self.best["t"]:
                h = self.hist[-1]
                more = int((h["ink"] & ~cv2.dilate(self.best["ink"].astype(np.uint8), ell(5)).astype(bool)).sum())
                h.setdefault("t_done", h["t"] if more > max(40, 0.004 * self.best["n"]) else self.best.get("t_done", h["t"]))
                self._out(h, reason)
        elif self.cool and self.hist:
            self._out(self.hist[-1], reason)
        self.reset()

_PROF = dict(frame=None, rows={})      # Track.profile 的缓存：当前这一帧里各列的行剖面（留着这一帧的引用，所以不会认错帧）

class Track:
    """一块板（在它自己的坐标系里）：虚拟黑板 + 擦除检测。"""
    def __init__(self, tid, col, Hp, y, info, bc, args, sink):
        self.col = col; self.tid = tid; self.name = f"{col['name']}{tid}"
        mx = int(round((col["x1"] - col["x0"]) * 0.002)); self.my = int(round(Hp * 0.012))
        self.x0, self.x1 = col["x0"] + mx, col["x1"] - mx
        self.Hfull = int(Hp); self.Hp = self.Hfull - 2 * self.my
        self.y = int(y); self.dx = 0; self.stable = 0; self.last_seen = -1e9
        self.W = self.x1 - self.x0
        self.FH = info["h"]
        self.bc = bc; self.args = args
        Wp, Hp = self.W, self.Hp
        self.k_top = odd(Wp / 70)
        self.k_thick = odd(Wp / 85)
        self.k_dil = odd(Wp / 40 * args.occ_margin)
        self.band = max(4, int(round(0.01 * Wp)))
        self.motion = deque(maxlen=nfr(4, args.fps, 2)); self.prev_gray = None; self.prev_occ = None
        self.warm = nfr(4, args.fps, 4)                # 虚拟黑板至少更新这么多次后才开始判断擦除
        self.bg_every = nfr(6 if FAST else 1.5, args.fps, 1)     # 板面底色多久重新拟合一次（光照变得慢；快速模式下隔得久一些）
        self.edge_every = nfr(10, args.fps, 5)
        self.scan_every = nfr(2, args.fps, 1)
        self.bg = None; self.bg_age = 99
        self.abs_thr = 20.0; self.ratio_thr = 0.25
        self.min_comp = max(4, int(Wp * Hp / 120000))
        self.canvas = None; self.quick = None; self.ref = None
        self.lastS = None; self.win = None; self.reg_dbg = None; self.edge_cut = None; self.edge_age = 0
        self.cover = None; self.reg_score = 0.0; self.scan_tick = 0
        self.last_raw = None; self.last_cov = None; self.last_refine = -1e9
        self.last_g4 = None; self.last_pos = None; self.last_full = -1e9; self.n_skip = 0; self.n_full = 0; self.n_ghost = 0
        self.seg = Segmenter(Wp * Hp, args, functools.partial(sink, self))
        # 真实画面库：最近 2 分钟的每一帧 + 更早的每 10 秒一帧（最多约 25 分钟）
        self.bank = deque(maxlen=nfr(120, args.fps, 20)); self.bank_old = deque(maxlen=150)
        self.last_dbg = None

    def crop(self, frame, y=None, dx=None):
        """按板的位置（上下 y、左右微小偏移 dx）裁出板面。超出画面的部分补 0 并标为不可见。"""
        y0 = (self.y if y is None else y) + self.my; y1 = y0 + self.Hp
        x0 = self.x0 + (self.dx if dx is None else dx); x1 = x0 + self.W
        FH, FW = frame.shape[:2]
        if y0 >= 0 and y1 <= FH and x0 >= 0 and x1 <= FW:
            return np.ascontiguousarray(frame[y0:y1, x0:x1]), None
        out = np.zeros((self.Hp, self.W, 3), np.uint8); valid = np.zeros((self.Hp, self.W), bool)
        a, b = max(0, y0), min(FH, y1); c, d = max(0, x0), min(FW, x1)
        if b > a and d > c:
            out[a - y0:b - y0, c - x0:d - x0] = frame[a:b, c:d]; valid[a - y0:b - y0, c - x0:d - x0] = True
        return out, valid

    def crop_wide(self, frame, img, valid):
        """板面四周各多留 MARGIN 的画面（到画面边缘为止）。返回 (图, (板面在图里的上沿, 左沿))；板面有一部分在画面外时就用板面本身。"""
        if valid is not None or MARGIN <= 0: return img, (0, 0)
        y0 = self.y + self.my; x0 = self.x0 + self.dx
        py, px = int(round(MARGIN * self.Hp)), int(round(MARGIN * self.W))
        a, b = max(0, y0 - py), min(frame.shape[0], y0 + self.Hp + py)
        c, d = max(0, x0 - px), min(frame.shape[1], x0 + self.W + px)
        return np.ascontiguousarray(frame[a:b, c:d]), (y0 - a, x0 - c)

    # ---------------------------------------------------------------- 上下位置配准
    M, S = 16, 12

    def profile(self, frame, r0, r1):
        a, b = int(self.x0 + 0.05 * self.W), int(self.x1 - 0.05 * self.W)
        out = np.zeros(r1 - r0, np.float32)
        q0, q1 = max(0, r0), min(self.FH, r1)
        if q1 > q0:
            # 同一帧里对板框要试好几个位置（每块板、每个候选位置各一次），每次都要这一列各行的“黑板色比例”。
            # 整列只算一次，之后取其中一段。逐行算的结果和分段算的完全一样。
            if _PROF["frame"] is not frame: _PROF["frame"] = frame; _PROF["rows"] = {}
            rows = _PROF["rows"].get((a, b, id(self.bc)))
            if rows is None:
                rows = _PROF["rows"][(a, b, id(self.bc))] = self.bc.mask(lab_f(frame[:, a:b:6])).mean(axis=1)
            out[q0 - r0:q1 - r0] = rows[q0:q1]
        return out

    def set_ref(self, frame, y):
        self.ref = self.profile(frame, y - self.M, y + self.Hfull + self.M)
        # 用剖面找到板面内部（去掉上下板框和粉笔槽），再往里收一点
        inside = np.nonzero(self.ref >= 0.35)[0]
        if len(inside) > 0.5 * self.Hfull:
            top, bot = inside[0] - self.M, inside[-1] - self.M
            pad = 3
            self.my = int(top + pad); self.Hp = int(bot - top + 1 - 2 * pad)

    def covered_frame_rows(self, r0, r1, cover):
        """帧里 [r0, r1) 这些行中，被别的（前面的）板挡住的行。"""
        m = np.zeros(r1 - r0, bool)
        for a, b in cover or ():
            a, b = max(a, r0), min(b, r1)
            if b > a: m[a - r0:b - r0] = True
        return m

    def cover_rows(self, y, cover):
        """板面裁剪图（Hp 行）里被前面的板挡住的行。"""
        r0 = y + self.my
        return self.covered_frame_rows(r0, r0 + self.Hp, cover)

    def register(self, frame, y0, cover=None):
        """用"黑板色"行剖面的梯度（主要是上下板框两条边）做一维匹配，精确到 1 像素。失败返回 None。
        cover：被前面的板挡住的帧行区间。这些行不参与匹配（交错的推拉黑板，后面那块只露出一部分）。"""
        M, S, L = self.M, self.S, len(self.ref)
        r0 = y0 - M - S
        p = self.profile(frame, r0, r0 + L + 2 * S)
        valid = ~self.covered_frame_rows(r0, r0 + L + 2 * S, cover)
        dp = np.diff(p); vd = valid[1:] & valid[:-1]
        dr_full = np.diff(self.ref)
        best, k = -1.0, 0
        if _SWV is not None and len(dp) >= 2 * S + L - 1 and vd[:2 * S + L - 1].all():
            # 没有被挡住的行（绝大多数情况）：所有错位一次算完，结果和下面逐个错位算的一样，只是快得多
            W = _SWV(dp[:2 * S + L - 1], L - 1)
            seg = W - W.mean(axis=1, keepdims=True); dr = dr_full - dr_full.mean()
            c = (seg @ dr) / (np.linalg.norm(seg, axis=1) * np.linalg.norm(dr) + 1e-6)
            k = int(np.argmax(c)); best = float(c[k])
            if not best > -1.0: best, k = -1.0, 0
            self.reg_score = best
            return None if best < 0.5 else y0 - S + k
        for j in range(2 * S + 1):
            v = vd[j:j + L - 1]
            if v.sum() < 0.25 * L: continue
            seg = dp[j:j + L - 1][v]; dr = dr_full[v]
            seg = seg - seg.mean(); dr = dr - dr.mean()
            c = float(seg @ dr) / (np.linalg.norm(seg) * np.linalg.norm(dr) + 1e-6)
            if c > best: best, k = c, j
        self.reg_score = best
        if best < 0.5: return None
        # 注意：参考剖面不随时间更新。若用"当前对齐结果"去更新参考，对齐有一两个像素的偏差就会
        # 被写进参考，下一次再偏一点，位置会越漂越远（实测上板曾从 228 漂到 280）。
        return y0 - S + k

    def quick_ink(self, img):
        """用于"这是哪块板"匹配的粗略字迹图（半分辨率）。"""
        sm = cv2.resize(img, (img.shape[1] // 2, img.shape[0] // 2), interpolation=cv2.INTER_AREA)
        V = vmax(sm)
        th = V.astype(np.int16) - cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(odd(self.W / 140))).astype(np.int16)
        return th >= self.abs_thr

    # ---------------------------------------------------------------- 遮挡（老师、投影仪等）
    def occluder(self, img):
        """找出挡住板面的东西（老师、投影仪、话筒……）。在半分辨率上算（遮挡区本来就要外扩二三十像素，
        半分辨率足够），最后放大回原尺寸。"""
        H0, W0 = img.shape[:2]
        h2 = cv2.resize(img, (W0 // 2, H0 // 2), interpolation=cv2.INTER_AREA)
        lab = lab_f(h2)
        if self.bg is None or self.bg_age >= self.bg_every:
            bgh = fit_bg(lab, init_mask=self.bc.mask(lab)); self.bg_age = 0
            self.bg_half = bgh
            self.bg = cv2.resize(bgh, (W0, H0), interpolation=cv2.INTER_LINEAR)
            self.bg_bgr = cv2.cvtColor(np.clip(self.bg, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)
        self.bg_age += 1
        d = lab - self.bg_half
        D = np.sqrt((0.5 * d[..., 0]) ** 2 + (1.5 * d[..., 1]) ** 2 + (1.5 * d[..., 2]) ** 2)
        bb = max(2, self.band // 2)                               # 边缘一圈（板框）不参与判断
        D[:bb] = 0; D[-bb:] = 0; D[:, :bb] = 0; D[:, -bb:] = 0
        gray = cv2.cvtColor(h2, cv2.COLOR_BGR2GRAY)
        if self.prev_gray is not None and self.prev_gray.shape == gray.shape:
            mv = (cv2.absdiff(gray, self.prev_gray) > 18).astype(np.uint8)
            self.motion.append(cv2.morphologyEx(mv, cv2.MORPH_OPEN, ell(3)))
        self.prev_gray = gray
        motion = np.zeros_like(gray, np.uint8)
        for m in self.motion: motion |= m
        kt = max(3, int(self.k_thick / 2) | 1)                  # 原分辨率核大小的一半（向下取奇数）
        motion = cv2.dilate(motion, ell(kt))
        Hh, Ww = gray.shape
        k = ell(kt)
        hi = cv2.morphologyEx((D > 24).astype(np.uint8), cv2.MORPH_OPEN, k)
        n, lab_cc, st, _ = cv2.connectedComponentsWithStats(hi, connectivity=8)
        occ = np.zeros((Hh, Ww), np.uint8)
        if n > 1:
            x, y, w, h, a = st[:, 0], st[:, 1], st[:, 2], st[:, 3], st[:, 4]
            e = bb + 2
            keep = (y + h >= Hh - e) | (y <= e) | (x <= e) | (x + w >= Ww - e) | (a > 0.15 * Hh * Ww)
            mov = np.bincount(lab_cc[motion > 0].ravel(), minlength=n)
            keep |= mov > 0.02 * a
            keep[0] = False
            occ = keep[lab_cc].astype(np.uint8)
        # 滞后阈值：和老师主体相连、颜色差异小一些的部分（比如深色裤子在偏灰的板边）也算遮挡
        mid = cv2.morphologyEx((D > 13).astype(np.uint8), cv2.MORPH_OPEN, k)
        n2, lab2, st2, _ = cv2.connectedComponentsWithStats(mid, connectivity=8)
        if n2 > 1:
            hit = np.bincount(lab2[(occ > 0) | (motion > 0)].ravel(), minlength=n2) > 0
            hit[0] = False
            occ |= hit[lab2].astype(np.uint8)
        occ = cv2.morphologyEx(occ, cv2.MORPH_CLOSE, ell(kt))
        # 逐像素的颜色检查：明显比板面暗、或者带颜色但不亮的像素，不可能是粉笔或板面，
        # 一律当作遮挡（漏检的深色衣服、头发、皮肤等）。粉笔比板面亮，擦痕也偏亮，都不受影响。
        dL = self.bg_half[..., 0] - lab[..., 0]
        chroma = np.sqrt(d[..., 1] ** 2 + d[..., 2] ** 2)
        odd_px = ((dL > 20) | ((chroma > 20) & (dL > -15))).astype(np.uint8)
        odd_px[:bb] = 0; odd_px[-bb:] = 0; odd_px[:, :bb] = 0; odd_px[:, -bb:] = 0
        odd_px = cv2.morphologyEx(odd_px, cv2.MORPH_OPEN, ell(3))
        occ |= cv2.dilate(odd_px, ell(5))
        # 和上一帧的遮挡区合并（老师的边缘容易漏掉）
        if self.prev_occ is not None and self.prev_occ.shape == occ.shape:
            occ_now = occ.copy(); occ |= self.prev_occ
            self.prev_occ = occ_now
        else:
            self.prev_occ = occ.copy()
        occ = cv2.dilate(occ, ell((int(self.k_dil / 2) | 1) + 2))
        return cv2.resize(occ, (W0, H0), interpolation=cv2.INTER_NEAREST).astype(bool)

    def drop_dark_ghosts(self):
        """黑板上不会有"比板面暗很多的一大块"——那只能是漏检、被画进虚拟黑板的老师（深色衣服、头发）。
        把这些像素当作"没看见过"：不参与字迹判断（否则它们的边缘会被当成字，消失时又被当成擦黑板），
        截图里用板面底色填充；等下次露出来时直接用新画面覆盖。"""
        H0, W0 = self.canvas.img.shape[:2]
        L = cv2.cvtColor(cv2.resize(self.canvas.img, (W0 // 2, H0 // 2), interpolation=cv2.INTER_AREA),
                         cv2.COLOR_BGR2LAB)[..., 0].astype(np.float32)
        dark = ((self.bg_half[..., 0] - L) > 22).astype(np.uint8)
        kt = max(3, int(self.k_thick / 2) | 1)
        dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, ell(kt))
        if not dark.any(): return
        dark = cv2.dilate(dark, ell(5))
        m = cv2.resize(dark, (W0, H0), interpolation=cv2.INTER_NEAREST).astype(bool)
        self.canvas.seen[m] = False
        self.canvas.img[m] = self.bg_bgr[m]
        self.n_ghost += 1

    # ---------------------------------------------------------------- 粉笔
    def strength(self, img):
        V = vmax(img)
        op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top))
        th = cv2.subtract(V, op).astype(np.float32)               # 开运算不会比原图亮，差值不会是负数：和先转成小数再减完全一样
        ratio = th / np.maximum(op, 20).astype(np.float32)
        ink = (th >= self.abs_thr) & (ratio >= self.ratio_thr)
        # 粉笔字是细笔画（1080p 下一般 3–6 像素宽）。实心的亮块（手、粉笔头、磁贴、反光点）不算字。
        dist = cv2.distanceTransform(ink.astype(np.uint8), cv2.DIST_L2, 3)
        core = (dist > 4).astype(np.uint8)
        if core.any():
            ink &= ~(cv2.dilate(core, ell(11)).astype(bool))
        bx, by = max(3, int(round(0.008 * ink.shape[1]))), max(3, int(round(0.015 * ink.shape[0])))
        ink[:by] = False; ink[-by:] = False; ink[:, :bx] = False; ink[:, -bx:] = False   # 边缘的板框不算字
        # 靠边的整行/整列如果大部分不是黑板色（板框、粉笔槽、相邻的板），也不算字
        if self.edge_cut is None or self.edge_age > self.edge_every:
            bm = self.bc.mask(lab_f(img), loose=True)
            H, W = bm.shape
            rows = bm.mean(axis=1) < 0.4; cols = bm.mean(axis=0) < 0.25
            t = 0
            for i in range(int(0.08 * H)):
                if rows[i]: t = i + 1
            b = H
            for i in range(H - 1, int(0.92 * H), -1):
                if rows[i]: b = i
            l = 0
            for j in range(int(0.025 * W)):
                if cols[j]: l = j + 1
            r = W
            for j in range(W - 1, int(0.975 * W), -1):
                if cols[j]: r = j
            self.edge_cut = (t, b, l, r); self.edge_age = 0
        self.edge_age += 1
        t, b, l, r = self.edge_cut
        pad = 3
        ink[:t + pad] = False; ink[max(0, b - pad):] = False; ink[:, :l + pad] = False; ink[:, max(0, r - pad):] = False
        ink = remove_small(ink, self.min_comp)
        return np.where(ink, th, 0).astype(np.float32), ink

    def calibrate(self, img):
        V = vmax(img)
        op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top))
        th = V.astype(np.float32) - op
        low = th[th < np.percentile(th, 85)]
        if low.size == 0: return
        med = float(np.median(low)); mad = float(np.median(np.abs(low - med))) * 1.4826
        self.abs_thr = float(np.clip(med + 7 * mad, 16, 40))

    # ---------------------------------------------------------------- 每帧
    def chalk_map(self, img):
        V = vmax(img)
        th = V.astype(np.float32) - cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top)).astype(np.float32)
        return np.where(th >= self.abs_thr, th, 0).astype(np.float32)

    def refine_by_content(self, frame, y):
        """用板面上的字和虚拟黑板做相位相关，把位置校准到 1 像素以内。
        推拉黑板时板子左右也会晃几个像素，所以同时校准左右偏移。返回 (y, dx, 是否可信)。"""
        dx = self.dx; y_anchor = y
        if self.lastS is None or self.seg.best is None or self.seg.best["n"] < 300:
            return y, dx, False
        if self.win is None or self.win.shape != self.lastS.shape:
            self.win = cv2.createHanningWindow((self.W, self.Hp), cv2.CV_32F)
        ref = self.lastS
        for _ in range(3):
            a = self.chalk_map(self.crop(frame, y, dx)[0])
            if self.cover:
                cr = self.cover_rows(y, self.cover)
                if cr.mean() > 0.75: return y_anchor, self.dx, False
                a[cr] = 0; ref = self.lastS.copy(); ref[cr] = 0
            if FAST:
                # 快速模式：相位相关在缩小一半的图上做（这一步是维护板面里最费时的，缩小后快约四倍）。
                # 它本身能给出不到一个像素的偏移，缩小一半后换算回来仍有一个像素左右的精度。
                hw, hh = self.W // 2, self.Hp // 2
                if getattr(self, "win2", None) is None or self.win2.shape != (hh, hw):
                    self.win2 = cv2.createHanningWindow((hw, hh), cv2.CV_32F)
                (sx, sy), resp = cv2.phaseCorrelate(cv2.resize(ref, (hw, hh), interpolation=cv2.INTER_AREA),
                                                    cv2.resize(a, (hw, hh), interpolation=cv2.INTER_AREA), self.win2)
                sx *= self.W / hw; sy *= self.Hp / hh
            else:
                (sx, sy), resp = cv2.phaseCorrelate(ref, a, self.win)
            self.reg_dbg = (round(sx, 1), round(sy, 1), round(resp, 2))
            if resp < 0.12 or abs(sy) > 24 or abs(sx) > 24: return y_anchor, self.dx, False
            ey, ex = int(round(sy)), int(round(sx))
            if ey == 0 and ex == 0: break
            y += ey; dx += ex
        # 内容校准只允许在板框位置附近微调，避免越漂越远
        if abs(y - y_anchor) > 4 or abs(dx) > 16: return y_anchor, self.dx, False
        return y, dx, True

    def observe(self, t, frame, y, extra_occ=None, cover=None, hold=False):
        """y = 这一帧检测到的板上沿。位置变了就等它停稳（连续 2 帧不变）再更新。
        cover = 被前面的板挡住的帧行区间（交错推拉黑板时，后面那块只露出一部分）。
        hold = 只跟位置，不更新板面：推拉过程中、以及为了盯推拉而加密的那些帧。"""
        self.last_seen = t
        self.cover = cover
        raw = int(y)
        # 用板上的字校准位置（相位相关）比较费时：只在刚动过、边框定位的结果变了、被挡情况变了，
        # 或者距上次校准超过 10 秒时才做；否则沿用上次校准的位置。
        cov_sig = tuple(cover) if cover else None
        # 快速模式：板框定位的结果在几个像素内来回跳（定位本身的抖动）不算“变了”，免得几乎每帧都重新校准
        moved_raw = (self.last_raw is None or abs(raw - self.last_raw) > 6) if FAST else (raw != self.last_raw)
        if (self.stable < 3 or moved_raw or cov_sig != self.last_cov
                or t - self.last_refine >= 10):
            y, dx, sure = self.refine_by_content(frame, raw)
            self.last_refine = t; self.last_raw = raw
        else:
            y, dx, sure = self.y, self.dx, True
        if not FAST: self.last_raw = raw                 # 快速模式下和“上次校准时”的位置比，免得一点点挪远了却一直不校准
        self.last_cov = cov_sig
        tol = 4 if cover else 2                          # 被挡住一部分时边缘少，位置抖动稍大
        if ((y != self.y or dx != self.dx) if sure else (abs(y - self.y) > tol)):
            self.y = int(y); self.dx = dx; self.stable = 0; self.prev_gray = None; self.motion.clear(); self.prev_occ = None
            return
        self.stable += 1
        if self.stable < 2: return
        if hold: return
        img, valid = self.crop(frame)
        if self.canvas is None:
            self.canvas = Canvas(img.shape)
        # 板面和上次完整处理时几乎一样（没人、没写字）：跳过这一帧。每 10 秒至少完整处理一次。
        g4 = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (self.W // 4, self.Hp // 4), interpolation=cv2.INTER_AREA)
        pos = (self.y, self.dx, cov_sig)
        if (self.canvas.n >= self.warm and self.last_g4 is not None and self.last_pos == pos
                and t - self.last_full < 10):
            if int((cv2.absdiff(g4, self.last_g4) > 10).sum()) <= max(3, int(0.0005 * g4.size)):
                self.n_skip += 1
                return
        self.last_g4 = g4; self.last_pos = pos; self.last_full = t; self.n_full += 1
        occ = self.occluder(img)
        if valid is not None: occ |= ~valid
        if extra_occ is not None:
            occ |= extra_occ
        if cover:
            cr = self.cover_rows(self.y, cover)
            if cr.mean() > 0.75: return                 # 几乎整块被挡住：这一帧不更新
            pad = max(4, int(0.02 * self.Hp))
            cr = cv2.dilate(cr.astype(np.uint8)[:, None], np.ones((2 * pad + 1, 1), np.uint8)).ravel() > 0
            occ[cr] = True
        vis = ~occ if valid is None else (~occ & valid)
        self.canvas.update(img, vis, self.bg_bgr)
        self.drop_dark_ghosts()
        if self.canvas.n in (self.warm, 5 * self.warm):
            self.calibrate(self.canvas.img)
        if self.canvas.n < self.warm:
            return
        S, ink = self.strength(self.canvas.img)
        known = None
        if not self.canvas.seen.all():
            unseen = cv2.dilate((~self.canvas.seen).astype(np.uint8), ell(7)).astype(bool)
            ink &= ~unseen; S[unseen] = 0
            known = ~unseen
        self.lastS = S
        # 真实画面库：最近几分钟每一帧的板面原图 + 当时哪里被挡住 + 当时板上有哪些字。
        # 存图时从这里挑一张"字露出得最多"的真实画面，而不是输出拼出来的虚拟黑板。
        if len(self.bank) == self.bank.maxlen:
            old = self.bank[0]
            if not self.bank_old or old["t"] - self.bank_old[-1]["t"] >= 10: self.bank_old.append(old)
        # 存的是比板面四周各宽出 MARGIN 的画面（off = 板面在其中的位置）：导出图片时连同板框外面一圈一起给出，分析时只取中间的板面。
        wide, off = self.crop_wide(frame, img, valid)
        self.bank.append(dict(t=t, jpg=cv2.imencode(".jpg", wide, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes(),
                              occ=_pack(occ), shape=occ.shape, off=off))
        lost, theta = self.seg.step(t, S, ink, self.canvas.img, known)
        shadow = getattr(self.args, "shadow_obj", None)       # 影子模式（--shadow）：只旁听这一帧的字迹，不改动任何数据
        if shadow is not None: shadow.observe(self, t, ink, known)
        self.quick = None
        if self.args.debug:
            top = img.copy(); top[occ] = (top[occ] * 0.5 + np.array([0, 0, 160])).astype(np.uint8)
            bot = self.canvas.img.copy(); bot[ink] = (0, 255, 255)
            if self.seg.best is not None and not self.seg.cool:
                lm = self.seg.best["ink"] & (cv2.dilate(S, ell(5)) < 0.5 * self.seg.best["S"])
                bot[lm] = (0, 0, 255)
            if self.args.debug_log is not None:
                self.args.debug_log.write(f"{t:.1f},{self.name},{self.y},{int(ink.sum())},{lost},{int(theta)},{int(self.seg.cool)},{self.seg.best['n'] if self.seg.best else 0},{self.reg_dbg}\n")
            txt = f"{self.name} {fmt_t(t)} y={self.y} ink={int(ink.sum())} lost={lost}/{int(theta)} {'ERASING' if self.seg.cool else ''}"
            cv2.putText(top, txt, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
            self.last_dbg = np.vstack([top, bot])

    def flush(self, reason):
        self.seg.flush(reason)

    def raw_strength(self, img):
        """直接从一帧真实画面里算字迹强度（不改变跟踪状态），用来核对这一帧里字到底露出了多少。"""
        V = vmax(img)
        op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(self.k_top))
        return cv2.dilate(V.astype(np.float32) - op.astype(np.float32), ell(5))

    def _frames(self, shape, t_from):
        fs = [h for h in list(self.bank_old) + list(self.bank) if h["shape"] == shape]
        if any(h["t"] >= t_from - 1 for h in fs): fs = [h for h in fs if h["t"] >= t_from - 1]
        return fs

    def _visible(self, rec, h):
        """rec 的字在帧 h 里实际露出了哪些：该处的笔画强度至少有虚拟黑板上的一半（和判断"擦掉"用同一个标准）。
        直接看画面，所以幕布放下来、老师正在擦、被别的板挡住……都能发现。"""
        wide = cv2.imdecode(np.frombuffer(h["jpg"], np.uint8), cv2.IMREAD_COLOR)
        oy, ox = h.get("off", (0, 0)); H, W = h["shape"]
        img = wide[oy:oy + H, ox:ox + W]                           # 中间的板面
        vis = rec["ink"] & (self.raw_strength(img) >= 0.5 * rec["S"])
        self.last_wide = wide                                      # 这一帧连同四周一圈的画面，导出图片时用
        return img, vis

    def real_frame(self, rec, t_from):
        """为截图 rec 挑一张真实画面：rec 的字在这一帧里实际露出得最多；差不多多的几帧里挑人挡得最少的，
        再一样取更晚的。库里每一帧都直接在画面上核对。返回 (图, 露出比例, 帧时间, 没露出来的字)。"""
        target = rec["ink"]
        nt = int(target.sum())
        if nt == 0: return None
        res = []
        for h in self._frames(target.shape, t_from):
            img, vis = self._visible(rec, h)
            res.append((int(vis.sum()) / nt, h["t"], h))
        if not res: return None
        top = max(z[0] for z in res)
        # 只有露出比例相近的候选才需要解开遮挡掩膜，仍优先选遮挡少、时间晚的帧。
        def rank(z):
            _, t, h = z
            return round(float(_unpack(h["occ"], h["shape"]).mean()), 2), -t
        sc, t_h, h = min((z for z in res if z[0] >= top - 0.02), key=rank)
        img, vis = self._visible(rec, h)
        return self.last_wide, sc, t_h, target & ~vis

    def second_frame(self, rec, t_from, missing, t_first):
        """第一帧里有一部分字被挡住时，另找一帧真实画面，让被挡住的那些字在这一帧里露出得最多。
        返回 (图, 帧时间, 两帧合起来的露出比例)；找不到能多露出字的就返回 None。"""
        target = rec["ink"]; nt = max(1, int(target.sum())); nm = int(missing.sum())
        if nm == 0: return None
        best = None
        for h in self._frames(target.shape, t_from):
            if h["t"] == t_first: continue
            img, vis = self._visible(rec, h)
            if int(vis.sum()) < 0.6 * nt: continue               # 这一帧里大部分字都对不上：多半是别的板推到了这个位置
            got = int((missing & vis).sum())
            if best is None or got > best[0] or (got == best[0] and h["t"] > best[1]):
                best = (got, h["t"], self.last_wide)
        # 要能多看到不少字才值得多存一张（话筒之类一直挡着的东西，换一帧也没用）
        if best is None or best[0] < max(30, 0.4 * nm, 0.03 * nt): return None
        return best[2], best[1], (nt - nm + best[0]) / nt

# ============================================================================ 每列：检测板块 + 认出是哪块板

def refine_edges(frame, x0, x1, y_s, h_s, bc):
    """在原分辨率上精确找板的上沿和下沿（"黑板色"比例跨过 50% 的行）。"""
    H = frame.shape[0]; W = x1 - x0
    a, b = int(x0 + 0.05 * W), int(x1 - 0.05 * W)
    r0, r1 = max(0, int(y_s) - 12), min(H, int(y_s + h_s) + 12)
    if r1 - r0 < 20: return None
    f = bc.mask(lab_f(frame[r0:r1, a:b:6])).mean(axis=1) >= 0.35
    n = len(f); ys = int(y_s) - r0
    top = next((i for i in range(max(0, ys - 12), min(n - 3, ys + 12)) if f[i] and f[i + 1] and f[i + 2]), None)
    ye = int(y_s + h_s) - r0
    bot = next((i for i in range(min(n - 1, ye + 12), max(2, ye - 12), -1) if f[i] and f[i - 1] and f[i - 2]), None)
    if top is None or bot is None or bot <= top: return None
    return r0 + top, bot - top + 1

class Column:
    def __init__(self, c, info, bc, args, sink):
        self.c = c; self.info = info; self.bc = bc; self.args = args; self.sink = sink
        self.tracks = []; self.next_id = 1; self.pending_new = []; self.sums = deque(maxlen=400)
        self.s = info["w"] / DET_W
        # 推拉：认板以位置为主。板在动的那几秒里每一帧都看（平时隔一帧），按“上一帧的位置 + 移动速度”把板接着认下去
        self.drag_until = -1e9        # 这个时间之前都算“正在拖拉”
        self.last_pos = {}            # 每块板上一次被认出的 (时间, 位置)
        self.vel = {}                 # 每块板的移动速度（像素/秒）
        self.depth = {}               # 前后关系的计票：正 = 在前面（推到一半时完整露出），负 = 在后面（被挡住过）。整节课不会变
        self.check_until = -1e9       # 这个时间之前，两块板都完整露出时核对一次“是不是对调了”
        self.hold_until = -1e9        # 这个时间之前不更新板面（板在动，或刚停下）

    DEPTH_MAX = 12        # 前后关系的票数上限：证据再多也不超过它，万一中途认反了，后面的证据能把它扳回来

    def vote(self, front, back, n=1):
        """记一次“front 在 back 前面”的证据。"""
        self.depth[front] = min(self.DEPTH_MAX, self.depth.get(front, 0) + n)
        self.depth[back] = max(-self.DEPTH_MAX, self.depth.get(back, 0) - n)

    def moved(self, cands):
        """有完整露出的板不在任何一块已知板的位置上：板被推拉了。"""
        # 检测框和按板框对出来的位置本身会差十来个像素，所以要差得更多才算动了
        return bool(self.tracks) and any(all(abs(cy - tr.y) > 20 for tr in self.tracks) for cy, _ in cands)

    def busy(self, t, cands):
        """这一列是不是正在拖拉（含停下后的几秒）。加密的那些帧只在这时才处理这一列。"""
        if self.moved(cands): self.drag_until = t + 5.0
        return t < self.drag_until

    def predict(self, tr, t):
        """这块板现在大概在哪。刚见过：上次的位置按速度外推。有一会儿没看到（推拉时后板被前板挡住）：
        两块联动的板上沿之和基本不变，用另一块板的位置反推。都不行：它上次停的位置。"""
        recent = 1.25 / self.args.fps
        p = self.last_pos.get(tr)
        if p is not None and t - p[0] <= recent: return p[1] + self.vel.get(tr, 0.0) * (t - p[0])
        if len(self.tracks) == 2 and self.sums:
            o = self.tracks[0] if self.tracks[1] is tr else self.tracks[1]
            q = self.last_pos.get(o)
            if q is not None and t - q[0] <= recent:
                return float(np.median([v for v, _ in self.sums])) - (q[1] + self.vel.get(o, 0.0) * (t - q[0]))
        return tr.y

    def assign(self, t, frame, rest, placed):
        """按位置把完整露出的板（rest：[(上沿, 高)]）分给还没着落的板，结果写进 placed；返回 (仍没着落的板, 没分出去的检测框序号)。
        每块板有一个“现在大概在哪”（见 predict），露出来的板分给离得最近的；这一列的板数是固定的，不会因为“不像”就另起一块新板。
        位置上分不出时才看前后关系和板面内容。"""
        T = [tr for tr in self.tracks if tr not in placed]
        R = list(range(len(rest)))
        if not (R and T): return T, R
        k = min(len(T), len(R)); opts = []
        # 这一列的板还没认全（开头另一块板被老师挡着，还没建编号）时：刚刚还看着的板不会在一帧之内跑出大半块板远，
        # 远处那块完整的板是还没认出来的另一块，留给第 4 步新建，不让已有的编号在两块板之间来回跳。
        short = len(self.tracks) < self.c["max_tracks"]
        def near(tr, i):
            p = self.last_pos.get(tr)
            return not (short and p is not None and t - p[0] <= 1.25 / self.args.fps
                        and abs(rest[i][0] - self.predict(tr, t)) > 0.6 * tr.Hfull)
        # 一块正被一帧帧跟着、在移动的板，下一帧一定还在它行进的路线上。落在这条路线上的检测框就是它（代价记 0），
        # 哪怕那里正好是另一块板的停靠位：另一块板一两秒前还在那儿被看到过，但此刻它被挡在后面了。
        # 不这样的话，前板一路推到底、到达下面的停靠位时，会被当成“本来就在那儿的后板”。
        def dist(tr, i):
            y = rest[i][0]; p = self.last_pos.get(tr); v = self.vel.get(tr, 0.0)
            if p is not None and abs(v) >= 30 and 0 < t - p[0] <= 1.1 and p[0] == getattr(self, "seen_t", None):   # 上一帧刚看到过它
                lo, hi = sorted((p[1], p[1] + 1.6 * v * (t - p[0])))
                if lo - 20 <= y <= hi + 20: return 0.0
            return abs(y - self.predict(tr, t))
        for trs in itertools.permutations(T, k):
            for idx in itertools.combinations(R, k):
                if all(self._hok(rest[i][1], tr) and near(tr, i) for tr, i in zip(trs, idx)):
                    opts.append((sum(dist(tr, i) for tr, i in zip(trs, idx)), trs, idx))
        if opts:
            opts.sort(key=lambda z: z[0])
            best = opts[0]
            # “推到一半”：这一列两块板都不在原位，只看得到一块完整的板，而且它不在任何一个停靠位置上——
            # 两块板此刻上下交叠，完整露出的一定是前面那块。前后关系整节课不变，所以认出前板就够了。
            #（只对“两块板”的列这样推理：板更多、或者活动范围更大时，不在停靠位的完整的板不一定是最前面那块。）
            half = (k == 1 and len(T) == 2 and len(self.tracks) == 2 and self.c["max_tracks"] == 2 and not placed
                    and all(abs(rest[R[0]][0] - tr.y) > 0.15 * tr.Hfull for tr in T))
            if half:
                a, b = T; ry = rest[R[0]][0]
                da, db = self.depth.get(a, 0), self.depth.get(b, 0)
                sa, sb = self._sim(a, frame, ry), self._sim(b, frame, ry)
                clear = abs(sa - sb) >= 0.15 and max(sa, sb) >= 0.6    # 这块完整的板的内容，明显只像其中一块
                if abs(da - db) >= 4:                                  # 证据攒够了，知道谁在前：直接认
                    front, other = (a, b) if da > db else (b, a)
                    # 自我纠正：前后关系不会变。如果完整露出的这块板内容上明明是“后板”那个编号的（差得很明显），
                    # 那只能是之前某个时候把两个编号认反了——按内容把它认回来，两个编号的票也跟着对换。
                    if clear and (sb - sa if front is a else sa - sb) >= 0.3:
                        front, other = other, front
                        self.depth[a], self.depth[b] = db, da
                    pick = [o for o in opts if o[1][0] is front]
                    if pick: best = pick[0]
                elif clear:                                            # 还不知道：这一次靠板面内容认，认得清楚就记两票
                    front, other = (a, b) if sa > sb else (b, a)
                    self.vote(front, other, 2)
                    pick = [o for o in opts if o[1][0] is front]
                    if pick: best = pick[0]
            else:
                close = [o for o in opts if o[0] - best[0] < 24]
                if len(close) > 1:                                     # 位置上分不出：看板面内容
                    best = max(close, key=lambda o: (round(sum(self._sim(tr, frame, rest[i][0]) for tr, i in zip(o[1], o[2])), 2), -o[0]))
            for tr, i in zip(best[1], best[2]):
                y = tr.register(frame, rest[i][0])
                if y is None: y = rest[i][0]              # 板框对不准时就用检测框的位置（之后还会按板面内容微调）
                if all(abs(y - v) > 12 for v in placed.values()):
                    placed[tr] = y; R.remove(i); T.remove(tr)
        return T, R

    def candidates(self, rects, frame):
        """属于本列、高度合理的矩形 → [(y, h)]（原分辨率）。"""
        c = self.c; out = []
        if c["fixed_y"] is not None:
            return [(c["fixed_y"], c["heights"][0])]
        cw = c["x1"] - c["x0"]
        for (x, y, w, h) in rects:
            X0, X1, Y, Hh = x * self.s, (x + w) * self.s, y * self.s, h * self.s
            if min(X1, c["x1"]) - max(X0, c["x0"]) < 0.7 * cw: continue
            if not any(abs(Hh - hc) <= max(6, c.get("h_tol", 0.04) * hc) for hc in c["heights"]): continue
            out.append((int(round(Y)), int(round(Hh))))
        return out

    def partial_candidates(self, rects):
        """本列里比整块板矮的"黑板色"矩形：被前面的板挡住、只露出一截的后板。"""
        c = self.c; cw = c["x1"] - c["x0"]; H = max(c["heights"]); out = []
        for (x, y, w, h) in rects:
            X0, X1, Y, Hh = x * self.s, (x + w) * self.s, y * self.s, h * self.s
            if min(X1, c["x1"]) - max(X0, c["x0"]) < 0.7 * cw: continue
            if 0.15 * H < Hh < 0.92 * H:
                out.append((int(round(Y)), int(round(Hh))))
        return out

    def _hok(self, h, tr):
        # 这一列的板都一样高时，不拿高度来否决：同一块板在上下两个停靠位看起来会差几个像素（机位的透视），
        # 检测框的高度本身也有几个像素的出入。对调之后每个编号记的“板高”和新位置上量到的对不上，
        # 如果因此否决，剩下的唯一分法就是“各回原位”，两块板就认反了。高度是否像一块板，candidates 已经筛过。
        if len(self.c["heights"]) == 1: return True
        return abs(h - tr.Hfull) <= max(6, 0.03 * tr.Hfull)

    def on_board(self, tr, frame, y, cover=None):
        """这个位置上是不是黑板（没被前板挡住的那些行里，黑板色占三成以上）。
        板框对位只看一行行的明暗变化，白墙、粉笔槽、讲台边也可能“对得上”：被挡在后面的板曾这样被定到板下方的白墙上，
        一停几分钟，位置和板面内容都成了错的，等它重新露出来时两块板就分反了。"""
        y0, y1 = max(0, int(y)), min(frame.shape[0], int(y) + tr.Hfull)
        if y1 - y0 < 0.5 * tr.Hfull: return False
        roi = frame[y0:y1:4, self.c["x0"]:self.c["x1"]:4]
        if roi.size == 0: return False
        rows = self.bc.mask(lab_f(roi), loose=True).mean(axis=1)
        if cover:
            keep = np.array([not any(a <= r < b for a, b in cover) for r in range(y0, y1, 4)])
            if keep.sum() < 4: return True                    # 几乎全被挡住：没法看，不否决
            rows = rows[keep]
        return float(rows.mean()) >= 0.3

    def foreign(self, tr, frame, y):
        """这个位置上现在是不是"另一块板"（推拉后换了一块板过来）。
        只看"有很多新字"还不够：老师擦掉重写、而虚拟黑板因为被挡着还没更新时也会这样。
        所以还要求这些字在同一列另一块板的虚拟黑板里找得到——确实是那块板被推到了这里。"""
        if tr.canvas is None or tr.seg.best is None or tr.seg.best["n"] < 800: return False
        if tr.quick is None: tr.quick = tr.quick_ink(tr.canvas.img)
        A = tr.quick_ink(tr.crop(frame, y, tr.dx)[0]); B = tr.quick
        na = int(A.sum())
        if na < 300: return False
        k = ell(7)
        newf = int((A & ~cv2.dilate(B.astype(np.uint8), k).astype(bool)).sum()) / na
        if newf <= 0.6: return False
        for o in self.tracks:
            if o is tr or o.canvas is None or o.seg.best is None or o.seg.best["n"] < 300: continue
            if o.quick is None: o.quick = o.quick_ink(o.canvas.img)
            Q = o.quick
            h, w = min(A.shape[0], Q.shape[0]), min(A.shape[1], Q.shape[1])
            if int((A[:h, :w] & cv2.dilate(Q[:h, :w].astype(np.uint8), ell(9)).astype(bool)).sum()) / na >= 0.5:
                return True
        return False

    # ------------------------------------------------------------------ 推拉黑板的联动关系
    def counterweight(self):
        """同一列上下两块板常用滑轮连在一起：y上 + y下 ≈ C。多次推拉后仍成立才启用。"""
        if len(self.sums) < 10: return None
        s = np.array([v for v, _ in self.sums], np.float32)
        conf = np.array([c for _, c in self.sums], np.float32)
        C = float(np.median(s))
        if np.median(np.abs(s - C)) > 3 or conf.max() - conf.min() < 60: return None
        return C

    def _cover_of(self, placed, except_tr=None):
        pad = 4
        return [(y - pad, y + tr.Hfull + pad) for tr, y in placed.items() if tr is not except_tr]

    def _sim(self, tr, frame, y, cover=None, shift=True):
        """这块板的板面内容，和画面里 y 这个位置上的内容有多像（0–1；两边都几乎是空板时 0.5）。
        shift：上下左右各挪几个像素取最像的。同一块板换到另一个停靠位后，看起来的高度和位置会差几个到十几个像素
        （机位的透视、检测框的出入、板还没完全停稳），不挪的话同一块板只有 0.4–0.6，和“不同的两块写满字的板”分不开；
        挪过之后同一块板在 0.75 以上，不同的板仍是 0.5–0.65。"""
        if tr.canvas is None: return 0.5
        if tr.quick is None: tr.quick = tr.quick_ink(tr.canvas.img)
        k = ell(5); best = 0.0
        Bd0 = None if cover else cv2.dilate(tr.quick.astype(np.uint8), k).astype(bool)   # 没有被挡的行时，每个错位用的都是同一张：只算一次
        for dy in (range(-24, 25, 4) if shift else (0,)):
            A0 = tr.quick_ink(tr.crop(frame, y + dy)[0]); B = tr.quick.copy() if cover else tr.quick
            if cover:
                cr = tr.cover_rows(y + dy, cover)[::2][:A0.shape[0]]
                A0[:len(cr)][cr] = False; B[:len(cr)][cr] = False
            nb = int(B.sum()); na = int(A0.sum())
            if na + nb < 150:                                  # 两块都几乎是空板：分不出
                if dy == 0: return 0.5
                continue
            Bd = Bd0 if Bd0 is not None else cv2.dilate(B.astype(np.uint8), k).astype(bool)
            for dx in ((-4, -2, 0, 2, 4) if shift else (0,)):
                A = np.roll(A0, dx, axis=1) if dx else A0
                v = (int((A & Bd).sum()) + int((B & cv2.dilate(A.astype(np.uint8), k).astype(bool)).sum())) / (na + nb)
                if v > best: best = v
        return best

    def handle(self, t, frame, rects, person=None, dense=False):
        """dense：这是为了盯推拉而加密的一帧——只跟板的位置，不更新板面。"""
        cands = self.candidates(rects, frame)
        placed, covers = {}, {}
        self.seen_t, self.this_t = getattr(self, "this_t", None), t        # 上一次处理这一列的时刻
        if self.c["fixed_y"] is None and self.moved(cands): self.drag_until = t + 5.0
        # 有板三秒以上没被看到（画面切走过、被挡了很久、推拉时跟丢了）：重新看到之后要核对一次有没有对调
        if any(0 < tr.last_seen < t - 3.0 for tr in self.tracks): self.check_until = t + 8.0
        if self.c["fixed_y"] is not None:
            if self.c.get("manual"):
                # 手动框的固定板：画面切走（比如切成电脑画面）时这个位置就不是黑板了
                y0, h0 = cands[0]
                roi = frame[max(0, y0):y0 + int(h0):4, self.c["x0"]:self.c["x1"]:4]
                if roi.size == 0 or self.bc.mask(lab_f(roi), loose=True).mean() < 0.3:
                    return False
            if not self.tracks:
                y, h = cands[0]
                tr = Track(self.next_id, self.c, h, y, self.info, self.bc, self.args, self.sink)
                self.next_id += 1; self.tracks.append(tr)
            placed[self.tracks[0]] = self.c["fixed_y"]
        else:
            # 0) 正在拖拉：先按位置把完整露出的板分掉。
            #    不能先做第 1 步：一块有几秒没看到的板（被挡在后面）会在自己的老位置上“对上板框”——
            #    那里现在其实是一路跟过来的另一块板，两块板的板框长得一样。一路跟着的位置更可信。
            if t < self.drag_until and self.tracks and cands:
                self.assign(t, frame, list(cands), placed)
            # 1) 完整露出的板：在原位置附近精确配准（板没动或只动了一点）
            regs = []
            recent = 2.5 / self.args.fps
            for tr in self.tracks:
                if tr in placed: continue
                y = tr.register(frame, tr.y)
                if y is not None and self.on_board(tr, frame, y):
                    # 边框最清楚（完整露出）的先定；上一帧就在这里的板优先（避免两个"板"轮流占同一块物理黑板）
                    regs.append((tr.reg_score + (0.15 if t - tr.last_seen <= recent else 0.0), tr, y))
            for _, tr, y in sorted(regs, key=lambda z: -z[0]):
                if all(abs(y - v) > 12 for v in placed.values()) and not self.foreign(tr, frame, y) \
                        and not any(min(y + tr.Hfull, v + o.Hfull) - max(y, v) > 20 for o, v in placed.items()):
                    placed[tr] = y
            # 检测框就在某块已知板的原位置（配准失败，比如老师挡住大半）：认为就是它，位置不变
            for tr in self.tracks:
                if tr in placed: continue
                # 检测框的上沿会随老师的遮挡上下差十来个像素，所以放宽到 14 个像素（原来是 4）。
                # 放不进来的话，这块明明完整露着、也没动的板会落到第 2 步去“按被挡住的板”找位置，
                # 找到一个差了几十像素的假位置：既给前后关系记了错票，下一帧又被当成“板动了”，两块板可能因此认反。
                if any(abs(c[0] - tr.y) <= 14 and self._hok(c[1], tr) for c in cands) and \
                        all(abs(tr.y - v) > 12 for v in placed.values()) and not self.foreign(tr, frame, tr.y):
                    placed[tr] = tr.y
            # 记录联动关系：两块板都完整露出时 y1 + y2
            full = list(placed.items())
            if len(full) == 2 and len(self.tracks) >= 2:
                (a1, y1), (a2, y2) = full
                self.sums.append((y1 + y2, min(y1, y2)))
            # 2) 被前面的板挡住一部分的板：用露出的那一截定位
            #    猜测位置来源：联动关系 y后 = C - y前；露出部分的检测框（露出的是哪条边就用哪条边）；
            #    上次的位置；必要时在附近扫描。最后都用剖面配准（只看没被挡的行）+ 板面内容确认。
            partial = self.partial_candidates(rects)
            for tr in self.tracks:
                if tr in placed: continue
                cover = self._cover_of(placed)
                if not cover: continue
                guesses = []
                if self.sums and len(placed) == 1:
                    C = self.counterweight()
                    C = C if C is not None else float(np.median([v for v, _ in self.sums]))
                    guesses.append(int(round(C - next(iter(placed.values())))))
                for (py, ph) in partial:
                    guesses += [py, py + ph - tr.Hfull]
                guesses.append(tr.y)
                tr.scan_tick += 1
                if tr.scan_tick % tr.scan_every == 0:
                    guesses += list(range(tr.y - tr.Hfull, tr.y + tr.Hfull + 1, 20))
                best = None
                for g in dict.fromkeys(int(v) for v in guesses):
                    y = tr.register(frame, g, cover)
                    if y is None: continue
                    if 1 - tr.cover_rows(y, cover).mean() < 0.25: continue
                    if best is None or tr.reg_score > best[0] + 0.02: best = (tr.reg_score, y)
                if best is None: continue
                y = best[1]
                if not self.on_board(tr, frame, y, cover): continue
                # 没有在拖拉、挡着它的那块板也没动：被挡住的板不会自己换地方。这时找到的“新位置”（差几十像素）是对错了，
                # 多半是老师挡住了它的板框。宁可这一帧不认它。
                if t >= self.drag_until and abs(y - tr.y) > 20: continue
                if self._sim(tr, frame, y, cover, shift=False) < 0.3 and tr.seg.best is not None and tr.seg.best["n"] > 800: continue
                placed[tr] = y; covers[tr] = cover; tr.scan_tick = 0
            # 还没有归属的检测框：离已定位的板远，而且不和它们大面积重叠（两块完整露出的板不可能叠在一起；
            # 检测框和对位结果差十几个像素时，不能把同一块板再当成另一块）
            rest = [c for c in cands if all(abs(c[0] - v) > 14 for v in placed.values())
                    and not any(min(c[0] + c[1], v + o.Hfull) - max(c[0], v) > 0.5 * c[1] for o, v in placed.items())]
            # 3) 推拉过、完整露出的板：按位置认。每块还没着落的板有一个“现在大概在哪”（上次的位置，刚见过的再按速度外推），
            #    把露出来的板分给离得最近的；这一列的板数是固定的，所以不会因为“不像”就另起一块新板。
            #    位置上分不出（比如两帧之间两块板正好对调）时，才看前后关系和板面内容。
            T, R = self.assign(t, frame, rest, placed)
            # 3.5) 跟丢之后核对有没有对调（平时不做：一路跟过来的位置比内容可靠，老师挡着一块板时比内容反而容易错）。
            #      两块板的板框长得一样，没看到的那段时间里如果对调了，两块板各占一个老位置，单看位置分不出。
            #      这时比板面内容：“各归各位”和“对调”哪种更像；对调明显更像、而且两块都对得上，才换。
            if t < self.check_until:
                fullp = [tr for tr in placed if tr not in covers]
                if len(fullp) == 2 and len(self.tracks) == 2:
                    a, b = fullp; ya, yb = placed[a], placed[b]
                    if abs(ya - yb) > 0.5 * a.Hfull and self._hok(b.Hfull, a):
                        keep = self._sim(a, frame, ya) + self._sim(b, frame, yb)
                        swap = self._sim(a, frame, yb) + self._sim(b, frame, ya)
                        if swap - keep >= 0.25 and swap >= 1.2:
                            placed[a], placed[b] = yb, ya
                        self.check_until = -1e9                    # 两块都完整露出、比过一次就够了
            # 4) 剩下的：完整的板、位置稳定两帧 → 新的一块板。
            #    只有在已有的板都有着落、画面里确实还多出一块完整的板时，才允许比开始前识别出的块数多一块。
            new_pending = []
            for i in R:
                y, h = rest[i]
                if len(self.tracks) >= self.c["max_tracks"] + (0 if T else 1): break
                # 同一个位置在三秒内又看到一次才新建。检测框本身有几个像素的出入，推拉加密时中间还会夹着看不到它的帧，
                # 所以不要求“紧挨着的两帧、位置几乎一样”——那样被老师时挡时不挡的板要等很久才认得出。
                if any(abs(y - py) <= 12 and abs(h - ph) <= 12 and 0 < t - pt <= 3.0 for py, ph, pt in (q for q in self.pending_new if len(q) == 3)):
                    tr = Track(self.next_id, self.c, h, y, self.info, self.bc, self.args, self.sink)
                    tr.set_ref(frame, y)
                    self.next_id += 1; self.tracks.append(tr); placed[tr] = y
                else:
                    new_pending.append((y, h, t))
            self.pending_new = new_pending + [q for q in self.pending_new if len(q) == 3 and t - q[2] < 3.0]
        # 长时间没出现、而它原来的位置已被别的板占着的"板"：多半是同一块物理黑板被认成了两块。
        # 先把它的内容存下来，再删掉，避免以后两个"板"轮流占同一块黑板、把两份内容混在一起。
        # 只在编号比板多的时候才这样清理：板数是开始前认好的，没有多出来的编号时，一块板久不出现只是被前面的板挡住了
        #（两块板叠在中间停几分钟很常见），删掉它，它再露出来就成了一块“新板”。
        for tr in list(self.tracks):
            if len(self.tracks) <= self.c["max_tracks"]: break
            if tr in placed or t - tr.last_seen < 120: continue
            if any(min(tr.y + tr.Hfull, v + o.Hfull) - max(tr.y, v) > 0.7 * tr.Hfull for o, v in placed.items()):
                tr.flush("换板前"); self.tracks.remove(tr)
        if self.c["fixed_y"] is None:                          # 记下每块板的位置和速度，下一帧接着认
            for tr, y in placed.items():
                p = self.last_pos.get(tr)
                self.vel[tr] = ((y - p[1]) / (t - p[0]) if p and 0 < t - p[0] <= 1.25 / self.args.fps and abs(y - p[1]) > 8 else 0.0)   # 对位本身有五六个像素的抖动，不算移动
                self.last_pos[tr] = (t, y)
            for tr in list(self.last_pos):
                if tr not in self.tracks: self.last_pos.pop(tr, None); self.vel.pop(tr, None); self.depth.pop(tr, None)
            # 被挡住一截的在后面，挡住它的在前面。必须是真的交叠（被挡住两成以上的高度）才算：
            # 第 2 步的“带遮挡对位”在两块板只是上下挨着、板框没对准时也会被用到，那种情况说明不了前后；
            # 对位差上十几到四十几个像素时，会凭空多出一成多的“交叠”（原来的门槛是一成，实测因此记过二十多张错票）。
            for tr, cv in covers.items():
                y = placed[tr]
                over = [o for o, v in placed.items() if o is not tr and o not in covers
                        and min(y + tr.Hfull, v + o.Hfull) - max(y, v) > 0.2 * tr.Hfull]
                for o in over: self.vote(o, tr)
        if not placed: return False
        if self.c["fixed_y"] is None and any(self.vel.get(tr, 0.0) != 0.0 for tr in placed): self.hold_until = t + 1.5
        hold = dense or t < self.hold_until                    # 板在动（或刚停）、以及加密的那些帧：只跟位置，不更新板面
        for tr, y in placed.items():
            extra = None
            if person is not None:
                extra = tr.crop(np.repeat(person[..., None], 3, axis=2), y)[0][..., 0] > 0
            tr.observe(t, frame, y, extra, covers.get(tr), hold)
        return True

    def flush(self, reason):
        for tr in self.tracks: tr.flush(reason)

    def pause(self):
        for tr in self.tracks: tr.prev_gray = None; tr.prev_occ = None; tr.motion.clear(); tr.stable = 0

# ============================================================================ 输出增强

def trim_frame(img, bc):
    """把图片边上残留的板框、粉笔槽、相邻的板切掉（靠边、大部分不是黑板色的行/列）。"""
    bm = bc.mask(lab_f(img), loose=True)
    H, W = bm.shape
    rows = bm.mean(axis=1) < 0.4; cols = bm.mean(axis=0) < 0.25
    t = max([i + 1 for i in range(int(0.08 * H)) if rows[i]], default=0)
    b = min([i for i in range(H - 1, int(0.92 * H), -1) if rows[i]], default=H)
    l = max([j + 1 for j in range(int(0.025 * W)) if cols[j]], default=0)
    r = min([j for j in range(W - 1, int(0.975 * W), -1) if cols[j]], default=W)
    return img[t:b, l:r]

def enhance(img, abs_thr):
    """返回 (增强版, 白底打印版)。"""
    H, W = img.shape[:2]
    V = vmax(img)
    k = odd(W / 70)
    op = cv2.morphologyEx(V, cv2.MORPH_OPEN, ell(k))
    bgc = cv2.GaussianBlur(cv2.morphologyEx(img, cv2.MORPH_OPEN, ell(k)), (0, 0), k / 2)
    th = V.astype(np.float32) - op
    ratio = th / np.maximum(op.astype(np.float32), 20.0)
    # 增强版：拉平光照（去光斑）+ 提高粉笔对比度
    target = np.median(bgc.reshape(-1, 3), axis=0)
    flat = img.astype(np.float32) - bgc.astype(np.float32) + target
    flat = np.clip(target + (flat - target) * 1.5, 0, 255).astype(np.uint8)
    lab = cv2.cvtColor(flat, cv2.COLOR_BGR2LAB)
    lab[..., 0] = cv2.createCLAHE(1.6, (8, 8)).apply(lab[..., 0])
    enh = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
    # 打印版：白底；白粉笔 → 深灰黑；彩色粉笔 → 保留色相的深色
    a = np.clip((th - abs_thr * 0.55) / (abs_thr * 1.8), 0, 1) * np.clip((ratio - 0.12) / 0.3, 0, 1)
    core = remove_small(a > 0.5, max(6, W * H // 150000))
    keep = cv2.dilate(core.astype(np.uint8), ell(5)).astype(bool)
    a = cv2.GaussianBlur(a * keep, (0, 0), 0.6)[..., None]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    bg_hsv = cv2.cvtColor(bgc, cv2.COLOR_BGR2HSV).astype(np.float32)
    colored = (hsv[..., 1] - bg_hsv[..., 1] * 0.5) > 70
    ink = np.zeros_like(hsv)
    ink[..., 0] = hsv[..., 0]; ink[..., 1] = np.where(colored, 230, 0); ink[..., 2] = np.where(colored, 150, 30)
    ink = cv2.cvtColor(ink.astype(np.uint8), cv2.COLOR_HSV2BGR).astype(np.float32)
    pr = (255 * (1 - a) + ink * a).astype(np.uint8)
    return enh, pr

# ============================================================================ 主流程

VIDEO_EXT = (".mp4", ".mkv", ".mov", ".avi", ".flv", ".m4v", ".ts", ".webm")

def _worker(job):
    video, out, args, threads = job
    cv2.setNumThreads(threads)
    a = copy.copy(args); a.video = video; a.out = out
    try:
        run(a)
        return video, None
    except SystemExit as e:
        return video, str(e)
    except Exception as e:                       # 一个视频出错不影响其它视频
        return video, f"{type(e).__name__}: {e}"

def main():
    cv2.setNumThreads(2)
    ap = argparse.ArgumentParser(description="从板书课视频中，在擦黑板前自动截取完整板书")
    ap.add_argument("videos", nargs="+", help="视频文件，或包含视频的文件夹（可以给多个）")
    ap.add_argument("-o", "--out", default=None,
                    help="输出文件夹。只处理一个视频时就是结果文件夹；处理多个时，每个视频在其中建一个子文件夹")
    ap.add_argument("-j", "--jobs", type=int, default=1, help="同时处理几个视频（批量处理时用，默认 1）")
    ap.add_argument("--roi", type=lambda s: [int(v) for v in s.split(",")], help="手动指定一块固定黑板 x,y,w,h")
    ap.add_argument("--fps", type=float, default=None, help="分析帧率，默认 0.5（每 2 秒一帧）；快速模式默认每 3 秒一帧")
    ap.add_argument("--preset", action="store_true", help="预设布局：画面角上的小窗只在右上（教室）、右下（电脑画面）找（北大录播的排版）")
    ap.add_argument("--fast", action="store_true", help="快速模式：用时约少三分之一，结果可能与标准模式略有出入（停留很短的幻灯片更容易漏）")
    ap.add_argument("--start", type=float, default=0.0); ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--erase-frac", type=float, default=0.20, help="已有字迹消失超过这个比例才算擦黑板（保留 80%% 以上都算小修改）")
    ap.add_argument("--erase-min-area", type=float, default=0.0012, help="擦除的最小面积（占板面比例）")
    ap.add_argument("--min-visible", type=float, default=0.85, help="真实画面里字露出不到这么多时，另附一帧能看到被挡住部分的画面")
    ap.add_argument("--composite", action="store_true", help="输出拼出来的“去人”黑板（旧做法），而不是真实画面")
    ap.add_argument("--settle", type=float, default=0, help=argparse.SUPPRESS)   # 已不用：小修改不再有时间限制
    ap.add_argument("--dedup", type=float, default=0.95, help="一张截图被另一张包含超过此比例即删除")
    ap.add_argument("--occ-margin", type=float, default=1.0, help="遮挡区域外扩倍数（老师边缘残影多时调大）")
    ap.add_argument("--yolo", action="store_true", help="额外用 YOLOv8-seg 检测人（需 pip install ultralytics）")
    ap.add_argument("--no-ppt", action="store_true", help="不导出 PPT 画面")
    ap.add_argument("--no-board", action="store_true", help="不截板书，只截幻灯片（整节都是电脑画面的录像用）")
    ap.add_argument("--regions", default=None, help="手动区域设置文件（默认自动找视频旁边的「视频名.区域.json」或「区域设置.json」）")
    ap.add_argument("--no-regions", action="store_true", help="忽略手动区域设置，全部自动识别")
    ap.add_argument("--no-hwaccel", action="store_true", help=argparse.SUPPRESS)      # 已是默认，留着只为兼容旧的调用
    ap.add_argument("--hwaccel", action="store_true", help="用 Mac 的硬件解码（默认用软件解码：课程录像上软件解码更快）")
    ap.add_argument("--budget", type=float, default=None,
                    help="每次最多运行多少秒，到时把进度存起来；再运行同一命令会接着处理（运行时长受限的环境用）")
    ap.add_argument("--save-cands", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--shadow", action="store_true",
                    help="影子模式：另外记下每处笔迹的出现和消失时间，结束后在输出文件夹的「影子模式」里列出可能漏截的内容；不改变输出的图片")
    ap.add_argument("--debug", action="store_true", help="输出调试视频 debug.mp4")
    args = ap.parse_args()
    args.fps_given = args.fps is not None
    global USE_HWACCEL
    USE_HWACCEL = bool(args.hwaccel) and not args.no_hwaccel and sys.platform == "darwin"
    if args.fps is None: args.fps = (1.0 / 3.0) if args.fast else 0.5

    videos = []
    for p in args.videos:
        if os.path.isdir(p):
            videos += sorted(os.path.join(p, f) for f in os.listdir(p)
                             if f.lower().endswith(VIDEO_EXT) and not f.startswith("."))
        else:
            videos.append(p)
    if not videos: sys.exit("没有找到视频文件。")
    if len(videos) == 1:
        a = copy.copy(args); a.video = videos[0]; a.out = args.out
        if run(a) == "partial": sys.exit(3)
        return
    jobs = []
    seen = set()
    for v in videos:
        name = os.path.basename(v) + "_板书"
        out = os.path.join(args.out, name) if args.out else os.path.join(os.path.dirname(v), name)
        key = os.path.normcase(os.path.abspath(out))
        if key in seen: sys.exit("输出目录重复，请分别处理同名视频。")
        seen.add(key)
        jobs.append((v, out))
    n = max(1, min(args.jobs, len(jobs)))
    threads = min(2, max(1, (os.cpu_count() or 2) // n))
    print(f"共 {len(jobs)} 个视频，同时处理 {n} 个", flush=True)
    t0 = time.time(); fails = []
    if n == 1:
        for v, out in jobs:
            print(f"\n===== {os.path.basename(v)} =====", flush=True)
            _, err = _worker((v, out, args, threads))
            if err: fails.append((v, err)); print("出错：", err, flush=True)
    else:
        import multiprocessing as mp
        with mp.get_context("spawn").Pool(n) as pool:
            for v, err in pool.imap_unordered(_worker, [(v, out, args, threads) for v, out in jobs]):
                print(f"===== {os.path.basename(v)}：{'完成' if not err else '出错：' + err}", flush=True)
                if err: fails.append((v, err))
    print(f"\n全部完成：{len(jobs) - len(fails)} 个成功，{len(fails)} 个出错，总用时 {(time.time() - t0) / 60:.1f} 分钟")
    if fails: sys.exit(1)

def run(args):
    global FAST
    FAST = bool(getattr(args, "fast", False)); slide_capture.FAST = FAST
    slide_capture.PRESET = bool(getattr(args, "preset", False))
    if getattr(args, "fps", None) is None: args.fps = (1.0 / 3.0) if FAST else 0.5
    # 快速模式只解关键帧（见 keyframe_frames）：分析的间隔就是关键帧的间隔，按秒定的门槛据此换算。
    # 没有用 --fps 指定间隔、没用硬件解码、关键帧间隔合适时才这样做；NOTES_FAST_KEYFRAMES=0 可以关掉（对比用）。
    kts = []
    if FAST and not getattr(args, "fps_given", False) and not USE_HWACCEL and os.environ.get("NOTES_FAST_KEYFRAMES", "1") != "0":
        kts = keyframe_times(args.video)
        gap = float(np.median(np.diff(kts))) if len(kts) >= 3 else 0.0
        if KEY_MIN <= gap <= KEY_MAX: args.fps = 1.0 / gap
        else: kts = []
    dense = max(1, int(round(2.0 / args.fps / 1.0)))         # 加密帧固定每 0.5 秒一帧：每 2 秒分析一帧时是 4 倍，每 3 秒时是 6 倍
    # 快速模式不加密：板在推拉、翻页、切换镜头时也不补每 0.5 秒一帧，只看分析帧。
    # 代价：推拉黑板跟得没那么细，停留不到两三秒的幻灯片多半存不到。
    if FAST: dense = 1
    source_stamp = results.stamp(args.video)
    info = probe(args.video)
    settings = None
    if not args.no_regions and not args.roi:
        sp = slide_capture.find_settings(args.video, args.regions)
        if sp:
            settings = slide_capture.load_settings(sp, info["w"], info["h"])
            if settings: print(f"使用手动区域设置：{sp}", flush=True)
    args.debug_log = None
    args.shadow_obj = None
    if getattr(args, "shadow", False):
        if args.budget: print("影子模式不支持 --budget 分段运行，本次不启用。", flush=True)
        else:
            import board_shadow
            args.shadow_obj = board_shadow.Shadow(os.environ.get("NOTES_SHADOW_RECORD"))      # 环境变量只给调试用：把逐帧字迹另存一份
    out = args.out or os.path.splitext(args.video)[0] + "_板书"
    for sub in ("board", "board_enhanced", "board_print", "ppt"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)
    # 中间结果放在输出文件夹的 .work 里；用 --budget 分段运行时，进度也存在这里，下次接着跑
    tmp = os.path.join(out, ".work"); os.makedirs(tmp, exist_ok=True)
    state_path = os.path.join(tmp, "state.pkl")
    if args.debug and not args.budget: args.debug_log = open(os.path.join(out, "debug.csv"), "w")
    t0 = time.time()
    resume = None
    if os.path.exists(state_path):
        with open(state_path, "rb") as f: resume = pickle.load(f)
        if resume.get("video") != os.path.abspath(args.video) or not isinstance(resume.get("sg"), slide_capture.SlideManager):
            resume = None
    if resume is not None:
        cinfo, bc = resume["cinfo"], resume["bc"]
        print(f"[续跑] 从 {fmt_t(resume['t_next'])} 继续（之前已用 {resume['elapsed'] / 60:.1f} 分钟）", flush=True)
    else:
        for f in os.listdir(tmp): os.remove(os.path.join(tmp, f))
        cinfo, bc, samples = pass1(args.video, info, args, settings)
        prev = samples[len(samples) // 2].copy(); s = prev.shape[1] / info["w"]
        for c in cinfo:
            cv2.rectangle(prev, (int(c["x0"] * s), 2), (int(c["x1"] * s), prev.shape[0] - 3), (0, 0, 255), 2)
            cv2.putText(prev, c["name"], (int(c["x0"] * s) + 8, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 255), 3)
        write_image(os.path.join(out, "roi_preview.jpg"), prev)
        del samples

    rect_min = rect_limits(cinfo, info)
    cands = resume["cands"] if resume else []
    def sink(tr, rec, seg_start, reason):
        p = os.path.join(tmp, f"c{len(cands):04d}.png")
        # 输出真实画面，不拼接：挑这块板的字露出得最多、人挡得最少的一帧，允许有少量遮挡。
        # 最好的一帧也挡住了 15% 以上的字时，再另存一帧（被挡住的那些字露出得最多的一帧），两张一起给出。
        img, vis_frac, t_frame = rec["img"], 0.0, rec["t"]
        p2 = t_frame2 = vis2 = None
        rf = tr.real_frame(rec, seg_start if seg_start is not None else rec["t"]) if not args.composite else None
        if rf is not None:
            img, vis_frac, t_frame, missing = rf
            if vis_frac < args.min_visible:
                sf = tr.second_frame(rec, seg_start if seg_start is not None else rec["t"], missing, t_frame)
                if sf is not None:
                    img2, t_frame2, vis2 = sf
                    p2 = p[:-4] + "_2.png"; write_image(p2, img2)
        # 整段时间的真实画面里都几乎找不到这些字：不是真的板书（幕布、影子、反光在虚拟黑板上留下的假字迹）
        ss = seg_start if seg_start is not None else rec["t"]
        fr0 = tr._frames(rec["ink"].shape, ss)
        phantom = (rf is not None and vis_frac < 0.3 and (vis2 is None or vis2 < 0.5)
                   and bool(fr0) and fr0[0]["t"] <= ss + 30)
        write_image(p, img)
        # 命名/排序用的时间 = min(板面最后一次更新完成, 擦除/结束)，避免没擦的板排到最后
        cands.append(dict(path=p, wide=rf is not None and MARGIN > 0, col=tr.col["name"], track=tr.name, y=tr.y,
                          t=min(rec.get("t_done", rec["t"]), rec["t"]), t_event=rec["t"],
                          t_half=rec.get("t_half", rec["t"]), t_frame=t_frame, visible=round(vis_frac, 3),
                          phantom=phantom, path2=p2, t_frame2=t_frame2, visible2=None if vis2 is None else round(vis2, 3),
                          seg_start=seg_start if seg_start is not None else rec["t"],
                          ink=rec["ink"].copy(), strong=text_like(rec["S"] >= 1.6 * tr.abs_thr),
                          n=rec["n"], reason=reason, abs_thr=tr.abs_thr,
                          area=tr.W * tr.Hp))

    if resume:
        cols, sg = resume["cols"], resume["sg"]
        sg.store.out = os.path.join(out, "ppt")
        for c in cols:                          # 重新接上回调和参数（它们不存进进度文件）
            c.sink = sink; c.args = args
            for tr in c.tracks:
                tr.seg.sink = functools.partial(sink, tr); tr.args = args
        was_board, miss, start = resume["was_board"], resume["miss"], resume["t_next"]
        elapsed0 = resume["elapsed"]
    else:
        cols = [Column(c, info, bc, args, sink) for c in cinfo]
        sg = slide_capture.SlideManager(os.path.join(out, "ppt"), settings, info["w"], info["h"])
        was_board, miss, start = True, 0, args.start
        elapsed0 = 0.0
    yolo = None
    if args.yolo:
        try:
            from ultralytics import YOLO
            yolo = YOLO("yolov8n-seg.pt")
        except Exception as e:
            print("    YOLO 不可用，改用内置方法：", e)

    dbg = None
    print(f"[2/3] 逐帧分析（约每 {1 / args.fps:.1f} 秒一帧{'，快速模式' if FAST else ''}）...", flush=True)
    last_print = start; last_prog = start
    # 解码的间隔是分析间隔的四分之一（默认每 0.5 秒一帧）。多出来的帧（“加密帧”）只看黑板有没有被推拉：没有就直接跳过；
    # 有，就只处理正在拖拉的那一列。这样板在动的几秒里每 0.5 秒看一次，能拍到“推到一半”的样子，并把每块板一路跟到新的位置。
    movable = any(c.c["fixed_y"] is None for c in cols) and not args.roi
    step = 0
    # 幻灯片也用这些加密帧，但只在画面刚切换过的几秒里用：老师常常切到电脑画面放几秒就切回来，
    # 按平时的节奏（先要连续两帧、也就是 4 秒看不到黑板，再等画面稳定）停留不到六七秒的页面来不及存。
    # 画面一有大的切换，接下来 SLIDE_FAST 秒里每一帧（0.5 秒）都看幻灯片，“看不到黑板”也按这些帧来数。
    # 正在看的电脑画面（全屏 / 角上的幻灯片小窗）翻了页也一样（sg.flipped）：全屏幻灯片之间翻页
    # 只变一成左右的像素，够不上“大的切换”，原来老师快速翻页时只停一两秒的页存不到。
    SLIDE_FAST = 8.0
    fast_until = -1e9; fast_miss = 0; prev_thumb = None

    def board_now(frame, rects):
        """这一帧画面里看不看得到黑板（便宜的判断，只在画面刚切换过的几秒里用）。"""
        for c in cols:
            if c.c["fixed_y"] is not None:
                if not c.c.get("manual"): return True
                y0, h0 = c.c["fixed_y"], c.c["heights"][0]
                roi = frame[max(0, y0):y0 + int(h0):4, c.c["x0"]:c.c["x1"]:4]
                if roi.size and bc.mask(lab_f(roi), loose=True).mean() >= 0.3: return True
            elif c.candidates(rects, frame) or c.partial_candidates(rects): return True
        return False

    # 过热保护：逐帧分析是最费处理器的一段。每隔两秒看一次处理器温度，偏热就干一段歇一段，太热就停下来等它凉；
    # 歇着的时候不读下一帧，解码的 ffmpeg 也跟着停。分别通知界面减速、暂停降温和恢复。
    def heat_report(state, temp):
        if PROGRESS: print("@继续" if state == "继续" else f"@{state} {temp:.0f}", flush=True)
        elif state in ("减速", "降温") and not getattr(heat_report, "said", False):
            heat_report.said = True
            action = "已减速" if state == "减速" else "已暂停"
            print(f"    处理器温度 {temp:.0f}°C，{action}，降温后自动恢复", flush=True)
    guard = thermal.Guard(heat_report) if thermal is not None else None

    def board_regions(frame, small, locate, measure):
        """同一帧只算一次黑板色掩膜。没有黑板列时，幻灯片判断一直按占比 0 处理。"""
        if not cols: return [], 0.0
        measure = measure and bc.mode == "green"
        if not locate and not measure: return [], 0.0
        lab = lab_f(small if small is not None else detection_frame(frame))
        mask = bc.mask(lab)
        rects = find_rects(lab, bc, *rect_min, m=mask) if locate else []
        return rects, float(mask.mean()) if measure else 0.0

    def thumb_of(small):
        return cv2.cvtColor(cv2.resize(small, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.int16)

    keymode = bool(kts) and not args.roi
    if keymode:
        print(f"    快速模式：只解关键帧（每 {1 / args.fps:.2f} 秒一个）", flush=True)
        frames = keyframe_frames(args.video, info, start, args.end, lambda *a: False)
    else:
        frames = ((t, f, None) for t, f in read_frames(args.video, info, fps=args.fps * dense, start=start, end=args.end))
    received_frame = False
    for t, frame, key in frames:
        received_frame = True
        step += 1
        regular = (not (step - 1) % dense) if key is None else key
        if guard is not None: guard.check()
        fast = False
        small0 = detection_frame(frame) if FAST and not args.no_ppt else None
        if not args.no_ppt:
            thumb = thumb_of(frame if small0 is None else small0)
            flip = sg.flipped(frame, thumb)                      # 每帧都要调用：它记着每个电脑画面上一帧的缩略图
            if (prev_thumb is not None and float((np.abs(thumb - prev_thumb) > 25).mean()) > 0.3) or flip:   # 画面大变 / 电脑画面翻了页
                if t >= fast_until: fast_miss = 0 if was_board else 2
                fast_until = t + SLIDE_FAST
            prev_thumb = thumb
            fast = t < fast_until
        if not regular:
            # 快速模式没有加密帧；标准模式保留推拉跟踪和翻页后的加密查看。
            if movable or fast:
                rects, bfrac = board_regions(frame, small0, locate=movable, measure=fast)
                for c in cols:
                    if c.c["fixed_y"] is None and c.busy(t, c.candidates(rects, frame)): c.handle(t, frame, rects, dense=True)
                if fast:
                    fast_miss = 0 if board_now(frame, rects) else fast_miss + 1
                    sg.step(t, frame, fast_miss < 2 and bool(cols), bfrac, thumb)
            continue
        if t - last_print >= 300:
            print(f"    已处理到 {fmt_t(t)}  （用时 {elapsed0 + time.time() - t0:.0f}s）", flush=True); last_print = t
        if PROGRESS and t - last_prog >= 16:                    # 给图形界面用的进度（视频时间 / 总时长）
            print(f"@进度 {t:.0f} {(args.end or info['dur']):.0f}", flush=True); last_prog = t
        if args.budget and time.time() - t0 > args.budget:
            # 时间到：把进度存下来，下次用同样的命令接着跑
            for c in cols:
                c.sink = None
                for tr in c.tracks: tr.seg.sink = None; tr.args = None
                c.args = None
            with open(state_path + ".tmp", "wb") as f:
                pickle.dump(dict(video=os.path.abspath(args.video), cinfo=cinfo, bc=bc, cols=cols, sg=sg,
                                 cands=cands, was_board=was_board, miss=miss, t_next=t,
                                 elapsed=elapsed0 + time.time() - t0), f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(state_path + ".tmp", state_path)
            print(f"[未完成] 已处理到 {fmt_t(t)}，进度已保存。再运行同一条命令即可继续。", flush=True)
            return "partial"
        rects, bfrac = board_regions(frame, small0, locate=not args.roi, measure=not args.no_ppt)
        person = None
        if yolo is not None:
            r = yolo(frame, classes=[0], verbose=False)[0]
            person = np.zeros(frame.shape[:2], np.uint8)
            if r.masks is not None:
                for poly in r.masks.xy:
                    if len(poly) >= 3: cv2.fillPoly(person, [poly.astype(np.int32)], 1)
            person = cv2.dilate(person, ell(31))
        seen = False
        for c in cols:
            seen |= c.handle(t, frame, rects, person)
        if seen:
            was_board = True; miss = 0
        else:
            miss += 1
            if was_board and miss >= 2:                       # 连续两帧没有黑板 → PPT / 其它画面
                # 画面切走了（电脑画面 / PPT）：板没有被擦，只是暂时看不到。不在这里截图，
                # 等画面切回来接着同一版板书继续；如果切走期间板被擦了，切回来时会按"擦除"截下之前那一版。
                for c in cols: c.pause()
                was_board = False
        if not args.no_ppt:
            # 幻灯片：手动框的 PPT 区域随时都在看（可以和板书同时出现）；没有手动区域在用、也看不到黑板时看整个画面
            if fast:                                             # 画面刚切换过：和加密帧用同一个“看不到黑板”的计数
                fast_miss = 0 if seen else fast_miss + 1
                sg.step(t, frame, fast_miss < 2 and bool(cols), bfrac, thumb)
            else:
                sg.step(t, frame, was_board and bool(cols), bfrac, thumb)
        if args.debug:
            tiles = [tr.last_dbg for c in cols for tr in c.tracks if tr.last_dbg is not None and tr.last_seen == t]
            DH = 700 * max(1, sum(len(c.tracks) for c in cols))
            DH = min(2800, DH)
            canvas_img = np.zeros((DH, 960, 3), np.uint8)
            yy = 0
            for x in tiles:
                x = cv2.resize(x, (960, int(x.shape[0] * 960 / x.shape[1])))
                if yy + x.shape[0] > DH: break
                canvas_img[yy:yy + x.shape[0]] = x; yy += x.shape[0]
            if dbg is None:
                dbg_h = 2800
                dbg = cv2.VideoWriter(os.path.join(out, "debug.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), max(1.0, args.fps), (960, dbg_h))
            canvas_img = np.vstack([canvas_img, np.zeros((dbg_h - canvas_img.shape[0], 960, 3), np.uint8)])
            dbg.write(canvas_img)
    for c in cols: c.flush("视频结束")
    if not received_frame: raise RuntimeError("没有读取到视频帧，请检查视频及所选时间段。")
    sg.close(); slides = sg.records
    if dbg is not None: dbg.release()
    nf = sum(tr.n_full for c in cols for tr in c.tracks); ns = sum(tr.n_skip for c in cols for tr in c.tracks)
    print(f"    板面画面没有变化而跳过的比例：{ns / max(1, nf + ns):.0%}", flush=True)
    if guard is not None and guard.paused >= 1:
        print(f"    过热保护：为降温共歇了 {guard.paused:.0f} 秒，处理器最高 {guard.peak:.0f}°C", flush=True)

    # ------------------------------------------------------------- 去重 + 输出
    print("[3/3] 去重并导出图片 ...", flush=True)
    if args.debug or args.save_cands:
        np.savez_compressed(os.path.join(out, "debug_cands.npz"),
                            **{f"{k}_{i}": c[k] for i, c in enumerate(cands) for k in ("ink", "strong")},
                            meta=json.dumps([{k: c.get(k) for k in ("col", "track", "t", "n", "reason", "t_event", "seg_start", "area", "path")} for c in cands], ensure_ascii=False))
    kept = select_boards(cands, [c["name"] for c in cinfo], args.dedup, keep_frac=1 - args.erase_frac)
    kept.sort(key=lambda c: c.get("t_half", c["t"]))
    if args.shadow_obj is not None:                           # 影子模式：对照最终保存的板书，列出没有被拍到的笔迹
        sh = args.shadow_obj.finish(kept, os.path.join(out, "影子模式"))
        print("影子模式：存在较久的笔迹中 %s 被已存板书拍到；可能漏截 %d 处 → %s"
              % ("—" if sh["coverage"] is None else "%.1f%%" % (100 * sh["coverage"]), len(sh["items"]), os.path.join(out, "影子模式", "漏截清单.html")), flush=True)
    boards = []
    for i, c in enumerate(kept, 1):
        # 带四周一圈的真实画面原样导出；拼出来的虚拟黑板（没有真实画面可用时）仍把边上残留的板框切掉
        keep = (lambda im: im) if c.get("wide") else (lambda im: trim_frame(im, bc))
        img = keep(read_image(c["path"]))
        base = f"board_{i:03d}_{fmt_tf(c.get('t_half', c['t']))}_{c['col']}"
        write_image(os.path.join(out, "board", base + ".jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 95])
        enh, pr = enhance(img, c["abs_thr"])
        write_image(os.path.join(out, "board_enhanced", base + ".jpg"), enh, [cv2.IMWRITE_JPEG_QUALITY, 95])
        write_image(os.path.join(out, "board_print", base + ".png"), pr)
        file2 = None
        if c.get("path2"):
            # 第一帧有不少字被挡住：另一帧（被挡住的字在这一帧里露出来了），文件名后加“_另一帧”
            file2 = base + "_另一帧"
            img2 = keep(read_image(c["path2"]))
            write_image(os.path.join(out, "board", file2 + ".jpg"), img2, [cv2.IMWRITE_JPEG_QUALITY, 95])
            enh2, pr2 = enhance(img2, c["abs_thr"])
            write_image(os.path.join(out, "board_enhanced", file2 + ".jpg"), enh2, [cv2.IMWRITE_JPEG_QUALITY, 95])
            write_image(os.path.join(out, "board_print", file2 + ".png"), pr2)
        boards.append(dict(file=base, panel=c["col"], track=c["track"], t=round(c["t"], 1), t_event=round(c["t_event"], 1),
                           t_start=round(c["seg_start"], 1), t_half=round(c.get("t_half", c["t"]), 1),
                           t_frame=round(c.get("t_frame", c["t"]), 1), visible=c.get("visible"),
                           file2=file2, t_frame2=None if file2 is None else round(c["t_frame2"], 1),
                           visible_both=c.get("visible2") if file2 else None,
                           reason=c["reason"], ink_pixels=c["n"]))
    if not args.save_cands: shutil.rmtree(tmp, ignore_errors=True)
    elapsed_total = elapsed0 + time.time() - t0
    if source_stamp != results.stamp(args.video):
        raise RuntimeError("录像已更改，未保存本次索引，请重新截取。")
    meta = dict(video=os.path.abspath(args.video), source_stamp=source_stamp, columns=cinfo, boards=boards, slides=slides, candidates=len(cands))
    write_html(out, meta)
    # 索引是本次截取完成的标志，所有结果写入成功后才发布。
    publish(os.path.join(out, "index.json"), json.dumps(meta, ensure_ascii=False, indent=1).encode())
    print(f"完成：{len(boards)} 张板书，{len(slides)} 张幻灯片 → {out}  （总用时 {elapsed_total:.0f}s）")

# ------------------------------------------------------------------ 截图筛选（去重）
def _pad_to(a, H, W):
    A = np.zeros((H, W), np.uint8); A[:a.shape[0], :a.shape[1]] = a
    return A

def _best_shift(t, region):
    """t 在 region 里滑动（region 比 t 每边大 R），返回 (最大重合像素数, dy, dx)，dy/dx 相对居中位置。"""
    m = cv2.matchTemplate(region, t, cv2.TM_CCORR)
    _, mx, _, loc = cv2.minMaxLoc(m)
    R = (region.shape[0] - t.shape[0]) // 2
    return int(round(mx)), loc[1] - R, loc[0] - R

PROGRESS = bool(os.environ.get("BOARD_PROGRESS"))
STRICT = (3, 2, 0.9)      # 严格比对：b 的笔画加粗多少、子块微调几个像素、子块里多大比例对上才算

def contain(a, b, r=6, ty=3, tx=6, masks=False, quick=0.0, ret_na=False):
    """a 的笔画有多少落在 b 里，返回 (比例, 严格意义下没找到的笔画像素数)。
    先整体平移对齐（同一块板不同时刻、或被认成两块板时，位置可能差几十个像素），
    再分块各自微调几个像素（推拉板在上/下位置时透视比例略有不同，整体平移对不齐边上的字）。
    比例用宽松标准（笔画落在 b 的字迹附近即可）；没找到的像素数用严格标准：
    笔画要和 b 的笔画在 2–3 像素内重合，而且一小块里 90% 以上都对得上才算，
    否则密密麻麻的板面上任何一笔都能在附近“碰到”别的字。
    只统计对齐后落在 b 板面内部的笔画：两张图的边缘一圈（板框、粉笔槽残留）都不算。
    masks=True 时另外返回 a 坐标下的 (参与比较的笔画, 严格意义下找到的笔画)。
    quick>0：粗对齐后的比例低于它就直接返回（省时间）。"""
    H, W = max(a.shape[0], b.shape[0]), max(a.shape[1], b.shape[1])
    A, Bm = _pad_to(a, H, W), _pad_to(b, H, W)
    mh, mw = int(0.07 * H), int(0.03 * W)
    A[:mh] = 0; A[a.shape[0] - mh:] = 0; A[:, :mw] = 0; A[:, a.shape[1] - mw:] = 0
    Z = np.zeros(a.shape, np.uint8)
    if not A.any(): return (1.0, 0, Z, Z) if masks else ((1.0, 0, 0) if ret_na else (1.0, 0))
    inner = np.zeros((H, W), np.uint8); inner[mh:b.shape[0] - mh, mw:b.shape[1] - mw] = 1
    Bd = cv2.dilate(Bm, ell(7))
    As = cv2.resize(A, (W // 4, H // 4), interpolation=cv2.INTER_AREA).astype(np.float32)
    Bs = cv2.resize(Bd, (W // 4, H // 4), interpolation=cv2.INTER_AREA).astype(np.float32)
    # 整体粗对齐：1/4 分辨率，dy ±12、dx ±8（原分辨率 ±48、±32）
    Bsp = cv2.copyMakeBorder(Bs, 12, 12, 8, 8, cv2.BORDER_CONSTANT, value=0)
    m = cv2.matchTemplate(Bsp, As, cv2.TM_CCORR)
    _, mx, _, loc = cv2.minMaxLoc(m)
    gy, gx = (loc[1] - 12) * 4, (loc[0] - 8) * 4
    A = np.roll(np.roll(A, gy, 0), gx, 1) & inner
    na = int(A.sum())
    if na == 0: return (1.0, 0, Z, Z) if masks else ((1.0, 0, 0) if ret_na else (1.0, 0))
    if quick > 0:
        v0 = int((A & Bd).sum()) / na
        if v0 < 0.8 * quick:                                   # 整体对齐后都差得远：肯定不是同一块板，不用细比
            return (v0, na, Z, Z) if masks else ((v0, na, na) if ret_na else (v0, na))
    R = r + 2
    Af = A.astype(np.float32)
    P = cv2.copyMakeBorder(Bd, R, R, R, R, cv2.BORDER_CONSTANT, value=0).astype(np.float32)
    SK, SR, ST = STRICT
    Ps = cv2.copyMakeBorder(cv2.dilate(Bm, ell(SK)), R + SR, R + SR, R + SR, R + SR, cv2.BORDER_CONSTANT, value=0)
    Psf = Ps.astype(np.float32)
    hit = np.zeros((H, W), np.uint8)
    tot = 0
    ys = np.linspace(0, H, ty + 1).astype(int); xs = np.linspace(0, W, tx + 1).astype(int)
    for i in range(ty):
        for j in range(tx):
            y0, y1, x0, x1 = ys[i], ys[i + 1], xs[j], xs[j + 1]
            t = Af[y0:y1, x0:x1]
            if not t.any(): continue
            bb, by, bx = _best_shift(t, P[y0:y1 + 2 * R, x0:x1 + 2 * R])
            tot += bb
            # 2×2 子块，在这个位置附近 ±2 像素内严格比对
            for sy0, sy1 in ((y0, (y0 + y1) // 2), ((y0 + y1) // 2, y1)):
                for sx0, sx1 in ((x0, (x0 + x1) // 2), ((x0 + x1) // 2, x1)):
                    u = Af[sy0:sy1, sx0:sx1]
                    nu = int(u.sum())
                    if nu == 0: continue
                    q = R + SR
                    reg = Psf[sy0 + q + by - SR:sy1 + q + by + SR, sx0 + q + bx - SR:sx1 + q + bx + SR]
                    bn, ddy, ddx = _best_shift(u, reg)
                    if bn >= ST * nu:
                        oy, ox = by + ddy, bx + ddx
                        hit[sy0:sy1, sx0:sx1] = A[sy0:sy1, sx0:sx1] & Ps[sy0 + q + oy:sy1 + q + oy, sx0 + q + ox:sx1 + q + ox]
    miss = na - int(hit.sum())
    if ret_na: return tot / na, miss, na
    if not masks: return tot / na, miss
    back = lambda m: np.roll(np.roll(m, -gy, 0), -gx, 1)[:a.shape[0], :a.shape[1]]
    return tot / na, miss, back(A), back(hit)

def select_boards(cands, col_names, dedup=0.95, log=None, keep_frac=0.7):
    kept = []
    for cname in col_names:
        mine = [c for c in cands if c["col"] == cname]
        for c in mine:
            H, W = c["strong"].shape; m = c["strong"].copy()
            m[:int(0.04 * H)] = 0; m[-int(0.04 * H):] = 0; m[:, :int(0.03 * W)] = 0; m[:, -int(0.03 * W):] = 0
            c["core"] = int(m.sum())
            c["ncomp"] = cv2.connectedComponents(c["strong"].astype(np.uint8))[0] - 1
        # 几乎是空板（只有擦痕、反光）的不要：字迹太少，或者连通块（笔画）太少
        mine = [c for c in mine if c["core"] >= max(400, int(0.003 * c["area"])) and c["ncomp"] >= 15
                and not c.get("phantom")]
        # 老师分几次擦黑板（擦一遍、停一下、再擦干净）时，两次之间会被存下一张"半擦状态"：
        # 只有上一版板书的残迹（最多再加刚开头的几个字）。去掉这种过渡截图。
        same_col = [c for c in cands if c["col"] == cname]
        trans = set()
        for i, c in enumerate(mine):
            prevs = [d for d in same_col if d is not c and d["track"] == c["track"] and d["reason"].startswith("擦除")
                     and d["t_event"] <= c["seg_start"] + 1]
            if not prevs: continue
            p = max(prevs, key=lambda d: d["t_event"])
            if c["seg_start"] - p["t_event"] > 40 or c["t_event"] - c["seg_start"] > 90: continue
            v, _ = contain(c["strong"], p["ink"])
            new_px = (1 - v) * int(c["strong"].sum())          # 不在上一版里的笔画像素（新写的字）
            if v >= 0.75 and new_px < 400: trans.add(i)
        mine = [c for i, c in enumerate(mine) if i not in trans]
        # 从最晚的截图往前看：如果某张截图的内容在一张【更晚、已保留】的截图里几乎都有，
        # 只差一小块（擦掉一个式子改写、擦掉一个圈之类的小修改），就不单独保留它。
        # 只和已保留的比，所以连续多次小修改不会累积丢掉大量内容。
        # 互相包含（同一块板被存了两次，例如推走前和下课时）也在这里去掉较早的那张。
        mine.sort(key=lambda c: c["t"], reverse=True)
        out = []
        for c in mine:
            n_small = 0.0015 * c["area"]                    # 大约一两个符号的笔画量（一行式子通常是它的 1.5 倍以上）
            drop = None
            for d in out:
                if c["core"] > 1.6 * d["core"] + 300: continue
                v, miss, na = contain(c["strong"], d["ink"], quick=0.75, ret_na=True)
                strict = 1 - miss / max(1, na)
                # 小修改都算同一版：这张的字有 80% 以上（和擦除判定同一个标准）在更晚那张里还在，就只留更晚那张
                if ((v >= dedup and miss < 2 * n_small) or (v >= 0.75 and miss < n_small)
                        or (v >= 0.8 and strict >= keep_frac)):
                    v2, _ = contain(c["strong"], d["strong"])
                    if v2 >= 0.85 * v:                       # 排除 d 里擦痕残影造成的误判
                        drop = d; break
            if drop is None:
                # 反过来：更晚的那张如果被这张包含（例如下课时存下的、已经被擦掉一部分的同一块板），去掉更晚的那张
                for d in list(out):
                    if d["core"] > 1.6 * c["core"] + 300: continue
                    n_d = 0.0015 * d["area"]
                    v, miss = contain(d["strong"], c["ink"], quick=0.75)
                    if (v >= dedup and miss < 2 * n_d) or (v >= 0.75 and miss < n_d):
                        v2, _ = contain(d["strong"], c["strong"])
                        _, miss_c = contain(c["strong"], d["ink"])
                        # 只有这张明显多出不少内容时才换掉更晚的那张；两张各有一点不同（一张多个标题，
                        # 一张多写了最后一行）时两张都留，宁可重复也不丢内容
                        if v2 >= 0.85 * v and miss_c >= 3 * max(miss, 50):
                            out.remove(d); c["seg_start"] = min(c["seg_start"], d["seg_start"])
                            if log: log(d, c)
                out.append(c)
            else:
                drop["seg_start"] = min(drop["seg_start"], c["seg_start"])
                if log: log(c, drop)
        # 再看每张截图是否能被其余几张【合起来】覆盖：例如擦了一半又开始写的过渡状态
        # （上半是上一版的残迹，下半是下一版刚开头的几个字），或者下课时存下的、内容早就截过的板。
        # 从字少的开始，每删一张都用剩下的重新判断，不会出现两张互相抵消、内容丢失。
        changed = True
        while changed and len(out) > 1:
            changed = False
            for c in sorted(out, key=lambda c: c["core"]):
                n_small = 0.001 * c["area"]                 # 比两两比较更严：拼起来覆盖更容易“碰巧”成立
                ev = np.zeros(c["strong"].shape, np.uint8); hit = ev.copy()
                for d in out:
                    if d is c: continue
                    v, miss, e, h = contain(c["strong"], d["ink"], masks=True, quick=0.6)
                    if v < 0.6: continue                          # 只和明显是同一块板（不同时刻）的截图合并
                    ev |= e; hit |= h
                if not ev.any(): continue
                rest = int((ev & (1 - hit)).sum())
                if rest < n_small and ev.sum() >= 0.8 * c["core"]:
                    out.remove(c); changed = True
                    if log: log(c, None)
                    break
        kept += out
    return kept

def write_html(out, meta):
    items = [("board", b.get("t_half", b["t"]), b) for b in meta["boards"]] + [("ppt", s.get("t_main", s["t"]), s) for s in meta["slides"]]
    items.sort(key=lambda z: z[1])
    cards = []
    for kind, t, r in items:
        if kind == "board":
            f = r["file"]
            vis = r.get("visible")
            note = ""
            if r.get("file2"):
                note = (f"（这一帧约 {1 - vis:.0%} 的字被挡住，下面另附 {fmt_t(r['t_frame2'])} 的一帧，"
                        f"两帧合起来能看到 {r['visible_both']:.0%}）")
            elif vis is not None and vis < 0.85:
                note = f"（约 {1 - vis:.0%} 的字被挡住，没有找到能看到这些字的其它画面）"
            extra = ""
            if r.get("file2"):
                f2 = r["file2"]
                extra = (f'<div class="tabs" style="margin-top:8px">另一帧（{fmt_t(r["t_frame2"])}）：'
                         f'<a href="board/{f2}.jpg" target="_blank">原图</a><a href="board_enhanced/{f2}.jpg" target="_blank">增强</a>'
                         f'<a href="board_print/{f2}.png" target="_blank">打印版</a></div><img src="board_enhanced/{f2}.jpg" loading="lazy">')
            cards.append(f"""<div class="card"><div class="h">{html.escape(r['panel'])} · 写到一半 {fmt_t(r.get('t_half', r['t']))}
<span>写于 {fmt_t(r['t_start'])} – {fmt_t(r['t'])} · 画面取自 {fmt_t(r.get('t_frame', r['t']))}{note} · {html.escape(r['reason'].replace('前', ''))}于 {fmt_t(r['t_event'])}</span></div>
<div class="tabs"><a href="board/{f}.jpg" target="_blank">原图</a><a href="board_enhanced/{f}.jpg" target="_blank">增强</a>
<a href="board_print/{f}.png" target="_blank">打印版</a></div>
<img src="board_enhanced/{f}.jpg" loading="lazy">{extra}</div>""")
        else:
            cards.append(f"""<div class="card"><div class="h">PPT · {fmt_t(r['t'])}</div><img src="ppt/{r['file']}" loading="lazy"></div>""")
    doc = f"""<!doctype html><meta charset="utf-8"><title>板书截图</title>
<style>body{{font-family:-apple-system,"PingFang SC",sans-serif;background:#f4f4f2;margin:0;padding:16px;color:#222}}
.card{{background:#fff;border-radius:10px;padding:10px;margin:0 auto 16px;max-width:1400px;box-shadow:0 1px 3px #0002}}
.h{{font-weight:600;margin-bottom:6px}} .h span{{font-weight:400;color:#888;margin-left:8px;font-size:13px}}
.tabs a{{margin-right:12px;font-size:13px}} img{{width:100%;border-radius:6px;margin-top:6px}}</style>
<h2>{html.escape(os.path.basename(meta['video']))}：{len(meta['boards'])} 张板书，{len(meta['slides'])} 张幻灯片</h2>
{''.join(cards)}"""
    publish(os.path.join(out, "index.html"), doc.encode())

if __name__ == "__main__":
    main()
