#!/usr/bin/env python3
"""Standalone lecture transcription using Beijing DashScope."""
import argparse
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parent
BASE = 'https://dashscope.aliyuncs.com/api/v1'
MODEL = 'qwen-audio-3.0-asr-flash-filetrans'

class UnknownTaskError(RuntimeError):
    pass

def record_query(state, response):
    """Keep useful diagnostics without saving keys or signed audio/result URLs."""
    output = response['output']
    fields = ('task_id', 'task_status', 'submit_time', 'scheduled_time', 'end_time', 'code', 'message')
    state['last_query'] = {name: output[name] for name in fields if name in output}
    state['last_query']['request_id'] = response.get('request_id')
    state['last_query']['queried_at'] = time.time()
    state['last_query']['results'] = [
        {name: result[name] for name in ('subtask_status', 'code', 'message') if name in result}
        for result in output.get('results', [])
    ]

def program(name):
    found = shutil.which(name)
    if not found:
        raise RuntimeError('未找到 %s。请在设置中安装视频处理组件。' % name)
    return found

def prepare(source, folder, track):
    info = json.loads(subprocess.check_output([
        program('ffprobe'), '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(source)
    ]))
    streams = [s for s in info.get('streams', []) if s.get('codec_type') == 'audio']
    if track < 0 or track >= len(streams):
        raise RuntimeError('所选音轨不存在；文件中共有 %d 条音轨。' % len(streams))
    duration = float(streams[track].get('duration') or info.get('format', {}).get('duration') or 0)
    if duration <= 0 or duration > 12 * 3600:
        raise RuntimeError('无法确认时长，或文件超过 12 小时。')
    print('音轨数：%d；选中第 %d 条；时长约 %.1f 分钟。' % (len(streams), track + 1, duration / 60))
    # 上传压缩过的音频：原来上传 16 kHz 的 WAV，两小时约 230 MB；
    # 压成 Opus 32 kbps 约 30 MB，语音识别不受影响。百炼的录音文件识别支持 opus / ogg / m4a / wav 等格式。
    # 本机的 ffmpeg 没有 Opus 编码器时改用 AAC（m4a），再不行才用 WAV。以前留下的 audio.wav 照旧使用（续传）。
    for old in ('audio.wav', 'audio.ogg', 'audio.m4a'):
        if (folder / old).exists():
            audio = folder / old
            break
    else:
        audio = None
        for suffix, codec in (('.ogg', ['-c:a', 'libopus', '-b:a', '32k', '-application', 'voip']),
                              ('.m4a', ['-c:a', 'aac', '-b:a', '48k']),
                              ('.wav', ['-c:a', 'pcm_s16le'])):
            print('生成 16 kHz 单声道音频（%s；多声道混合；不降噪、不改变播放速度）。' % suffix[1:], flush=True)
            temporary = folder / ('audio.partial' + suffix)
            done = subprocess.run([
                program('ffmpeg'), '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
                '-i', str(source), '-map', '0:a:%d' % track, '-vn', '-ac', '1', '-ar', '16000',
                *codec, str(temporary)
            ])
            if done.returncode == 0 and temporary.exists() and temporary.stat().st_size > 0:
                audio = folder / ('audio' + suffix)
                temporary.replace(audio)
                break
            if temporary.exists(): temporary.unlink()
        if audio is None:
            raise RuntimeError('无法从视频中提取音频。')
    if audio.stat().st_size > 1_000_000_000:
        raise RuntimeError('音频超过临时上传的 1 GB 限制，请先将课程分段。')
    return audio, info

def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)

class Rejected(RuntimeError):
    """服务明确拒绝请求，区分超时和结果未知。"""


def api(route, key, body=None, extra=None):
    headers = {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}
    headers.update(extra or {})
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + route, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=90) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            code = json.loads(error.read()).get('code', 'Unknown')
        except Exception:
            code = 'Unknown'
        failure = Rejected if error.code in (400, 401, 403, 413, 422, 429) else RuntimeError
        raise failure('百炼请求失败：HTTP %s，错误代码 %s。' % (error.code, code)) from None

