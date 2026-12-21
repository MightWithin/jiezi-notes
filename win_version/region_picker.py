#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""手动选择黑板 / PPT 位置（在浏览器里用鼠标框选）。

用法: python3 region_picker.py [视频文件 或 视频文件夹]
会在本机打开一个网页：拖动时间条找到合适的画面，用鼠标框出黑板和 PPT / 投影的位置，点"保存"。
设置保存在视频文件夹里的「区域设置.json」（整个文件夹的视频共用），或「视频名.区域.json」（只用于一个视频）。
之后截板书时会自动使用。只在本机运行，不联网。
"""
import base64, json, os, subprocess, sys, threading, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import slide_capture

VIDEO_EXT = (".mp4", ".mkv", ".mov", ".m4v", ".avi", ".flv", ".ts")
VIEW_W = 1280
VIDEOS = []          # [dict(path, name, w, h, dur)]
CACHE = {}


def probe(path):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                   "stream=width,height:format=duration", "-of", "json", path],
                                  stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    j = json.loads(out)
    st = j["streams"][0]
    return int(st["width"]), int(st["height"]), float(j["format"].get("duration", 0) or 0)


def grab(i, t, width=VIEW_W):
    """取第 i 个视频在 t 秒的一帧（JPEG 字节）。"""
    key = (i, round(t, 1), width)
    if key in CACHE: return CACHE[key]
    v = VIDEOS[i]
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{max(0.0, t):.2f}", "-i", v["path"], "-frames:v", "1",
           "-vf", f"scale={width}:-2", "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
    data = subprocess.run(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40).stdout
    if len(CACHE) > 60: CACHE.clear()
    if data: CACHE[key] = data
    return data


def settings_paths(i):
    v = VIDEOS[i]; d = os.path.dirname(v["path"]); stem = os.path.splitext(v["name"])[0]
    from video_results import region_file
    return str(region_file(v["path"])), os.path.join(d, slide_capture.SETTINGS_NAME)


def column_boards(c):
    """网页上框的是一整列黑板（从最上面一块的上边到最下面一块的下边）。截图程序要的是单块板：
    能滑动的一列 → 一块板的大小 + 这一列有几块；固定的一列 → 从上到下等分成几块固定的板。"""
    n = max(1, min(5, int(c.get("count") or 1))); h = float(c["h"]) / n
    base = dict(x=int(c["x"]), w=int(c["w"]), h=int(h), name=str(c.get("name") or ""))
    if c.get("movable"):
        return [dict(base, y=int(c["y"]), movable=True, count=n)]
    return [dict(base, y=int(c["y"] + k * h), movable=False, count=1) for k in range(n)]


def boards_columns(boards, fh):
    """旧版设置里存的是单块板，读进来时换成整列。"""
    out = []
    for b in boards:
        n = int(b.get("count") or 1) if b.get("movable") else 1
        H = min(float(fh), b["h"] * n)
        out.append(dict(x=b["x"], y=max(0.0, min(float(b["y"]), fh - H)), w=b["w"], h=H,
                        movable=bool(b.get("movable")), count=n, name=b.get("name", "")))
    return out


def build_layouts(items):
    """把网页上的框整理成设置文件里的格式（带一张参考画面的缩略图，用来认出是哪种画面）。"""
    layouts = []
    for L in items:
        if not L.get("boards") and not L.get("ppt"): continue
        vi = int(L["v"]); v = VIDEOS[vi]
        img = cv2.imdecode(np.frombuffer(grab(vi, float(L["t"]), 640), np.uint8), cv2.IMREAD_COLOR)
        if img is None: raise RuntimeError("无法读取参考画面：" + v["name"])
        th = cv2.imencode(".png", slide_capture.make_thumb(img))[1].tobytes()
        cols = [dict(x=int(c["x"]), y=int(c["y"]), w=int(c["w"]), h=int(c["h"]), movable=bool(c.get("movable")),
                     count=max(1, min(5, int(c.get("count") or 1))), name=str(c.get("name") or "")) for c in L.get("boards", [])]
        layouts.append(dict(name=L.get("name") or "", video=v["name"], time=round(float(L["t"]), 1),
                            frame_size=[v["w"], v["h"]], thumb=base64.b64encode(th).decode(),
                            columns=cols, boards=[b for c in cols for b in column_boards(c)],
                            ppt=[dict(x=int(r["x"]), y=int(r["y"]), w=int(r["w"]), h=int(r["h"])) for r in L.get("ppt", [])]))
    return layouts


def save(body):
    i = int(body["v"]); per_video, folder = settings_paths(i)
    path = per_video if body.get("scope") == "video" else folder
    layouts = build_layouts(body["layouts"])
    if not layouts:
        if os.path.exists(path): os.remove(path)
        return dict(path=path, removed=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dict(version=1, layouts=layouts), f, ensure_ascii=False, indent=1)
    return dict(path=path, removed=False)


def load(i):
    """读出已有设置，供网页继续编辑（参考画面按文件名对应回视频）。"""
    for p in settings_paths(i):
        if not os.path.isfile(p): continue
        try:
            cfg = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        names = {v["name"]: k for k, v in enumerate(VIDEOS)}
        out = []
        for L in cfg.get("layouts", []):
            vi = names.get(L.get("video"), i)
            fw, fh = L.get("frame_size") or [VIDEOS[vi]["w"], VIDEOS[vi]["h"]]
            sx, sy = VIDEOS[vi]["w"] / fw, VIDEOS[vi]["h"] / fh
            sc = lambda r: dict(r, x=r["x"] * sx, y=r["y"] * sy, w=r["w"] * sx, h=r["h"] * sy)
            out.append(dict(v=vi, t=float(L.get("time", 0)), name=L.get("name", ""),
                            boards=[sc(c) for c in (L["columns"] if "columns" in L else boards_columns(L.get("boards", []), fh))],
                            ppt=[sc(r) for r in L.get("ppt", [])]))
        return dict(path=p, scope="video" if p.endswith(".区域.json") else "folder", layouts=out)
    return dict(path=None, scope="folder", layouts=[])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)): body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        try:
            if u.path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/themes.css":
                with open(os.path.join(os.path.dirname(__file__), "themes.css"), "rb") as f:
                    self._send(200, f.read(), "text/css; charset=utf-8")
            elif u.path == "/api/videos":
                self._send(200, [dict(name=v["name"], w=v["w"], h=v["h"], dur=v["dur"]) for v in VIDEOS])
            elif u.path == "/api/frame":
                data = grab(int(q["v"][0]), float(q["t"][0]))
                if not data: return self._send(500, dict(error="无法读取该帧"))
                self._send(200, data, "image/jpeg")
            elif u.path == "/api/settings":
                self._send(200, load(int(q["v"][0])))
            else:
                self._send(404, dict(error="not found"))
        except Exception as e:
            self._send(500, dict(error=str(e)))

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); raw = self.rfile.read(n) if n else b"{}"
        try:
            if self.path == "/api/save":
                self._send(200, save(json.loads(raw.decode("utf-8"))))
            elif self.path == "/api/quit":
                self._send(200, dict(ok=True))
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._send(404, dict(error="not found"))
        except Exception as e:
            self._send(500, dict(error=str(e)))


PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>框选黑板和幻灯片的位置</title>
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/themes.css">
<script>document.documentElement.dataset.theme=new URLSearchParams(location.search).get('theme')||'green'</script>
<style>
:root{--board:#2da44e; --ppt:#d4760a}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased;display:flex;flex-direction:column;user-select:none;-webkit-user-select:none;cursor:default}
button{font:inherit;color:inherit;cursor:pointer;border:0;background:none;padding:0}
button:disabled{cursor:default}
button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.num{font-variant-numeric:tabular-nums} .sp{flex:1}
.btn{height:36px;padding:0 14px;border-radius:10px;background:var(--line2);display:inline-flex;align-items:center;gap:7px;font-weight:500;
  transition:transform .08s var(--ease),background .15s,filter .15s;white-space:nowrap}
.btn:enabled:hover{background:color-mix(in srgb,var(--ink) 9%,var(--line2))} .btn:enabled:active{transform:scale(.965)}
.btn.primary{background:var(--accent);color:var(--accent-ink);font-weight:600}
.btn.primary:enabled:hover{background:color-mix(in srgb,var(--ink) 16%,var(--accent))}
.btn.ghost{background:transparent;color:var(--ink2)} .btn.ghost:enabled:hover{background:var(--hover);color:var(--ink);filter:none}
.btn.big{height:44px;padding:0 24px;font-size:16px;border-radius:12px}
.btn.sm{height:32px;padding:0 11px;font-size:14px;border-radius:9px}
.btn.danger{color:var(--bad)}
.segs{display:inline-flex;border-radius:11px;background:var(--line2);padding:3px;gap:2px}
.segs button{height:32px;padding:0 14px;font-weight:500;color:var(--ink2);border-radius:8px;transition:background .15s,color .15s;display:inline-flex;align-items:center;gap:8px}
.segs button:enabled:hover{color:var(--ink);box-shadow:inset 0 0 0 20px var(--hover)}
.segs button.on{background:var(--panel);color:var(--ink);font-weight:600;box-shadow:0 1px 3px rgba(0,0,0,.12)}
.dot{width:11px;height:11px;border-radius:3px;display:inline-block;border:2px solid currentColor}
header{display:flex;align-items:center;gap:12px;padding:14px 24px 12px;flex:none;flex-wrap:wrap}
header h1{font-size:20px;font-weight:650;margin:0}
select{font:inherit;font-weight:500;color:var(--ink);height:36px;padding:0 34px 0 14px;border-radius:10px;border:0;max-width:440px;cursor:pointer;
  -webkit-appearance:none;appearance:none;text-overflow:ellipsis;
  background:var(--line2) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 12 12'%3E%3Cpath d='M2.5 4.5l3.5 3.5 3.5-3.5' fill='none' stroke='%23808680' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") no-repeat right 12px center}
select:enabled:hover{background-color:color-mix(in srgb,var(--ink) 9%,var(--line2))}
#msg{color:var(--ink2);font-size:14px}
main{flex:1;min-height:0;display:flex;gap:16px;padding:2px 24px 20px;align-items:flex-start;overflow:auto}
#left{flex:1;min-width:0} #right{width:340px;flex:none;display:flex;flex-direction:column;gap:12px}
.bar{display:flex;gap:10px;align-items:center;margin:0 0 10px;flex-wrap:wrap}
.tabs{gap:8px}
.tab{height:34px;padding:0 13px;border-radius:999px;font-weight:500;color:var(--ink2);transition:background .15s}
.tab:enabled:hover{box-shadow:inset 0 0 0 18px var(--hover)} .tab.on{background:var(--accent-soft);color:var(--accent);font-weight:600}
#tm{font-size:16px;font-weight:600;width:84px}
input[type=range]{flex:1;min-width:180px;accent-color:var(--accent-mark);height:28px}
#wrap{position:relative;background:#000;line-height:0;border-radius:12px;overflow:hidden;border:1px solid var(--line);box-shadow:var(--shadow);min-height:200px}
#img{width:100%;display:block} #cv{position:absolute;left:0;top:0;width:100%;height:100%;cursor:crosshair}
#load{position:absolute;inset:0;display:grid;place-items:center;color:#cfd4d0;font-size:15px;line-height:1.5;pointer-events:none}
.hint{color:var(--ink3);font-size:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px 16px;box-shadow:var(--shadow)}
.card h3{margin:0 0 8px;font-size:15.5px}
.card ol{margin:0;padding-left:20px;color:var(--ink2);font-size:14.5px;line-height:1.65} .card li{margin:4px 0}
details summary{cursor:pointer;font-weight:650;font-size:15.5px;list-style:none;display:flex;align-items:center;gap:6px}
details summary:hover{color:var(--accent)}
details summary::before{content:"›";display:inline-block;transition:transform .15s;color:var(--ink3);font-size:17px}
details[open] summary::before{transform:rotate(90deg)} details[open] summary{margin-bottom:8px}
.reg{border-left:4px solid var(--board);border-radius:4px 10px 10px 4px;padding:8px 8px 10px 12px;margin:8px 0 0;transition:background .15s}
.reg,.reg input[type=checkbox],.reg label:has(input[type=checkbox]),.scope input,input[type=range]{cursor:pointer}
.reg:hover{background:var(--hover)}
.reg.sel:hover{background:color-mix(in srgb,var(--ink) 9%,var(--line2))}
.reg.ppt{border-left-color:var(--ppt)} .reg.sel{background:var(--line2)}
.reg .top{display:flex;align-items:center;gap:8px;font-weight:600}
.reg .opt{display:flex;align-items:center;gap:8px;margin-top:8px;color:var(--ink2);font-size:14.5px;flex-wrap:wrap}
.reg input[type=checkbox]{width:18px;height:18px;accent-color:var(--accent);margin:0}
.reg input[type=number],.reg input[type=text]{font:inherit;color:var(--ink);height:32px;border:1px solid var(--line);border-radius:8px;padding:0 8px;background:var(--panel);user-select:text;-webkit-user-select:text}
.reg input:is([type=number],[type=text]):hover{border-color:var(--ink3)}
.reg input[type=number]{width:54px} .reg input[type=text]{width:170px}
.reg label{display:inline-flex;align-items:center;gap:7px}
.scope{display:flex;flex-direction:column;gap:2px;margin:0 -4px 12px}
.scope label{display:flex;align-items:center;gap:9px;padding:8px 10px;border-radius:10px;cursor:pointer;transition:background .15s}
.scope label:hover{background:var(--line2)}
.scope label:has(input:checked){background:var(--accent-soft);color:var(--accent);font-weight:550}
.tab.on:enabled:hover,.scope label:has(input:checked):hover{box-shadow:var(--selected-edge)}
.scope input{accent-color:var(--accent);width:17px;height:17px;margin:0}
#saved{color:var(--ink3);font-size:13.5px;margin-top:10px;word-break:break-all;user-select:text;-webkit-user-select:text}
.scrim{position:fixed;inset:0;background:rgba(15,18,16,.45);display:none;place-items:center;z-index:20}
.scrim.show{display:grid}
.modal{background:var(--panel);border-radius:18px;box-shadow:0 24px 70px rgba(0,0,0,.3);width:min(480px,92vw);padding:20px 22px 18px}
.modal h3{margin:0 0 6px;font-size:18px} .modal p{color:var(--ink2);margin:6px 0 18px}
.modal .row{display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap}
.modal.wide{width:min(1100px,95vw);max-height:92vh;display:flex;flex-direction:column;padding:18px 22px}
#tbody{overflow:auto;flex:1;min-height:120px;margin:10px 0 14px}
#tbody figure{margin:0 0 14px} #tbody img{width:100%;display:block;border-radius:9px;border:1px solid var(--line)}
#tbody figcaption{color:var(--ink2);font-size:14px;margin-bottom:6px;font-weight:600}
.pbar{height:8px;border-radius:4px;background:var(--line2);overflow:hidden;margin:14px 0 8px} .pbar b{display:block;height:100%;background:var(--accent-mark);width:0;transition:width .5s linear}
.tnote{background:var(--warn-soft);color:var(--warn);border-radius:10px;padding:10px 13px;font-size:14.5px;margin-bottom:12px}
@media (max-width:1000px){main{flex-direction:column} #right{width:100%}}
</style></head><body>
<header>
 <button class="btn" id="quit">‹ 返回</button>
 <h1>框选黑板和幻灯片的位置</h1>
 <select id="vid" title="更换用于框选的视频画面"></select>
 <span class="sp"></span><span id="msg"></span>
 <button class="btn primary big" id="save">保存</button>
</header>
<main><div id="left">
 <div class="bar tabs" id="tabs"></div>
 <div class="bar"><div class="segs"><button id="tb" class="on"><i class="dot" style="color:var(--board)"></i>一列黑板</button><button id="tp"><i class="dot" style="color:var(--ppt)"></i>幻灯片区域</button></div>
  <span class="hint">在画面上拖出方框。拖方框可移动，拖四角可调大小，Delete 删除</span></div>
 <div id="wrap"><img id="img" alt=""><canvas id="cv"></canvas><div id="load">正在读取画面…</div></div>
 <div class="bar" style="margin-top:12px"><span id="tm" class="num">00:00:00</span>
  <button class="btn sm" id="b0" title="快捷键 Shift + ←">−1 分</button><button class="btn sm" id="b1" title="快捷键 ←">−10 秒</button>
  <input type="range" id="sl" min="0" max="100" step="1" value="0">
  <button class="btn sm" id="b2" title="快捷键 →">+10 秒</button><button class="btn sm" id="b3" title="快捷键 Shift + →">+1 分</button></div>
</div>
<div id="right">
 <div class="card"><h3>已经框的</h3><div id="list" class="hint"></div></div>
 <div class="card"><h3>适用范围</h3>
  <div class="scope"><label><input type="radio" name="sc" value="folder" checked>此文件夹中的全部视频</label>
  <label><input type="radio" name="sc" value="video">仅上方选中的视频</label></div>
  <div id="trywrap" style="display:none;margin-bottom:12px">
   <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><button class="btn" id="try">试截一段</button>
    <select id="trylen" style="height:36px" title="从时间条当前位置往后试多长"><option value="180">3 分钟</option><option value="480">8 分钟</option><option value="900">15 分钟</option></select></div>
   <div class="hint" style="margin-top:6px">无需先保存。按当前的框，从时间条所在位置起试截一段，以检查框选是否准确。</div></div>
  <div class="hint">保存后在此后截取板书时生效。已截取过的视频不会自动重截；如需重截，请返回列表勾选该视频，并勾选「重截关键帧」。</div>
  <div id="saved"></div></div>
 <div class="card"><details id="help"><summary>怎么框</summary><ol>
  <li>拖时间条，找一帧黑板（或幻灯片）看得清楚的画面。</li>
  <li><b>黑板按列框</b>：上下叠放的若干块板视为一列：用一个方框框住整列（从最上面一块的上边到最下面一块的下边），并填写该列的板数。左右并排的各列分别框选。</li>
  <li>板可上下滑动时保持勾选“可上下滑动”；各块板固定不动时取消勾选。</li>
  <li><b>幻灯片区域</b>：框住幻灯片显示的范围，投影幕或者电脑画面里放幻灯片的那一块。</li>
  <li>录像中途会切到另一种画面（比如从教室切到电脑画面）时，点“另一种画面”，在那种画面上再框一次。</li>
  <li>没框的照常自动识别：只框幻灯片的话，黑板仍然自动找。</li></ol></details></div>
</div></main>
<div class="scrim" id="scrim"><div class="modal"><h3>尚未保存</h3><p>框选位置有改动，是否保存？</p>
 <div class="row"><button class="btn" id="q0">继续编辑</button><button class="btn danger" id="q1">不保存</button><button class="btn primary" id="q2">保存并返回</button></div></div></div>
<div class="scrim" id="tscrim"><div class="modal wide"><div style="display:flex;align-items:center;gap:10px"><h3 id="ttitle" style="margin:0">试截</h3><span class="sp"></span><button class="btn sm" id="tclose">关闭</button></div>
 <div id="tbody"></div></div></div>
<script>
const EMBED=false;
let V=[], cur=0, layouts=[], li=0, tool='board', drag=null, sel=null, clean='';
const $=id=>document.getElementById(id), img=$('img'), cv=$('cv'), ctx=cv.getContext('2d');
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=t=>{t=Math.round(t);const p=n=>String(n).padStart(2,'0');return p(Math.floor(t/3600))+':'+p(Math.floor(t%3600/60))+':'+p(t%60)};
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
function L(){return layouts[li]}
const arr=k=>k=='board'?L().boards:L().ppt;
const dirty=()=>JSON.stringify(layouts)!==clean;
function mark(){$('msg').textContent=dirty()?'有未保存的改动':'';}
function newLayout(){layouts.push({v:cur,t:Math.min(V[cur].dur*0.3,600),name:'',boards:[],ppt:[]});li=layouts.length-1}
function tabs(){const el=$('tabs');el.innerHTML='';layouts.forEach((l,i)=>{const b=document.createElement('button');
  b.textContent='画面 '+(i+1)+(l.boards.length+l.ppt.length?' · '+(l.boards.length+l.ppt.length)+' 个框':'');b.className='tab'+(i==li?' on':'');b.onclick=()=>{li=i;sel=null;show()};el.appendChild(b)});
  const a=document.createElement('button');a.textContent='＋ 另一种画面';a.className='btn sm ghost';a.title='录像中途切换成另一种画面时用';a.onclick=()=>{newLayout();sel=null;show()};el.appendChild(a);
  if(layouts.length>1){const d=document.createElement('button');d.textContent='删除这种画面';d.className='btn sm ghost danger';
   d.onclick=()=>{layouts.splice(li,1);li=Math.max(0,li-1);sel=null;show()};el.appendChild(d)}}
let timer=null;
function loadFrame(){clearTimeout(timer);$('load').textContent='正在读取画面…';$('load').style.display=img.naturalWidth?'none':'';
  timer=setTimeout(()=>{img.src='/api/frame?v='+L().v+'&t='+L().t.toFixed(1)},120)}
function show(){tabs();const l=L();$('vid').value=l.v;$('sl').max=Math.max(1,Math.floor(V[l.v].dur));$('sl').value=l.t;$('tm').textContent=fmt(l.t);loadFrame();list();draw();mark()}
function seek(d){const l=L();l.t=Math.max(0,Math.min(V[l.v].dur-1,l.t+d));$('sl').value=l.t;$('tm').textContent=fmt(l.t);loadFrame()}
function list(){const l=L(),el=$('list');el.innerHTML='';el.className='';
  const all=l.boards.map((r,i)=>['board',r,i]).concat(l.ppt.map((r,i)=>['ppt',r,i]));
  if(!all.length){el.className='hint';el.textContent='尚未框选。请在左侧画面上用一个方框框住一整列黑板。';return}
  all.forEach(([k,r,i])=>{const d=document.createElement('div');d.className='reg '+(k=='ppt'?'ppt':'')+(sel&&sel.k==k&&sel.i==i?' sel':'');
   if(k=='board'){d.innerHTML='<div class="top">第 '+(i+1)+' 列黑板<span class="sp"></span><button class="btn sm ghost danger">删除</button></div>'+
     '<div class="opt"><label>这一列有 <input type="number" min="1" max="5" value="'+(r.count||1)+'"> 块板</label>'+
     '<label><input type="checkbox" '+(r.movable?'checked':'')+'>可上下滑动</label></div>'+
     '<div class="opt"><label>名称 <input type="text" value="'+esc(r.name||'')+'" placeholder="可不填，如 左"></label></div>';
     const [nm,c,tx]=d.querySelectorAll('input');c.onchange=()=>{r.movable=c.checked;draw();mark()};
     nm.onchange=()=>{r.count=Math.max(1,Math.min(5,+nm.value||1));nm.value=r.count;draw();mark()};tx.onchange=()=>{r.name=tx.value.trim();draw();mark()}}
   else d.innerHTML='<div class="top">幻灯片区域 '+(i+1)+'<span class="sp"></span><button class="btn sm ghost danger">删除</button></div>';
   d.querySelector('button').onclick=e=>{e.stopPropagation();arr(k).splice(i,1);sel=null;show()};
   d.onmousedown=e=>{if(e.target.closest('input,button'))return;sel={k,i};list();draw()};el.appendChild(d)})}
function draw(){cv.width=img.clientWidth;cv.height=img.clientHeight;ctx.clearRect(0,0,cv.width,cv.height);
  if(!V.length||!cv.width)return;const l=L(),s=cv.width/V[l.v].w,cb=css('--board'),cp=css('--ppt');
  const one=(r,col,txt,on,n)=>{const x=r.x*s,y=r.y*s,w=r.w*s,h=r.h*s;
    ctx.fillStyle=col+'22';ctx.fillRect(x,y,w,h);ctx.lineWidth=on?3.5:2.5;ctx.strokeStyle=col;ctx.strokeRect(x,y,w,h);
    if(n>1){ctx.setLineDash([8,6]);ctx.lineWidth=1.5;for(let k=1;k<n;k++){ctx.beginPath();ctx.moveTo(x,y+h*k/n);ctx.lineTo(x+w,y+h*k/n);ctx.stroke()}ctx.setLineDash([])}
    ctx.font='600 15px -apple-system,"PingFang SC",sans-serif';const tw=ctx.measureText(txt).width+12;ctx.fillStyle=col;ctx.fillRect(x,y,tw,24);
    ctx.fillStyle='#fff';ctx.fillText(txt,x+6,y+17);
    if(on){ctx.fillStyle='#fff';ctx.strokeStyle=col;ctx.lineWidth=2;for(const [hx,hy] of [[x,y],[x+w,y],[x,y+h],[x+w,y+h]]){ctx.beginPath();ctx.rect(hx-6,hy-6,12,12);ctx.fill();ctx.stroke()}}};
  l.boards.forEach((r,i)=>one(r,cb,'第 '+(i+1)+' 列'+(r.name?' · '+r.name:'')+' · '+(r.count||1)+' 块',sel&&sel.k=='board'&&sel.i==i,r.count||1));
  l.ppt.forEach((r,i)=>one(r,cp,'幻灯片 '+(i+1),sel&&sel.k=='ppt'&&sel.i==i,1));
  if(drag&&drag.mode=='new'){ctx.setLineDash([7,5]);ctx.lineWidth=2.5;ctx.strokeStyle=tool=='board'?cb:cp;
    ctx.strokeRect(Math.min(drag.x0,drag.x1),Math.min(drag.y0,drag.y1),Math.abs(drag.x1-drag.x0),Math.abs(drag.y1-drag.y0));ctx.setLineDash([])}}
function pos(e){const b=cv.getBoundingClientRect();return [Math.max(0,Math.min(b.width,e.clientX-b.left)),Math.max(0,Math.min(b.height,e.clientY-b.top))]}
// 鼠标落在什么上：某个框的角（调整大小）、框内（移动）、空白（画新框）
function hit(x,y){const l=L(),s=cv.width/V[l.v].w,T=11;
  const all=l.ppt.map((r,i)=>['ppt',r,i]).concat(l.boards.map((r,i)=>['board',r,i]));
  if(sel){all.sort((a,b)=>(b[0]==sel.k&&b[2]==sel.i)-(a[0]==sel.k&&a[2]==sel.i))}
  for(const [k,r,i] of all){const X=r.x*s,Y=r.y*s,W=r.w*s,H=r.h*s;
    for(const [cx,cy,c] of [[X,Y,'nw'],[X+W,Y,'ne'],[X,Y+H,'sw'],[X+W,Y+H,'se']]) if(Math.abs(x-cx)<=T&&Math.abs(y-cy)<=T) return {k,i,c}}
  for(const [k,r,i] of all){const X=r.x*s,Y=r.y*s,W=r.w*s,H=r.h*s; if(x>=X&&x<=X+W&&y>=Y&&y<=Y+H) return {k,i,c:''}}
  return null}
cv.onmousedown=e=>{if(!V.length||!cv.width)return;const [x,y]=pos(e),h=hit(x,y);
  if(h){sel={k:h.k,i:h.i};const r=arr(h.k)[h.i];drag={mode:h.c?'size':'move',c:h.c,x0:x,y0:y,o:Object.assign({},r),r};list()}
  else{sel=null;drag={mode:'new',x0:x,y0:y,x1:x,y1:y};list()}
  draw();e.preventDefault()};
window.onmousemove=e=>{if(!V.length||!cv.width)return;const [x,y]=pos(e);
  if(!drag){if(e.target===cv){const h=hit(x,y);cv.style.cursor=!h?'crosshair':h.c?(h.c=='nw'||h.c=='se'?'nwse-resize':'nesw-resize'):'move'}return}
  const v=V[L().v],s=v.w/cv.width;
  if(drag.mode=='new'){drag.x1=x;drag.y1=y}
  else if(drag.mode=='move'){const o=drag.o,r=drag.r;r.x=Math.max(0,Math.min(v.w-o.w,o.x+(x-drag.x0)*s));r.y=Math.max(0,Math.min(v.h-o.h,o.y+(y-drag.y0)*s))}
  else{const o=drag.o,r=drag.r;let x1=o.x,y1=o.y,x2=o.x+o.w,y2=o.y+o.h;const px=x*s,py=y*s;
    if(drag.c[1]=='w')x1=Math.min(px,x2-30);else x2=Math.max(px,x1+30);
    if(drag.c[0]=='n')y1=Math.min(py,y2-30);else y2=Math.max(py,y1+30);
    r.x=x1;r.y=y1;r.w=x2-x1;r.h=y2-y1}
  draw()};
window.onmouseup=()=>{if(!drag)return;const l=L(),s=V[l.v].w/cv.width,d=drag;drag=null;
  if(d.mode=='new'){const r={x:Math.min(d.x0,d.x1)*s,y:Math.min(d.y0,d.y1)*s,w:Math.abs(d.x1-d.x0)*s,h:Math.abs(d.y1-d.y0)*s};
    if(r.w>30&&r.h>30){if(tool=='board'){l.boards.push(Object.assign(r,{movable:true,count:2,name:''}));sel={k:'board',i:l.boards.length-1}}else{l.ppt.push(r);sel={k:'ppt',i:l.ppt.length-1}}}}
  tabs();list();draw();mark()};
img.onload=()=>{$('load').style.display='none';draw()};
img.onerror=()=>{$('load').style.display='';$('load').textContent='无法读取该帧，请拖动时间条更换时间后重试'};
window.onresize=draw;
function setTool(t){tool=t;$('tb').className=t=='board'?'on':'';$('tp').className=t=='ppt'?'on':''}
$('tb').onclick=()=>setTool('board');$('tp').onclick=()=>setTool('ppt');
$('sl').oninput=()=>{L().t=+$('sl').value;$('tm').textContent=fmt(L().t);loadFrame()};
$('b0').onclick=()=>seek(-60);$('b1').onclick=()=>seek(-10);$('b2').onclick=()=>seek(10);$('b3').onclick=()=>seek(60);
document.onkeydown=e=>{if(e.target.matches('input[type=text],input[type=number],select'))return;
  if(e.key=='ArrowLeft'){seek(e.shiftKey?-60:-10);e.preventDefault()} if(e.key=='ArrowRight'){seek(e.shiftKey?60:10);e.preventDefault()}
  if((e.key=='Backspace'||e.key=='Delete')&&sel){arr(sel.k).splice(sel.i,1);sel=null;show();e.preventDefault()}
  if(e.key=='Escape'){if($('tscrim').classList.contains('show')){$('tclose').click();return}sel=null;list();draw()}
  if((e.metaKey||e.ctrlKey)&&e.key=='s'){e.preventDefault();save()}};
$('vid').onchange=()=>{cur=+$('vid').value;const l=L();l.v=cur;l.t=Math.min(l.t,V[cur].dur-1);img.removeAttribute('src');show()};
async function save(){const scope=document.querySelector('input[name=sc]:checked').value;let j;
  try{j=await (await fetch('/api/save',{method:'POST',body:JSON.stringify({v:+$('vid').value,scope,layouts})})).json()}catch(e){j={error:'无法连接后台程序，它可能已退出'}}
  if(j.error){$('saved').textContent='保存失败：'+j.error;$('msg').textContent='保存失败';return false}
  $('saved').textContent=j.removed?'没有任何框，已删除设置文件，恢复自动识别。':'已保存到：'+j.path;
  clean=JSON.stringify(layouts);$('msg').textContent='已保存 ✓';return true}
$('save').onclick=save;
async function leave(){if(EMBED){location.href='/';return}
  await fetch('/api/quit',{method:'POST'});document.body.innerHTML='<p style="padding:40px;font-size:18px">已退出，可关闭本页面。</p>'}
$('quit').onclick=()=>{dirty()?$('scrim').classList.add('show'):leave()};
$('q0').onclick=()=>$('scrim').classList.remove('show');$('q1').onclick=leave;
$('q2').onclick=async()=>{if(await save())leave();else $('scrim').classList.remove('show')};
window.onbeforeunload=e=>{if(dirty()&&!$('scrim').classList.contains('show')){e.preventDefault();return ''}};
// 试截一小段：用还没保存的框跑一遍真正的截图程序，看结果
let tryId=null;
async function tryRun(){const l=L(), n=+$('trylen').value;
  $('tscrim').classList.add('show');$('ttitle').textContent='试截 '+fmt(l.t)+' 起的 '+Math.round(n/60)+' 分钟';
  $('tbody').innerHTML='<div class="pbar"><b id="tbar"></b></div><div class="hint" id="tmsg">准备中…</div>';
  let r;try{r=await (await fetch('/api/try',{method:'POST',body:JSON.stringify({v:l.v,t:l.t,len:n,layouts})})).json()}catch(e){r={error:'连不上程序'}}
  if(r.error){$('tbody').innerHTML='<div class="tnote">没能开始：'+esc(r.error)+'</div>';return}
  const id=tryId=r.id;
  for(;;){await new Promise(z=>setTimeout(z,700)); if(tryId!==id) return;
    let s;try{s=await (await fetch('/api/try?id='+id)).json()}catch(e){continue}
    if(s.status=='running'){$('tbar').style.width=(s.progress*100).toFixed(0)+'%';$('tmsg').textContent=s.msg+'…';continue}
    tryId=null;
    if(s.status!='done'){$('tbody').innerHTML='<div class="tnote">'+(s.status=='failed'?'试截失败：'+esc(s.error||''):'试截已停止。')+'</div>';return}
    const u=f=>'/try/'+id+'/'+f.split('/').map(encodeURIComponent).join('/'); let h='';
    if(!s.boards.length&&!s.slides.length) h+='<div class="tnote">该时间段内未截取到内容。可能其间既无板书也无幻灯片：请将时间条拖至正在书写板书的位置后重试，或延长试截时长。</div>';
    else h+='<div class="hint" style="margin-bottom:12px">这一段截到 '+s.boards.length+' 张板书、'+s.slides.length+' 张幻灯片'+(s.manual?'，用的是你框的位置':'，未框选，采用自动识别')+'。每张板书图应恰为一整块板：缺边说明框偏小，包含墙面或相邻的板说明框偏大。</div>';
    s.boards.forEach(b=>h+='<figure><figcaption>板书 · '+esc(b.panel)+' · '+fmt(b.t)+'</figcaption><img src="'+u('board/'+b.file+'.jpg')+'"></figure>');
    s.slides.forEach(x=>h+='<figure><figcaption>幻灯片 · '+fmt(x.t)+(x.source?' · '+esc(x.source):'')+'</figcaption><img src="'+u('ppt/'+x.file)+'"></figure>');
    if(s.roi) h+='<figure><figcaption>程序实际使用的黑板位置</figcaption><img src="'+u('roi_preview.jpg')+'"></figure>';
    $('tbody').innerHTML=h;return}}
$('try').onclick=tryRun;
$('tclose').onclick=()=>{$('tscrim').classList.remove('show');if(tryId){tryId=null;fetch('/api/try_stop',{method:'POST',body:'{}'})}};
(async()=>{if(!EMBED)$('quit').textContent='完成并退出';else $('trywrap').style.display='';
  $('msg').textContent='正在读取视频…';V=await (await fetch('/api/videos')).json();$('msg').textContent='';
  V.forEach((v,i)=>{const o=document.createElement('option');o.value=i;o.textContent=v.name;$('vid').appendChild(o)});
  const st=await (await fetch('/api/settings?v=0')).json();
  if(st.layouts.length){layouts=st.layouts;li=0;cur=layouts[0].v||0;document.querySelector('input[name=sc][value='+st.scope+']').checked=true;$('saved').textContent='已读入现有设置：'+st.path}
  else{newLayout();$('help').open=true}
  clean=st.layouts.length?JSON.stringify(layouts):JSON.stringify(layouts);
  show()})();
</script></body></html>"""


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if not arg:
        print("把视频文件夹（或一个视频）拖进来，按回车：")
        arg = input("> ").strip().strip("'\"").replace("\\ ", " ")
    arg = os.path.expanduser(arg.rstrip("/"))
    if os.path.isdir(arg):
        files = sorted(os.path.join(arg, f) for f in os.listdir(arg) if f.lower().endswith(VIDEO_EXT) and not f.startswith("."))
    elif os.path.isfile(arg):
        d = os.path.dirname(os.path.abspath(arg))
        files = [os.path.abspath(arg)] + sorted(os.path.join(d, f) for f in os.listdir(d)
                                                if f.lower().endswith(VIDEO_EXT) and not f.startswith(".")
                                                and os.path.join(d, f) != os.path.abspath(arg))
    else:
        sys.exit("找不到：" + arg)
    for f in files:
        try:
            w, h, dur = probe(f)
            VIDEOS.append(dict(path=os.path.abspath(f), name=os.path.basename(f), w=w, h=h, dur=dur))
        except Exception:
            pass
    if not VIDEOS: sys.exit("未找到可打开的视频。")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print("已在浏览器里打开选择页面：", url)
    print("选好并保存后，点页面上的「完成并退出」，或者在这里按 Ctrl+C。")
    if not os.environ.get("REGION_PICKER_NO_BROWSER"):
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    print("已退出。")


if __name__ == "__main__":
    main()
