"""Real FFmpeg + local HTTP integration tests; no requests to the target site."""
from __future__ import annotations
import base64
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from net import Client, DownloadError, cookie_header
from page_parser import parse_page
from media_resolver import resolve_media
from m3u8_download import download_media, verify_file, write_json, binary
from main import safe_name, episode_numbers

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def do_GET(self):
        path = urlsplit(self.path).path
        self.server.hits[path] = self.server.hits.get(path,0)+1
        self.server.cookies[path] = self.headers.get('Cookie','')
        if path=='/redirect':
            self.send_response(302)
            self.send_header('Location',f'http://localhost:{self.server.server_port}/plain/index.m3u8')
            self.end_headers()
            return
        if path=='/flaky/index.m3u8' and self.server.hits[path]==1:
            self.send_response(503)
            self.end_headers()
            return
        if path.startswith('/vodplay/'):
            number = int(path.rsplit('-',1)[1].split('.')[0])
            url = f'http://127.0.0.1:{self.server.server_port}/plain/index.m3u8'
            config = {'encrypt':2,'url':base64.b64encode(url.encode()).decode(),
                      'from':'test','vod_data':{'vod_name':'本地验证动漫'}}
            links = ''.join(f'<a href="/vodplay/demo-1-{i}.html">第{i}集</a>' for i in range(1,4))
            content = ('<h1>本地验证动漫</h1><h3>测试线路</h3><ul class="playlist">'+links+
                       '</ul><script>var player_aaaa = '+json.dumps(config)+'; var next = 1;</script>').encode()
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(content)
            return
        file = self.server.folder/path.lstrip('/')
        if path=='/range-only.mp4' and (self.headers.get('Referer') or not self.headers.get('Range')):
            self.send_response(403)
            self.end_headers()
            return
        if not file.is_file():
            self.send_response(404)
            self.end_headers()
            return
        data = file.read_bytes()
        if self.headers.get('Range'):
            first,last_text = self.headers['Range'][6:].split('-')
            first = int(first)
            last = min(int(last_text) if last_text else len(data)-1,len(data)-1)
            self.send_response(206)
            self.send_header('Content-Range',f'bytes {first}-{last}/{len(data)}')
            data = data[first:last+1]
        else:
            self.send_response(200)
        self.send_header('Content-Type','application/vnd.apple.mpegurl' if file.suffix=='.m3u8' else 'application/octet-stream')
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)

