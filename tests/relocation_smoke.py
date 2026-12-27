"""Verify the delivered folder, Conda runtime, native picker runtime and API."""
import json
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from restore.config import DATA

previous=json.loads((DATA/'location.json').read_text(encoding='utf-8'))['root']
def rebase(value):
    if isinstance(value,dict): return {k:rebase(v) for k,v in value.items()}
    if isinstance(value,list): return [rebase(v) for v in value]
    if isinstance(value,str) and value.startswith(previous+'\\'): return str(ROOT/Path(value).relative_to(Path(previous)))
    return value

report=ROOT/'test-results/verification.json'
if report.exists():
    report.write_text(json.dumps(rebase(json.loads(report.read_text(encoding='utf-8'))),ensure_ascii=False,indent=2),encoding='utf-8')

from fastapi.testclient import TestClient
from restore.api import app, env
import runpy
runpy.run_path(str(ROOT / 'tests/clean_test_state.py'), run_name='__main__')
assert Path(sys.prefix).name=='anime-restorer',sys.prefix
assert env['ready'],env
assert ROOT.name=='动漫修复',str(ROOT)
assert not (ROOT/'.venv').exists()
assert json.loads((DATA/'location.json').read_text(encoding='utf-8'))['root']==str(ROOT)
with TestClient(app,base_url='http://127.0.0.1') as client:
    assert client.get('/').status_code==200
    assert client.get('/static/app.js').status_code==200
    assert client.get('/api/bootstrap').json()['output_dir']==str(ROOT/'outputs')
    assert client.get('/api/tasks').json()==[]
import tkinter
picker=tkinter.Tk()
picker.withdraw()
picker.update()
picker.destroy()
result={'status':'passed','root':str(ROOT),'conda':sys.prefix,'environment':env,'native_picker_runtime':'passed','empty_delivery_queue':True}
(ROOT/'test-results/relocation-verification.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(result,ensure_ascii=False,indent=2))