def upload(path, key):
    query = urllib.parse.urlencode({'action': 'getPolicy', 'model': MODEL})
    policy = api('/uploads?' + query, key)['data']
    object_key = policy['upload_dir'] + '/' + uuid.uuid4().hex + path.suffix
    fields = {
        'OSSAccessKeyId': policy['oss_access_key_id'], 'Signature': policy['signature'],
        'policy': policy['policy'], 'x-oss-object-acl': policy['x_oss_object_acl'],
        'x-oss-forbid-overwrite': policy['x_oss_forbid_overwrite'],
        'key': object_key, 'success_action_status': '200',
    }
    boundary = uuid.uuid4().hex
    # Stream through a temporary file instead of holding a long recording in RAM.
    with tempfile.TemporaryFile() as payload:
        for name, value in fields.items():
            payload.write(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, name, value)).encode())
        payload.write(('--%s\r\nContent-Disposition: form-data; name="file"; filename="audio%s"\r\nContent-Type: application/octet-stream\r\n\r\n' % (boundary, path.suffix)).encode())
        with path.open('rb') as source:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                payload.write(chunk)
        payload.write(('\r\n--%s--\r\n' % boundary).encode())
        length = payload.tell()
        payload.seek(0)
        host = policy['upload_host']
        if not host.startswith('https://'):
            raise RuntimeError('上传服务没有返回 HTTPS 地址，已停止。')
        req = urllib.request.Request(host, data=payload, method='POST', headers={
            'Content-Type': 'multipart/form-data; boundary=' + boundary,
            'Content-Length': str(length),
        })
        with urllib.request.urlopen(req, timeout=1800) as response:
            if response.status != 200:
                raise RuntimeError('音频上传失败。')
    return 'oss://' + object_key

def timestamp(ms, srt=False):
    seconds, milliseconds = divmod(int(ms), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    result = '%02d:%02d:%02d' % (hours, minutes, seconds)
    return result + (',%03d' % milliseconds if srt else '')

def task_identity(source, track=0):
    source = Path(source)
    st = source.stat()
    return [str(source), st.st_size, st.st_mtime_ns, track, MODEL]


def task_name(identity):
    suffix = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:12]
    return Path(identity[0]).stem + '-' + suffix


def task_stamp(identity, state):
    # 同一路径的录像可能在排队时被替换，旧任务也可能已经被处理。
    return hashlib.sha256(json.dumps([identity, state.get("task_id"), bool(state.get("submitting")), bool(state.get('rejected'))]).encode()).hexdigest()


def failed_task(state):
    """仅明确失败的任务允许重新提交。确认只对这一个旧任务有效。"""
    last = state.get('last_query') or {}
    if not isinstance(last, dict) or not isinstance(state.get('task_id'), str): return None
    terminal = ('FAILED', 'CANCELED')
    failed = last.get('task_status') in terminal or (
        last.get('task_status') == 'SUCCEEDED' and len(last.get('results') or []) == 1
        and last['results'][0].get('subtask_status') in terminal)
    if failed and state.get('task_id') and not state.get('submitting'):
        return hashlib.sha256(state['task_id'].encode()).hexdigest()


def export(result, folder, repair=False):
    transcripts = result.get('transcripts', [])
    sentences = sorted([s for t in transcripts for s in t.get('sentences', [])], key=lambda s: s['begin_time'])
    if not transcripts:
        raise RuntimeError('返回结果没有转写内容，请检查原始结果。')
    if not repair:
        save(folder / '原始结果.json', result)

    def write(name, text):
        path = folder / name
        if repair and path.is_file() and path.stat().st_size:
            return  # 不覆盖已校订的稿件和字幕
        save_file = path.with_suffix(path.suffix + '.tmp')
        save_file.write_text(text, encoding='utf-8')
        save_file.replace(path)

    write('完整原文.txt', '\n\n'.join(t.get('text', '') for t in transcripts))
    write('带时间戳原文.md', '# 课程转写（机器初稿，公式待核对）\n\n' + '\n\n'.join('[%s] %s' % (timestamp(s['begin_time']), s['text']) for s in sentences))
    write('课程字幕.srt', '\n\n'.join('%d\n%s --> %s\n%s' % (i, timestamp(s['begin_time'], True), timestamp(s['end_time'], True), s['text']) for i, s in enumerate(sentences, 1)) + '\n')
    vtt = '\n\n'.join('%s --> %s\n%s' % (timestamp(s['begin_time'], True).replace(',', '.'), timestamp(s['end_time'], True).replace(',', '.'), s['text']) for s in sentences)
    write('课程字幕.vtt', 'WEBVTT\n\n' + vtt + '\n')
    if not sentences:
        print('注意：服务未返回句级时间戳，字幕为空；完整原文仍已保存。')

    # 全部结果落盘后才清理本次任务的音频。准备、失败和中断时仍可续传。
    for ext in ('ogg', 'm4a', 'wav'):
        for name in ('audio.', 'audio.partial.'):
            temporary = folder / (name + ext)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                print('未能删除临时音频：', temporary.name)


