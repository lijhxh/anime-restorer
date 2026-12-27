from __future__ import annotations
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class PipelineError(RuntimeError):
    pass

def read_json(path):
    if os.name != 'nt':
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    # Permit atomic replacement while the web UI reads a CLI/crawler manifest.
    # The handle keeps one coherent snapshot, including after its path is renamed.
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,
                                  ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path),0x80000000,0x1|0x2|0x4,None,3,0x80,None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle,os.O_RDONLY|os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(descriptor,'r',encoding='utf-8-sig') as file:
        return json.load(file)

def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
    # Windows readers/antivirus can briefly hold a handle without delete sharing.
    # Keep the previous complete file until the atomic replacement succeeds.
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(.02 * (attempt + 1))

def digest(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024*1024), b''):
            result.update(block)
    return result.hexdigest()

def fingerprint(path):
    path = Path(path).resolve()
    before = path.stat()
    result = {'path':str(path), 'size':before.st_size, 'mtime_ns':before.st_mtime_ns,
              'sha256':digest(path)}
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise PipelineError('校验时输入文件发生变化：'+str(path))
    return result

def key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode('utf-8')).hexdigest()

def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', value).strip(' .')[:65]
    if re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)',value,re.I):
        value = '_'+value
    return value or '未命名'

@contextlib.contextmanager
def lock(path):
    """OS-held lock, released even on a killed process; never steals an active lock."""
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+b') as handle:
        if path.stat().st_size == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise PipelineError('已有同一任务正在运行：'+str(path)) from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
            else:
                fcntl.flock(handle,fcntl.LOCK_UN)

def run_process(command, cwd, log=None, env=None):
    """Stream UTF-8 logs, propagate exit codes, stop only this child on interruption."""
    child_env = {**os.environ, 'PYTHONUTF8':'1', 'PYTHONIOENCODING':'utf-8', **(env or {})}
    flags = getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)
    proc = subprocess.Popen([str(x) for x in command],cwd=cwd,env=child_env,
                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                            creationflags=flags)
    log_handle = None
    if log:
        Path(log).parent.mkdir(parents=True,exist_ok=True)
        log_handle = Path(log).open('ab')
    def pump():
        for line in iter(proc.stdout.readline,b''):
            if log_handle:
                log_handle.write(line)
                log_handle.flush()
            print(line.decode('utf-8','replace').rstrip(),flush=True)
    reader = threading.Thread(target=pump,daemon=True)
    reader.start()
    try:
        while proc.poll() is None:
            time.sleep(.2)
        reader.join()
        return proc.returncode
    except BaseException:
        if proc.poll() is None:
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT if os.name=='nt' else signal.SIGINT)
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                proc.terminate()
                proc.wait(timeout=10)
        reader.join(timeout=3)
        raise
    finally:
        proc.stdout.close()
        if log_handle:
            log_handle.close()

def load_config(path):
    config = read_json(path)
    for field in ('crawler_project','crawler_python','restore_python','download_dir',
                  'restored_dir','concat_dir','state_dir','engine_path','models_path'):
        if not config.get(field):
            raise PipelineError('配置缺少 '+field)
        # The documented "python" value means the interpreter running this CLI/service.
        # Explicit interpreter paths keep their existing behavior.
        target = Path(sys.executable if field in ('crawler_python','restore_python')
                      and config[field] == 'python' else config[field]).expanduser()
        config[field] = str((ROOT/target).resolve() if not target.is_absolute() else target.resolve())
    for executable in ('crawler_python','restore_python'):
        if not Path(config[executable]).is_file():
            raise PipelineError('解释器不存在：'+config[executable])
    for executable in ('ffmpeg','ffprobe'):
        if config.get(executable):
            value=Path(config[executable]).expanduser()
            config[executable]=str(value.resolve() if value.is_absolute() else (ROOT/value).resolve())
            if not Path(config[executable]).is_file():
                raise PipelineError('可执行文件不存在：'+config[executable])
    if not (Path(config['crawler_project'])/'main.py').is_file():
        raise PipelineError('爬虫入口不存在')
    if config.get('download_workers',1)!=1 or config.get('gpu_workers',1)!=1:
        raise PipelineError('当前流程仅支持 download_workers=1、gpu_workers=1，以保证资源与浏览器会话安全')
    if config['concat']['method'] not in ('smart','encode'):
        raise PipelineError('concat.method 必须为 smart 或 encode')
    if config['subtitle_policy'] not in ('preserve','drop'):
        raise PipelineError('subtitle_policy 必须为 preserve 或 drop')
    return config
