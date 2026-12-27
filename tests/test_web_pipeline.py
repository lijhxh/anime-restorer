"""Real CLI/GPU queue + owned local pages, no external anime downloads."""
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from http.server import ThreadingHTTPServer

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'tests'))
from test_pipeline import Handler, media
from integration.common import digest, load_config, write_json
from integration.web_jobs import PipelineJobs, ACTIVE

BASE=ROOT/'test-results/ui-workspace'/time.strftime('%Y%m%d-%H%M%S')
BASE.mkdir(parents=True,exist_ok=True)
SERVICE='http://127.0.0.1:8766'

def get(path):
    with urllib.request.urlopen(SERVICE+path,timeout=30) as response:
        return json.load(response)

PARAMS={'stage':'download','resolution':'custom','custom_edge':192,'mode':'balanced',
        'concat_source':'auto','skip_restore':False,'output_name':None}

def finished(manager,job_id,timeout=180):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        row=manager.detail(job_id)
        if row['state'] not in ACTIVE:
            return row
        time.sleep(.2)
    raise AssertionError('流程超时：'+json.dumps(manager.detail(job_id),ensure_ascii=False))

class WebPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        cls.server.media={n:media(BASE/f'http/{n}.mp4',color,subtitles=True) for n,color in [(1,'red'),(2,'green'),(10,'blue')]}
        cls.server.repaired=False
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()
        cls.url=f'http://127.0.0.1:{cls.server.server_port}/vodplay/owned-1-2.html'
        config=load_config(ROOT/'pipeline.config.example.json')
        for field in ('download_dir','restored_dir','concat_dir','state_dir'):
            config[field]=str(BASE/field)
        config['crawler'].update(http_only=True,episode_interval=0,request_interval=0,media_wait=0,line_retries=1,retries=1)
        config['poll_seconds']=.1
        config['validation']['full_decode']=True
        cls.config_path=BASE/'config.json'
        write_json(cls.config_path,config)
        cls.manager=PipelineJobs(BASE/'web',cls.config_path)

    @classmethod
    def tearDownClass(cls):
        cls.manager.close()
        cls.server.shutdown()
        cls.server.server_close()

    def test_01_session_and_validation(self):
        token=get('/api/bootstrap')['token']
        for headers,body,expected in [({},PARAMS,403),
             ({'X-Session-Token':token},{**PARAMS,'url':'file:///D:/video.mp4'},400),
             ({'X-Session-Token':token},{**PARAMS,'url':self.url,'custom_edge':None},422),
             ({'X-Session-Token':token,'Origin':'https://untrusted.example'},{**PARAMS,'url':self.url},403)]:
            request=urllib.request.Request(SERVICE+'/api/pipeline/jobs',data=json.dumps(body).encode(),
                headers={'Content-Type':'application/json',**headers})
            with self.assertRaises(urllib.error.HTTPError) as result:
                urllib.request.urlopen(request)
            self.assertEqual(result.exception.code,expected)

    def test_02_download_retry_duplicate_and_concat(self):
        row=self.manager.submit({**PARAMS,'url':self.url},SERVICE)
        duplicate=self.manager.submit({**PARAMS,'url':self.url},SERVICE)
        self.assertEqual(row['id'],duplicate['id'])
        with self.assertRaisesRegex(ValueError,'已有下载流程'):
            self.manager.submit({**PARAMS,'url':self.url.replace('owned','another')},SERVICE)
        first=finished(self.manager,row['id'])
        self.assertEqual(first['state'],'incomplete',first.get('log_tail'))
        self.assertEqual(first['counts']['download'],2)
        self.server.repaired=True
        self.manager.submit(first['params'],SERVICE,row['id'])
        final=finished(self.manager,row['id'])
        self.assertEqual(final['state'],'completed',final.get('log_tail'))
        self.assertEqual(final['counts']['download'],3)
        self.assertEqual([r['number'] for r in final['episodes']],[1,2,10])
        before={r['path']:digest(r['path']) for r in final['results'] if r['stage']=='download'}
        self.manager.submit({**PARAMS,'stage':'concat','concat_source':'original'},SERVICE,row['id'])
        concat=finished(self.manager,row['id'])
        self.assertEqual(concat['state'],'completed',concat.get('log_tail'))
        self.assertTrue(concat['concat_complete'])
        self.assertEqual(before,{p:digest(p) for p in before})
        write_json(BASE/'original-concat.json',concat)

    def test_03_actual_restore_and_persistent_recovery(self):
        row=self.manager.list()[0]
        self.manager.submit({**PARAMS,'stage':'restore'},SERVICE,row['id'])
        restored=finished(self.manager,row['id'],300)
        self.assertEqual(restored['state'],'completed',restored.get('log_tail'))
        self.assertEqual(restored['counts']['restore'],3)
        self.manager.submit({**PARAMS,'stage':'concat','concat_source':'restored'},SERVICE,row['id'])
        concat=finished(self.manager,row['id'])
        self.assertEqual(concat['state'],'completed',concat.get('log_tail'))
        self.assertTrue(concat['concat_complete'])
        ids=concat['queue_ids'][:]
        # Emulate a terminated web controller; OS-held manifest locks were tested
        # independently by the CLI suite. Completed GPU IDs must not be resubmitted.
        self.manager.jobs[row['id']]['state']='running'
        self.manager.save()
        recovered=PipelineJobs(BASE/'web',self.config_path)
        self.assertEqual(recovered.detail(row['id'])['state'],'interrupted')
        recovered.submit(concat['params'],SERVICE,row['id'])
        resume=finished(recovered,row['id'])
        self.assertEqual(resume['state'],'completed',resume.get('log_tail'))
        self.assertEqual(ids,resume['queue_ids'])
        recovered.close()
        self.manager.jobs=recovered.jobs
        write_json(BASE/'restored-concat.json',resume)

    def test_04_pause_hidden_controller(self):
        # A fresh catalog plus a delayed response makes pausing deterministic.
        old=self.server.RequestHandlerClass
        class Slow(Handler):
            def do_GET(inner):
                if inner.path.startswith('/media/'):
                    time.sleep(5)
                try:
                    super(Slow,inner).do_GET()
                except (BrokenPipeError,ConnectionResetError):
                    pass
        self.server.RequestHandlerClass=Slow
        url=self.url
        row=self.manager.submit({**PARAMS,'url':url,'download_dir':str(BASE/'pause-download')},SERVICE)
        until=time.monotonic()+30
        while time.monotonic()<until:
            if '[统一流程]' in self.manager.detail(row['id']).get('log_tail',''):
                break
            time.sleep(.1)
        self.manager.pause(row['id'])
        paused=finished(self.manager,row['id'],30)
        self.assertEqual(paused['state'],'paused',paused.get('log_tail'))
        self.server.RequestHandlerClass=old
        self.manager.submit(paused['params'],SERVICE,row['id'])
        resumed=finished(self.manager,row['id'])
        self.assertEqual(resumed['state'],'completed',resumed.get('log_tail'))
        write_json(BASE/'paused-resumed.json',resumed)

    def test_05_browser_ui(self):
        self.server.repaired=True
        env=os.environ.copy()
        proc=subprocess.run(['node',str(ROOT/'tests/workspace_ui.cjs'),self.url,str(BASE/'browser')],
                            cwd=ROOT,env=env,capture_output=True,timeout=300)
        print(proc.stdout.decode('utf-8','replace'),flush=True)
        self.assertEqual(proc.returncode,0,proc.stderr.decode('utf-8','replace'))

if __name__=='__main__':
    print('UI 证据目录：'+str(BASE),flush=True)
    suite=unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:],module=sys.modules[__name__]) if len(sys.argv)>1 else unittest.defaultTestLoader.loadTestsFromTestCase(WebPipelineTests)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    write_json(BASE/'report.json',{'scope':'自有本地短样本网页流程，不是整部实测',
                                 'tests':result.testsRun,'failures':len(result.failures),'errors':len(result.errors),'passed':result.wasSuccessful()})
    raise SystemExit(0 if result.wasSuccessful() else 2)
