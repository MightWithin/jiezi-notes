#!/usr/bin/env python3
"""图形界面的教学网回放入口；凭据不进入任务参数或日志。"""
import _thread
import fcntl
import json
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path
import pku_teaching as core
from pku_media import export_source, clear_secrets


def emit(tag, value):
    print(tag + ' ' + json.dumps(value, ensure_ascii=False), flush=True)


def main():
    try:
        api = core.CourseAPI()
        what = sys.argv[1] if len(sys.argv) > 1 else ''
        payload = json.loads(sys.stdin.read() or '{}')
        if what == 'courses':
            emit('@json', [dict(label=core.course_label(c), name=c['course_name'], raw=c) for c in api.courses()])
        elif what == 'lessons':
            course = payload
            emit('@json', [dict(title=core.lesson_label(l), ended=core.lesson_ended(l),
                names=[core.clean_name(course['course_name'] + '_' + core.lesson_label(l))], raw=l)
                for l in api.lessons(course)])
        elif what == 'download':
            if not all(shutil.which(c) for c in ('ffmpeg', 'ffprobe')):
                raise core.ReplayError('未找到 ffmpeg，请安装后重试。')
            out = Path(payload['out']).expanduser().resolve()
            out.mkdir(parents=True, exist_ok=True)
            cache = core.NEW_CACHE
            cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (cache / '.download.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise core.ReplayError('另一个教学网下载正在进行，请等待完成后重试。') from None
                status = export_source(api, payload['course'], payload['lesson'], out, cache)
            emit('@结果', dict(status=status))
        else:
            raise core.ReplayError('未知的下载操作。')
        return 0
    except KeyboardInterrupt:
        emit('@错误', dict(kind='canceled', msg='已取消，完整分段缓存可用于续传。'))
        return 130
    except core.LoginAccessError as e:
        emit('@错误', dict(kind='login', msg=str(e)))
        return 1
    except core.ReplayError as e:
        emit('@错误', dict(kind='replay', msg=str(e)))
        return 1
    except Exception:
        # 底层异常可能包含签名 URL，不能原样写入用户日志。
        emit('@错误', dict(kind='other', msg='教学网查询或下载失败，请检查网络后重试。'))
        return 1


def interrupted(*_):
    clear_secrets()
    raise KeyboardInterrupt


def watch_cancel(path):
    """Windows 上界面没有可靠的办法给本进程发中断信号：界面写出这个标记文件表示“取消”。
    看到后先清掉临时密钥并让各下载线程停下，再中断主线程，走和 Ctrl+C 相同的收尾。"""
    while not os.path.exists(path):
        time.sleep(0.3)
    try:
        clear_secrets()
    except Exception:
        pass                      # 密钥文件正被占用时先不管：主线程收尾时还会再清一次
    _thread.interrupt_main()


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    if os.environ.get('NOTES_CANCEL_FILE'):
        threading.Thread(target=watch_cancel, args=(os.environ['NOTES_CANCEL_FILE'],), daemon=True).start()
    try:
        sys.exit(main())
    finally:
        clear_secrets()
