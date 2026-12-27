import hashlib
import json
import math
import subprocess
from fractions import Fraction
from pathlib import Path
from PIL import Image, ImageOps
from .config import IMAGE_EXTS, VIDEO_EXTS, PRESETS, NO_WINDOW, ffprobe

# A verified 4x engine result can contain 16x the input pixels.
# Enforce the input limit explicitly before any image decoding below.
Image.MAX_IMAGE_PIXELS = 1_024_000_000

def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], creationflags=NO_WINDOW, check=True,
                          capture_output=True, **kwargs)

def fingerprint(path):
    path = Path(path)
    stat = path.stat()
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        digest.update(handle.read(1024 * 1024))
        if stat.st_size > 1024 * 1024:
            handle.seek(max(0, stat.st_size - 1024 * 1024))
            digest.update(handle.read(1024 * 1024))
    return {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns, 'sample_sha256': digest.hexdigest()}

def dimensions(width, height, preset, custom=None, video=False):
    if preset == 'custom':
        if not isinstance(custom, int) or not 64 <= custom <= 8192:
            raise ValueError('自定义长边必须是 64～8192 的整数。')
        edge = custom
    elif preset in PRESETS:
        edge = PRESETS[preset]
    else:
        raise ValueError('未知输出分辨率。')
    ratio = edge / max(width, height) if edge else 1
    result = [max(1, math.floor(width * ratio + .5)), max(1, math.floor(height * ratio + .5))]
    if video:
        result = [max(2, math.floor(x / 2 + .5) * 2) for x in result]
    if result[0] * result[1] > 64_000_000:
        raise ValueError('目标图片超过 6400 万像素，请降低分辨率。')
    return result

