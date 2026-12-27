"""Whole-season discovery, fallback, interruption recovery and simple CLI tests."""
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from main import main
from page_parser import parse_page
from season_download import season_plan, check_episode_page
from net import DownloadError, acquire_lock
from m3u8_download import binary, download_media, parse_master

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def do_GET(self):
        path = self.path.split('?')[0]
        if path.startswith('/vodplay/'):
            _,line,num = path.rsplit('/',1)[1][:-5].rsplit('-',2)
            line,num = int(line),int(num)
            logical = num if line==1 else num-10
            body = f'<h1>测试动漫 第二季</h1><div class="module-tab-item active"><span>当前线路</span></div><div class="playlist">'
            for l in (1,2):
                for i in range(1,5):
                    nid = i if l==1 else i+10
                    body += f'<a href="/vodplay/season-{l}-{nid}.html">第{i:02d}集</a>'
            body += '<a href="/vodplay/season-1-5.html">第05集（未上线）</a><a href="/vodplay/season-1-6.html">SP特别篇</a><a href="/vodplay/other-1-1.html">第01集</a></div>'
            # First episode fails on line 1; line 2's nid=11 means logical episode 1.
            media = f'/media/{logical}.mp4' if not (line==1 and logical==1) else '/missing.mp4'
            if logical==3 and not self.server.repaired:
                media = '/missing.mp4'
            config = {'url':f'http://127.0.0.1:{self.server.server_port}'+media,'encrypt':0,
                      'id':'season','sid':line,'nid':num,'vod_data':{'vod_name':'测试动漫 第二季'}}
            body += '<script>var player_aaaa = '+json.dumps(config)+';</script>'
            data = body.encode()
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
        elif path.startswith('/media/'):
            data = self.server.video
            self.send_response(200)
            self.send_header('Content-Type','video/mp4')
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)

class SeasonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = ROOT/'verification'/'season_fixture'
        cls.root.mkdir(parents=True,exist_ok=True)
        video = cls.root/'source.mp4'
        subprocess.run([binary('ffmpeg'),'-v','error','-nostdin','-y','-f','lavfi','-i','testsrc=size=160x90:rate=25',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','2','-c:v','libx264',
                        '-pix_fmt','yuv420p','-c:a','aac',str(video)],check=True,timeout=60,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        cls.server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        cls.server.video = video.read_bytes()
        cls.server.repaired = False
        cls.thread = threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_plan_current_line_middle_and_exclusions(self):
        html = '<h1>动漫 第三季</h1><div class="playlist">'
        for line in (1,3):
            for logical in (1,2,4):
                nid = logical if line==3 else logical+10
                html += f'<a href="/vodplay/s-{line}-{nid}.html">第{logical}集</a>'
        html += '<a href="/vodplay/s-3-5.html">第5集（待播）</a><a href="/vodplay/s-3-6.html">OVA</a><a href="/vodplay/other-3-1.html">第1集</a></div>'
        p = parse_page(html,self.base+'/vodplay/s-3-2.html')
        plan = season_plan(p)
        self.assertEqual(p['season'],'第三季')
        self.assertEqual([e['number'] for e in plan['tasks']],[1,2,4])
        self.assertEqual(plan['tasks'][0]['candidates'][0]['line'],3)
        self.assertEqual(plan['tasks'][0]['candidates'][1]['route_number'],11)
    def test_simple_and_interactive_entry(self):
        url = self.base+'/vodplay/s-1-2.html'
        with patch('main.workflow',return_value=0) as work:
            self.assertEqual(main([url]),0)
            args = work.call_args.args[0]
            self.assertEqual(args.command,'season')
            self.assertEqual(args.url,url)
            self.assertTrue(args.keep_browser)
        with patch('builtins.input',return_value=url),patch('main.workflow',return_value=0) as work:
            self.assertEqual(main([]),0)
            self.assertEqual(work.call_args.args[0].command,'season')
    def test_wrong_episode_rejected(self):
        page = {'url':self.base+'/vodplay/s-1-2.html','players':[],'lines':[]}
        candidate = {'url':self.base+'/vodplay/s-1-1.html','line':1,'route_number':1}
        with self.assertRaises(DownloadError):
            check_episode_page(page,'s',candidate,1)
    def test_dead_lock_recovery_and_active_lock_protection(self):
        path = self.root/'test.lock'
        path.write_text('99999999')
        acquire_lock(path)
        self.assertEqual(int(path.read_text()),os.getpid())
        with self.assertRaises(DownloadError):
            acquire_lock(path)
        path.unlink()
    def test_whole_cli_fallback_failure_continue_resume(self):
        folder = ROOT/'downloads'/'_season_selftest'/str(time.time_ns())
        url = self.base+'/vodplay/season-1-2.html'
        command = [sys.executable,str(ROOT/'main.py'),url,'--http-only','--download-dir',str(folder),
                   '--request-interval','0','--episode-interval','0','--line-retries','1','--media-wait','0']
        def run(expected):
            p = subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120)
            self.assertEqual(p.returncode,expected,p.stdout.decode('utf-8','replace')+p.stderr.decode('utf-8','replace'))
            return json.loads((folder/'测试动漫 第二季'/'season.json').read_text(encoding='utf-8'))
        first = run(2)
        self.assertEqual(first['counts'],{'discovered':4,'downloaded':3,'skipped':0,'failed':1,'remaining':0,'verified':3})
        self.assertEqual(first['results'][0]['line'],2)
        self.assertEqual(first['results'][2]['status'],'failed')
        self.assertEqual(first['results'][3]['status'],'downloaded')
        self.server.repaired = True
        second = run(0)
        self.assertEqual(second['counts']['skipped'],3)
        self.assertEqual(second['counts']['downloaded'],1)
        third = run(0)
        self.assertEqual(third['counts']['skipped'],4)
        # Exercise genuinely no-argument stdin entry on complete files.
        with patch('builtins.input',return_value=url):
            # Settings are passed through workflow so the production entry still takes only stdin.
            from main import workflow
            def configured(args):
                args.http_only = True
                args.download_dir = str(folder)
                args.request_interval = args.episode_interval = 0
                return workflow(args)
            with patch('main.workflow',side_effect=configured):
                self.assertEqual(main([]),0)
        write = ROOT/'verification'/'season_cli_test.json'
        write.write_text(json.dumps({'first':first['counts'],'resume':second['counts'],'rerun':third['counts']},indent=2),encoding='utf-8')

if __name__=='__main__':
    unittest.main(verbosity=2)
