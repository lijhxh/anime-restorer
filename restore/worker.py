import json
import math
import os
import shutil
import subprocess
import threading
import time
from fractions import Fraction
from pathlib import Path
from PIL import Image, ImageOps
from .config import DATA, NO_WINDOW, ffmpeg
from .engine import engine_signature, scale_for, upscale, encoder_args, validate_segment, encoder_for_target
from .media import concat_compatible, concat_fps, fingerprint, probe, run
from .naming import output_stem, publish_result

MAX_CHUNK_FRAMES = 240
CONCAT_STALL_SECONDS = 300

class SpaceError(RuntimeError):
    pass

class Stopped(Exception):
    """Internal signal: the task was paused or cancelled while FFmpeg was running."""

class NotJoinable(RuntimeError):
    """Internal signal: the fast join did not hold up, so the task re-encodes instead."""

def need_space(path, required):
    if shutil.disk_usage(path).free < required + 1024**3:
        raise SpaceError('磁盘空间不足，任务已暂停。请清理空间后继续。')

def clean_work(path):
    path = path.resolve()
    root = (DATA / 'jobs').resolve()
    if path == root or not path.is_relative_to(root):
        raise RuntimeError('拒绝清理工作目录之外的路径。')
    if path.exists():
        shutil.rmtree(path)

def read_frame(pipe, size):
    data = bytearray()
    while len(data) < size:
        block = pipe.read(size - len(data))
        if not block:
            if data:
                raise RuntimeError('视频解码得到不完整帧。')
            return None
        data.extend(block)
    return bytes(data)

