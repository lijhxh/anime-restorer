"""Existing API without opening a browser; preserves Windows child-process lifetime."""
import argparse
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from launch import keep_children_with_parent
import uvicorn

if __name__=='__main__':
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):
            stream.reconfigure(encoding='utf-8',line_buffering=True)
    parser=argparse.ArgumentParser()
    parser.add_argument('--port',type=int,default=8766)
    args=parser.parse_args()
    job_handle=keep_children_with_parent()
    uvicorn.run('restore.api:app',host='127.0.0.1',port=args.port,log_level='warning')