def run(args, source, folder, context, vocabulary):
    state_path = folder / '任务.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
    can_resubmit = bool(state.get('task_id')) and getattr(args, 'resubmit_unknown', False)
    identity = task_identity(source, args.audio_track)
    if state and state.get('source') != identity:
        raise RuntimeError('同名任务对应不同文件，请先给新的音频改名。')
    if state.get('task_id') and 'submitted_at' not in state:
        # Legacy task files were written when submission returned; preserve that estimate.
        state['submitted_at'] = state_path.stat().st_mtime
        state['submitted_at_estimated'] = True
    from video_results import usable
    if usable(folder):
        export(json.loads((folder / '原始结果.json').read_text(encoding='utf-8')), folder, repair=True)
        print('已有结果，已重新导出，不会重复提交：', folder)
        return
    expected = getattr(args, "expected_task", None)
    if expected and expected != task_stamp(identity, state):
        raise RuntimeError('录像或转录任务已更改，请核对后重新开始。')
    raw = folder / '原始结果.json'
    if raw.exists():
        if not state.get('task_id') and (not expected or not getattr(args, 'confirm_repair', False)):
            raise RuntimeError('原始结果损坏，请在界面重新确认转录，可能再次收费。')
        raw.replace(folder / ('原始结果-损坏-' + uuid.uuid4().hex + '.json'))
    if state.get('submitting') and not state.get('task_id'):
        raise RuntimeError('上次提交结果不确定。请先在百炼核查任务，避免重复收费；不要直接删除任务文件。')
    retry = getattr(args, 'retry_failed', None)
    if retry:
        if retry != failed_task(state) or args.prepare_only:
            raise RuntimeError('任务状态已更改，请重新确认转录。')
        # 保留原记录至即将提交时。准备、上传中断不会丢失原有授权边界。
        history = folder / '历史任务'
        history.mkdir(exist_ok=True)
        save(history / ('任务-' + retry + '.json'), state)
        state = {}
        can_resubmit = False
    if args.prepare_only or not state.get('task_id'):
        audio, info = prepare(source, folder, args.audio_track)
        save(folder / '输入信息.json', {'source': str(source), 'audio_track': args.audio_track, 'media': info})
        if args.prepare_only:
            print('本地音轨准备完成，没有上传或调用收费接口：', audio)
            return
    if not state.get('task_id') and context is None:
        if not sys.stdin.isatty():
            raise RuntimeError('非交互运行请指定 --context-file（可以是空文件）。')
        context = input('课程名称、本节主题和术语（可留空，最多 400 字）：').strip()
    if context and len(context) > 400:
        raise RuntimeError('课程背景超过 400 字，请缩短后重试。')
    if state.get('task_id'):
        print('北京地域；先查询已保存的任务，本次尚未重新提交。')
    else:
        print('北京地域；将音频上传至阿里云临时存储并调用付费转写服务。')
    print('密钥只用于本次运行，不保存到文件、不显示在屏幕。')
    key = os.environ.get('DASHSCOPE_API_KEY', '').strip()
    if not key:
        if not sys.stdin.isatty():
            raise RuntimeError('请在终端隐藏输入密钥，或通过 DASHSCOPE_API_KEY 环境变量配置。')
        key = getpass.getpass('粘贴北京地域 API Key 后按回车（屏幕不显示字符）：').strip()
    if not key:
        raise RuntimeError('没有输入密钥。')
    if not state.get('task_id'):
        if expected and task_identity(source, args.audio_track) != identity:
            raise RuntimeError('录像已更改，未上传音频。')
        print('正在上传音频，请保持终端打开……', flush=True)
        url = upload(audio, key)
        body = {'model': MODEL, 'input': {'file_urls': [url]}, 'parameters': {'language_hints': ['zh', 'en'], 'channel_id': [0], 'diarization_enabled': False}}
        if context:
            body['input']['context'] = [{'role': 'user', 'content': [{'type': 'input_text', 'text': context}]}]
        if vocabulary:
            body['parameters']['vocabulary'] = vocabulary
        state = {'source': identity, 'model': MODEL, 'context': context or '', 'vocabulary': vocabulary,
                 'submitting': True, 'submitted_at': time.time(), 'api_base': BASE}
        save(state_path, state)
        print('上传完成，提交转写任务……', flush=True)
        try:
            response = api('/services/audio/asr/transcription', key, body, {'X-DashScope-Async': 'enable', 'X-DashScope-OssResourceResolve': 'enable'})
        except Rejected:
            state.update(submitting=False, rejected=True)
            save(state_path, state)
            raise
        state['task_id'] = response['output']['task_id']
        state['submitting'] = False
        save(state_path, state)
    print('任务已保存。中断后可继续查询旧任务；云端结果有效期为 24 小时，请及时下载。', flush=True)
    failures = 0
    unknown_count = 0
    while True:
        try:
            response = api('/tasks/' + urllib.parse.quote(state['task_id'], safe=''), key)
            output = response['output']
            failures = 0
        except (urllib.error.URLError, TimeoutError):
            failures += 1
            if failures >= 5:
                raise
            print('查询网络暂时失败，稍后重试；不会重新提交任务。', flush=True)
            time.sleep(20)
            continue
        record_query(state, response)
        save(state_path, state)
        status = output['task_status']
        print(time.strftime('%H:%M:%S'), '状态：', status, flush=True)
        if status == 'UNKNOWN':
            unknown_count += 1
            if unknown_count < 3:
                print('云端暂时查不到该任务，5 秒后复查；不会重新提交。', flush=True)
                time.sleep(5)
                continue
            if can_resubmit:
                history = folder / '历史任务'
                history.mkdir(exist_ok=True)
                archive = history / ('任务-' + uuid.uuid4().hex + '.json')
                state_path.replace(archive)
                print('旧任务连续三次无法查询，已保存在：', archive, flush=True)
                print('按本次明确授权重新上传并提交，可能再次消耗额度或产生费用。', flush=True)
                retry_args = argparse.Namespace(**vars(args))
                retry_args.resubmit_unknown = False  # At most one replacement per invocation.
                run(retry_args, source, folder, state.get('context', context), state.get('vocabulary', vocabulary))
                return
            age_hours = max(0, time.time() - state['submitted_at']) / 3600
            raise UnknownTaskError(
                '云端连续三次无法查询该任务（UNKNOWN）；本地记录距今约 %.1f 小时。\n'
                '云端结果有效期为 24 小时，旧任务可能已经过期；也需核对账号和地域是否与提交时一致。\n'
                '本地任务记录已保留，不会自动再次提交。\n'
                '如确认需要重新转写，请在批量工具选择 4 并确认费用；'
                '单独使用本脚本时可加 --resubmit-unknown。' % age_hours)
        unknown_count = 0
        if status == 'SUCCEEDED':
            results = output.get('results', [])
            if len(results) != 1 or results[0].get('subtask_status') != 'SUCCEEDED':
                raise RuntimeError('文件识别失败；错误代码：' + ', '.join(r.get('code', 'Unknown') for r in results))
            result_url = results[0]['transcription_url']
            with urllib.request.urlopen(result_url, timeout=120) as response:
                export(json.load(response), folder)
            print('完成！文件保存在：', folder)
            return
        if status in ('FAILED', 'CANCELED'):
            raise RuntimeError('任务未成功，状态 %s，代码 %s，说明 %s。' % (
                status, output.get('code', '服务未提供'), output.get('message', '服务未提供')))
        time.sleep(20)

