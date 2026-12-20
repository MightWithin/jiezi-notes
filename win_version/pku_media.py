"""教学网回放的分段下载、续传和 MP4 合并，不读取任何外部应用数据。"""
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from pku_teaching import ReplayError, LoginAccessError, USER_AGENT, clean_name, lesson_label, lesson_ended, media_options, log

ACTIVE = set()

def clear_secrets():
    for downloader in list(ACTIVE):
        downloader.close()

def probe_media(path):
    if not shutil.which("ffprobe"):
        raise RuntimeError("未找到 ffprobe，请先安装 ffmpeg：brew install ffmpeg")
    result = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration:stream=codec_type", "-of", "json", str(path)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise RuntimeError("视频结构尚未就绪，或文件损坏：" + result.stderr.strip()[:250])
    data = json.loads(result.stdout)
    duration = float(data.get("format", {}).get("duration", 0))
    if not math.isfinite(duration) or duration <= 0 or not any(
            s.get("codec_type") == "video" for s in data.get("streams", [])):
        raise RuntimeError("文件中尚未找到有效的视频轨道或时长")
    return duration


def positive_size(value):
    try:
        size = int(value)
        return size if size > 0 else None
    except (TypeError, ValueError):
        return None


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)


class MediaDownload:
    def __init__(self, cache, api):
        self.cache = cache
        self.api = api
        self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cancelled = threading.Event()
        self.last_progress = 0
        self.secret_dir = tempfile.TemporaryDirectory(prefix=".keys-", dir=self.cache)
        ACTIVE.add(self)

    def close(self):
        self.cancelled.set()
        self.secret_dir.cleanup()
        ACTIVE.discard(self)

    def open(self, url, headers=None):
        if self.cancelled.is_set(): raise KeyboardInterrupt
        return self.api.open(url, headers)

    def text(self, url):
        try:
            with self.open(url) as response:
                payload = response.read(8 * 1024 * 1024 + 1)
                final_url = response.geturl()
            if len(payload) > 8 * 1024 * 1024:
                raise ReplayError('播放清单过大。')
            text = payload.decode('utf-8-sig')
            if not text.lstrip().startswith('#EXTM3U'):
                raise ReplayError('回放服务没有返回有效播放清单，请重新查询回放。')
            return text, final_url
        except (urllib.error.URLError, OSError, UnicodeError):
            raise ReplayError('无法获取播放清单，请检查网络或稍后重新查询回放。') from None

    def source_id(self, url, byte_range=None):
        return hashlib.sha256((urlsplit(url)._replace(query='', fragment='').geturl()
                               + str(byte_range)).encode()).hexdigest()

    def cached(self, url, target, expected=None, byte_range=None):
        expected = positive_size(expected)
        done = target.with_name(target.name + '.done.json')
        source_id = self.source_id(url, byte_range)
        try:
            stamp = json.loads(done.read_text(encoding='utf-8'))
            if stamp.get('source') == source_id and target.is_file() and (
                    target.stat().st_size == stamp.get('size')) and (
                    expected is None or target.stat().st_size == expected):
                return True
        except (OSError, ValueError):
            pass
        return False

    def fetch(self, url, target, expected=None, byte_range=None, show_progress=True):
        expected = positive_size(expected)
        done = target.with_name(target.name + '.done.json')
        source_id = self.source_id(url, byte_range)
        if self.cached(url, target, expected, byte_range):
            return target
        part = target.with_name(target.name + '.part')
        meta = part.with_name(part.name + '.json')
        for attempt in range(3):
            try:
                previous = json.loads(meta.read_text(encoding='utf-8')) if meta.exists() else {}
                offset = part.stat().st_size if part.exists() and previous.get('source') == source_id else 0
                if byte_range:
                    # HLS 的 BYTERANGE 资源逐个保存为完整小文件，重试时从范围起点下载。
                    offset = 0
                    start, length = byte_range
                    headers = {'Range': f'bytes={start}-{start + length - 1}'}
                else:
                    headers = {'Range': f'bytes={offset}-'} if offset else {}
                    validator = previous.get('etag') or previous.get('modified')
                    if offset and validator:
                        headers['If-Range'] = validator
                with self.open(url, headers) as response:
                    status = response.status
                    if byte_range:
                        start, length = byte_range
                        if status != 206 or not response.headers.get('Content-Range', '').startswith(
                                f'bytes {start}-{start + length - 1}/'):
                            raise ReplayError('媒体服务器未按播放清单返回指定字节范围。')
                        total = length
                    elif offset and status == 206:
                        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+|\*)',
                                             response.headers.get('Content-Range', ''))
                        if not match or int(match[1]) != offset:
                            raise ReplayError('媒体服务器返回了错误的续传位置。')
                        total = int(match[3]) if match[3] != '*' else expected
                    else:
                        offset = 0
                        total = positive_size(response.headers.get('Content-Length')) or expected
                    if expected and total and expected != total:
                        raise ReplayError('回放文件大小与课程记录不一致，请重新查询回放。')
                    atomic_json(meta, {'source': source_id, 'etag': response.headers.get('ETag'),
                                       'modified': response.headers.get('Last-Modified')})
                    written = offset
                    with part.open('ab' if offset else 'wb') as stream:
                        while True:
                            if self.cancelled.is_set(): raise KeyboardInterrupt
                            read_block = getattr(response, 'read1', response.read)
                            block = read_block(256 * 1024)
                            if not block:
                                break
                            stream.write(block)
                            written += len(block)
                            if show_progress and time.monotonic() - self.last_progress >= 3:
                                progress = (f'{written / total:.1%}，{written / 1048576:.1f}/{total / 1048576:.1f} MB'
                                            if total else f'{written / 1048576:.1f} MB')
                                log('视频下载总进度：' + progress)
                                self.last_progress = time.monotonic()
                        stream.flush()
                        os.fsync(stream.fileno())
                    if not written or (total and written != total) or (expected and written != expected):
                        raise ReplayError('下载未完整完成，将保留进度以便续传。')
                    part.replace(target)
                    atomic_json(done, {'source': source_id, 'size': written})
                    meta.unlink(missing_ok=True)
                    return target
            except urllib.error.HTTPError as error:
                retry_reason = f'服务器返回 HTTP {error.code}'
                if error.code == 416:
                    # 上次已写完但尚未来得及提交；重新下载以核实完整性。
                    part.unlink(missing_ok=True)
                    meta.unlink(missing_ok=True)
                if error.code in (401, 403, 404):
                    raise ReplayError(f'回放下载地址不可用（HTTP {error.code}），请稍后重新查询。') from None
                if attempt == 2:
                    raise ReplayError(f'媒体服务器返回 HTTP {error.code}。') from None
            except (urllib.error.URLError, OSError, TimeoutError, socket.timeout, http.client.HTTPException):
                retry_reason = '连接中断或等待服务器超时'
                if attempt == 2:
                    raise ReplayError('下载中断，已保留缓存；再次选择同一回放可继续。') from None
            except ReplayError as error:
                retry_reason = str(error)
                if attempt == 2:
                    raise
            log(f'{"视频" if show_progress else "一个回放分片"}下载重试 {attempt + 2}/3：{retry_reason}')
            time.sleep(2 * (attempt + 1))
        raise ReplayError('下载未完成。')

    def hls(self, url):
        for depth in range(5):
            text, base_url = self.text(url)
            lines = text.splitlines()
            variants = []
            for i, line in enumerate(lines):
                if line.startswith('#EXT-X-STREAM-INF:'):
                    bandwidth = re.search(r'(?:^|,)BANDWIDTH=(\d+)', line.split(':', 1)[1])
                    next_uri = next((x.strip() for x in lines[i + 1:] if x.strip() and not x.startswith('#')), None)
                    if next_uri:
                        variants.append((int(bandwidth[1]) if bandwidth else 0, urljoin(base_url, next_uri)))
            if not variants:
                break
            # 独立音轨需要额外合并，遇到这种清单明确报错，避免无声导出。
            if any(x.startswith('#EXT-X-MEDIA:') and 'TYPE=AUDIO' in x and 'URI=' in x for x in lines):
                raise ReplayError('此回放使用独立音轨，当前版本暂不支持。')
            url = max(variants)[1]
        else:
            raise ReplayError('播放清单嵌套过深。')
        if '#EXT-X-ENDLIST' not in text:
            raise ReplayError('回放尚未生成完整点播清单，请稍后再试。')
        if '#EXT-X-SESSION-KEY' in text:
            raise ReplayError('此播放清单的加密方式不受支持。')
        output, count, range_spec, last_resource, last_end = [], 0, None, None, 0
        segment_jobs = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('#EXT-X-BYTERANGE:'):
                range_spec = stripped.split(':', 1)[1]
                continue
            if stripped.startswith(('#EXT-X-KEY:', '#EXT-X-MAP:')):
                if stripped.startswith('#EXT-X-KEY:') and 'KEYFORMAT=' in stripped and 'KEYFORMAT="identity"' not in stripped:
                    raise ReplayError('此回放的加密格式不受支持。')
                if stripped.startswith('#EXT-X-KEY:') and not re.search(r'METHOD=(?:AES-128|NONE)(?:,|$)', stripped):
                    raise ReplayError('此回放的加密方式不受支持。')
                match = re.search(r'URI="([^"]+)"', line)
                if match:
                    uri = urljoin(base_url, match[1])
                    byte_range = None
                    range_match = re.search(r'BYTERANGE="(\d+)(?:@(\d+))?"', line)
                    if range_match:
                        if range_match[2] is None:
                            raise ReplayError('初始化分片缺少字节范围起点。')
                        byte_range = (int(range_match[2]), int(range_match[1]))
                    key = hashlib.sha256((uri.split('?', 1)[0] + str(byte_range)).encode()).hexdigest()[:20]
                    is_key = stripped.startswith('#EXT-X-KEY:')
                    target = (Path(self.secret_dir.name) if is_key else self.cache) / (key + ('.key' if is_key else '.mp4'))
                    self.fetch(uri, target, expected=16 if is_key else None, byte_range=byte_range, show_progress=False)
                    # 写成相对于播放清单的路径、用正斜杠：ffmpeg 把引号内的反斜杠当作转义符，
                    # Windows 的 C:\Users\… 会被读成 C:Users…，导致找不到密钥、合并失败。
                    local = Path(os.path.relpath(target, self.cache)).as_posix()
                    line = line[:match.start(1)] + local + line[match.end(1):]
                    line = re.sub(r',?BYTERANGE="[^"]+"', '', line)
                output.append(line)
            elif stripped and not stripped.startswith('#'):
                uri = urljoin(base_url, stripped)
                byte_range = None
                if range_spec:
                    match = re.fullmatch(r'(\d+)(?:@(\d+))?', range_spec)
                    if not match or (match[2] is None and last_resource != uri):
                        raise ReplayError('播放清单的分片范围不完整。')
                    start = int(match[2]) if match[2] else last_end
                    byte_range = (start, int(match[1]))
                    last_end, last_resource, range_spec = start + int(match[1]), uri, None
                extension = Path(urlsplit(uri).path).suffix.lower()
                if extension not in {'.ts', '.m4s', '.mp4', '.aac', '.ac3', '.ec3', '.mp3'}:
                    extension = '.m4s' if '#EXT-X-MAP:' in text else '.ts'
                target = self.cache / f'segment_{count:06d}{extension}'
                segment_jobs.append((uri, target, byte_range))
                output.append(target.name)
                count += 1
            else:
                output.append(line)
        if not count:
            raise ReplayError('播放清单中没有视频分片。')
        completed = [job for job in segment_jobs if self.cached(job[0], job[1], byte_range=job[2])]
        pending = [job for job in segment_jobs if job not in completed]
        done_count = len(completed)
        completed_bytes = sum(job[1].stat().st_size for job in completed)
        log(f'整节缓存总进度：{done_count}/{count} 个分片（{done_count / count:.1%}），'
            f'已缓存 {completed_bytes / 1048576:.1f} MB。')
        if pending:
            connections = min(4, len(pending))
            log(f'同时下载 {connections} 个分片；已有缓存会复用，全部完成后自动合并。')
            started, reported, finished_new = time.monotonic(), time.monotonic(), 0
            with ThreadPoolExecutor(max_workers=connections) as pool:
                futures = {pool.submit(self.fetch, uri, target, byte_range=byte_range, show_progress=False): target
                           for uri, target, byte_range in pending}
                try:
                    for future in as_completed(futures):
                        target = future.result()
                        done_count += 1
                        finished_new += 1
                        completed_bytes += target.stat().st_size
                        now = time.monotonic()
                        if now - reported >= 3 or done_count == count:
                            seconds = (now - started) / finished_new * (count - done_count)
                            remaining = (f'约 {math.ceil(seconds / 60)} 分钟' if seconds >= 60
                                         else f'约 {math.ceil(seconds)} 秒')
                            log(f'整节缓存总进度：{done_count}/{count} 个分片（{done_count / count:.1%}），'
                                f'已缓存 {completed_bytes / 1048576:.1f} MB，预计剩余 {remaining}。')
                            reported = now
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
        manifest = self.cache / 'local.m3u8'
        manifest.write_text('\n'.join(output) + '\n', encoding='utf-8')
        log(f'缓存完成：{count} 个分片。')
        return manifest


