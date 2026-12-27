from pathlib import Path
import ctypes
from ctypes import wintypes
import json
import os
import socket
import threading
import time
import urllib.request
import webbrowser
import uvicorn

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)

def keep_children_with_parent():
    """Close NCNN/FFmpeg children when the Windows console is terminated."""
    if os.name != 'nt':
        return None
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    class BASIC(ctypes.Structure):
        _fields_ = [('ProcessTime', ctypes.c_int64), ('JobTime', ctypes.c_int64), ('Flags', wintypes.DWORD),
                    ('Min', ctypes.c_size_t), ('Max', ctypes.c_size_t), ('Limit', wintypes.DWORD),
                    ('Affinity', ctypes.c_size_t), ('Priority', wintypes.DWORD), ('Scheduling', wintypes.DWORD)]
    class IO(ctypes.Structure):
        _fields_ = [(x, ctypes.c_uint64) for x in ('Read', 'Write', 'Other', 'ReadBytes', 'WriteBytes', 'OtherBytes')]
    class EXT(ctypes.Structure):
        _fields_ = [('Basic', BASIC), ('Io', IO), ('ProcessMemory', ctypes.c_size_t), ('JobMemory', ctypes.c_size_t),
                    ('PeakProcess', ctypes.c_size_t), ('PeakJob', ctypes.c_size_t)]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    handle = kernel.CreateJobObjectW(None, None)
    info = EXT()
    info.Basic.Flags = 0x2000
    if handle:
        kernel.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
        kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess())
    return handle

def open_when_ready(url):
    for _ in range(60):
        try:
            with urllib.request.urlopen(url + '/api/bootstrap', timeout=1):
                webbrowser.open(url)
                return
        except Exception:
            time.sleep(.5)

if __name__ == '__main__':
    job_handle = keep_children_with_parent()
    for port in range(8766, 8776):
        url = f'http://127.0.0.1:{port}'
        try:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', port))
            break
        except OSError:
            try:
                with urllib.request.urlopen(url + '/api/bootstrap', timeout=1) as response:
                    if json.load(response).get('app') == 'anime-restorer':
                        webbrowser.open(url)
                        raise SystemExit(0)
            except (OSError, ValueError):
                pass
    else:
        raise SystemExit('Ports 8766–8775 are occupied.')
    threading.Thread(target=open_when_ready, args=(url,), daemon=True).start()
    print(f'Anime Restorer: {url}\nKeep this window open while processing.', flush=True)
    uvicorn.run('restore.api:app', host='127.0.0.1', port=port, log_level='warning')
