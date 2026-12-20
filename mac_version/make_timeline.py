#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把转写稿和板书 / 幻灯片按时间合成一份「时间轴.md」，方便对照讲课内容。

用法: python3 make_timeline.py <板书结果文件夹> <带时间戳原文.md> [输出文件]
板书按"写到一半的时间"（就是文件名里的时间）插入。幻灯片插入在第一次停留（显示 8 秒以上）的时间；
只被快速翻过、从没停留过的，插入在第一次出现的时间。老师之后翻回来再讲的，在那里加一行“回到此前的幻灯片”（见 slide_times.py）。
"""
import json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slide_times


def fmt(t):
    t = int(round(t)); return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def build(board_dir, transcript, out=None):
    with open(os.path.join(board_dir, "index.json"), encoding="utf-8") as f:
        meta = json.load(f)
    try:                                           # 在界面里标了“不要”的图不放进时间轴
        with open(os.path.join(board_dir, "核对.json"), encoding="utf-8") as f:
            marks_ = json.load(f)
        drop = {k for k, x in marks_.items() if x == "drop"}
    except Exception:
        drop = set()
    slide_times.annotate(meta.get("slides", []))   # 先按全部幻灯片算时段，再去掉标了“不要”的（它们也占过屏幕）
    meta["boards"] = [b for b in meta.get("boards", []) if b["file"] not in drop]
    meta["slides"] = [x for x in meta.get("slides", []) if x["file"] not in drop]
    sents = []
    with open(transcript, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"\[(\d+):(\d\d):(\d\d)\]\s*(.*)", line.strip())
            if m and m.group(4):
                sents.append((int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)), m.group(4)))
    marks = []
    for b in meta.get("boards", []):
        t = b.get("t_half", b["t"])
        s = (f"> **板书** `board_enhanced/{b['file']}.jpg`（{b['panel']}；写于 {fmt(b['t_start'])}–{fmt(b['t'])}，"
             f"{b['reason'].replace('前', '')}于 {fmt(b['t_event'])}）")
        v = b.get("visible")
        if b.get("file2"):
            s += f"\n> 这一帧有部分字被挡住，另见 `board_enhanced/{b['file2']}.jpg`"
        elif v is not None and v < 0.85:
            s += f"\n> 注意：约 {1 - v:.0%} 的字被挡住，没有更好的画面"
        marks.append((t, 0, s))
    for sl in meta.get("slides", []):
        sp = sl["spans"]
        marks.append((sl["t_main"], 1, f"> **幻灯片** `ppt/{sl['file']}`（显示到 {fmt(sp[0][1])}）"))
        for a, b in sp[1:]:                        # 翻回来再讲：不重复放图，只写一行（不加反引号，查看页不会把它当成图片）
            marks.append((a, 1, f"> 回到此前的幻灯片 ppt/{sl['file']}（{fmt(a)}–{fmt(b)}）"))
    marks.sort()
    name = os.path.splitext(os.path.basename(meta.get("video", "")))[0]
    lines = [f"# {name} · 时间轴", "",
             f"转写稿与 {len(meta.get('boards', []))} 张板书、{len(meta.get('slides', []))} 张幻灯片按时间对照。"
             "转写是机器初稿；公式和记号以板书、幻灯片为准。图片路径相对本文件所在的文件夹。", ""]
    i = 0; para = []

    def flush():
        if para:
            lines.append(f"**[{fmt(para[0][0])}]** " + "".join(p[1] for p in para)); lines.append(""); para.clear()

    for t, text in sents:
        while i < len(marks) and marks[i][0] <= t:
            flush(); lines.append(marks[i][2]); lines.append(""); i += 1
        if para and (t - para[0][0] > 60 or t - para[-1][0] > 20): flush()     # 每分钟左右、或停顿较长处分段
        para.append((t, text))
    flush()
    for m in marks[i:]:
        lines.append(m[2]); lines.append("")
    out = out or os.path.join(board_dir, "时间轴.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return out


if __name__ == "__main__":
    if len(sys.argv) < 3: sys.exit(__doc__)
    print("时间轴：", build(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None))
