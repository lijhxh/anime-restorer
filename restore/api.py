from contextlib import asynccontextmanager
from integration.common import lock as worker_instance_lock, load_config, PipelineError
from integration.web_jobs import PipelineJobs
from integration.web_routes import install_routes
import json
import secrets
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from PIL import Image, ImageOps
from .config import ROOT, DATA, OUTPUTS, MODEL_NAMES, NO_WINDOW, init_dirs, ffmpeg, ENGINE, MODELS
from .engine import environment, engine_signature
from .media import concat_canvas, concat_fps, dimensions, probe, run
from .store import Store, relocate_internal_paths
from .worker import Worker
from .naming import output_stem

init_dirs()
SESSION = secrets.token_urlsafe(32)
store = Store()
relocate_internal_paths(store)
env = environment()
worker = Worker(store, env)
picker_lock = threading.Lock()
pipeline_jobs = PipelineJobs()

@asynccontextmanager
async def lifespan(app):
    with worker_instance_lock(Path(store.path).with_suffix('.worker.lock')):
        worker.start()
        try:
            yield
        finally:
            pipeline_jobs.close()
            worker.stop_event.set()

app = FastAPI(title='动漫修复', lifespan=lifespan)

@app.middleware('http')
async def local_only(request: Request, call_next):
    host = request.headers.get('host', '').split(':')[0]
    if host not in ('127.0.0.1', 'localhost'):
        return JSONResponse({'detail': '仅允许本机访问'}, status_code=403)
    origin = request.headers.get('origin')
    if origin and origin not in (f'http://{request.headers.get("host")}',):
        return JSONResponse({'detail': '拒绝跨站请求'}, status_code=403)
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and request.headers.get('x-session-token') != SESSION:
        return JSONResponse({'detail': '页面会话已过期，请刷新后重试'}, status_code=403)
    response = await call_next(request)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Cache-Control'] = 'no-store'
    return response

@app.exception_handler(PipelineError)
@app.exception_handler(ValueError)
async def invalid(request, exc):
    return JSONResponse({'detail': str(exc)}, status_code=400)

@app.exception_handler(KeyError)
async def missing(request, exc):
    return JSONResponse({'detail': str(exc)}, status_code=404)

@app.get('/')
def index():
    return FileResponse(ROOT / 'web/index.html')

@app.get('/api/bootstrap')
def bootstrap():
    return {'token': SESSION, 'environment': env, 'output_dir': str(OUTPUTS), 'app': 'anime-restorer', 'identity': {'root': str(ROOT), 'python': sys.executable, 'engine_path': str(ENGINE), 'models_path': str(MODELS), 'ffmpeg': ffmpeg()}, 'capabilities': {'output_names': True, 'concat': True, 'concat_version': 2, 'media_restore': True, 'pipeline': True}, 'pipeline_defaults': pipeline_defaults()}

def pipeline_defaults():
    try:
        config=load_config(ROOT / 'pipeline.config.json')
        return {field: config[field] for field in ('download_dir','restored_dir','concat_dir')}
    except (PipelineError, OSError, ValueError, KeyError) as exc:
        return {'error':str(exc)}

class PathInput(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=100)

class MediaRestoreInput(BaseModel):
    media_ids: list[str] = Field(min_length=1, max_length=100)

class TaskInput(BaseModel):
    media_ids: list[str] = Field(min_length=1, max_length=100)
    resolution: str = '4k'
    custom_edge: int | None = None
    mode: str = 'balanced'
    preview: bool = False
    preview_start: float = Field(default=0, ge=0, allow_inf_nan=False)
    output_dir: str | None = None
    output_names: dict[str, str] = Field(default_factory=dict)

class ConcatClip(BaseModel):
    media_id: str | None = None
    task_id: str | None = None

class ConcatInput(BaseModel):
    clips: list[ConcatClip] = Field(min_length=2, max_length=50)
    method: str = 'smart'
    output_dir: str | None = None
    output_name: str | None = None

def media_path(media_id):
    if not media_id.isalnum() or len(media_id) != 32:
        raise ValueError('无效素材标识。')
    path = DATA / 'media' / (media_id + '.json')
    if not path.exists():
        raise KeyError('素材不存在，请重新导入。')
    return path

def get_media(media_id):
    return json.loads(media_path(media_id).read_text(encoding='utf-8'))