def encode_video_segment(enhanced, destination, count, target, fps, encoder):
    """Stream restored pixels to FFmpeg without rewriting intermediate PNGs.

    Keep Pillow's Lanczos resizing for custom targets so existing tasks resume
    with the same pixels, frame order and encoding settings.
    """
    output_args = ['-frames:v', str(count), *encoder_args(encoder),
                   '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p',
                   '-pix_fmt', 'yuv420p', '-video_track_timescale', str(fps.numerator),
                   '-color_primaries', 'bt709', '-color_trc', 'bt709',
                   '-colorspace', 'bt709', '-color_range', 'tv', destination]
    # Exact-size AI results can go straight to FFmpeg's parallel PNG decoder.
    # Check every header so unexpected dimensions still use the resize path.
    exact_size = True
    try:
        for index in range(count):
            with Image.open(enhanced / f'{index:08d}.png') as source:
                exact_size = exact_size and source.size == tuple(target)
    except OSError as exc:
        raise RuntimeError(f'视频编码失败：{exc}') from exc
    if exact_size:
        try:
            run([ffmpeg(), '-y', '-v', 'error', '-xerror', '-nostdin',
                 '-framerate', str(fps), '-i', enhanced / '%08d.png',
                 *output_args], timeout=300)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b'').decode('utf-8', errors='replace')[-1200:]
            raise RuntimeError(f'视频编码失败：{detail}') from exc
        return
    log = destination.with_suffix('.encode.log')
    args = [ffmpeg(), '-y', '-v', 'error', '-nostdin', '-f', 'rawvideo',
            '-pixel_format', 'rgb24', '-video_size', f'{target[0]}x{target[1]}',
            '-framerate', str(fps), '-i', 'pipe:0', *output_args]
    with log.open('wb') as errors:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=errors, creationflags=NO_WINDOW)
        try:
            for index in range(count):
                with Image.open(enhanced / f'{index:08d}.png') as source:
                    image = source.convert('RGB')
                    if image.size != tuple(target):
                        image = image.resize(target, Image.Resampling.LANCZOS)
                    proc.stdin.write(image.tobytes())
            proc.stdin.close()
            if proc.wait(timeout=300):
                raise RuntimeError('视频编码失败')
        except (BrokenPipeError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            errors.flush()
            detail = log.read_text(encoding='utf-8', errors='replace')[-1200:]
            raise RuntimeError(f'视频编码失败：{detail or str(exc)}') from exc
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

def read_progress(path):
    """Last out_time FFmpeg reported through -progress, in seconds."""
    try:
        size = path.stat().st_size
        with path.open('rb') as handle:
            handle.seek(max(0, size - 4096))
            tail = handle.read().decode('utf-8', errors='replace')
    except OSError:
        return None
    seconds = None
    for line in tail.splitlines():
        key, _, value = line.partition('=')
        if key != 'out_time':
            continue
        fields = value.strip().split(':')
        try:
            seconds = int(fields[0]) * 3600 + int(fields[1]) * 60 + float(fields[2])
        except (IndexError, ValueError):
            pass
    return seconds

def manifest_entry(path):
    """FFmpeg's concat demuxer reads forward slashes and escaped quotes on Windows."""
    return str(path).replace('\\', '/').replace("'", "'\\''")

def concat_audio_tracks(clips):
    """Audio streams the joined file keeps; mixed layouts fall back to the first track."""
    counts = {len(clip['audio']) for clip in clips}
    if counts == {0}:
        return 0
    return counts.pop() if len(counts) == 1 else 1

def concat_language(clips, index):
    for clip in clips:
        if index < len(clip['audio']):
            return clip['audio'][index].get('language') or 'und'
    return 'und'

def concat_clip_args(clip, destination, target, fps, encoder, tracks, progress):
    """Fit one clip onto the shared canvas so stream copy can join the parts.

    Different sizes are letterboxed instead of cropped, and clips without the
    expected audio track get silence so every part keeps the same layout.
    """
    silence = len(clip['audio']) < tracks
    args = [ffmpeg(), '-y', '-v', 'error', '-xerror', '-nostdin', '-i', clip['path']]
    if silence:
        args += ['-t', f"{clip['duration'] + 1:.9f}", '-f', 'lavfi',
                 '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000']
    args += ['-map', f"0:{clip['video_index']}"]
    for index in range(tracks):
        args += ['-map', f'0:a:{index}'] if index < len(clip['audio']) else ['-map', '1:a:0']
    # probe() reports display dimensions including SAR and rotation. Fit those
    # dimensions, then normalize SAR before padding to avoid distorted frames.
    ratio = min(target[0] / clip['width'], target[1] / clip['height'])
    fitted = [max(2, 2 * math.floor(size * ratio / 2)) for size in (clip['width'], clip['height'])]
    args += ['-vf', f"scale={fitted[0]}:{fitted[1]},setsar=1,"
                    f"pad={target[0]}:{target[1]}:(ow-iw)/2:(oh-ih)/2,setpts=PTS-STARTPTS,fps={fps},"
                    'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p',
             *encoder_args(encoder), '-pix_fmt', 'yuv420p', '-video_track_timescale', '90000',
             '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv',
             *( ['-c:a', 'aac', '-ar', '48000', '-ac', '2'] if tracks else ['-an'] )]
    if tracks:
        # Fill short/missing audio, but let decoded video EOF define each part.
        # This also works for containers whose reported duration includes a tail.
        offset = 0 if silence else clip.get('start_time', 0) - clip.get('format_start_time', 0)
        args += ['-af', f'asetpts=PTS-({offset})/TB,aresample=async=1:first_pts=0,apad', '-shortest']
    return args + ['-progress', progress, destination]

def concat_mux_args(manifest, destination, clips, tracks, progress):
    args = [ffmpeg(), '-y', '-v', 'error', '-nostdin', '-f', 'concat', '-safe', '1', '-i', manifest,
            '-map', '0:v:0', '-map', '0:a?', '-c:v', 'copy']
    if tracks:
        args += ['-c:a', 'copy']
    for index in range(tracks):
        args += [f'-metadata:s:a:{index}', 'language=' + concat_language(clips, index),
                 f'-disposition:a:{index}', 'default' if index == 0 else '0']
    return args + ['-movflags', '+faststart', '-progress', progress, destination]

def check_part(path, target):
    """A registered part must decode, keep the canvas, and hold real time."""
    if not path.is_file():
        raise RuntimeError('已完成的拼接分段缺失，请清理缓存后重新拼接。')
    info = probe(path)
    if [info['width'], info['height']] != list(target) or info['duration'] <= 0:
        raise RuntimeError('拼接分段校验失败，请清理缓存后重新拼接。')
    return info['duration']

class Worker:
    def __init__(self, store, env):
        self.store, self.env = store, env
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.active = None
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def start(self):
        self.store.recover()
        self.thread.start()

    def control(self, task_id, action):
        with self.lock:
            task = self.store.get(task_id)
            state = task['state']
            if action == 'pause' and state in ('running', 'queued'):
                return self.store.update(task_id, state='pausing' if state == 'running' else 'paused', message='将在当前分段完成后暂停' if state == 'running' else '已暂停')
            if action == 'cancel' and state in ('running', 'pausing', 'queued', 'paused', 'failed'):
                return self.store.update(task_id, state='cancelling' if task_id == self.active else 'cancelled', message='取消后保留恢复数据')
            if action == 'resume' and state in ('paused', 'failed', 'cancelled'):
                if task_id == self.active:
                    raise ValueError('当前分段尚未退出，请稍后重试。')
                return self.store.update(task_id, state='queued', message='等待继续', rate=None, eta=None)
            if action == 'clean' and state in ('completed', 'paused', 'failed', 'cancelled'):
                if task_id == self.active:
                    raise ValueError('任务尚未退出，暂不能清理。')
                clean_work(DATA / 'jobs' / task_id)
                reset = {'segments': [], 'frames_done': 0, 'active_seconds': 0,
                         'progress': 100 if state == 'completed' else 0,
                         'message': '缓存已清理；未完成任务再次继续将从头处理。'}
                if task.get('kind') == 'concat':
                    reset['parts'] = []
                return self.store.update(task_id, **reset)
            if action == 'remove' and state in ('completed', 'paused', 'failed', 'cancelled', 'queued'):
                if task_id == self.active:
                    raise ValueError('任务仍在运行，请先取消再移除。')
                clean_work(DATA / 'jobs' / task_id)
                return self.store.remove(task_id)
            raise ValueError('当前状态不支持此操作。')

    def checkpoint(self, task_id):
        with self.lock:
            state = self.store.get(task_id)['state']
            if state in ('pausing', 'cancelling') or self.stop_event.is_set():
                self.store.update(task_id, state='cancelled' if state == 'cancelling' else 'paused',
                                  message='已保存分段，可继续', rate=None, eta=None)
                return False
        return True

    def loop(self):
        while not self.stop_event.is_set():
            with self.lock:
                pending = [x for x in reversed(self.store.list()) if x['state'] == 'queued']
                task = pending[0] if pending else None
                if task:
                    self.active = task['id']
                    self.store.update(task['id'], state='running', message='检查环境与恢复数据')
            if not task:
                self.stop_event.wait(.5)
                continue
            try:
                self.process(task)
            except Stopped:
                pass
            except SpaceError as exc:
                self.store.update(task['id'], state='paused', message=str(exc), rate=None, eta=None)
            except Exception as exc:
                message = str(exc)
                if isinstance(exc, subprocess.CalledProcessError):
                    message += '\n' + (exc.stderr or b'').decode('utf-8', errors='replace')[-1200:]
                self.store.update(task['id'], state='failed', message=message[-1800:], rate=None, eta=None)
            finally:
                with self.lock:
                    self.active = None

    def message(self, task_id, value):
        self.store.update(task_id, message=value)

    def process(self, task):
        media, settings = task['media'], task['settings']
        work = DATA / 'jobs' / task['id']
        work.mkdir(parents=True, exist_ok=True)
        output_dir = Path(task['output_dir'])
        if not output_dir.is_dir():
            raise ValueError('输出目录已不存在，请恢复该目录后继续。')
        selected_encoder = encoder_for_target(task['encoder'], task['target']) if media['kind'] == 'video' else task['encoder']
        if selected_encoder != task['encoder']:
            task = self.store.update(task['id'], encoder=selected_encoder, message='目标尺寸无法使用 NVENC，改用 CPU 编码。')
        if task.get('kind') == 'concat':
            try:
                self.concat(task, work, output_dir)
            except Stopped:
                pass
            return
        if fingerprint(media['path']) != media['fingerprint']:
            raise ValueError('源文件已变更，请重新导入并创建任务。')
        if engine_signature(settings['mode']) != task['engine_signature']:
            raise ValueError('模型或引擎版本已变更，请创建新任务。')
        if media['kind'] == 'image':
            self.image(task, work, output_dir)
        else:
            self.video(task, work, output_dir)

    def finish(self, task, destination):
        with self.lock:
            if not self.checkpoint(task['id']):
                return
            self.store.update(task['id'], state='completed', progress=100, output=str(destination),
                              message='修复完成', eta=0, rate=None)

    def destination(self, task, output_dir, ext):
        if not task['preview'] and task.get('output_name'):
            return output_dir / f"{output_stem(task['output_name'])}.{ext}"
        if task.get('kind') == 'concat':
            first = Path(task['clips'][0]['name']).stem
            return output_dir / f"{first}_等{len(task['clips'])}段_拼接_{task['id'][:8]}.{ext}"
        suffix = 'preview' if task['preview'] else 'restored'
        width, height = task['target']
        return output_dir / f"{Path(task['media']['name']).stem}_{width}x{height}_{suffix}_{task['id'][:8]}.{ext}"

    def watched(self, task_id, args, work, tag, on_progress=None, stall=CONCAT_STALL_SECONDS):
        """Run FFmpeg under a stall watchdog that also honours pause and cancel."""
        log, progress = work / f'{tag}.log', work / f'{tag}.progress'
        if progress.exists():
            progress.unlink()
        with log.open('wb') as errors:
            process = subprocess.Popen([str(x) for x in args], stdout=subprocess.DEVNULL,
                                       stderr=errors, creationflags=NO_WINDOW)
            last_change, last_size = time.monotonic(), -1
            try:
                while process.poll() is None:
                    time.sleep(.5)
                    seconds = read_progress(progress)
                    size = progress.stat().st_size if progress.exists() else -1
                    if size != last_size:
                        last_size, last_change = size, time.monotonic()
                    if seconds is not None and on_progress:
                        on_progress(seconds)
                    if time.monotonic() - last_change > stall:
                        raise RuntimeError(f'FFmpeg 连续 {stall // 60} 分钟无进展，已停止。')
                    if not self.checkpoint(task_id):
                        raise Stopped()
                if process.returncode:
                    detail = log.read_text(encoding='utf-8', errors='replace')[-1200:]
                    raise RuntimeError('视频处理失败：' + (detail or f'FFmpeg 退出码 {process.returncode}'))
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
        return True

    def concat(self, task, work, output_dir):
        clips = []
        for clip in task['clips']:
            current = probe(clip['path'])
            if current['fingerprint'] != clip['fingerprint']:
                raise ValueError(f"片段已变更，请重新添加：{clip['name']}")
            clips.append(current)
        task_id, method = task['id'], task['settings'].get('method', 'smart')
        target = task['target']
        partial = output_dir / f'.restore-{task_id}.part.mp4'
        destination = self.destination(task, output_dir, 'mp4')
        if method == 'smart' and concat_compatible(clips):
            self.message(task_id, f'素材编码一致 · 直接合并 {len(clips)} 个片段，不重新编码')
            if self.join_unchanged(task, clips, work, partial):
                destination = publish_result(partial, destination)
                self.finish(task, destination)
                return
            if partial.exists():
                partial.unlink()
            self.message(task_id, '素材编码存在差异 · 改用统一参数重新编码')
        self.rencode(task, clips, work, output_dir, partial, destination)

    def join_unchanged(self, task, clips, work, partial):
        """Stream-copy the sources into one file, then prove the whole result decodes."""
        task_id = task['id']
        need_space(partial.parent, sum(Path(x['path']).stat().st_size for x in clips) + 128 * 1024**2)
        manifest = work / 'concat-source.txt'
        manifest.write_text(''.join(f"file '{manifest_entry(x['path'])}'\n" for x in clips), encoding='utf-8')
        args = [ffmpeg(), '-y', '-v', 'error', '-nostdin', '-f', 'concat', '-safe', '0', '-i', manifest,
                '-map', '0:v:0', '-map', '0:a?', '-c', 'copy', '-movflags', '+faststart',
                '-progress', work / 'copy.progress', partial]
        # A long episode copies for minutes; report out_time so the queue keeps moving.
        total = sum(clip['duration'] for clip in clips)
        elapsed = float(task.get('active_seconds') or 0)
        started = time.monotonic()
        written = [-1]
        def progress(seconds, total=total, elapsed=elapsed, started=started, written=written):
            percent = min(98, seconds / total * 98) if total else 0
            if int(percent) <= written[0]:
                return
            written[0] = int(percent)
            self.store.update(task_id, progress=percent, active_seconds=elapsed + time.monotonic() - started)
        try:
            self.watched(task_id, args, work, 'copy', progress)
            self.message(task_id, '校验合并结果可完整解码')
            info = probe(partial)
            if [info['width'], info['height']] != list(task['target']) or info['duration'] <= 0:
                raise NotJoinable('画面尺寸或时长异常')
            tolerance = max(.05, 2 * len(clips) / float(concat_fps(clips)))
            if abs(info['duration'] - total) > tolerance:
                raise NotJoinable('合并时长与原片段合计不符')
            run([ffmpeg(), '-v', 'error', '-xerror', '-nostdin', '-i', partial, '-f', 'null', '-'], timeout=7200)
        except (NotJoinable, RuntimeError, subprocess.SubprocessError) as exc:
            self.message(task_id, f'直接合并未通过校验（{exc}）· 改用统一参数重新编码')
            return False
        return True

    def rencode(self, task, clips, work, output_dir, partial, destination):
        """Normalize every clip onto one canvas, then join the parts with stream copy."""
        task_id = task['id']
        target, encoder = task['target'], task['encoder']
        fps = concat_fps(clips)
        total = sum(clip['duration'] for clip in clips)
        tracks = concat_audio_tracks(clips)
        # Old cached parts can contain stretched frames or untrimmed audio.
        # Rebuild them once after this pipeline change; new checkpoints are reusable.
        if task.get('concat_version') != 2:
            task = self.store.update(task_id, parts=[], concat_version=2, active_seconds=0, progress=0)
        parts = list(task.get('parts') or [])
        done = sum(check_part(work / part['name'], target) for part in parts)
        elapsed = float(task.get('active_seconds') or 0)
        for index in range(len(parts), len(clips)):
            if not self.checkpoint(task_id):
                return
            clip = clips[index]
            need_space(work, int(clip['duration'] * target[0] * target[1] * 6) + 256 * 1024**2)
            need_space(output_dir, int(total * target[0] * target[1] * .12) + 256 * 1024**2)
            name = f'part-{index:06d}.mp4'
            temporary = work / ('partial-' + name)
            if temporary.exists():
                temporary.unlink()
            label = f'统一参数 {index + 1}/{len(clips)} 段'
            self.message(task_id, f'{label} · {clip["name"]}')
            started = time.monotonic()
            written = [-1]
            def progress(seconds, done=done, clip=clip, started=started, elapsed=elapsed, written=written):
                percent = min(98, (done + min(seconds, clip['duration'])) / total * 98) if total else 0
                if int(percent) <= written[0]:
                    return
                written[0] = int(percent)
                self.store.update(task_id, progress=percent, active_seconds=elapsed + time.monotonic() - started)
            self.watched(task_id, concat_clip_args(clip, temporary, target, fps, encoder, tracks,
                                                  work / 'encode.progress'), work, 'encode', progress)
            seconds = check_part(temporary, target)
            if tracks:
                # AAC encoder buffering may still write packets beyond video EOF
                # with -shortest. Clip packets to the measured video duration
                # before they become a reusable part or overlap the next clip.
                trimmed = work / ('trimmed-' + name)
                self.watched(task_id, [ffmpeg(), '-y', '-v', 'error', '-nostdin',
                             '-i', temporary, '-map', '0:v:0', '-map', '0:a?', '-c', 'copy',
                             '-t', f'{seconds:.9f}', '-progress', work / 'trim.progress', trimmed],
                             work, 'trim')
                check_part(trimmed, target)
                os.replace(trimmed, temporary)
            os.replace(temporary, work / name)
            parts.append({'name': name, 'seconds': seconds, 'source': clip['name']})
            done += seconds
            elapsed += time.monotonic() - started
            self.store.update(task_id, parts=parts, active_seconds=elapsed, progress=min(98, done / total * 98),
                              message=f'{label} 已完成')
        if not self.checkpoint(task_id):
            return
        self.message(task_id, f'合并 {len(parts)} 个分段并写出结果')
        manifest = work / 'concat.txt'
        manifest.write_text(''.join(f"file '{x['name']}'\nduration {x['seconds']:.9f}\n" for x in parts), encoding='ascii')
        need_space(output_dir, int(sum((work / x['name']).stat().st_size for x in parts) * 1.1) + 128 * 1024**2)
        self.watched(task_id, concat_mux_args(manifest, partial, clips, tracks, work / 'mux.progress'), work, 'mux')
        info = probe(partial)
        if [info['width'], info['height']] != list(target):
            raise RuntimeError('拼接结果画面尺寸异常，请清理缓存后重新拼接。')
        if abs(info['duration'] - done) > max(.05, 2 * len(parts) / float(fps)):
            raise RuntimeError('拼接结果时长与分段合计不符，请清理缓存后重新拼接。')
        destination = publish_result(partial, destination)
        self.finish(task, destination)

    def image(self, task, work, output_dir):
        start = time.monotonic()
        inp, enhanced = work / 'input', work / 'enhanced'
        for folder in (inp, enhanced):
            clean_work(folder)
            folder.mkdir()
        target = task['target']
        scale = scale_for(task['settings']['mode'], task['media']['width'], task['media']['height'], target)
        need_space(work, task['media']['width'] * task['media']['height'] * scale**2 * 8)
        need_space(output_dir, target[0] * target[1] * 8)
        with Image.open(task['media']['path']) as source:
            source = ImageOps.exif_transpose(source).convert('RGBA')
            alpha = source.getchannel('A').resize(target, Image.Resampling.LANCZOS) if task['media']['alpha'] else None
            source.convert('RGB').save(inp / '00000000.png')
        upscale(inp, enhanced, task['settings']['mode'], scale, lambda x: self.message(task['id'], x))
        with Image.open(enhanced / '00000000.png') as restored:
            restored = restored.resize(target, Image.Resampling.LANCZOS)
            if alpha is not None:
                restored.putalpha(alpha)
            destination = self.destination(task, output_dir, 'png')
            temporary = output_dir / f".restore-{task['id']}.part.png"
            restored.save(temporary)
        destination = publish_result(temporary, destination)
        self.store.update(task['id'], active_seconds=time.monotonic() - start)
        self.finish(task, destination)
        for folder in (inp, enhanced):
            clean_work(folder)

    def video(self, task, work, output_dir):
        media, settings, task_id = task['media'], task['settings'], task['id']
        fps = Fraction(media['fps'])
        target = task['target']
        width, height = media['width'], media['height']
        start_time = settings['preview_start'] if task['preview'] else 0
        duration = min(5, media['duration'] - start_time) if task['preview'] else media['duration']
        total = max(1, math.ceil(duration * fps))
        scale = scale_for(settings['mode'], width, height, target)
        per_frame = width * height * 3 * (1 + scale**2) + target[0] * target[1] * 3
        chunk_size = max(1, min(MAX_CHUNK_FRAMES, (2 * 1024**3) // per_frame))
        segments = list(task['segments'])
        done = sum(x['frames'] for x in segments)
        for segment in segments:
            validate_segment(work / segment['name'], segment['frames'], target)
        # Decode from the same timeline on resume. Trimming after fps conversion
        # preserves frame identity even for VFR and non-keyframe checkpoints.
        args = [ffmpeg(), '-v', 'error', '-xerror', '-nostdin']
        if start_time:
            args += ['-ss', f'{start_time:.9f}']
        args += ['-i', media['path'], '-map', f"0:{media['video_index']}", '-an', '-sn',
                 '-vf', f'fps={fps}:start_time=0,scale={width}:{height},setsar=1,trim=start_frame={done},setpts=PTS-STARTPTS']
        if task['preview']:
            args += ['-frames:v', str(max(0, total - done))]
        args += ['-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1']
        inp, enhanced = work / 'input', work / 'enhanced'
        decode_log = (work / 'decode.log').open('wb')
        decoder = None
        elapsed = task.get('active_seconds', 0)
        try:
            if not task['preview'] or done < total:
                decoder = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=decode_log, creationflags=NO_WINDOW)
            eof = task['preview'] and done >= total
            while not eof:
                if not self.checkpoint(task_id):
                    return
                need_space(work, chunk_size * per_frame)
                need_space(output_dir, max(64 * 1024**2, int(duration * target[0] * target[1] * float(fps) * .02)))
                started = time.monotonic()
                for folder in (inp, enhanced):
                    clean_work(folder)
                    folder.mkdir()
                count = 0
                self.message(task_id, f'解码第 {len(segments) + 1} 段 · 已完成 {done:,} 帧')
                batch_count = min(chunk_size, total - done) if task['preview'] else chunk_size
                for index in range(batch_count):
                    frame = read_frame(decoder.stdout, width * height * 3)
                    if frame is None:
                        eof = True
                        break
                    Image.frombytes('RGB', (width, height), frame).save(inp / f'{index:08d}.png', compress_level=1)
                    count += 1
                if not count:
                    break
                upscale(inp, enhanced, settings['mode'], scale,
                        lambda x: self.message(task_id, f'{x} · 第 {len(segments) + 1} 段 / 已完成 {done:,} 帧'))
                name = f'segment-{len(segments):06d}.mp4'
                partial = work / ('partial-' + name)
                self.message(task_id, f'编码第 {len(segments) + 1} 段')
                encode_video_segment(enhanced, partial, count, target, fps, task['encoder'])
                validate_segment(partial, count, target)
                os.replace(partial, work / name)
                segments.append({'name': name, 'frames': count})
                done += count
                elapsed += time.monotonic() - started
                rate = done / elapsed if elapsed else 0
                self.store.update(task_id, segments=segments, frames_done=done, active_seconds=elapsed,
                                  progress=min(98, done / total * 98), rate=rate,
                                  eta=max(0, (total - done) / rate) if rate else None)
                for folder in (inp, enhanced):
                    clean_work(folder)
                eof = eof or (task['preview'] and done >= total)
            if decoder:
                decoder.stdout.close()
                code = decoder.wait(timeout=30)
                if code:
                    raise RuntimeError('视频解码失败：' + (work / 'decode.log').read_text(errors='replace')[-800:])
            if not done:
                raise ValueError('视频没有可解码的帧。')
            # Container duration can include a longer audio stream (common in MKV).
            # The decoder's clean EOF is authoritative, metadata is only an estimate.
            if not self.checkpoint(task_id):
                return
            self.message(task_id, '合并分段并封装音频')
            manifest = work / 'concat.txt'
            manifest.write_text(''.join(f"file '{x['name']}'\n" for x in segments), encoding='ascii')
            destination = self.destination(task, output_dir, 'mp4')
            partial = output_dir / f'.restore-{task_id}.part.mp4'
            need_space(output_dir, sum((work / x['name']).stat().st_size for x in segments) * 2)
            mux = [ffmpeg(), '-y', '-v', 'error', '-nostdin', '-f', 'concat', '-safe', '1', '-i', manifest]
            if start_time:
                mux += ['-ss', f'{start_time:.9f}']
            mux += ['-i', media['path'], '-map', '0:v:0', '-map', '1:a?', '-c:v', 'copy']
            for index, audio in enumerate(media['audio']):
                mux += [f'-c:a:{index}', 'copy' if audio['codec'] in ('aac', 'mp3', 'ac3', 'eac3', 'alac') else 'aac',
                        f'-metadata:s:a:{index}', 'language=' + audio['language'],
                        f'-disposition:a:{index}', 'default' if audio['default'] else '0']
            mux += ['-map_metadata', '1', '-metadata:s:v:0', 'rotate=0', '-t', f'{float(done / fps):.9f}',
                    '-movflags', '+faststart', partial]
            run(mux)
            validate_segment(partial, done, target)
            destination = publish_result(partial, destination)
            self.finish(task, destination)
        finally:
            if decoder and decoder.poll() is None:
                decoder.kill()
                decoder.wait()
            if decoder and decoder.stdout:
                decoder.stdout.close()
            decode_log.close()
