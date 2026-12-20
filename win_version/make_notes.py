#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把一讲课的转写稿、板书和幻灯片交给大模型，整理成 LaTeX 讲义的一章，并在本机编译成 PDF。

用法:
    python3 make_notes.py --board-dir 板书/视频名 --transcript 转写/视频名-xxxx/带时间戳原文.md \\
        --out 讲义文件夹 --lec 3 --course 课程名 --base-url https://api.openai.com/v1 --model 模型名 --key-file 密钥文件

接口用 OpenAI 的 chat/completions 格式（图片以 image_url 放在消息里），所以任何兼容这个格式的服务都能用，
但模型必须能看图。密钥从文件（里面一行 sk-…，或者有一行 apiKey,sk-… 的 csv）或环境变量 OPENAI_API_KEY 读取，
任何地方都不显示。会把整讲的转写稿和图片发给所配置的服务并按它的标准计费：调用前要由用户确认。

讲义文件夹的结构（没有时自动建立，已有的文件不覆盖）:
    main.tex  notes.sty  chapters/lecNN.tex  figures/lecNN/B03.jpg  整理说明/lecNN.md
进度和结果以「@进度 …」「@结果 …」「@错误 …」开头的一行给出，其余是给人看的文字。
"""
import argparse, base64, csv, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.request

TOOL = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(TOOL, "笔记模板")
PROMPT_FILE = os.path.join(TEMPLATE, "整理提示词_App版.md")
MARKS = ("%%%% BEGIN TEX", "%%%% END TEX", "%%%% BEGIN REPORT", "%%%% END REPORT")
INCLUDE_BEGIN, INCLUDE_END = "% >>> 各讲 (由工具维护, 不要手改这两行之间的内容)", "% <<< 各讲"


def emit(tag, value):
    print(tag + " " + json.dumps(value, ensure_ascii=False), flush=True)


def clock(t):
    t = int(round(t)); return "%02d:%02d:%02d" % (t // 3600, t % 3600 // 60, t % 60)


def read_key(path):
    """从密钥文件里取出密钥；没给文件就用环境变量。不要求文件是什么格式，按内容来认：
    1. 文件里任何位置出现的 sk-… 那一串（所以 rtf 富文本、带引号、写成 KEY=sk-… 的都行）；
    2. csv 里 apiKey,xxx 那一行；
    3. 某一行整行就是一串像密钥的字符（给不以 sk- 开头的服务用）。
    都不是就返回空，由调用的地方报“没有读到密钥”，不把随便一行当密钥发出去。"""
    if not path: return os.environ.get("OPENAI_API_KEY", "").strip()
    with open(path, "rb") as f: raw = f.read()
    text = raw.decode("utf-8-sig", "replace")
    m = re.search(r"sk-[A-Za-z0-9_\-]{16,}", text)
    if m: return m.group(0)
    try:
        for row in csv.reader(text.splitlines()):
            if len(row) >= 2 and row[0].strip().lower() in ("apikey", "api_key", "key") and looks_like_key(row[1].strip()): return row[1].strip()
    except csv.Error:
        pass
    for line in text.splitlines():
        s = line.strip().strip("\"'“”‘’")
        s = re.sub(r"^(?:export\s+)?[A-Za-z_]*(?:KEY|TOKEN)\s*[=:]\s*", "", s, flags=re.I).strip().strip("\"'")
        s = re.sub(r"^Bearer\s+", "", s, flags=re.I)
        if looks_like_key(s): return s
    return ""


def looks_like_key(s):
    """一串连续的字母、数字和 - _ . ，至少 16 位：排除说明文字、排版代码之类。"""
    return bool(re.fullmatch(r"[A-Za-z0-9_\-\.]{16,}", s or ""))


# ------------------------------------------------------------------ 材料
def load_materials(board_dir, transcript):
    """返回 (时间轴文字, 图片列表)。图片重新编成 B01、S02 这样的短编号，讲义里用编号引用。"""
    with open(os.path.join(board_dir, "index.json"), encoding="utf-8") as f: meta = json.load(f)
    try:                                           # 在界面里标了“排除”的图不发
        with open(os.path.join(board_dir, "核对.json"), encoding="utf-8") as f:
            drop = {k for k, v in json.load(f).items() if v == "drop"}
    except Exception:
        drop = set()
    images, marks = [], []
    boards = sorted((b for b in meta.get("boards", []) if b["file"] not in drop), key=lambda b: b.get("t_half", b["t"]))
    for k, b in enumerate(boards, 1):
        bid = "B%02d" % k
        note = "板书（%s；写于 %s–%s）" % (b.get("panel", ""), clock(b.get("t_start", b["t"])), clock(b["t"]))
        images.append(dict(id=bid, path=os.path.join(board_dir, "board_enhanced", b["file"] + ".jpg"), note=note))
        line = "> 板书 %s（%s；写于 %s–%s）" % (bid, b.get("panel", ""), clock(b.get("t_start", b["t"])), clock(b["t"]))
        if b.get("file2"):
            images.append(dict(id=bid + "b", path=os.path.join(board_dir, "board_enhanced", b["file2"] + ".jpg"),
                               note="板书 %s 的另一帧，能看到上一张被挡住的部分" % bid))
            line += "，另一帧 %sb" % bid
        marks.append((b.get("t_half", b["t"]), 0, line))
    slides = sorted((s for s in meta.get("slides", []) if s["file"] not in drop), key=lambda s: s["t"])
    for k, s in enumerate(slides, 1):
        sid = "S%02d" % k
        images.append(dict(id=sid, path=os.path.join(board_dir, "ppt", s["file"]), note="幻灯片（%s 出现）" % clock(s["t"])))
        marks.append((s["t"], 1, "> 幻灯片 %s（显示到 %s）" % (sid, clock(s.get("t_end", s["t"])))))
    images = [x for x in images if os.path.isfile(x["path"])]
    marks.sort()
    sents = []
    with open(transcript, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"\[(\d+):(\d\d):(\d\d)\]\s*(.*)", line.strip())
            if m and m.group(4): sents.append((int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)), m.group(4)))
    lines, para, i = [], [], 0

    def flush():
        if para: lines.append("[%s] %s" % (clock(para[0][0]), "".join(p[1] for p in para))); para.clear()
    for t, text in sents:
        while i < len(marks) and marks[i][0] <= t:
            flush(); lines.append(marks[i][2]); i += 1
        if para and (t - para[0][0] > 60 or t - para[-1][0] > 20): flush()
        para.append((t, text))
    flush(); lines += [m[2] for m in marks[i:]]
    return "\n\n".join(lines), images


def material_text(path, limit=80000):
    """课件里的文字：pdf（用系统的 PDFKit，没有的话试 pdftotext）、pptx（它本身是个压缩包）、txt / md / tex。"""
    low = path.lower(); text = ""
    if low.endswith(".pdf"):
        try:
            import Quartz
            from Foundation import NSURL
            doc = Quartz.PDFDocument.alloc().initWithURL_(NSURL.fileURLWithPath_(path))
            text = "\n".join("--- 第 %d 页 ---\n%s" % (i + 1, doc.pageAtIndex_(i).string() or "") for i in range(doc.pageCount()))
        except Exception:
            try:                                        # Windows 等没有 PDFKit 的系统：用 pypdf（pip install pypdf）
                import pypdf
                rd = pypdf.PdfReader(path)
                text = "\n".join("--- 第 %d 页 ---\n%s" % (i + 1, pg.extract_text() or "") for i, pg in enumerate(rd.pages))
            except ImportError:
                exe = shutil.which("pdftotext")
                if not exe: raise RuntimeError("无法读取 PDF 课件（请在设置 → 依赖组件中安装“PDF 课件读取”）：" + os.path.basename(path))
                text = subprocess.run([exe, "-layout", path, "-"], stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace").stdout
    elif low.endswith(".pptx"):
        import html, zipfile
        with zipfile.ZipFile(path) as z:
            names = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=lambda n: int(re.findall(r"\d+", n)[-1]))
            parts = []
            for k, n in enumerate(names, 1):
                xml = z.read(n).decode("utf-8", "replace")
                paras = ["".join(html.unescape(x) for x in re.findall(r"<a:t[^>]*>([^<]*)</a:t>", para)) for para in re.findall(r"<a:p[ >].*?</a:p>", xml, re.S)]
                parts.append("--- 第 %d 页 ---\n%s" % (k, "\n".join(x for x in paras if x.strip())))
            text = "\n".join(parts)
    else:
        with open(path, encoding="utf-8", errors="replace") as f: text = f.read()
    text = text.strip()
    return text[:limit] + ("\n（课件太长，后面的部分没有发送）" if len(text) > limit else "")


def image_data_url(path, max_side=1568):
    """图片转成 data URL；太大的先缩小（长边不超过 max_side），省流量也省费用。"""
    try:
        import cv2
        img = cv2.imread(path)
        if img is not None:
            h, w = img.shape[:2]; k = max_side / float(max(h, w))
            if k < 1: img = cv2.resize(img, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if ok: return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")
    except Exception:
        pass
    with open(path, "rb") as f: return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode("ascii")


def sample_chapter():
    """模板里的示例章节，用来给模型看环境和排版的写法。其中演示“待核标记”的那一段不发：成品里不要这类标记。"""
    with open(os.path.join(TEMPLATE, "chapters", "lec01.tex"), encoding="utf-8") as f: paras = f.read().split("\n\n")
    return "\n\n".join(p for p in paras if "\\tocheck" not in p)


def style_file():
    """notes.sty 原样发给模型，只去掉待核标记那几行的定义和说明，免得它照着用。讲义文件夹里用的仍是完整的 notes.sty。"""
    with open(os.path.join(TEMPLATE, "notes.sty"), encoding="utf-8") as f: lines = f.read().split("\n")
    return "\n".join(l for l in lines if "tocheck" not in l and "待核" not in l)


def build_messages(a, timeline, images):
    with open(a.prompt or PROMPT_FILE, encoding="utf-8") as f: prompt = f.read()
    prompt = re.sub(r"<!--.*?-->\s*", "", prompt, flags=re.S)
    name = "lec%02d" % a.lec
    for k, v in {"文件名": name, "课程名称": a.course or "（未填）", "讲次": str(a.lec), "日期": a.date or "（未填）",
                 "节次": a.session or "", "课程背景": a.context or "（无）", "图片目录": "figures/" + name}.items():
        prompt = prompt.replace("{{" + k + "}}", v)

    def read(p):
        with open(p, encoding="utf-8") as f: return f.read()
    content = [dict(type="text", text="【notes.sty】\n" + style_file()
                    + "\n\n【示例章节 lec01.tex】\n" + sample_chapter())]
    if a.prev and os.path.isfile(a.prev): content.append(dict(type="text", text="【上一讲的讲义】\n" + read(a.prev)))
    for mpath in a.material or []:
        content.append(dict(type="text", text="【课件：%s】（以下是从课件里提取的文字，公式可能不完整）\n%s" % (os.path.basename(mpath), material_text(mpath))))
    content.append(dict(type="text", text="【时间轴】\n" + timeline))
    for x in images:
        content.append(dict(type="text", text="【图片 %s】%s" % (x["id"], x["note"])))
        content.append(dict(type="image_url", image_url=dict(url=image_data_url(x["path"]))))
    return [dict(role="system", content=prompt), dict(role="user", content=content)]


# ------------------------------------------------------------------ 调用接口
def endpoint(base_url):
    """chat/completions 的完整地址。只填了域名（没有路径）时自动补上 /v1；已经写到 /chat/completions 的原样使用。"""
    from urllib.parse import urlsplit
    u = base_url.strip().rstrip("/")
    if u.endswith("/chat/completions"): return u
    if urlsplit(u).path in ("", "/"): u += "/v1"
    return u + "/chat/completions"


def call_api(a, key, messages):
    """流式调用，返回 (全文, 结束原因)。服务不支持流式、一次性返回 JSON 时也能处理。"""
    body = dict(model=a.model, messages=messages, stream=True)
    if a.max_tokens: body["max_tokens"] = a.max_tokens
    url = endpoint(a.base_url)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + key, "Accept": "text/event-stream"})
    try:
        resp = urllib.request.urlopen(req, timeout=a.timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        try: detail = json.loads(detail)["error"]["message"]
        except Exception: pass
        hint = {401: "密钥不对或已失效。", 403: "这个密钥没有权限用这个模型。", 404: "接口地址或模型名不对。", 429: "请求太频繁或额度不足。"}.get(e.code, "")
        raise RuntimeError("接口返回错误 %d。%s%s" % (e.code, hint, (" 服务返回的说明：" + str(detail)) if detail else ""))
    except urllib.error.URLError as e:
        raise RuntimeError("无法连接接口（%s）：%s" % (url, e.reason))
    text, finish, last, other = [], None, 0.0, []
    with resp:
        ctype = resp.headers.get("Content-Type") or ""
        for raw in resp:                         # 不看服务自报的类型：有的服务流式返回时类型写得不对。一行行看内容
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                if line and len(other) < 400: other.append(line)
                continue
            payload = line[5:].strip()
            if payload == "[DONE]": break
            try: ch = (json.loads(payload).get("choices") or [{}])[0]
            except ValueError: continue
            piece = (ch.get("delta") or {}).get("content")
            if piece: text.append(piece)
            if ch.get("finish_reason"): finish = ch["finish_reason"]
            if time.time() - last > 0.5:
                last = time.time(); emit("@进度", dict(chars=sum(len(x) for x in text)))
    if text: return "".join(text), finish
    whole = "\n".join(other)                     # 没有流式内容：看是不是一次性返回的 JSON
    try:
        data = json.loads(whole)
    except ValueError:
        if "<html" in whole[:600].lower() or "text/html" in ctype:
            raise RuntimeError("接口地址有误：%s 返回的是网页而非接口。接口地址通常以 /v1 结尾，例如 https://api.openai.com/v1，请在设置中核对。" % url)
        raise RuntimeError("无法解析接口返回的内容（类型 %s）。请核对接口地址 %s 是否正确。开头是：%s" % (ctype or "未知", url, whole[:120]))
    if isinstance(data, dict) and data.get("error"):
        e = data["error"]; raise RuntimeError("接口报错：%s" % (e.get("message") if isinstance(e, dict) else e))
    try:
        ch = data["choices"][0]; return ch["message"]["content"] or "", ch.get("finish_reason")
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("接口返回的内容不符合 chat/completions 格式。请核对接口地址 %s。" % url)


def split_reply(reply):
    """按四个标记行拆出 tex 和整理说明；标记不全就返回 None。"""
    pos = [reply.find(m) for m in MARKS]
    if min(pos) < 0 or not (pos[0] < pos[1] < pos[2] < pos[3]): return None
    tex = reply[pos[0] + len(MARKS[0]):pos[1]].strip("\n")
    report = reply[pos[2] + len(MARKS[2]):pos[3]].strip("\n")
    tex = re.sub(r"^```\w*\n|\n```$", "", tex.strip()).strip("\n")
    return tex + "\n", report + "\n"


# ------------------------------------------------------------------ 写进讲义文件夹并编译
def prepare_project(out):
    """讲义文件夹里缺什么补什么；已有的 main.tex、notes.sty 不动（只在 main.tex 里维护各讲的引用）。"""
    for d in ("chapters", "figures", "整理说明"): os.makedirs(os.path.join(out, d), exist_ok=True)
    if not os.path.isfile(os.path.join(out, "notes.sty")): shutil.copyfile(os.path.join(TEMPLATE, "notes.sty"), os.path.join(out, "notes.sty"))
    main = os.path.join(out, "main.tex")
    if not os.path.isfile(main):
        with open(os.path.join(TEMPLATE, "main.tex"), encoding="utf-8") as f: t = f.read()
        t = re.sub(r"% 每讲一个文件[^\n]*\n\\include\{chapters/lec01\}\n", INCLUDE_BEGIN + "\n" + INCLUDE_END + "\n", t)
        if INCLUDE_BEGIN not in t: t = t.replace("\\end{document}", INCLUDE_BEGIN + "\n" + INCLUDE_END + "\n\n\\end{document}")
        with open(main, "w", encoding="utf-8") as f: f.write(t)


def add_include(out, name):
    main = os.path.join(out, "main.tex")
    with open(main, encoding="utf-8") as f: t = f.read()
    if INCLUDE_BEGIN not in t or INCLUDE_END not in t: return False          # 用户自己改过结构：不去动它
    i, j = t.index(INCLUDE_BEGIN) + len(INCLUDE_BEGIN), t.index(INCLUDE_END)
    names = set(re.findall(r"\\include\{chapters/(lec\d+)\}", t[i:j])) | {name}
    # 每讲之前把章号设好：只生成了其中几讲时，“第 N 讲”也和文件名对得上
    block = "\n" + "".join("\\setcounter{chapter}{%d}\\include{chapters/%s}\n" % (int(n[3:]) - 1, n) for n in sorted(names))
    with open(main, "w", encoding="utf-8") as f: f.write(t[:i] + block + t[j:])
    return True


def compile_pdf(out):
    exe = shutil.which("xelatex") or ("/Library/TeX/texbin/xelatex" if os.path.isfile("/Library/TeX/texbin/xelatex") else None)
    if not exe: return False, "未找到 xelatex（Windows 需安装 MiKTeX 或 TeX Live，macOS 需安装 MacTeX）。讲义的 tex 文件已保存，可稍后编译。"
    for _ in range(2):                                                     # 第二遍生成交叉引用和目录
        r = subprocess.run([exe, "-interaction=nonstopmode", "-halt-on-error", "main.tex"], cwd=out, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=600)
        if r.returncode != 0:
            m = re.search(r"^!.*(?:\n.*){0,6}", r.stdout, re.M)
            return False, "编译未通过：\n" + (m.group(0) if m else r.stdout[-600:])
    return True, ""


def main():
    ap = argparse.ArgumentParser(description="把一讲课整理成 LaTeX 讲义")
    ap.add_argument("--board-dir", required=True); ap.add_argument("--transcript", required=True); ap.add_argument("--out", required=True)
    ap.add_argument("--lec", type=int, required=True); ap.add_argument("--course", default=""); ap.add_argument("--date", default="")
    ap.add_argument("--session", default=""); ap.add_argument("--context", default=""); ap.add_argument("--prev", default="")
    ap.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")); ap.add_argument("--model", required=True)
    ap.add_argument("--key-file", default=""); ap.add_argument("--prompt", default=""); ap.add_argument("--max-tokens", type=int, default=0)
    ap.add_argument("--material", action="append", help="课件等材料（pdf / pptx / txt / md / tex），可以给多个")
    ap.add_argument("--timeout", type=int, default=900); ap.add_argument("--no-compile", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只统计要发送的内容，不调用接口")
    a = ap.parse_args()
    name = "lec%02d" % a.lec
    try:
        timeline, images = load_materials(a.board_dir, a.transcript)
        if a.dry_run:
            emit("@结果", dict(status="dry", chars=len(timeline), images=len(images))); return 0
        key = read_key(a.key_file)
        if not key:
            raise RuntimeError(("未能从密钥文件「%s」中读取密钥。文件中应包含 sk-… 形式的密钥，建议使用纯文本文件（.txt）保存。" % os.path.basename(a.key_file))
                               if a.key_file else "没有密钥：请在设置里选择密钥文件。")
        print("整理第 %d 讲：转写稿约 %d 字，图片 %d 张，模型 %s，接口 %s" % (a.lec, len(timeline), len(images), a.model, endpoint(a.base_url)), flush=True)
        reply, finish = call_api(a, key, build_messages(a, timeline, images))
        out = os.path.abspath(a.out); prepare_project(out)
        parts = split_reply(reply)
        if not parts:
            raw = os.path.join(out, "整理说明", name + "_原始回复_" + time.strftime("%m%d_%H%M%S") + ".txt")
            with open(raw, "w", encoding="utf-8") as f: f.write(reply)
            why = "输出太长被截断了（可以换输出上限更大的模型）。" if finish == "length" else "模型没有按约定的格式输出。"
            raise RuntimeError(why + "原始回复已保存到：" + raw)
        tex, report = parts
        dst = os.path.join(out, "chapters", name + ".tex")
        if os.path.isfile(dst): os.rename(dst, os.path.join(out, "chapters", name + "_旧版_" + time.strftime("%m%d_%H%M%S") + ".tex"))   # 不覆盖已有的
        with open(dst, "w", encoding="utf-8") as f: f.write(tex)
        with open(os.path.join(out, "整理说明", name + ".md"), "w", encoding="utf-8") as f:
            f.write("# 第 %d 讲 · 整理说明\n\n生成时间：%s　模型：%s\n\n" % (a.lec, time.strftime("%Y-%m-%d %H:%M"), a.model) + report)
        used = set(re.findall(r"figures/%s/([A-Za-z0-9]+)\.jpg" % name, tex)); by_id = {x["id"]: x for x in images}
        if used: os.makedirs(os.path.join(out, "figures", name), exist_ok=True)
        missing = sorted(u for u in used if u not in by_id)
        for u in used:
            if u in by_id: shutil.copyfile(by_id[u]["path"], os.path.join(out, "figures", name, u + ".jpg"))
        included = add_include(out, name)
        ok, why = (True, "") if a.no_compile else compile_pdf(out)
        emit("@结果", dict(status="done", tex=dst, pdf=os.path.join(out, "main.pdf") if ok and not a.no_compile else None, compiled=ok, compile_error=why,
                         figures=sorted(used), missing_figures=missing, included=included, truncated=finish == "length"))
        return 0
    except Exception as e:
        emit("@错误", dict(msg=str(e)[:600])); return 1


if __name__ == "__main__":
    sys.exit(main())