def convert_cached(source, output, before_publish=None):
    fd, name = tempfile.mkstemp(prefix='.pku-export-', suffix='.part', dir=output.parent)
    os.close(fd)
    part = Path(name)
    try:
        if source.suffix == '.m3u8':
            command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
                       '-allowed_extensions', 'ALL', '-protocol_whitelist', 'file,crypto',
                       '-i', str(source), '-map', '0:v:0', '-map', '0:a?', '-c', 'copy',
                       '-movflags', '+faststart', '-f', 'mp4', '-y', str(part)]
            # 部分新版 ffmpeg 还要求允许 HLS 的分片扩展名。
            help_result = subprocess.run(['ffmpeg', '-hide_banner', '-h', 'demuxer=hls'],
                                         capture_output=True, text=True, timeout=10)
            if 'allowed_segment_extensions' in help_result.stdout:
                command[command.index('-i'):command.index('-i')] = ['-allowed_segment_extensions', 'ALL']
            # 合并可能持续数十秒：轮询等待，取消时（主线程收到中断）能立即结束 ffmpeg，Windows 上也是。
            with tempfile.TemporaryFile() as errors:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors)
                try:
                    while process.poll() is None:
                        time.sleep(0.2)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                if process.returncode:
                    # 输入全是本机文件，出错信息里没有签名地址；记下末尾几行便于排查。
                    errors.seek(0)
                    detail = ' / '.join(x.strip() for x in errors.read().decode('utf-8', 'replace').splitlines() if x.strip())
                    log('ffmpeg 合并出错：' + (detail[-600:] or '（没有输出）'))
            if process.returncode:
                raise ReplayError('回放合并失败；缓存已保留，可再次选择此回放重试。')
        else:
            probe_media(source)
            shutil.copy2(source, part)
        duration = probe_media(part)
        if source.suffix == '.m3u8':
            expected = sum(float(x) for x in re.findall(r'#EXTINF:([0-9.]+)', source.read_text(encoding='utf-8')))
            if expected and abs(duration - expected) > max(3, expected * 0.01):
                raise ReplayError('合并后视频时长与播放清单不一致，未发布不完整文件；缓存已保留。')
        if before_publish:
            before_publish(part.stat().st_size)
        # 临时文件默认仅本人可读写；成品按系统默认权限发布，与用户自己保存的文件一致。
        mask = os.umask(0)
        os.umask(mask)
        os.chmod(part, 0o666 & ~mask)
        # hard link 的原子创建不会覆盖同名文件，即使同时有其他导出进程运行。
        try:
            os.link(part, output)
        except FileExistsError:
            raise ReplayError('目标文件已存在，未覆盖；请移走该文件后重试。') from None
        except OSError:
            # exFAT、FAT32 等磁盘格式不支持硬链接。Windows 的改名遇到同名文件会失败，同样不会覆盖。
            try:
                if os.name != 'nt':
                    raise
                os.rename(part, output)
            except FileExistsError:
                raise ReplayError('目标文件已存在，未覆盖；请移走该文件后重试。') from None
            except OSError:
                raise ReplayError('无法保存成品，请检查输出目录的空间和访问权限。') from None
    finally:
        part.unlink(missing_ok=True)


