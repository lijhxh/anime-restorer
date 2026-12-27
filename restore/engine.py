import hashlib
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path
from PIL import Image
from .config import ENGINE, MODELS, MODEL_NAMES, MODEL_VERSION, NO_WINDOW, ffmpeg, ffprobe
from .media import run

def engine_signature(mode):
    name = MODEL_NAMES[mode]
    paths = [ENGINE, *sorted(MODELS.glob(name + '*.param')), *sorted(MODELS.glob(name + '*.bin'))]
    if len(paths) < 3 or not ENGINE.is_file():
        raise ValueError('AI 模型尚未安装完整，请运行 install.bat。')
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.name.encode())
        with path.open('rb') as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b''):
                digest.update(block)
    return MODEL_VERSION + ':' + digest.hexdigest()

def environment():
    gpu = '未检测到 NVIDIA 显卡（仍可尝试 Vulkan 设备）'
    try:
        gpu = run(['nvidia-smi', '--query-gpu=name,memory.total', '--format=csv,noheader'], timeout=10).stdout.decode().strip()
    except Exception:
        pass
    encoder, note = 'libx264', '使用 CPU 编码，AI 推理仍由显卡执行。'
    available = Path(ffmpeg()).is_file() and Path(ffprobe()).is_file()
    if available:
        try:
            run([ffmpeg(), '-v', 'error', '-f', 'lavfi', '-i', 'color=s=256x256:r=1',
                 '-frames:v', '1', '-c:v', 'h264_nvenc', '-f', 'null', '-'], timeout=20)
            encoder, note = 'h264_nvenc', 'GPU 推理与 NVIDIA 硬件编码已就绪。'
        except Exception:
            pass
    return {'engine': ENGINE.is_file(), 'ffmpeg': available, 'gpu': gpu,
            'encoder': encoder, 'note': note, 'ready': ENGINE.is_file() and available,
            'model_version': MODEL_VERSION}

def scale_for(mode, width, height, target):
    if mode != 'balanced':
        return 4
    return min(4, max(2, math.ceil(max(target[0] / width, target[1] / height))))

def upscale(input_dir, output_dir, mode, scale, progress=None):
    """NCNN gets ASCII relative paths, including on Chinese Windows folders."""
    cwd = input_dir.parent
    for tile in (128, 64, 32):
        output_dir.mkdir(exist_ok=True)
        for path in output_dir.glob('*.png'):
            path.unlink()
        args = [str(ENGINE), '-i', input_dir.name, '-o', output_dir.name, '-n', MODEL_NAMES[mode],
                '-m', os.path.relpath(MODELS, cwd), '-s', str(scale), '-t', str(tile), '-j', '2:1:2', '-f', 'png']
        log = cwd / 'engine.log'
        if progress:
            progress(f'AI 修复中 · 分块 {tile} px')
        with log.open('wb') as handle:
            proc = subprocess.Popen(args, cwd=cwd, stdout=handle, stderr=handle, creationflags=NO_WINDOW)
            last_change, last_size = time.monotonic(), -1
            while proc.poll() is None:
                time.sleep(.5)
                size = log.stat().st_size
                if size != last_size:
                    last_size, last_change = size, time.monotonic()
                if time.monotonic() - last_change > 300:
                    proc.kill()
                    proc.wait()
                    raise RuntimeError('AI 引擎连续 5 分钟无响应，已保留已完成分段。')
        expected = len(list(input_dir.glob('*.png')))
        if proc.returncode == 0 and len(list(output_dir.glob('*.png'))) == expected:
            # Open/decode each result: truncated or invalid images must never be accepted.
            for path in output_dir.glob('*.png'):
                with Image.open(path) as im:
                    im.verify()
            return
        tail = log.read_text(encoding='utf-8', errors='replace')[-2000:]
        if not any(x in tail.lower() for x in ('memory', 'alloc', 'out of', 'failed')):
            break
    raise RuntimeError('AI 引擎未成功完成。请检查显卡 Vulkan 驱动或减小输入尺寸。\n' + tail[-800:])

def encoder_args(encoder):
    if encoder == 'h264_nvenc':
        return ['-c:v', 'h264_nvenc', '-preset', 'p5', '-cq', '19', '-b:v', '0']
    return ['-c:v', 'libx264', '-preset', 'fast', '-crf', '18']

def validate_segment(path, expected, target):
    data = json.loads(run([ffprobe(), '-v', 'error', '-select_streams', 'v:0', '-count_frames',
                          '-show_entries', 'stream=width,height,nb_read_frames', '-of', 'json', path]).stdout)
    stream = data['streams'][0]
    if [stream['width'], stream['height']] != target or int(stream['nb_read_frames']) != expected:
        raise RuntimeError('视频分段校验失败，未登记为完成。')


def encoder_for_target(encoder, target):
    """NVENC availability alone does not prove a particular frame size is supported."""
    if encoder != 'h264_nvenc':
        return encoder
    return 'h264_nvenc' if _nvenc_target_supported(*target) else 'libx264'

from functools import lru_cache

@lru_cache(maxsize=64)
def _nvenc_target_supported(width, height):
    try:
        run([ffmpeg(), '-v', 'error', '-f', 'lavfi', '-i',
             f'color=s={width}x{height}:r=1', '-frames:v', '1',
             *encoder_args('h264_nvenc'), '-f', 'null', '-'], timeout=20)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