def analyze(paths):
    result, errors = [], []
    folder = DATA / 'media'
    folder.mkdir(exist_ok=True)
    for path in paths:
        try:
            media = probe(path)
            media['id'] = uuid.uuid4().hex
            (folder / (media['id'] + '.json')).write_text(json.dumps(media, ensure_ascii=False), encoding='utf-8')
            result.append(media)
        except Exception as exc:
            errors.append({'path': path, 'message': str(exc)})
    return {'media': result, 'errors': errors}

@app.post('/api/media/analyze')
def analyze_route(body: PathInput):
    return analyze(body.paths)

@app.post('/api/media/restore')
def restore_media(body: MediaRestoreInput):
    result, errors = [], []
    for media_id in dict.fromkeys(body.media_ids):
        try:
            stored = get_media(media_id)
            current = probe(stored['path'])
            if current['fingerprint'] != stored['fingerprint']:
                raise ValueError('源文件已变更，请重新导入。')
            result.append({**current, 'id': media_id})
        except (ValueError, KeyError, OSError) as exc:
            errors.append({'media_id': media_id, 'message': str(exc)})
    return {'media': result, 'errors': errors}

def pick(kind):
    if not picker_lock.acquire(blocking=False):
        raise ValueError('文件选择窗口已打开，请先完成选择。')
    try:
        result = subprocess.run([sys.executable, str(ROOT / 'picker.py'), kind], capture_output=True,
                                creationflags=NO_WINDOW, timeout=600)
        if result.returncode:
            raise ValueError('无法打开文件选择窗口，可在导入框中粘贴完整路径。')
        return json.loads(result.stdout.decode('utf-8'))
    finally:
        picker_lock.release()

@app.post('/api/pick-files')
def pick_files():
    paths = pick('files')
    return analyze(paths) if paths else {'media': [], 'errors': []}

@app.post('/api/pick-output')
def pick_output():
    return {'path': pick('directory')}

@app.get('/api/media/{media_id}/thumbnail')
def thumbnail(media_id: str):
    media = get_media(media_id)
    target = DATA / 'media' / (media_id + '.jpg')
    if not target.exists():
        if media['kind'] == 'image':
            with Image.open(media['path']) as source:
                source = ImageOps.exif_transpose(source).convert('RGB')
                source.thumbnail((960, 600))
                source.save(target, quality=90)
        else:
            run([ffmpeg(), '-y', '-v', 'error', '-ss', str(min(1, media['duration'] / 4)),
                 '-i', media['path'], '-map', f"0:{media['video_index']}", '-frames:v', '1',
                 '-vf', 'scale=960:600:force_original_aspect_ratio=decrease', target])
    return FileResponse(target)

def file_present(path):
    """A path that vanished must be reported, never silently treated as usable."""
    if not path:
        return False
    try:
        return Path(path).exists()
    except OSError:
        return False

@app.get('/api/tasks')
def tasks():
    result = []
    for task in store.list():
        source = (task.get('media') or {}).get('path')
        # These flags drive both the queue actions and the concat candidates: a task whose
        # files were moved or deleted must not keep offering actions that fail on click.
        task['source_missing'] = bool(source) and not file_present(source)
        task['output_missing'] = bool(task.get('output')) and not file_present(task['output'])
        result.append(task)
    return result

@app.post('/api/tasks')
def create_tasks(body: TaskInput):
    if body.mode not in MODEL_NAMES:
        raise ValueError('未知修复模式。')
    if not env['ready']:
        raise ValueError('环境尚未就绪，请运行 install.bat 后重启。')
    signature = engine_signature(body.mode)
    if set(body.output_names) - set(body.media_ids):
        raise ValueError('文件名设置包含未选中的素材。')
    prepared = []
    for media_id in body.media_ids:
        media = get_media(media_id)
        # Re-probe before queuing: dimensions and fingerprints cannot silently diverge.
        current = probe(media['path'])
        if current['fingerprint'] != media['fingerprint']:
            raise ValueError('源文件已变更，请重新导入。')
        if media['kind'] == 'video' and body.preview and body.preview_start >= media['duration']:
            raise ValueError('预览开始时间必须小于视频总时长。')
        target = dimensions(media['width'], media['height'], body.resolution, body.custom_edge, media['kind'] == 'video')
        name = output_stem(body.output_names.get(media_id)) if not body.preview else None
        prepared.append((media, target, name))
    output = (DATA / 'previews') if body.preview else Path(body.output_dir or OUTPUTS).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    results = []
    for media, target, name in prepared:
        results.append(store.add({'media': media, 'settings': {'resolution': body.resolution, 'custom_edge': body.custom_edge,
                                  'mode': body.mode, 'preview_start': body.preview_start}, 'target': target,
                                  'preview': body.preview, 'output_dir': str(output), 'output_name': name, 'encoder': env['encoder'],
                                  'engine_signature': signature}))
    return results