def export_source(api, course, lesson, output_dir, cache_root):
    if not lesson_ended(lesson):
        log('跳过尚未结束的课程：' + lesson_label(lesson))
        return 'unavailable'
    identity = clean_name(str(course['course_id']) + '_' + str(lesson['id']))
    cache = cache_root / identity
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    # 上次强制退出可能遗留的短期密钥；此时已持有整个下载器的互斥锁。
    for stale in cache.glob('.keys-*'):
        if stale.is_dir(): shutil.rmtree(stale, ignore_errors=True)
    state_path = cache / 'export.json'
    try:
        record = json.loads(state_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        record = {}
    old = Path(record['output']) if record.get('output') else None
    if old and old.parent == output_dir and old.is_file():
        if old.stat().st_size == record.get('size'):
            probe_media(old)
            log('已导出，跳过：' + old.name)
            return 'skipped'
    replay = api.replay(course, lesson)
    choices = media_options(replay)
    if not choices:
        log('暂无可下载回放：' + lesson_label(lesson))
        return 'unavailable'
    media = max(choices, key=lambda x: x.get('quality', 0))
    url = media['url']
    name = clean_name(str(course.get('course_name') or replay.get('course_name') or '课程') + '_'
                      + str(lesson.get('sub_title') or replay.get('title') or lesson['id']))
    output = output_dir / (name + '.mp4')
    if output.exists():
        output = output_dir / (name + '_' + identity + '.mp4')
        number = 2
        while output.exists():
            output = output_dir / (name + '_' + identity + f'_{number}.mp4')
            number += 1
    # 先持久化计划路径；发布前再记录经校验的大小，便于中断后识别已完成结果。
    atomic_json(state_path, {'output': str(output), 'status': 'downloading'})
    log('开始下载：' + name + '（' + media['tag'] + '）')
    downloader = MediaDownload(cache, api)
    try:
        suffix = urlsplit(url).path.lower()
        if suffix.endswith('.m3u8'):
            source = downloader.hls(url)
        else:
            source = downloader.fetch(url, cache / 'source.mp4', expected=media.get('size'))
        log('正在校验并导出：' + output.name)
        convert_cached(source, output, lambda size: atomic_json(
            state_path, {'output': str(output), 'status': 'publishing', 'size': size}))
    finally:
        downloader.close()
    atomic_json(state_path, {'output': str(output), 'status': 'done', 'size': output.stat().st_size})
    # 成品已发布并记录在案：分段缓存不再有用，清掉（否则每节课会在缓存目录里多占一份同样大小的空间）。
    for item in cache.iterdir():
        if item.name != state_path.name:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                try:
                    item.unlink()
                except OSError:
                    pass
    log('导出完成：' + str(output))
    return 'done'


