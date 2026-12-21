#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给图形界面用的「好学回放下载」入口（下载回放的另一个来源；默认来源是教学网，见 replay_job.py）。

调用用户在设置中选择的外部脚本。命令如下。
    python3 haoxue_job.py courses            列出课程
    python3 haoxue_job.py lessons            列出一门课的回放课次（课程从标准输入读，JSON）
    python3 haoxue_job.py download           下载一节（{course, lesson, out} 从标准输入读）
结果以「@json …」「@结果 …」「@错误 …」开头的一行给出，其余是脚本自己的进度文字。
登录状态一律取自芥子听课自己的会话（haoxue_session.py）：不读取好学 App 的数据，电脑上不需要装好学 App。
"""
import fcntl, json, os, re, shutil, socket, sys, time, types, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import app_paths
import haoxue_session

NEEDED = ("CourseAPI", "group_courses", "course_label", "available_course_lessons", "lesson_label",
          "lesson_ended", "export_selected", "clean_name", "ReplayError", "LoginAccessError", "NEW_CACHE")
DAY_NEEDED = ("API_ROOT", "USER_AGENT", "login_token", "normalized_text")       # 按日期查询另外用到的


def script_source(path):
    """从 .command 里取出 Python 部分（<<'PY' 和最后一行 PY 之间）。纯 .py 文件原样返回。"""
    with open(path, encoding="utf-8") as f: text = f.read()
    if path.endswith(".py"): return text
    m = re.search(r"<<'PY'[ \t]*\n(.*)\nPY[ \t]*\n?\s*$", text, re.S)
    if not m: raise ValueError("未在该文件中找到脚本内容。")
    return m.group(1) + "\n"


def load_core(tokens=None):
    path = os.environ.get("NOTES_HAOXUE_SCRIPT")
    if not path: raise ValueError("请先选择回放来源脚本。")
    mod = types.ModuleType("haoxue_replay"); mod.__file__ = path
    exec(compile(script_source(path), path, "exec"), mod.__dict__)
    missing = [n for n in NEEDED if not hasattr(mod, n)]
    if missing: raise ValueError("脚本里缺少：" + "、".join(missing))
    if os.environ.get("NOTES_REPLAY_API"): mod.API_ROOT = os.environ["NOTES_REPLAY_API"]      # 只用于自测
    # 登录会话由当前应用管理。
    def own_login_value(app_data, field):
        try:
            values = haoxue_session.normalized_tokens(tokens) if tokens is not None else haoxue_session.load_tokens()
        except haoxue_session.LoginError as error:
            raise mod.LoginAccessError(str(error)) from None
        key = {"PKToken": "_token", "cookieToken": "_cookieToken"}.get(field)
        if key is None: raise mod.LoginAccessError("不支持的好学登录字段。")
        return values[key]
    mod.login_value = own_login_value
    return mod


BEIJING = timezone(timedelta(hours=8))          # 课表按北京时间；不能用本机时区算日期和钟点


def day_rows(core, api, date):
    """好学“按日期”接口：某一天的全部课次（原始条目）。只读，一页 10 条（好学 App 自己的用法），翻到取完为止。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date)): raise core.ReplayError("日期格式不正确。")
    rows, seen = [], set()
    for page in range(1, 21):
        request = urllib.request.Request(
            core.API_ROOT + "get-use-member-sub?" + urlencode(dict(course_time=date, page=page, pageSize=10)),
            headers={"token": core.login_token(api.app_data), "Accept": "application/json", "User-Agent": core.USER_AGENT})
        result = None
        for attempt in range(3):
            try:
                with api.opener.open(request, timeout=30) as response:          # api.opener 不跟随跳转，登录头不会被带到别处
                    payload = response.read(16 * 1024 * 1024 + 1)
                if len(payload) > 16 * 1024 * 1024: raise core.ReplayError("课程信息过大，已停止读取。")
                result = json.loads(payload)
                break
            except urllib.error.HTTPError as error:
                if error.code in (401, 403):
                    raise core.ReplayError("登录已失效或当前账号无权访问，请在芥子听课中重新登录好学后再试。") from None
                if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise core.ReplayError("课程查询失败（HTTP %d）。" % error.code) from None
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError):
                if attempt == 2: raise core.ReplayError("无法连接课程服务，请检查网络后重试。") from None
            except (ValueError, UnicodeError):
                raise core.ReplayError("课程服务返回了无法识别的内容，请在 App 重新登录后再试。") from None
            time.sleep(2 * (attempt + 1))
        if not isinstance(result, dict) or result.get("success") is not True:
            raise core.ReplayError("课程服务未允许此次查询，请重新登录好学后重试。")
        data = result.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("lists", []), list): raise core.ReplayError("课程数据格式发生变化。")
        added = 0
        for row in data.get("lists", []):
            key = (str(row.get("course_id", "")), str(row.get("sub_id", "")))
            if all(key) and key not in seen:
                seen.add(key); rows.append(row); added += 1
        count = int(data.get("count") or 0)
        if not data.get("lists") or not added or (count and len(rows) >= count) or len(data.get("lists")) < 10: break
    return rows