class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = ROOT/'verification'/'fixtures'
        cls.folder.mkdir(parents=True,exist_ok=True)
        ffmpeg = binary('ffmpeg')
        def generate(name,extra=None,audio=True,video=True):
            folder = cls.folder/name
            folder.mkdir(exist_ok=True)
            args = [ffmpeg,'-v','error','-nostdin','-y','-f','lavfi','-i','testsrc=size=160x90:rate=25',
                    '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','8']
            if video:
                args += ['-map','0:v','-c:v','libx264','-pix_fmt','yuv420p','-g','50','-sc_threshold','0']
            if audio:
                args += ['-map','1:a','-c:a','aac']
            args += ['-hls_time','2','-hls_playlist_type','vod']+(extra or [])+['index.m3u8']
            subprocess.run(args,cwd=folder,check=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=60)
        generate('plain')
        subprocess.run([ffmpeg,'-v','error','-nostdin','-y','-i',str(cls.folder/'plain'/'index.m3u8'),'-c','copy',
                        str(cls.folder/'range-only.mp4')],check=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=60)
        generate('fmp4',['-hls_segment_type','fmp4'])
        generate('video',audio=False)
        generate('audio',video=False)
        aes = cls.folder/'aes'
        aes.mkdir(exist_ok=True)
        (aes/'key.key').write_bytes(bytes(range(16)))
        (aes/'keyinfo').write_text('key.key\n'+str((aes/'key.key').resolve())+'\n',encoding='utf-8')
        generate('aes',['-hls_key_info_file',str(aes/'keyinfo')])
        # A second key proves key rotation rather than a single-key special case.
        aes2 = cls.folder/'aes2'
        aes2.mkdir(exist_ok=True)
        (aes2/'key.key').write_bytes(bytes(range(16,32)))
        (aes2/'keyinfo').write_text('key.key\n'+str((aes2/'key.key').resolve())+'\n',encoding='utf-8')
        generate('aes2',['-hls_key_info_file',str(aes2/'keyinfo')])
        first = (aes/'index.m3u8').read_text().splitlines()
        second = (aes2/'index.m3u8').read_text().splitlines()
        first_key = next(l for l in first if l.startswith('#EXT-X-KEY')).replace('key.key','aes/key.key')
        second_key = next(l for l in second if l.startswith('#EXT-X-KEY')).replace('key.key','aes2/key.key')
        rotation = ['#EXTM3U','#EXT-X-VERSION:3','#EXT-X-TARGETDURATION:2','#EXT-X-MEDIA-SEQUENCE:0',first_key,
                    '#EXTINF:2.0,','aes/index0.ts','#EXTINF:2.0,','aes/index1.ts','#EXT-X-DISCONTINUITY',second_key,
                    '#EXTINF:2.0,','aes2/index2.ts','#EXTINF:2.0,','aes2/index3.ts','#EXT-X-ENDLIST']
        (cls.folder/'rotation.m3u8').write_text('\n'.join(rotation))
        master = '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="test",DEFAULT=YES,URI="audio/index.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=100000,AUDIO="a"\nvideo/index.m3u8\n'
        (cls.folder/'master.m3u8').write_text(master)
        p = (cls.folder/'plain'/'index.m3u8').read_text()
        (cls.folder/'flaky').mkdir(exist_ok=True)
        (cls.folder/'flaky'/'index.m3u8').write_text(p.replace('index','../plain/index'))
        (cls.folder/'html.m3u8').write_text('<html>Forbidden</html>')
        (cls.folder/'live.m3u8').write_text(p.replace('#EXT-X-ENDLIST','').replace('index','plain/index'))
        (cls.folder/'drm.m3u8').write_text(p.replace('#EXT-X-VERSION:3','#EXT-X-VERSION:3\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key"').replace('index','plain/index'))
        (cls.folder/'range').mkdir(exist_ok=True)
        segments = [line for line in p.splitlines() if line and not line.startswith('#')]
        combined = b''.join((cls.folder/'plain'/s).read_bytes() for s in segments)
        (cls.folder/'range'/'all.ts').write_bytes(combined)
        offset,idx = 0,0
        ranges = []
        for line in p.splitlines():
            if line and not line.startswith('#'):
                length = (cls.folder/'plain'/line).stat().st_size
                ranges += [f'#EXT-X-BYTERANGE:{length}@{offset}' if idx==0 else f'#EXT-X-BYTERANGE:{length}','all.ts']
                offset += length
                idx += 1
            else:
                ranges.append(line)
        (cls.folder/'range'/'index.m3u8').write_text('\n'.join(ranges))
        discontinuous = p.replace('index1.ts','#EXT-X-DISCONTINUITY\nplain/index1.ts').replace('index0.ts','plain/index0.ts').replace('index2.ts','plain/index2.ts').replace('index3.ts','plain/index3.ts')
        (cls.folder/'discontinuity.m3u8').write_text(discontinuous)
        cls.server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        cls.server.folder,cls.server.hits,cls.server.cookies = cls.folder,{},{}
        cls.thread = threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'
        cls.client = Client(interval=0,retries=2,timeout=5)
        cls.results = []

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.server.shutdown()
        cls.server.server_close()
        write_json(ROOT/'verification'/'local_media_results.json',cls.results)

    def media(self,path):
        return {'type':'hls','url':self.base+'/'+path,'referer':self.base+'/page'}
    def output(self,name):
        return ROOT/'downloads'/'_selftest'/name

    def check_download(self,path,name):
        result = download_media(self.media(path),self.output(name),self.client,force=True)
        self.assertEqual(result['status'],'downloaded')
        self.assertAlmostEqual(result['verification']['duration'],8,delta=.3)
        self.assertEqual({s['type'] for s in result['verification']['streams']},{'audio','video'})
        self.results.append({'fixture':path,**result})

    def test_01_plain(self):
        self.check_download('plain/index.m3u8','plain.mp4')
    def test_02_aes(self):
        self.check_download('aes/index.m3u8','aes.mp4')
    def test_03_fmp4(self):
        self.check_download('fmp4/index.m3u8','fmp4.mp4')
    def test_04_audio_master(self):
        self.check_download('master.m3u8','master.mp4')
    def test_05_byterange(self):
        self.check_download('range/index.m3u8','range.mp4')
    def test_06_discontinuity(self):
        self.check_download('discontinuity.m3u8','discontinuity.mp4')
    def test_07_errors(self):
        for path in ('html.m3u8','live.m3u8','drm.m3u8'):
            out = self.output(path+'.mp4')
            with self.assertRaises(DownloadError):
                download_media(self.media(path),out,self.client)
            self.assertFalse(out.exists())
            self.assertTrue(out.with_name(out.name+'.failed.json').exists())
    def test_08_skip_and_repair(self):
        out = self.output('plain.mp4')
        self.assertEqual(download_media(self.media('plain/index.m3u8'),out,self.client)['status'],'skipped')
        out.write_bytes(b'broken file')
        self.assertEqual(download_media(self.media('plain/index.m3u8'),out,self.client)['status'],'downloaded')
    def test_09_retry(self):
        self.check_download('flaky/index.m3u8','flaky.mp4')
        self.assertGreaterEqual(self.server.hits['/flaky/index.m3u8'],2)
    def test_10_cookie_redirect(self):
        client = Client(cookies=[{'name':'secret','value':'private','domain':'127.0.0.1','path':'/','secure':False}],interval=0)
        try:
            client.get(self.base+'/redirect')
            self.assertEqual(self.server.cookies['/redirect'],'secret=private')
            self.assertEqual(self.server.cookies['/plain/index.m3u8'],'')
        finally:
            client.close()
        cookies = [{'name':'a','value':'b','domain':'example.org','secure':True,'path':'/auth'}]
        self.assertEqual(cookie_header(cookies,'https://example.org/auth/x'),'a=b')
        for url in ('https://sub.example.org/auth','https://example.org/authbad','http://example.org/auth'):
            self.assertEqual(cookie_header(cookies,url),'')
    def test_11_nested_player(self):
        page = parse_page(self.client.get(self.base+'/vodplay/demo-1-1.html').text,self.base+'/vodplay/demo-1-1.html')
        self.assertEqual(len(page['lines'][0]['episodes']),3)
        self.assertTrue(page['players'][0]['decoded_url'].endswith('.m3u8'))
        self.assertEqual(safe_name('CON'),'_CON')
        self.assertEqual(episode_numbers('1,3-5'),{1,3,4,5})
    def test_12_cli_single_then_batch(self):
        base = [sys.executable,str(ROOT/'main.py'),'download','--url',self.base+'/vodplay/demo-1-1.html',
                '--http-only','--download-dir',str(ROOT/'downloads'/'_cli_selftest'),'--episode-interval','0','--request-interval','0']
        for episodes in ('1','1-3','1-3'):
            p = subprocess.run(base+['--episodes',episodes],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120)
            self.assertEqual(p.returncode,0,p.stdout.decode('utf-8','replace')+p.stderr.decode('utf-8','replace'))
        report = json.loads((ROOT/'downloads'/'_cli_selftest'/'last_run.json').read_text(encoding='utf-8'))
        self.assertEqual([r['status'] for r in report['results']],['skipped']*3)
    def test_13_key_rotation(self):
        self.check_download('rotation.m3u8','rotation.mp4')
    def test_14_corrupt_resource_recovery(self):
        folder = self.folder/'corrupt'
        folder.mkdir(exist_ok=True)
        playlist = (self.folder/'plain'/'index.m3u8').read_text().replace('index1.ts','../plain/index1.ts').replace('index2.ts','../plain/index2.ts').replace('index3.ts','../plain/index3.ts')
        (folder/'index.m3u8').write_text(playlist)
        (folder/'index0.ts').write_bytes(b'bad binary data')
        out = self.output('corrupt.mp4')
        out.unlink(missing_ok=True)
        with self.assertRaises(DownloadError):
            download_media(self.media('corrupt/index.m3u8'),out,self.client,force=True)
        self.assertFalse(out.exists())
        (folder/'index0.ts').write_bytes((self.folder/'plain'/'index0.ts').read_bytes())
        result = download_media(self.media('corrupt/index.m3u8'),out,self.client)
        self.assertEqual(result['status'],'downloaded')
        self.assertAlmostEqual(result['verification']['duration'],8,delta=.3)
    def test_15_range_only_mp4(self):
        base = self.base
        class BrowserStub:
            def media_candidates(self):
                return [{'url':base+'/range-only.mp4','referer':base+'/page'}]
            def cookies(self):
                return []
        page = {'url':self.base+'/page','players':[]}
        media = resolve_media(page,self.client,BrowserStub(),wait=0)
        self.assertEqual(media['type'],'mp4')
        self.assertEqual(media['referer'],None)
        result = download_media(media,self.output('range-only.mp4'),self.client,force=True)
        self.assertAlmostEqual(result['verification']['duration'],8,delta=.3)
    def test_16_line_ids_not_display_order(self):
        html = '<h1>Test</h1><div class="module-tab-item active"><span>A</span><small>1</small></div><a class="module-tab-item" href="/vodplay/demo-3-1.html"><span>C</span><small>1</small></a><a class="module-tab-item" href="/vodplay/demo-2-1.html"><span>B</span><small>1</small></a><a href="/vodplay/demo-1-1.html">第1集 Test</a>'
        html += '<div class="module-play-list">'+''.join(f'<a href="/vodplay/demo-{i}-1.html">第01集</a>' for i in (1,3,2))+'</div>'
        page = parse_page(html,self.base+'/vodplay/demo-1-1.html')
        self.assertEqual([l['name'] for l in page['lines']],['A','B','C'])
        self.assertEqual(page['lines'][0]['episodes'][0]['name'],'第01集')
    def test_17_highest_available_quality(self):
        master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000,RESOLUTION=1920x1080\nmissing.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=1280x720\nplain/index.m3u8\n'
        (self.folder/'quality.m3u8').write_text(master)
        self.check_download('quality.m3u8','quality.mp4')

if __name__=='__main__':
    unittest.main(verbosity=2)
