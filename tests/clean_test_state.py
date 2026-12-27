"""Remove only app state created from fixtures inside this project's test-results."""
import json
import shutil
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from restore.store import Store
from restore.config import DATA

def safe_remove(path):
    path=Path(path).resolve()
    if not path.is_relative_to(DATA.resolve()) or path==DATA.resolve():
        raise RuntimeError('Refusing to delete outside project data')
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()

def main():
    store=Store()
    for task in store.list():
        if Path(task['media']['path']).resolve().is_relative_to(ROOT/'test-results'):
            if task['state'] in ('running','pausing','cancelling'):
                raise RuntimeError('A test task is still running')
            safe_remove(DATA/'jobs'/task['id'])
            if task.get('output') and Path(task['output']).is_relative_to(DATA):
                safe_remove(task['output'])
            with store.connect() as conn:
                conn.execute('DELETE FROM tasks WHERE id=?',(task['id'],))
    for path in (DATA/'media').glob('*.json'):
        media=json.loads(path.read_text(encoding='utf-8'))
        if Path(media['path']).resolve().is_relative_to(ROOT/'test-results'):
            safe_remove(path)
            safe_remove(path.with_suffix('.jpg'))
    for db in (ROOT/'test-results').glob('verify-*.sqlite3'):
        for task in Store(db).list():
            safe_remove(DATA/'jobs'/task['id'])
    print('Test fixtures removed from the application queue; reports and outputs retained.')

if __name__=='__main__':
    main()