def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='视频/音频 → 千问文字稿、时间戳及字幕（北京地域）')
    parser.add_argument('file', nargs='?', help='视频或音频文件路径')
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'output', help='输出根目录')
    parser.add_argument('--context-file', type=Path, help='UTF-8 课程背景文件，最多 400 字')
    parser.add_argument('--hotwords-file', type=Path, help='UTF-8 术语文件，每行一个，中英文均可')
    parser.add_argument('--audio-track', type=int, default=0, help='音轨序号，从 0 开始，默认第一条')
    parser.add_argument('--prepare-only', action='store_true', help='仅本地提取音轨，不上传、不计费')
    parser.add_argument('--confirm-repair', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--retry-failed', help=argparse.SUPPRESS)
    parser.add_argument('--expected-task', help=argparse.SUPPRESS)
    parser.add_argument('--resubmit-unknown', action='store_true',
                        help='明确允许旧任务连续三次 UNKNOWN 后归档并重新提交一次（可能再次收费）；已有结果优先使用')
    args = parser.parse_args()
    path = args.file
    if not path:
        if not sys.stdin.isatty():
            parser.error('请提供文件路径')
        path = input('输入完整视频/音频路径（不要加引号）：').strip().strip('"\'')
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise RuntimeError('找不到文件：' + str(source))
    context = args.context_file.read_text(encoding='utf-8-sig').strip() if args.context_file else None
    if context and len(context) > 400:
        raise RuntimeError('课程背景最多 400 字。')
    vocabulary = {}
    if args.hotwords_file:
        for word in args.hotwords_file.read_text(encoding='utf-8-sig').splitlines():
            if word.strip():
                vocabulary[word.strip()] = 2
        if len(vocabulary) > 2000:
            raise RuntimeError('热词超过 2000 个，请精简。')
    identity = task_identity(source, args.audio_track)
    folder = args.output_dir.expanduser().resolve() / task_name(identity)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / '.run.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('同一文件已有一个进程在处理，请不要重复启动。') from None
        run(args, source, folder, context, vocabulary)

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\n已停止本机等待；已提交的云端任务仍可能继续并计费。')
    except Exception as error:
        if isinstance(error, (urllib.error.URLError, TimeoutError)):
            print('网络请求失败。若任务已提交，重新运行可继续查询；不要反复提交。', file=sys.stderr)
        else:
            print(str(error), file=sys.stderr)
        sys.exit(1)