def probe(path):
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ValueError('文件不存在，请重新选择。')
    suffix = path.suffix.lower()
    common = {'path': str(path), 'name': path.name, 'fingerprint': fingerprint(path), 'warnings': []}
    if suffix in IMAGE_EXTS:
        with Image.open(path) as im:
            if im.width * im.height > 64_000_000:
                raise ValueError('图片超过 6400 万像素。')
            if getattr(im, 'is_animated', False):
                raise ValueError('暂不支持动态图片，请转换为视频。')
            im = ImageOps.exif_transpose(im)
            return {**common, 'kind': 'image', 'width': im.width, 'height': im.height,
                    'duration': 0, 'fps': None, 'audio': [], 'alpha': 'A' in im.getbands() or 'transparency' in im.info}
    if suffix not in VIDEO_EXTS:
        raise ValueError('支持 JPG、PNG、静态 WebP、MP4、MKV、MOV、AVI、WebM。')
    try:
        raw = json.loads(run([ffprobe(), '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path]).stdout)
    except FileNotFoundError:
        raise ValueError('未找到 FFmpeg / ffprobe，请先安装环境。')
    except subprocess.CalledProcessError:
        raise ValueError('无法解码此视频，文件可能损坏或编码不受支持。')
    stream = next((x for x in raw['streams'] if x['codec_type'] == 'video' and not x.get('disposition', {}).get('attached_pic')), None)
    if not stream:
        raise ValueError('文件没有可处理的视频轨道。')
    if stream.get('color_transfer') in ('smpte2084', 'arib-std-b67'):
        raise ValueError('首版暂不支持 HDR，请先转换成 SDR。')
    width, height = stream['width'], stream['height']
    sar = stream.get('sample_aspect_ratio', '1:1')
    if sar not in ('0:1', 'N/A'):
        width = round(width * float(Fraction(sar.replace(':', '/'))))
    rotation = next((x.get('rotation', 0) for x in stream.get('side_data_list', []) if 'rotation' in x), 0)
    if abs(int(rotation)) % 180 == 90:
        width, height = height, width
    if width * height > 64_000_000:
        raise ValueError('视频画面尺寸过大。')
    def frame_rate(value):
        try:
            return Fraction(value)
        except (ValueError, ZeroDivisionError):
            return Fraction(0)
    fps = frame_rate(stream.get('avg_frame_rate', '0/1'))
    if fps <= 0:
        fps = frame_rate(stream.get('r_frame_rate', '0/1'))
    if not 1 <= fps <= 240:
        raise ValueError('暂支持 1～240 fps 视频。')
    duration = float(stream.get('duration') or raw.get('format', {}).get('duration') or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('无法读取视频时长。')
    warnings = []
    vfr = stream.get('avg_frame_rate') != stream.get('r_frame_rate')
    if vfr:
        warnings.append('检测到可能的可变帧率：输出按原平均帧率转换为固定帧率。')
    if any(x['codec_type'] == 'subtitle' for x in raw['streams']):
        warnings.append('此视频含软字幕，本版不封装软字幕；画面内字幕会保留。')
    return {**common, 'kind': 'video', 'width': width, 'height': height, 'duration': duration,
            'fps': str(fps), 'vcodec': stream.get('codec_name'), 'pix_fmt': stream.get('pix_fmt'),
            'video_index': stream['index'], 'vfr': vfr, 'warnings': warnings,
            'time_base': stream.get('time_base'), 'coded_width': stream['width'], 'coded_height': stream['height'],
            'sar': sar, 'rotation': rotation, 'video_duration_known': bool(stream.get('duration')),
            'container_duration': float(raw.get('format', {}).get('duration') or duration),
            'start_time': float(stream.get('start_time') or 0),
            'format_start_time': float(raw.get('format', {}).get('start_time') or 0),
            'audio': [{'index': x['index'], 'codec': x.get('codec_name'),
                       'language': x.get('tags', {}).get('language', 'und'),
                       'channels': x.get('channels'), 'sample_rate': x.get('sample_rate'),
                       'time_base': x.get('time_base'), 'duration': float(x.get('duration') or 0),
                       'start_time': float(x.get('start_time') or 0),
                       'default': x.get('disposition', {}).get('default', 0)}
                      for x in raw['streams'] if x['codec_type'] == 'audio']}

def concat_canvas(clips):
    """Every joined clip is fitted onto the first clip's frame; yuv420p needs even edges."""
    if len(clips) < 2:
        raise ValueError('拼接至少需要两个片段。')
    for clip in clips:
        if clip.get('kind') != 'video':
            raise ValueError('拼接仅支持视频片段。')
    canvas = [max(2, clips[0]['width'] + clips[0]['width'] % 2),
              max(2, clips[0]['height'] + clips[0]['height'] % 2)]
    if canvas[0] * canvas[1] > 64_000_000:
        raise ValueError('拼接画布过大，请先降低素材分辨率。')
    return canvas

def concat_fps(clips):
    """Highest rate among the clips, so no source frame is dropped."""
    return max(Fraction(clip['fps']) for clip in clips)

def concat_compatible(clips):
    """True only when every clip shares codec, frame, and audio layout with the first."""
    # Equal frame rates do not imply equal packet timestamp units. Unknown
    # timings and audio tails must go through normalization, not stream copy.
    for clip in clips:
        if (clip.get('vcodec') != 'h264' or not clip.get('pix_fmt') or not clip.get('time_base')
                or not clip.get('video_duration_known') or clip.get('rotation', 0)):
            return False
        tolerance = max(.025, 1 / float(Fraction(clip['fps'])))
        if abs(clip.get('container_duration', 0) - clip['duration']) > tolerance:
            return False
        if abs(clip.get('start_time', 0)) > tolerance:
            return False
        for audio in clip['audio']:
            if (not audio.get('time_base') or not audio.get('duration')
                    or abs(audio['duration'] - clip['duration']) > tolerance
                    or abs(audio.get('start_time', 0) - clip.get('start_time', 0)) > tolerance):
                return False
    layout = lambda clip: (clip['vcodec'], clip['pix_fmt'], clip['width'], clip['height'], clip['fps'],
                           clip['time_base'], clip.get('coded_width'), clip.get('coded_height'), clip.get('sar'),
                           tuple((x.get('codec'), x.get('channels'), x.get('sample_rate'), x['time_base'])
                                 for x in clip['audio']))
    return len({layout(clip) for clip in clips}) == 1
