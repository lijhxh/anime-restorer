import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from .config import DATA, ROOT, init_dirs

def relocate_internal_paths(store):
    """Keep project-contained media/results usable when the project folder moves."""
    location = DATA / 'location.json'
    previous = json.loads(location.read_text(encoding='utf-8'))['root'] if location.exists() else str(ROOT)
    old_root = Path(previous)
    def convert(value):
        if isinstance(value, dict):
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        if isinstance(value, str) and (value == previous or value.startswith(previous + '\\') or value.startswith(previous + '/')):
            return str(ROOT / Path(value).relative_to(old_root))
        return value
    if old_root != ROOT:
        for task in store.list():
            task = convert(task)
            store.update(task.pop('id'), **task)
        for path in (DATA / 'media').glob('*.json'):
            metadata = convert(json.loads(path.read_text(encoding='utf-8')))
            path.write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
    pending = location.with_suffix('.tmp')
    pending.write_text(json.dumps({'root': str(ROOT)}, ensure_ascii=False), encoding='utf-8')
    pending.replace(location)

class Store:
    def __init__(self, path=None):
        init_dirs()
        self.path = path or DATA / 'tasks.sqlite3'
        self.lock = threading.RLock()
        with self.connect() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, created REAL, state TEXT, body TEXT)')
            conn.execute('PRAGMA journal_mode=WAL')

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def add(self, body):
        task = {**body, 'id': uuid.uuid4().hex, 'created': time.time(), 'state': 'queued',
                'progress': 0, 'frames_done': 0, 'segments': [], 'message': '等待处理', 'output': None,
                'rate': None, 'eta': None, 'active_seconds': 0}
        with self.lock, self.connect() as conn:
            conn.execute('INSERT INTO tasks VALUES (?, ?, ?, ?)',
                         (task['id'], task['created'], task['state'], json.dumps(task, ensure_ascii=False)))
        return task

    def get(self, task_id):
        with self.connect() as conn:
            row = conn.execute('SELECT body FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            raise KeyError('任务不存在')
        return json.loads(row[0])

    def list(self):
        with self.connect() as conn:
            rows = conn.execute('SELECT body FROM tasks ORDER BY created DESC').fetchall()
        return [json.loads(row[0]) for row in rows]

    def update(self, task_id, **fields):
        with self.lock, self.connect() as conn:
            row = conn.execute('SELECT body FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not row:
                raise KeyError('任务不存在')
            task = json.loads(row[0])
            task.update(fields)
            conn.execute('UPDATE tasks SET state=?,body=? WHERE id=?',
                         (task['state'], json.dumps(task, ensure_ascii=False), task_id))
        return task

    def remove(self, task_id):
        with self.lock, self.connect() as conn:
            cursor = conn.execute('DELETE FROM tasks WHERE id=?', (task_id,))
            deleted = cursor.rowcount
        if not deleted:
            raise KeyError('任务不存在')
        return {'id': task_id, 'state': 'removed', 'message': '任务记录已移除'}

    def recover(self):
        for task in self.list():
            if task['state'] in ('running', 'pausing', 'cancelling'):
                self.update(task['id'], state='paused', message='上次运行已中断，可继续未完成分段。', rate=None, eta=None)
