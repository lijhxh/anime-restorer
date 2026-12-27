"""Portable configuration and a real download through the bundled crawler."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from integration.common import PipelineError, load_config
from integration.pipeline import Pipeline
from integration.web_jobs import PipelineJobs


class DistributionTests(unittest.TestCase):
    def test_default_configuration_is_self_contained(self):
        config = load_config(ROOT / 'pipeline.config.example.json')
        self.assertEqual(Path(config['crawler_project']), ROOT / 'crawler')
        self.assertEqual(Path(config['crawler_python']), Path(sys.executable).resolve())
        self.assertEqual(Path(config['restore_python']), Path(sys.executable).resolve())
        self.assertTrue((Path(config['crawler_project']) / 'main.py').is_file())

    def test_missing_explicit_interpreter_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            config = json.loads((ROOT / 'pipeline.config.example.json').read_text(encoding='utf-8'))
            config['crawler_python'] = str(Path(folder) / 'missing-python.exe')
            path.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(PipelineError, '解释器不存在'):
                load_config(path)

    def test_web_downloads_use_the_shipped_example_without_local_config(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            shutil.copytree(ROOT / 'integration', folder / 'integration',
                            ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copy2(ROOT / 'pipeline.config.example.json', folder)
            (folder / 'crawler').mkdir()
            shutil.copy2(ROOT / 'crawler/main.py', folder / 'crawler/main.py')
            # Import the real modules in a relocated, clean checkout, independent
            # of an existing user's optional local configuration.
            code = ("from pathlib import Path; "
                    "from integration.common import load_config; "
                    "from integration.web_jobs import PipelineJobs; "
                    "root=Path.cwd(); manager=PipelineJobs(root/'jobs'); "
                    "assert manager.config_path==root/'pipeline.config.example.json'; "
                    "assert Path(load_config(manager.config_path)['crawler_project'])==root/'crawler'; "
                    "manager.close()")
            subprocess.run([sys.executable, '-c', code], cwd=folder,
                           check=True, capture_output=True, timeout=30)

    def test_real_download_uses_only_bundled_source_and_local_media(self):
        ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
        if not ffmpeg or not ffprobe:
            self.skipTest('FFmpeg and ffprobe are required for the media integration test')
        with tempfile.TemporaryDirectory(prefix='anime restorer ') as folder:
            folder = Path(folder)
            media = folder / 'source.mp4'
            subprocess.run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=c=blue:s=96x64:r=12:d=0.5', '-an', '-c:v',
                            'libx264', '-pix_fmt', 'yuv420p', str(media)],
                           check=True, capture_output=True, timeout=30)
            media_bytes = media.read_bytes()

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_GET(self):
                    if self.path.startswith('/vodplay/'):
                        player = {'url': f'http://127.0.0.1:{self.server.server_port}/media.mp4',
                                  'encrypt': 0, 'id': 'local', 'sid': 1, 'nid': 1}
                        body = ('<h1>Local sample</h1><div class="playlist">'
                                '<a href="/vodplay/local-1-1.html">第1集</a></div>'
                                '<script>var player_aaaa = ' + json.dumps(player) + ';</script>').encode()
                        mime = 'text/html; charset=utf-8'
                    elif self.path == '/media.mp4':
                        body, mime = media_bytes, 'video/mp4'
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                config = load_config(ROOT / 'pipeline.config.example.json')
                config.update(ffmpeg=ffmpeg, ffprobe=ffprobe)
                for field in ('download_dir', 'restored_dir', 'concat_dir', 'state_dir'):
                    config[field] = str(folder / field)
                config['crawler'].update(http_only=True, episode_interval=0, request_interval=0,
                                         media_wait=0, line_retries=1, retries=1)
                pipeline = Pipeline(config, folder / 'manifest.json')
                url = f'http://127.0.0.1:{server.server_port}/vodplay/local-1-1.html'
                pipeline.source(url)
                self.assertEqual(pipeline.download(url), 0)
                self.assertEqual(pipeline.expected(), [1])
                result = pipeline.state['episodes']['1']['download']
                self.assertEqual(result['state'], 'verified')
                # Remuxing changes container bytes; compare decoded frames instead.
                def frame_hashes(path):
                    output = subprocess.run([ffmpeg, '-v', 'error', '-i', str(path),
                                             '-map', '0:v:0', '-f', 'framemd5', '-'],
                                            check=True, capture_output=True, timeout=30).stdout.decode()
                    return [line.rsplit(',', 1)[-1].strip() for line in output.splitlines()
                            if line and not line.startswith('#')]
                expected_frames = frame_hashes(media)
                self.assertEqual(len(expected_frames), 6)
                self.assertEqual(frame_hashes(result['path']), expected_frames)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
