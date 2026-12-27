"""Owned short media + local HTTP pages; no external anime downloads."""
from __future__ import annotations
import copy
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from integration.common import PipelineError, digest, key, load_config, lock, read_json, write_json
from integration.pipeline import Pipeline, episode_number, source_key
from integration.media_backend import inspect, verify
from restore.config import ffmpeg

BASE=ROOT/'test-results'/'integration'/time.strftime('%Y%m%d-%H%M%S')
BASE.mkdir(parents=True,exist_ok=True)

def media(path,color='red',size='96x64',rate='12',subtitles=False,two_audio=True):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    frequency={'red':330,'green':440,'blue':550}.get(color,330)
    args=[ffmpeg(),'-y','-v','error','-f','lavfi','-i',f'color=c={color}:s={size}:r={rate}:d=0.5',
          '-f','lavfi','-i',f'sine=frequency={frequency}:sample_rate=48000:duration=0.5']
    if two_audio:
        args+=['-f','lavfi','-i',f'sine=frequency={frequency+330}:sample_rate=48000:duration=0.5']
    if subtitles:
        sub=path.with_suffix('.srt')
        sub.write_text('1\n00:00:00,100 --> 00:00:00,400\nowned subtitle\n',encoding='utf-8')
        args+=['-i',str(sub)]
    args+=['-map','0:v:0','-map','1:a:0']
    if two_audio:
        args+=['-map','2:a:0']
    if subtitles:
        args+=['-map',f'{3 if two_audio else 2}:s:0','-c:s','mov_text' if path.suffix=='.mp4' else 'ass',
               '-metadata:s:s:0','language=eng']
    args+=['-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p','-video_track_timescale','90000',
           '-c:a','aac','-ar','48000','-ac','2','-metadata:s:a:0','language=jpn',
           '-disposition:a:0','0' if two_audio else 'default']
    if two_audio:
        args+=['-metadata:s:a:1','language=eng','-disposition:a:1','default']
    args+=[str(path)]
    proc=subprocess.run(args,capture_output=True,timeout=60)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode('utf-8','replace'))
    return path

def cli(config,*args,expected=0,stdin=None,interpreter=None,timeout=900):
    config_path=BASE/(key(config)[:12]+'.config.json')
    write_json(config_path,config)
    cmd=[interpreter or sys.executable,'-X','utf8',str(ROOT/'main.py'),*map(str,args),'--config',str(config_path)]
    proc=subprocess.run(cmd,input=stdin.encode() if stdin else None,capture_output=True,
                        timeout=timeout,cwd=ROOT,env={**os.environ,'PYTHONUTF8':'1'})
    log=proc.stdout.decode('utf-8','replace')+proc.stderr.decode('utf-8','replace')
    (BASE/(str(time.time_ns())+'.log')).write_text(log,encoding='utf-8')
    if proc.returncode!=expected:
        raise AssertionError(f'退出 {proc.returncode}，预期 {expected}\n{log[-9000:]}')
    return log

def config_for(name):
    config=load_config(ROOT/'pipeline.config.example.json')
    for field in ('download_dir','restored_dir','concat_dir','state_dir'):
        config[field]=str(BASE/name/field)
    config['restore']={'resolution':'custom','custom_edge':192,'mode':'balanced'}
    config['poll_seconds']=.1
    config['validation']['full_decode']=True
    config['crawler'].update(http_only=True,episode_interval=0,request_interval=0,
                             media_wait=0,line_retries=1,retries=1)
    return config

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def do_GET(self):
        path=self.path.split('?')[0]
        if path.startswith('/vodplay/'):
            number=int(path.rsplit('-',1)[1][:-5])
            body='<h1>自有短样本 第一季</h1><div class="playlist">'
            for n in (1,2,10):
                body+=f'<a href="/vodplay/owned-1-{n}.html">第{n}集</a>'
            body+='<a href="/vodplay/owned-1-11.html">第11集（未上线）</a></div>'
            config={'url':f'http://127.0.0.1:{self.server.server_port}/media/{number}.mp4',
                    'encrypt':0,'id':'owned','sid':1,'nid':number}
            body+='<script>var player_aaaa = '+json.dumps(config)+';</script>'
            data=body.encode()
            mime='text/html; charset=utf-8'
        elif path.startswith('/media/'):
            number=int(path.rsplit('/',1)[1][:-4])
            if number==2 and not self.server.repaired:
                self.send_error(404)
                return
            data=self.server.media[number].read_bytes()
            mime='video/mp4'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type',mime)
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)

