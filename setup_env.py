"""Install pinned dependencies and the official portable restoration engine."""
from pathlib import Path
import hashlib
import json
import shutil
import subprocess
import sys
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
URL = 'https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesrgan-ncnn-vulkan-20220424-windows.zip'
ENV_NAME = 'anime-restorer'
ARCHIVE_SHA256 = 'abc02804e17982a3be33675e4d471e91ea374e65b70167abc09e31acb412802d'

def conda_executable():
    candidates = [Path(sys.base_prefix) / 'Scripts/conda.exe', Path(sys.prefix) / '../../Scripts/conda.exe']
    found = shutil.which('conda.exe')
    if found:
        candidates.insert(0, Path(found))
    for path in candidates:
        if path.is_file():
            return str(path.resolve())
    raise RuntimeError('Conda not found. Run this installer using Anaconda Python.')

def main():
    conda = conda_executable()
    info = json.loads(subprocess.check_output([conda, 'env', 'list', '--json']))
    env = next((Path(x) for x in info['envs'] if Path(x).name == ENV_NAME), None)
    if env is None:
        print('Creating Conda environment: ' + ENV_NAME, flush=True)
        subprocess.run([conda, 'create', '--name', ENV_NAME, 'python=3.10', 'pip', '--yes',
                        '--override-channels', '--channel', 'conda-forge'], check=True)
        info = json.loads(subprocess.check_output([conda, 'env', 'list', '--json']))
        env = next(Path(x) for x in info['envs'] if Path(x).name == ENV_NAME)
    requirements = ROOT / 'requirements-lock.txt'
    if not requirements.exists():
        requirements = ROOT / 'requirements.txt'
    subprocess.run([conda, 'run', '--no-capture-output', '-n', ENV_NAME, 'python', '-m', 'pip',
                    'install', '--disable-pip-version-check', '-r', str(requirements)], check=True)
    engine = ROOT / 'runtime/realesrgan'
    if not (engine / 'realesrgan-ncnn-vulkan.exe').exists():
        runtime = ROOT / 'runtime'
        runtime.mkdir(exist_ok=True)
        archive = runtime / 'engine.zip.part'
        print('Downloading official Real-ESRGAN engine and models...', flush=True)
        with urllib.request.urlopen(URL, timeout=60) as response, archive.open('wb') as handle:
            shutil.copyfileobj(response, handle)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if digest != ARCHIVE_SHA256:
            raise RuntimeError('Engine archive SHA256 does not match the pinned release.')
        engine.mkdir(exist_ok=True)
        with zipfile.ZipFile(archive) as bundle:
            names = bundle.namelist()
            executable = next(x for x in names if x.endswith('/realesrgan-ncnn-vulkan.exe') or x == 'realesrgan-ncnn-vulkan.exe')
            prefix = executable[:-len('realesrgan-ncnn-vulkan.exe')]
            for item in bundle.infolist():
                if item.is_dir() or not item.filename.startswith(prefix):
                    continue
                rel = item.filename[len(prefix):]
                target = (engine / rel).resolve()
                if not target.is_relative_to(engine.resolve()):
                    raise RuntimeError('Invalid archive entry')
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(item) as source, target.open('wb') as destination:
                    shutil.copyfileobj(source, destination)
        (engine / 'download.json').write_text(json.dumps({'url': URL, 'sha256': digest}, indent=2), encoding='utf-8')
        archive.unlink()
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise RuntimeError('FFmpeg / ffprobe not found. Install FFmpeg and add its bin directory to PATH.')
    print('Ready. Run start.bat.', flush=True)

if __name__ == '__main__':
    main()
