from __future__ import annotations
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from .common import ROOT, PipelineError

class Service:
    def __init__(self,config):
        self.config=config
        self.url=config['service_url'].rstrip('/')
        parsed=urlsplit(self.url)
        if parsed.scheme!='http' or parsed.hostname not in ('127.0.0.1','localhost') or parsed.username or parsed.password or parsed.path:
            raise PipelineError('service_url 必须是本机 HTTP 地址，不允许向外部发送文件路径与会话令牌')
        self.token=None
        self.bootstrap=None

    def call(self,path,body=None):
        headers={}
        data=None
        if body is not None:
            data=json.dumps(body,ensure_ascii=False).encode('utf-8')
            headers={'Content-Type':'application/json; charset=utf-8','X-Session-Token':self.token or ''}
        req=urllib.request.Request(self.url+path,data=data,headers=headers)
        try:
            with urllib.request.urlopen(req,timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            detail=exc.read().decode('utf-8','replace')
            raise PipelineError(f'本地接口 {path} 返回 {exc.code}：{detail}') from None
        except (OSError,ValueError) as exc:
            raise PipelineError('本地服务不可用；任务 ID 已保留，重跑会恢复：'+str(exc)) from None

    def ready(self):
        try:
            bootstrap=self.call('/api/bootstrap')
        except PipelineError:
            if not self.config.get('auto_start_service',True):
                raise
            # Existing FastAPI entry point, not a second implementation of the worker.
            parsed=urlsplit(self.url)
            log_dir=Path(self.config['state_dir'])/'service'
            log_dir.mkdir(parents=True,exist_ok=True)
            env={**os.environ,'PYTHONUTF8':'1','ANIME_ENGINE':self.config['engine_path'],
                 'ANIME_MODELS':self.config['models_path']}
            if self.config.get('ffmpeg'):
                env['ANIME_FFMPEG']=self.config['ffmpeg']
            if self.config.get('ffprobe'):
                env['ANIME_FFPROBE']=self.config['ffprobe']
            with (log_dir/'service.log').open('ab') as log:
                subprocess.Popen([self.config['restore_python'],str(ROOT/'integration/serve.py'),
                                  '--port',str(parsed.port or 80)],
                                 cwd=ROOT,env=env,stdout=log,stderr=log,
                                 creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            for _ in range(60):
                time.sleep(.5)
                try:
                    bootstrap=self.call('/api/bootstrap')
                    break
                except PipelineError:
                    pass
            else:
                raise PipelineError('本地服务启动失败，日志：'+str(log_dir/'service.log'))
        if bootstrap.get('app')!='anime-restorer':
            raise PipelineError('该端口不是动漫修复服务')
        self.bootstrap=bootstrap
        self.token=bootstrap['token']
        # Older running services omit identity; default paths are still validated by task model hashes.
        for field,expected in [('root',str(ROOT)),('engine_path',self.config['engine_path']),
                               ('models_path',self.config['models_path']),('python',self.config['restore_python'])]:
            value=bootstrap.get('identity',{}).get(field)
            if value and Path(value).resolve()!=Path(expected).resolve():
                raise PipelineError('运行中服务的 '+field+' 与配置不符，请结束其任务后使用配置的环境重新启动')
        actual_ffmpeg=bootstrap.get('identity',{}).get('ffmpeg')
        if self.config.get('ffmpeg') and (not actual_ffmpeg or Path(actual_ffmpeg).resolve()!=Path(self.config['ffmpeg']).resolve()):
            raise PipelineError('运行中服务的 FFmpeg 与配置不符，请结束任务后重新启动服务')
        return self

    def find(self,output_dir,name):
        rows=[t for t in self.call('/api/tasks')
              if Path(t['output_dir']).resolve()==Path(output_dir).resolve() and t.get('output_name')==name]
        if len(rows)>1:
            raise PipelineError('检测到重复任务，拒绝再提交：'+name)
        return rows[0] if rows else None

    def wait(self,task_id,save):
        last=None
        started=time.monotonic()
        try:
            while True:
                task=next((t for t in self.call('/api/tasks') if t['id']==task_id),None)
                if not task:
                    raise PipelineError('任务记录被移除：'+task_id)
                save(task)
                state=task['state']
                message=(state,int(task['progress']),task['message'])
                if message!=last:
                    print(f"[队列] {task['output_name']} {state} {task['progress']:.1f}% · {task['message']}",flush=True)
                    last=message
                if state=='completed':
                    if not task.get('output') or not Path(task['output']).is_file():
                        raise PipelineError('队列成品缺失')
                    return task
                if state in ('failed','cancelled','paused'):
                    raise PipelineError('任务 '+state+'：'+task['message'])
                timeout=self.config.get('queue_timeout',0)
                if timeout and time.monotonic()-started>timeout:
                    self.call(f'/api/tasks/{task_id}/pause',{})
                    raise PipelineError('等待队列超时，已请求暂停本任务，可重新运行继续')
                time.sleep(self.config.get('poll_seconds',3))
        except KeyboardInterrupt:
            try:
                self.call(f'/api/tasks/{task_id}/pause',{})
            except PipelineError:
                pass
            raise