def day_lessons(core, date, rows):
    """把当天的条目整理成界面要的课次：同一节课的多个入口并成一条（有回放标记的入口排在前面，下载时依次尝试）。"""
    def clock(value):
        try: return datetime.fromtimestamp(float(value), BEIJING).strftime("%H:%M")
        except (TypeError, ValueError, OSError, OverflowError): return ""
    groups = {}
    for row in rows:
        title = re.sub(r"\s+", "", str(row.get("sub_name") or "")) or "课次 " + str(row.get("sub_id"))
        if not re.search(r"\d{4}-\d{1,2}-\d{1,2}", title): title = date + title         # 文件名里要带日期，和按课程下载的一致
        course = dict(course_id=row.get("course_id"), course_name=str(row.get("course_name") or "课程"), course_teacher=str(row.get("course_teacher") or ""))
        lesson = dict(id=row.get("sub_id"), sub_title=title, class_begin=row.get("start_at"), class_over=row.get("end_at"), sub_status=row.get("sub_status"))
        key = (core.normalized_text(course["course_name"]), core.normalized_text(course["course_teacher"]), str(row.get("start_at")), str(row.get("end_at")))
        groups.setdefault(key, dict(room=str(row.get("room_name") or ""), sources=[]))["sources"].append(dict(course=course, lesson=lesson))
    out = []
    for g in groups.values():
        sources = sorted(g["sources"], key=lambda s: str(s["lesson"].get("sub_status")) == "6", reverse=True)       # 稳定排序：其余按接口给的顺序
        first = sources[0]
        lesson = dict(first["lesson"], _sources=sources)
        out.append(dict(title=first["lesson"]["sub_title"], course=first["course"]["course_name"], teacher=first["course"]["course_teacher"], room=g["room"],
                        begin=clock(first["lesson"]["class_begin"]), end=clock(first["lesson"]["class_over"]),
                        ended=bool(core.lesson_ended(first["lesson"])), replay=str(first["lesson"].get("sub_status")) == "6",
                        names=[core.clean_name(first["course"]["course_name"] + "_" + first["lesson"]["sub_title"])],
                        raw=dict(course=first["course"], lesson=lesson), _order=str(first["lesson"]["class_begin"] or "")))
    out.sort(key=lambda x: (x["_order"], x["course"]))
    for x in out: x.pop("_order")
    return out


AUTH_WORDS = ("登录已失效", "登录服务发生重定向", "未允许此次查询", "无法识别的内容")       # 课程接口不认登录头时，脚本的几种说法


def fix_wording(msg):
    """旧版脚本的报错里让人去好学 App 重新登录；登录已改在芥子听课里完成。"""
    return (str(msg).replace(app_paths.PREVIOUS_NAME, app_paths.NAME)
            .replace("请在好学 App 重新登录", "请在芥子听课中重新登录好学")
            .replace("请在好学 App 确认课程可正常打开", "请在芥子听课中重新登录好学")
            .replace("请在 App 重新登录", "请在芥子听课中重新登录好学"))


def login_state(core, api):
    """用最基本的一次查询（课程列表的第一条）看登录还在不在。
    返回 (True 在 / False 不在 / None 判断不了，如网络或服务故障, 这次查询的报错)。"""
    try:
        api.get("get-use-member", _attempts=1, page=1, pageSize=1)
        return True, None
    except core.LoginAccessError as e:
        return False, e
    except core.ReplayError as e:
        return (False if any(w in str(e) for w in AUTH_WORDS) else None), e
    except Exception as e:                  # 脚本的接口和预想的不一样：当作判断不了
        return None, e


