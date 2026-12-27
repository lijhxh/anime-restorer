from pathlib import Path
import os
import shutil

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'
OUTPUTS = ROOT / 'outputs'
RUNTIME = ROOT / 'runtime'
ENGINE = Path(os.environ.get('ANIME_ENGINE', RUNTIME / 'realesrgan' / 'realesrgan-ncnn-vulkan.exe'))
MODELS = Path(os.environ.get('ANIME_MODELS', ENGINE.parent / 'models'))
MODEL_VERSION = 'realesrgan-ncnn-vulkan-20220424'
MODEL_NAMES = {'balanced': 'realesr-animevideov3', 'detailed': 'realesrgan-x4plus-anime', 'game': 'realesrgan-x4plus'}
PRESETS = {'original': None, '1080p': 1920, '1440p': 2560, '4k': 3840}
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp'}
VIDEO_EXTS = {'.mp4', '.mkv', '.mov', '.avi', '.webm', '.m4v'}
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0

def ffmpeg():
    return os.environ.get('ANIME_FFMPEG') or shutil.which('ffmpeg') or str(RUNTIME / 'ffmpeg' / 'bin' / 'ffmpeg.exe')

def ffprobe():
    return os.environ.get('ANIME_FFPROBE') or str(Path(ffmpeg()).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe'))

def init_dirs():
    for path in (DATA, OUTPUTS, RUNTIME):
        path.mkdir(parents=True, exist_ok=True)
