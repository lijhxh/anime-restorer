"""Persistent web controls over the existing CLI, not another media pipeline."""
from __future__ import annotations
import copy
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from .common import ROOT, PipelineError, load_config, read_json, write_json
from .pipeline import source_key

ACTIVE = {'starting', 'running', 'pausing'}

def read_if_exists(path, default=None):
    try:
        return read_json(path)
    except (OSError, ValueError):
        return default if default is not None else {}

def tail(path, size=16000):
    try:
        with Path(path).open('rb') as file:
            file.seek(0, 2)
            file.seek(max(0, file.tell()-size))
            return file.read().decode('utf-8', 'replace')
    except OSError:
        return ''

class PipelineJobs:
    def __init__(self, folder=None, config_path=None):
        self.folder = Path(folder or ROOT/'data/pipeline-web').resolve()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.config_path = Path(config_path or ROOT/'pipeline.config.json')
        if config_path is None and not self.config_path.is_file():
            self.config_path = ROOT/'pipeline.config.example.json'
        self.path = self.folder/'jobs.json'
        self.jobs = read_if_exists(self.path, {})
        self.mutex = threading.RLock()
        self.processes = {}
        self.stopping = False
        for job in self.jobs.values():
            if job['state'] in ACTIVE:
                job.update(state='interrupted', message='服务重启，点击继续；已有清单与结果保留。')
        self.save()

    def save(self):
        write_json(self.path, self.jobs)

    def get(self, job_id):
        if job_id not in self.jobs:
            raise KeyError('下载任务不存在')
        return self.jobs[job_id]

    def submit(self, params, service_url, job_id=None):
        with self.mutex:
            if self.stopping:
                raise ValueError('服务正在关闭，请稍后重试。')
            old = self.get(job_id) if job_id else None
            url = old['url'] if old else params['url'].strip()
            catalog = source_key(url)
            config = load_config(self.config_path)
            job_id = job_id or catalog
            previous = self.jobs.get(job_id)
            if previous and previous['state'] in ACTIVE:
                return self.snapshot(previous)
            if any(job['state'] in ACTIVE for job in self.jobs.values()):
                raise ValueError('已有下载流程正在运行，请完成或暂停后再开始另一部。')
            if params['stage'] in ('restore','concat') and not previous:
                raise ValueError('请先下载并校验，再执行修复或拼接。')
            config['service_url'] = service_url
            config['auto_start_service'] = False
            if not config.get('crawler',{}).get('profile'):
                config.setdefault('crawler',{})['profile']=str(self.folder/'browser-profile')
            config['restore'].update(resolution=params['resolution'],
                                     custom_edge=params.get('custom_edge'), mode=params['mode'])
            for field in ('download_dir','concat_dir'):
                if params.get(field):
                    value=Path(params[field]).expanduser()
                    config[field]=str(value.resolve() if value.is_absolute() else (ROOT/value).resolve())
            # Reuse established policy: keep audio/subtitles, refuse unapproved stream loss.
            config['subtitle_policy'] = 'preserve'
            config['allow_stream_loss'] = False
            run_folder = self.folder/job_id
            run_folder.mkdir(parents=True, exist_ok=True)
            manifest = previous['manifest'] if previous else str(Path(config['state_dir'])/catalog/'manifest.json')
            config_file = run_folder/'config.json'
            write_json(config_file, config)
            now = time.time()
            job = {**(previous or {}), 'id':job_id, 'url':url, 'manifest':manifest,
                   'created':previous.get('created',now) if previous else now,
                   'updated':now, 'state':'starting', 'message':'准备启动',
                   'params':copy.deepcopy(params), 'log':str(run_folder/'run.log'),
                   'exit_code':None}
            self.jobs[job_id] = job
            self.save()
            thread = threading.Thread(target=self.run, args=(job_id,config_file), daemon=True)
            thread.start()
            return self.snapshot(job)

    def run(self, job_id, config_file):
        proc = None
        with self.mutex:
            job = copy.deepcopy(self.get(job_id))
        params = job['params']
        config = read_json(config_file)
        command = [config['restore_python'], '-X','utf8',str(ROOT/'integration/web_runner.py'),job['url'],
                   '--manifest',job['manifest'],'--config',str(config_file),'--stage',params['stage'],
                   '--resolution',params['resolution'],'--mode',params['mode'],
                   '--concat-source',params['concat_source']]
        if params.get('custom_edge') is not None:
            command += ['--custom-edge',str(params['custom_edge'])]
        if params.get('skip_restore'):
            command += ['--skip-restore']
        if params.get('output_name'):
            command += ['--output-name',params['output_name']]
        try:
            with self.mutex:
                if self.get(job_id)['state']=='pausing' or self.stopping:
                    self.get(job_id).update(state='paused',message='已暂停，可继续')
                    self.save()
                    return
                log = open(job['log'],'wb')
                stop_file = Path(job['log']).with_suffix('.stop')
                stop_file.unlink(missing_ok=True)
                try:
                    proc = subprocess.Popen(command,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,
                         env={**os.environ,'PYTHONUTF8':'1','PYTHONIOENCODING':'utf-8','ANIME_WEB_STOP_FILE':str(stop_file)},
                         creationflags=getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)|getattr(subprocess,'CREATE_NO_WINDOW',0))
                except BaseException:
                    log.close()
                    raise
                self.processes[job_id] = proc
                self.get(job_id).update(state='running',message='流程运行中',pid=proc.pid)
                self.save()
            try:
                code = proc.wait()
            finally:
                log.close()
            with self.mutex:
                current = self.get(job_id)
                paused = current['state']=='pausing' or code==130
                final = read_if_exists(job['manifest'])
                current.update(state='paused' if paused else 'completed' if code==0 else 'incomplete',
                    message='已暂停，可继续' if paused else '本阶段完成' if code==0 else final.get('last_error','部分集数失败，请查看详情后重试'),
                    exit_code=code,updated=time.time())
                self.save()
        except Exception as exc:
            with self.mutex:
                self.get(job_id).update(state='failed',message=str(exc),updated=time.time())
                self.save()
        finally:
            with self.mutex:
                if self.processes.get(job_id) is proc:
                    self.processes.pop(job_id,None)

    def pause(self, job_id):
        with self.mutex:
            job = self.get(job_id)
            if job['state'] not in ACTIVE:
                return self.snapshot(job)
            job.update(state='pausing',message='正在保存断点；GPU 在当前分段结束后暂停')
            self.save()
            proc = self.processes.get(job_id)
            if proc and proc.poll() is None:
                # A hidden subprocess has no console for CTRL_BREAK; a stop-file is
                # watched by web_runner and raises the same KeyboardInterrupt path.
                Path(job['log']).with_suffix('.stop').touch()
            return self.snapshot(job)

    def close(self):
        with self.mutex:
            self.stopping = True
            ids = list(self.processes)
        for job_id in ids:
            self.pause(job_id)
        with self.mutex:
            processes = list(self.processes.values())
        for proc in processes:
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.terminate()

    def snapshot(self, job, detail=False):
        job = copy.deepcopy(job)
        manifest = read_if_exists(job['manifest'])
        plan = read_if_exists(Path(job['manifest']).parent/'crawler/plan.json')
        report = read_if_exists(Path(job['manifest']).parent/'crawler/report.json')
        numbers = sorted(manifest.get('expected_episodes') or [r['number'] for r in plan.get('tasks',[])])
        rows = manifest.get('episodes',{})
        done = sum(r.get('status') in ('downloaded','skipped') for r in report.get('results',[]))
        counts = {stage:sum(rows.get(str(n),{}).get(stage,{}).get('state')=='verified' for n in numbers) for stage in ('download','restore')}
        counts.update(discovered=len(numbers),downloaded=max(done,counts['download']))
        results = []
        episodes = []
        for n in numbers:
            row = rows.get(str(n),{})
            episode = {'number':n}
            for stage in ('download','restore'):
                value = row.get(stage,{})
                episode[stage] = {'state':value.get('state','pending'),'reason':value.get('reason','')}
                if value.get('state')=='verified' and Path(value.get('path','')).is_file():
                    results.append({'episode':n,'stage':stage,'path':value['path']})
            episodes.append(episode)
        concat = manifest.get('concat',{})
        if concat.get('state')=='verified' and Path(concat.get('path','')).is_file():
            results.append({'stage':'concat','path':concat['path']})
        log = tail(job['log'])
        lines = [line for line in log.splitlines() if line.strip()]
        progress = next((line for line in reversed(lines) if line.startswith('[')),job['message'])
        # Browser verification remains manual in the crawler's own visible window.
        needs_manual = job['state'] in ACTIVE and any(word in '\n'.join(lines[-12:]) for word in ('验证码','手动完成','手动验证'))
        output = {**job,'title':manifest.get('title') or plan.get('title') or '正在识别动漫',
                  'counts':counts,'current':progress[-500:],'manual_verification':needs_manual,
                  'concat_complete':bool(concat.get('complete')),'results':results,
                  'warnings':manifest.get('warnings',[]),'episodes':episodes,
                  'queue_ids':[r['id'] for r in manifest.get('queue_tasks',{}).values()]}
        if detail:
            output['log_tail']=log
        return output

    def list(self):
        with self.mutex:
            return [self.snapshot(job) for job in sorted(self.jobs.values(),key=lambda r:r['created'],reverse=True)]

    def detail(self, job_id):
        with self.mutex:
            return self.snapshot(self.get(job_id),True)