def classify_error(core, api, what, error):
    """把脚本的一条报错整理成给界面的 dict(kind, msg)。

    查课次、下载时的报错有时分不清是不是登录失效：脚本会把各种原因合成一句“请检查登录和网络”，
    某一节打不开时报的话也和登录失效一样。这时再核实一次登录：确实失效才报 kind="login"（界面退回未登录页）；
    登录还在，或者核实不了（比如网络不通），就带上 keep_session，后台不会因此清掉登录状态。
    媒体地址的 401 / 403 核实不了（用的是另一个登录值），仍按原来的办法由后台判断。"""
    msg = fix_wording(error)
    out = dict(kind="replay", msg=msg)
    if what in ("lessons", "download") and not re.search(r"HTTP 40[13]", msg) and ("检查登录" in msg or any(w in msg for w in AUTH_WORDS)):
        state, cause = login_state(core, api)
        if state is False:
            return dict(kind="login", msg=fix_wording(cause))
        out["keep_session"] = True
        if state is True: out["msg"] = "课程服务未能完成此次查询；登录状态正常，可能是该课程或课次暂时无法访问，请稍后重试。"
        elif isinstance(cause, core.ReplayError): out["msg"] = fix_wording(cause)        # 一般是“无法连接课程服务…”
    return out


def emit(tag, value):
    print(tag + " " + json.dumps(value, ensure_ascii=False), flush=True)


def main():
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        core = load_core()
    except Exception as e:
        emit("@错误", dict(kind="script", msg="无法读取回放下载脚本：%s" % e)); return 2
    app_data = haoxue_session.SESSION_DIR       # 脚本的接口要一个“数据目录”参数；登录值已改由上面的函数提供，这个目录不会被读取
    cache_root = Path(os.environ.get("NOTES_REPLAY_CACHE") or core.NEW_CACHE).expanduser()
    api = None
    try:
        api = core.CourseAPI(app_data)
        if what == "courses":
            groups = core.group_courses(api.courses())
            emit("@json", [dict(label=core.course_label(g), name=str(g.get("course_name") or ""), raw=g) for g in groups])
        elif what == "lessons":
            course = json.loads(sys.stdin.read())
            out = []
            for l in core.available_course_lessons(api, course):
                names = []
                for s in (l.get("_sources") or [dict(course=course, lesson=l)]):
                    n = core.clean_name(str(s["course"].get("course_name") or "课程") + "_"
                                        + str(s["lesson"].get("sub_title") or s["lesson"].get("id")))
                    if n not in names: names.append(n)
                out.append(dict(title=core.lesson_label(l), ended=bool(core.lesson_ended(l)), names=names, raw=l))
            emit("@json", out)
        elif what == "day":
            date = str((json.loads(sys.stdin.read() or "{}")).get("date") or "")
            emit("@json", day_lessons(core, date, day_rows(core, api, date)))
        elif what == "download":
            job = json.loads(sys.stdin.read())
            for c in ("ffmpeg", "ffprobe"):
                if not shutil.which(c): raise core.ReplayError("未找到 ffmpeg。请先在“设置 → 依赖组件”中安装“视频处理”。")
            out_dir = Path(job["out"]).expanduser().resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            cache_root = cache_root.resolve(); cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (cache_root / ".download.lock").open("a") as lock:      # 和脚本自己用同一把锁
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise core.ReplayError("另一个回放下载正在进行，请先将其关闭。") from None
                status = core.export_selected(api, job["course"], job["lesson"], out_dir, cache_root)
            emit("@结果", dict(status=status))
        else:
            emit("@错误", dict(kind="script", msg="未知的操作")); return 2
        return 0
    except KeyboardInterrupt:
        emit("@错误", dict(kind="canceled", msg="已取消，下载进度会保留。")); return 130
    except core.LoginAccessError as e:
        emit("@错误", dict(kind="login", msg=str(e))); return 1
    except core.ReplayError as e:
        emit("@错误", classify_error(core, api, what, e)); return 1
    except (OSError, ValueError, RuntimeError) as e:
        emit("@错误", dict(kind="other", msg="文件读写或视频校验失败：%s" % (str(e)[:200] or type(e).__name__))); return 1


def watch_cancel(path):
    import _thread
    while not os.path.exists(path):
        time.sleep(0.3)
    _thread.interrupt_main()


if __name__ == "__main__":
    if os.environ.get("NOTES_CANCEL_FILE"):
        import threading
        threading.Thread(target=watch_cancel, args=(os.environ["NOTES_CANCEL_FILE"],), daemon=True).start()
    sys.exit(main())
