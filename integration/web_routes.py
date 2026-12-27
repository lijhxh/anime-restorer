"""Session-protected routes installed on the existing local FastAPI app."""
from typing import Literal
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from restore.naming import output_stem

class RunInput(BaseModel):
    url: str = Field(default='',max_length=4000)
    stage: Literal['download','restore','concat','all'] = 'download'
    resolution: Literal['original','1080p','1440p','4k','custom'] = '4k'
    custom_edge: int | None = Field(default=None,ge=64,le=8192)
    mode: Literal['balanced','detailed','game'] = 'balanced'
    concat_source: Literal['auto','original','restored'] = 'auto'
    skip_restore: bool = False
    output_name: str | None = Field(default=None,max_length=120)
    download_dir: str | None = Field(default=None,max_length=2000)
    concat_dir: str | None = Field(default=None,max_length=2000)

    @model_validator(mode='after')
    def validate_settings(self):
        if self.resolution=='custom' and self.custom_edge is None:
            raise ValueError('自定义分辨率需要目标长边')
        if self.output_name:
            output_stem(self.output_name)
        return self

def install_routes(app, manager, analyze):
    @app.get('/api/pipeline/jobs')
    def jobs():
        return manager.list()

    @app.get('/api/pipeline/jobs/{job_id}')
    def detail(job_id: str):
        return manager.detail(job_id)

    @app.post('/api/pipeline/jobs')
    def create(body: RunInput, request: Request):
        return manager.submit(body.model_dump(),str(request.base_url).rstrip('/'))

    @app.post('/api/pipeline/jobs/{job_id}/run')
    def run(job_id: str, body: RunInput, request: Request):
        return manager.submit(body.model_dump(),str(request.base_url).rstrip('/'),job_id)

    @app.post('/api/pipeline/jobs/{job_id}/pause')
    def pause(job_id: str):
        return manager.pause(job_id)

    @app.post('/api/pipeline/jobs/{job_id}/resume')
    def resume(job_id: str, request: Request):
        with manager.mutex:
            params=manager.get(job_id)['params'].copy()
        return manager.submit(params,str(request.base_url).rstrip('/'),job_id)

    @app.post('/api/pipeline/jobs/{job_id}/import')
    def import_downloads(job_id: str):
        job = manager.detail(job_id)
        paths = [row['path'] for row in job['results'] if row['stage']=='download']
        if not paths:
            raise ValueError('尚无已验证的下载文件')
        media, errors = [], []
        for index in range(0,len(paths),100):
            batch=analyze(paths[index:index+100])
            media.extend(batch['media'])
            errors.extend(batch['errors'])
        return {'media':media,'errors':errors}

    @app.get('/api/pipeline/jobs/{job_id}/result')
    def result(job_id: str):
        rows = [row for row in manager.detail(job_id)['results'] if row['stage']=='concat']
        if not rows:
            raise HTTPException(404,'正式拼接成品尚未生成或文件已移动')
        from pathlib import Path
        path=Path(rows[0]['path'])
        return FileResponse(path,filename=path.name)