class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        cls.server.media={n:media(BASE/f'http/{n}.mp4',color,subtitles=True) for n,color in [(1,'red'),(2,'green'),(10,'blue')]}
        cls.server.repaired=False
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()
        cls.url=f'http://127.0.0.1:{cls.server.server_port}/vodplay/owned-1-2.html'
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_01_sort_identity_and_duplicate_protection(self):
        self.assertEqual(sorted([episode_number(n) for n in ['10.mp4','2.mp4','第1集.mkv']]),[1,2,10])
        self.assertEqual(source_key(self.url),source_key(self.url.replace('-1-2.html','-3-10.html')))
        config=config_for('duplicates')
        folder=BASE/'duplicates/input'
        folder.mkdir(parents=True)
        media(folder/'001.mp4')
        media(folder/'第1集.mp4')
        cli(config,'--local',folder,'--stage','concat',expected=2)

    def test_02_os_lock_and_interruption_release(self):
        path=BASE/'held.lock'
        with lock(path):
            with self.assertRaises(PipelineError):
                with lock(path):
                    pass
        # A process exiting releases the OS lock without deleting or stealing it.
        with lock(path):
            pass

    def test_03_download_failure_continue_resume_and_interactive(self):
        config=config_for('download')
        self.server.repaired=False
        cli(config,self.url,expected=2)
        manifest=Path(config['state_dir'])/source_key(self.url)/'manifest.json'
        first=read_json(manifest)
        self.assertEqual(first['counts']['download'],2)
        self.assertEqual(first['episodes']['2']['download']['state'],'failed')
        self.assertEqual(first['episodes']['10']['download']['state'],'verified')
        one=Path(first['episodes']['1']['download']['path'])
        identity=(digest(one),one.stat().st_mtime_ns)
        self.server.repaired=True
        cli(config,self.url)
        complete=read_json(manifest)
        self.assertEqual(complete['expected_episodes'],[1,2,10])
        self.assertEqual(complete['counts']['download'],3)
        self.assertEqual(len(complete['episodes']['1']['download']['info']['audio']),2)
        self.assertEqual(len(complete['episodes']['1']['download']['info']['subtitles']),1)
        self.assertEqual(identity,(digest(one),one.stat().st_mtime_ns))
        cli(config,stdin=self.url+'\n')
        self.assertEqual(identity,(digest(one),one.stat().st_mtime_ns))
        # Existing downloads are concatenated through the actual queue, with numeric order.
        cli(config,'--manifest',manifest,'--stage','concat')
        result=read_json(manifest)['concat']
        self.assertEqual(result['episodes'],[1,2,10])
        self.assertTrue(result['complete'])
        self.assertEqual(len(result['info']['audio']),2)
        self.assertEqual(len(result['info']['subtitles']),1)
        for a,w in zip(result['info']['audio'],[('jpn',0),('eng',1)]):
            self.assertEqual((a['language'],a['default']),w)
        expected_frames=[]
        for n in (1,2,10):
            expected_frames+=self.hashes(complete['episodes'][str(n)]['download']['path'])
        self.assertEqual(self.hashes(result['path']),expected_frames)
        import numpy as np
        for index,wanted in enumerate([330,440,550]):
            for track in (0,1):
                sound=subprocess.run([ffmpeg(),'-v','error','-ss',str(index*.5+.15),'-i',result['path'],
                                      '-t','0.15','-map',f'0:a:{track}','-ar','48000','-ac','1','-f','s16le','-'],
                                     capture_output=True,check=True,timeout=30).stdout
                samples=np.frombuffer(sound,dtype=np.int16).astype(float)
                bins=np.fft.rfftfreq(len(samples),1/48000)
                peak=bins[int(np.argmax(np.abs(np.fft.rfft(samples))))]
                self.assertAlmostEqual(peak,wanted+track*330,delta=15)

    @staticmethod
    def hashes(path):
        proc=subprocess.run([ffmpeg(),'-v','error','-i',str(path),'-map','0:v:0','-f','framemd5','-'],
                            capture_output=True,check=True,timeout=60)
        return [s.split(',')[-1].strip() for s in proc.stdout.decode().splitlines() if s and not s.startswith('#')]

    def test_04_complete_gpu_flow_reexecution_and_parameter_change(self):
        config=config_for('full')
        local=BASE/'full/local'
        media(local/'001.mp4','red',subtitles=True)
        media(local/'002.mp4','blue',subtitles=True)
        original_hashes={p.name:digest(p) for p in local.glob('*.mp4')}
        cli(config,'--local',local,'--stage','all')
        manifest=Path(config['state_dir'])/source_key(local=local)/'manifest.json'
        first=read_json(manifest)
        self.assertTrue(first['concat']['complete'])
        self.assertEqual(first['concat']['expected']['target'],[192,128])
        self.assertEqual(first['counts']['restore'],2)
        identities={n:(r['restore']['path'],Path(r['restore']['path']).stat().st_mtime_ns) for n,r in first['episodes'].items()}
        task_ids={k:v['id'] for k,v in first['queue_tasks'].items()}
        cli(config,'--manifest',manifest,'--stage','all')
        second=read_json(manifest)
        self.assertEqual(task_ids,{k:v['id'] for k,v in second['queue_tasks'].items()})
        self.assertEqual(identities,{n:(r['restore']['path'],Path(r['restore']['path']).stat().st_mtime_ns) for n,r in second['episodes'].items()})
        changed=copy.deepcopy(config)
        changed['restore']['custom_edge']=128
        cli(changed,'--manifest',manifest,'--stage','concat',expected=2)
        cli(changed,'--manifest',manifest,'--stage','all')
        third=read_json(manifest)
        self.assertEqual(third['concat']['expected']['target'],[128,86])
        self.assertNotEqual(second['episodes']['1']['restore']['operation_key'],third['episodes']['1']['restore']['operation_key'])
        self.assertEqual(original_hashes,{p.name:digest(p) for p in local.glob('*.mp4')})
        # Replacing one input invalidates that episode while the other remains reusable.
        before_other=third['episodes']['2']['restore']['path']
        media(local/'001.mp4','green',subtitles=True)
        cli(changed,'--manifest',manifest,'--stage','all')
        fourth=read_json(manifest)
        self.assertEqual(before_other,fourth['episodes']['2']['restore']['path'])
        self.assertNotEqual(third['episodes']['1']['restore']['params']['input'],fourth['episodes']['1']['restore']['params']['input'])

    def test_05_missing_episode_and_explicit_partial(self):
        config=config_for('missing')
        local=BASE/'missing/local'
        media(local/'001.mp4')
        media(local/'003.mp4','blue')
        cli(config,'--local',local,'--stage','concat',expected=2)
        manifest=Path(config['state_dir'])/source_key(local=local)/'manifest.json'
        self.assertFalse(read_json(manifest)['concat']['complete'])
        cli(config,'--manifest',manifest,'--stage','concat','--allow-incomplete',expected=2)
        result=read_json(manifest)['concat']
        self.assertFalse(result['complete'])
        self.assertIn('部分集数',result['path'])

    def test_06_mixed_sizes_fps_tracks_and_subtitle_protection(self):
        config=config_for('mixed')
        config['concat']['target']=[160,120]
        config['concat']['fps']='24'
        local=BASE/'mixed/local'
        media(local/'001.mp4',size='96x64',two_audio=True)
        media(local/'002.mp4',color='blue',size='64x64',rate='24',two_audio=False)
        cli(config,'--local',local,'--stage','concat')
        manifest=Path(config['state_dir'])/source_key(local=local)/'manifest.json'
        result=read_json(manifest)['concat']
        self.assertEqual(result['expected']['target'],[160,120])
        self.assertEqual(len(result['info']['audio']),2)
        self.assertEqual(float(__import__('fractions').Fraction(result['info']['fps'])),24)
        # Count mismatch is rejected before submitting, so captions cannot silently disappear.
        protected=config_for('subtitle-protection')
        protected_local=BASE/'subtitle-protection/local'
        media(protected_local/'001.mp4',subtitles=True)
        media(protected_local/'002.mp4',subtitles=False)
        cli(protected,'--local',protected_local,'--stage','concat',expected=2)
        protected_manifest=Path(protected['state_dir'])/source_key(local=protected_local)/'manifest.json'
        state=read_json(protected_manifest)
        self.assertIn('字幕',state['concat']['reason'])
        self.assertFalse(state.get('queue_tasks'))
        cli(protected,'--manifest',protected_manifest,'--stage','concat','--drop-subtitles')
        self.assertEqual(len(read_json(protected_manifest)['concat']['info']['subtitles']),0)

    def test_07_interrupted_queue_job_reused_and_corruption_rejected(self):
        config=config_for('interrupt')
        local=BASE/'interrupt/local'
        media(local/'001.mp4')
        pipeline=Pipeline(config,Path(config['state_dir'])/'manifest.json')
        pipeline.source(local=local)
        pipeline.local(local)
        with patch('integration.service.Service.wait',side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                pipeline.restore()
        original_id=next(iter(pipeline.state['queue_tasks'].values()))['id']
        pipeline.restore()
        self.assertEqual(original_id,next(iter(pipeline.state['queue_tasks'].values()))['id'])
        record=pipeline.state['episodes']['1']['restore']
        with open(record['path'],'ab') as handle:
            handle.write(b'changed output')
        with self.assertRaises(PipelineError):
            pipeline.selected('restored')

    def test_08_plain_system_python_and_local_subtitles_mkv(self):
        config=config_for('mkv')
        local=BASE/'mkv/local'
        media(local/'001.mkv',subtitles=True)
        media(local/'002.mkv',color='blue',subtitles=True)
        cli(config,'--local',local,'--stage','all',interpreter=r'C:\Python314\python.exe')
        manifest=Path(config['state_dir'])/source_key(local=local)/'manifest.json'
        state=read_json(manifest)
        self.assertTrue(state['concat']['complete'])
        self.assertEqual(Path(state['concat']['path']).suffix,'.mkv')
        self.assertEqual(len(state['concat']['info']['subtitles']),1)
        self.assertAlmostEqual(state['concat']['info']['duration'],1,delta=.15)

    def test_09_real_process_interruption_and_1080p_to_4k(self):
        config=config_for('process-interrupt-4k')
        config['restore']={'resolution':'4k','custom_edge':None,'mode':'balanced'}
        local=BASE/'process-interrupt-4k/local'
        media(local/'001.mp4',size='1920x1080',rate='2')
        original=digest(local/'001.mp4')
        config_path=BASE/'process-interrupt-4k/config.json'
        write_json(config_path,config)
        manifest=Path(config['state_dir'])/source_key(local=local)/'manifest.json'
        with (BASE/'process-interrupt-4k/interrupted.log').open('wb') as log:
            proc=subprocess.Popen([sys.executable,'-X','utf8',str(ROOT/'main.py'),'--local',str(local),
                                   '--stage','restore','--config',str(config_path)],cwd=ROOT,stdout=log,stderr=log)
            deadline=time.monotonic()+120
            task_id=None
            while time.monotonic()<deadline:
                if manifest.exists():
                    state=read_json(manifest)
                    if state.get('queue_tasks'):
                        task_id=next(iter(state['queue_tasks'].values()))['id']
                        break
                if proc.poll() is not None:
                    break
                time.sleep(.05)
            self.assertIsNotNone(task_id)
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
        cli(config,'--manifest',manifest,'--stage','restore')
        state=read_json(manifest)
        self.assertEqual(task_id,next(iter(state['queue_tasks'].values()))['id'])
        self.assertEqual(state['episodes']['1']['restore']['expected']['target'],[3840,2160])
        self.assertEqual(original,digest(local/'001.mp4'))

    def test_10_more_than_fifty_clips_and_single_server_lock(self):
        config=config_for('large')
        local=BASE/'large/local'
        first=media(local/'001.mp4',subtitles=True)
        import shutil
        for number in range(2,52):
            shutil.copy2(first,local/f'{number:03d}.mp4')
        cli(config,'--local',local,'--stage','concat',timeout=900)
        manifest=Path(config['state_dir'])/source_key(local=local)/'manifest.json'
        state=read_json(manifest)
        self.assertEqual(state['concat']['episodes'],list(range(1,52)))
        self.assertEqual(len(state['concat']['info']['audio']),2)
        self.assertEqual(len(state['concat']['info']['subtitles']),1)
        self.assertAlmostEqual(state['concat']['info']['duration'],25.5,delta=.2)
        self.assertEqual(len(self.hashes(state['concat']['path'])),51*6)
        import socket
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port=sock.getsockname()[1]
        proc=subprocess.run([sys.executable,str(ROOT/'integration/serve.py'),'--port',str(port)],
                            cwd=ROOT,capture_output=True,timeout=30)
        self.assertNotEqual(proc.returncode,0)
        self.assertIn('已有同一任务',proc.stderr.decode('utf-8','replace'))

    def test_11_existing_anime_two_short_1080p_clips_to_4k(self):
        sample_dir = os.environ.get('ANIME_TEST_MEDIA_DIR')
        if not sample_dir:
            self.skipTest('Set ANIME_TEST_MEDIA_DIR to an authorized local test-media directory')
        sources=[Path(sample_dir)/f'{n:03d}.mp4' for n in (1,2)]
        if not all(p.is_file() for p in sources):
            self.skipTest('当前机器没有此前已授权下载的本地动漫；合成样本仍可运行')
        before={str(p):digest(p) for p in sources}
        config=config_for('real-anime-smoke')
        config['restore']={'resolution':'4k','custom_edge':None,'mode':'balanced'}
        local=BASE/'real-anime-smoke/真实动漫短样本'
        local.mkdir(parents=True,exist_ok=True)
        for index,source in enumerate(sources,1):
            output=local/f'{index:03d}.mp4'
            proc=subprocess.run([ffmpeg(),'-y','-v','error','-ss','60','-i',str(source),'-t','1',
                                 '-map','0:v:0','-map','0:a?','-c:v','libx264','-preset','fast','-crf','18',
                                 '-c:a','aac',str(output)],capture_output=True,timeout=120)
            self.assertEqual(proc.returncode,0,proc.stderr.decode('utf-8','replace'))
        cli(config,'--local',local,'--stage','all',timeout=900)
        manifest=Path(config['state_dir'])/source_key(local=local)/'manifest.json'
        state=read_json(manifest)
        self.assertTrue(state['concat']['complete'])
        self.assertEqual(state['concat']['expected']['target'],[3840,2160])
        self.assertEqual(state['counts']['restore'],2)
        expected_frames=[]
        for n in (1,2):
            expected_frames+=self.hashes(state['episodes'][str(n)]['restore']['path'])
        self.assertEqual(self.hashes(state['concat']['path']),expected_frames)
        self.assertEqual(before,{str(p):digest(p) for p in sources})
        write_json(BASE/'real-anime-smoke/measurements.json',
                   {'scope':'仅两段各约 1 秒的真实动漫片段；不是整部实测',
                    'source_sampling_seconds':60,'source_hashes_unchanged':True,
                    'final':state['concat']['path'],'dimensions':state['concat']['expected']['target'],
                    'frames':len(expected_frames),'duration':state['concat']['info']['duration'],
                    'queue_tasks':state['queue_tasks']})

    def test_12_source_changed_during_processing_is_not_published(self):
        config=config_for('input-race')
        local=BASE/'input-race/local'
        original=media(local/'001.mp4')
        pipeline=Pipeline(config,Path(config['state_dir'])/'manifest.json')
        pipeline.source(local=local)
        pipeline.local(local)
        queue=pipeline.queue
        def changed_after_processing(*args,**kwargs):
            task=queue(*args,**kwargs)
            with original.open('ab') as handle:
                handle.write(b'input changed after GPU processing')
            return task
        with patch.object(pipeline,'queue',side_effect=changed_after_processing):
            pipeline.restore()
        row=pipeline.state['episodes']['1']
        self.assertEqual(row['restore']['state'],'failed')
        self.assertIn('处理期间输入发生变化',row['restore']['reason'])
        self.assertFalse(list(Path(config['restored_dir']).rglob('*_修复.mp4')))

if __name__=='__main__':
    print('测试证据目录：'+str(BASE),flush=True)
    suite=unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:],module=sys.modules[__name__]) if len(sys.argv)>1 else unittest.defaultTestLoader.loadTestsFromTestCase(PipelineTests)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    write_json(BASE/'report.json',{'scope':'自有短样本完整流程；不是整部动漫实测',
                                 'tests':result.testsRun,'failures':len(result.failures),'errors':len(result.errors),
                                 'passed':result.wasSuccessful()})
    raise SystemExit(0 if result.wasSuccessful() else 2)