@app.post('/api/concat')
def create_concat(body: ConcatInput):
    if body.method not in ('smart', 'encode'):
        raise ValueError('未知拼接方式。')
    if not env['ready']:
        raise ValueError('环境尚未就绪，请运行 install.bat 后重启。')
    name = output_stem(body.output_name)
    clips = []
    for clip in body.clips:
        if bool(clip.media_id) == bool(clip.task_id):
            raise ValueError('每个片段需要且只能指定一个来源。')
        if clip.media_id:
            stored = get_media(clip.media_id)
            if not file_present(stored['path']):
                raise ValueError('该素材的源文件已被移动或删除，请重新导入后再拼接。')
            current = probe(stored['path'])
            if current['fingerprint'] != stored['fingerprint']:
                raise ValueError('源文件已变更，请重新导入。')
        else:
            source = store.get(clip.task_id)
            if source['state'] != 'completed' or not source['output'] or not Path(source['output']).is_file():
                raise ValueError('只能拼接已完成且结果文件仍在的任务。')
            if source.get('preview'):
                raise ValueError('预览只处理了前几秒，不能作为拼接片段；请对整段视频发起“开始修复”，或直接导入原视频。')
            current = probe(source['output'])
            current['name'] += ' · 修复结果'
        if current['kind'] != 'video':
            raise ValueError('拼接仅支持视频片段。')
        clips.append(current)
    target = concat_canvas(clips)
    output = Path(body.output_dir or OUTPUTS).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    summary = {'kind': 'video', 'name': f"拼接 {len(clips)} 段 · {Path(clips[0]['name']).stem}",
               'path': '', 'fingerprint': {}, 'width': target[0], 'height': target[1], 'audio': [],
               'duration': sum(clip['duration'] for clip in clips), 'fps': str(concat_fps(clips)), 'warnings': []}
    return store.add({'kind': 'concat', 'media': summary, 'clips': clips, 'clip_count': len(clips),
                      'settings': {'method': body.method, 'resolution': 'original', 'custom_edge': None,
                                   'mode': 'balanced', 'preview_start': 0},
                      'target': target, 'preview': False, 'output_dir': str(output), 'parts': [], 'concat_version': 2,
                      'output_name': name, 'encoder': env['encoder'], 'engine_signature': None})

@app.post('/api/tasks/{task_id}/{action}')
def control(task_id: str, action: str):
    return worker.control(task_id, action)

@app.get('/api/tasks/{task_id}/result')
def result(task_id: str, download: bool = False):
    task = store.get(task_id)
    if task['state'] != 'completed' or not task['output'] or not Path(task['output']).is_file():
        raise HTTPException(404, '结果尚未生成或文件已移动。')
    return FileResponse(task['output'], filename=Path(task['output']).name if download else None)

@app.get('/api/tasks/{task_id}/original')
def original(task_id: str):
    task = store.get(task_id)
    media = task['media']
    folder = DATA / 'jobs' / task_id
    folder.mkdir(parents=True, exist_ok=True)
    if media['kind'] == 'image':
        output = folder / 'original.png'
        if not output.exists():
            with Image.open(media['path']) as im:
                ImageOps.exif_transpose(im).convert('RGBA' if media['alpha'] else 'RGB').save(output)
    else:
        output = folder / 'original.mp4'
        if not output.exists():
            start = task['settings']['preview_start'] if task['preview'] else 0
            run([ffmpeg(), '-y', '-v', 'error', '-ss', str(start), '-i', media['path'], '-t', '5',
                 '-map', f"0:{media['video_index']}", '-an', '-vf', 'scale=1280:1280:force_original_aspect_ratio=decrease:force_divisible_by=2',
                 '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', output])
    return FileResponse(output)

install_routes(app, pipeline_jobs, analyze)

app.mount('/static', StaticFiles(directory=ROOT / 'web'), name='static')
