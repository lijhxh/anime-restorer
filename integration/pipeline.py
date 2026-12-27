from __future__ import annotations
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from .common import ROOT, PipelineError, digest, fingerprint, key, lock, read_json, run_process, safe_name, write_json
from .service import Service

VIDEO_SUFFIXES={'.mp4','.mkv','.mov','.avi','.webm','.m4v'}

def episode_number(path):
    name=Path(path).stem
    if re.search(r'OVA|OAD|特别篇|剧场版|预告|\bSP\b',name,re.I):
        raise PipelineError('本地目录含特别篇，请单独建立有明确集号的目录：'+name)
    match=(re.search(r'第\s*(\d+)\s*[集话話]',name) or re.match(r'(?:EP|E)?(\d+)(?:\D|$)',name,re.I))
    if not match or not 0<int(match.group(1))<=10000:
        raise PipelineError('无法确定真实集数，请将文件命名为 001.mp4 或 第1集.mkv：'+name)
    return int(match.group(1))

def source_key(url=None,local=None):
    if local:
        return key({'local':str(Path(local).resolve())})[:20]
    parsed=urlsplit(url)
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password:
        raise PipelineError('只接受不含登录信息的 HTTP(S) 播放页网址')
    match=re.search(r'/vod(?:play|detail)/([^/]+?)(?:-\d+-\d+)?\.html',parsed.path)
    return key({'origin':parsed.netloc.lower(),'catalog':match.group(1) if match else url})[:20]

class Pipeline:
    def __init__(self,config,manifest_path):
        self.config=config
        self.path=Path(manifest_path).resolve()
        self.folder=self.path.parent
        self.folder.mkdir(parents=True,exist_ok=True)
        self.state=read_json(self.path) if self.path.exists() else {'version':1,'episodes':{},'operations':{},'warnings':[]}
        self.service=None
        self.doctor_info=None

    def save(self):
        self.state['updated_at']=time.strftime('%Y-%m-%dT%H:%M:%S%z')
        write_json(self.path,self.state)

    def backend(self,action,**params):
        exchange=self.folder/'exchange'
        exchange.mkdir(exist_ok=True)
        token=uuid.uuid4().hex
        request,result=exchange/(token+'.request.json'),exchange/(token+'.result.json')
        write_json(request,{'action':action,**params})
        env={'ANIME_ENGINE':self.config['engine_path'],'ANIME_MODELS':self.config['models_path']}
        if self.config.get('ffmpeg'):
            env['ANIME_FFMPEG']=self.config['ffmpeg']
        if self.config.get('ffprobe'):
            env['ANIME_FFPROBE']=self.config['ffprobe']
        try:
            code=run_process([self.config['restore_python'],ROOT/'integration/media_backend.py',
                              '--request',request,'--result',result],ROOT,self.folder/'pipeline.log',env)
            payload=read_json(result) if result.exists() else {'ok':False,'error':f'媒体子进程退出 {code}'}
            if code or not payload['ok']:
                raise PipelineError(payload.get('error',f'媒体子进程退出 {code}'))
            return payload['result']
        finally:
            request.unlink(missing_ok=True)
            result.unlink(missing_ok=True)

    def doctor(self):
        if self.doctor_info is None:
            self.doctor_info=self.backend('doctor')
        return self.doctor_info

    def api(self):
        if self.service is None:
            self.service=Service(self.config).ready()
        return self.service

    def source(self,url=None,local=None):
        identity={'type':'local' if local else 'url','value':str(Path(local).resolve()) if local else url}
        old=self.state.get('source')
        if old and source_key(old['value'] if old['type']=='url' else None,old['value'] if old['type']=='local' else None)!=source_key(url,local):
            raise PipelineError('任务清单属于其他条目或本地目录，拒绝混入不同动漫')
        self.state['source']=identity
        self.save()

    def verify_input(self,row,path):
        current=fingerprint(path)
        info=self.backend('verify',path=str(path),expected={})
        old=row.get('download',{})
        if old.get('fingerprint')!=current:
            row['restore']={'state':'pending','reason':'输入变化，旧修复结果不再复用'}
        row['download']={'state':'verified','path':str(path),'fingerprint':current,'info':info}
        self.save()

    def local(self,folder):
        folder=Path(folder).resolve()
        if not folder.is_dir():
            raise PipelineError('--local 必须为包含分集视频的目录')
        files=sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES)
        mapping={}
        for path in files:
            number=episode_number(path)
            if number in mapping:
                raise PipelineError(f'第 {number} 集有重复文件，拒绝猜测：{mapping[number].name}、{path.name}')
            mapping[number]=path
        if not mapping:
            raise PipelineError('本地目录没有视频文件')
        expected=sorted(set(mapping) | set(self.state.get('expected_episodes',[])))
        configured=self.config.get('expected_episodes')
        if configured:
            expected=sorted(set(configured))
        else:
            # Gaps in local numbering must never be advertised as a complete season.
            expected=list(range(min(expected),max(expected)+1))
        self.state.update(title=folder.name,scope='本地目录（不代表站点整季）',expected_episodes=expected)
        for number in expected:
            row=self.state['episodes'].setdefault(str(number),{'number':number,'sources':[]})
            path=mapping.get(number)
            try:
                if not path:
                    raise PipelineError('本地缺少这一集')
                print(f'[输入校验] 第 {number:03d} 集 · {path}',flush=True)
                self.verify_input(row,path)
            except (PipelineError,OSError) as exc:
                row['download']={'state':'failed','reason':str(exc)}
                self.save()
                print(f'[单集失败] 第 {number:03d} 集：{exc}',flush=True)
        self.save()

    def download(self,url):
        crawler_dir=self.folder/'crawler'
        crawler_dir.mkdir(exist_ok=True)
        report,plan,request=[crawler_dir/name for name in ('report.json','plan.json','request.json')]
        # Never adopt a previous run's report if the child fails before discovery.
        report.unlink(missing_ok=True)
        plan.unlink(missing_ok=True)
        write_json(request,{'project':self.config['crawler_project'],'url':url,
                            'download_dir':self.config['download_dir'],'report':str(report),'plan':str(plan),
                            'subtitle_policy':self.config['subtitle_policy'],
                            'allow_stream_loss':self.config.get('allow_stream_loss',False),
                            'options':{**self.config.get('crawler',{}),
                                       **{k:self.config[k] for k in ('ffmpeg','ffprobe') if self.config.get(k)}}})
        self.state['download_stage']={'state':'running','url':url}
        self.save()
        code=None
        interrupted=False
        try:
            with lock(ROOT/'data/pipeline/crawler-session.lock'):
                code=run_process([self.config['crawler_python'],ROOT/'integration/crawler_bridge.py','--request',request],
                                 self.config['crawler_project'],self.folder/'crawler.log')
        except KeyboardInterrupt:
            interrupted=True
        finally:
            if plan.exists():
                found=read_json(plan)
                self.state.update(title=found['title'],scope=found.get('season','当前条目'),
                                  expected_episodes=[t['number'] for t in found['tasks']],
                                  catalog_id=found['catalog_id'],excluded=found['excluded'])
                self.state['warnings']=list(dict.fromkeys(self.state['warnings']+found.get('warnings',[])))
                rows={r['episode']:r for r in read_json(report).get('results',[])} if report.exists() else {}
                for task in found['tasks']:
                    number=task['number']
                    row=self.state['episodes'].setdefault(str(number),{'number':number})
                    row['sources']=task['candidates']
                    original=rows.get(number,{})
                    row['download_attempts']=original.get('attempts',[])
                    if interrupted:
                        row['download']={'state':'pending_validation','path':original.get('path'),
                                         'reason':'命令中断；保留下载报告，下次重新校验后才能修复'}
                        self.save()
                        continue
                    try:
                        if original.get('status') not in ('downloaded','skipped'):
                            raise PipelineError(original.get('reason','下载未完成；重跑会继续'))
                        self.verify_input(row,Path(original['path']))
                        receipt=read_json(Path(original['path']).with_name(Path(original['path']).name+'.verified.json'))
                        row['download']['source_receipt']=receipt
                    except (PipelineError,OSError,ValueError) as exc:
                        row['download']={'state':'failed','reason':str(exc)}
                    self.save()
            self.state['download_stage']={'state':'interrupted' if interrupted else 'verified' if code==0 else 'incomplete','exit_code':code}
            self.save()
        if interrupted:
            raise KeyboardInterrupt
        if not plan.exists():
            raise PipelineError(f'爬虫未能发现动漫；退出码 {code}，日志 {self.folder / "crawler.log"}')
        return code

    def expected(self):
        return sorted(self.state.get('expected_episodes',[]))

    def cached(self,operation_key,params):
        operation=self.state['operations'].get(operation_key)
        if not operation or operation.get('state') not in ('verified','publishing') or operation.get('params')!=params:
            return None
        path=Path(operation['path'])
        if not path.is_file() or digest(path)!=operation['sha256']:
            return None
        info=self.backend('verify',path=str(path),expected=operation['expected'],
                          boundaries=operation.get('boundaries',[]),full_decode=self.config['validation'].get('full_decode',False))
        operation['state']='verified'
        operation['info']=info
        self.save()
        print('[复用] 已重新校验且参数一致：'+str(path),flush=True)
        return operation

    def clean_queue_cache(self,operation_key):
        if not self.config.get('cleanup_completed_cache',True):
            return
        record=self.state.get('queue_tasks',{}).get(operation_key)
        if record and record['state']=='completed' and not record.get('cache_cleaned'):
            try:
                self.api().call('/api/tasks/'+record['id']+'/clean',{})
                record['cache_cleaned']=True
            except (PipelineError,OSError) as exc:
                record['cache_cleanup_error']=str(exc)
                print('[缓存说明] 成品已验证，但临时缓存清理失败：'+str(exc),flush=True)
            self.save()

    def queue(self,operation_key,payload,kind):
        work=self.folder/'queue'/operation_key
        work.mkdir(parents=True,exist_ok=True)
        name='pipeline-'+operation_key[:20]
        api=self.api()
        task=api.find(work,name)
        if not task:
            if kind=='restore':
                media=api.call('/api/media/analyze',{'paths':[payload.pop('path')]})
                if media['errors']:
                    raise PipelineError(str(media['errors']))
                media_id=media['media'][0]['id']
                body={**payload,'media_ids':[media_id],'output_dir':str(work),'output_names':{media_id:name},'preview':False}
                task=api.call('/api/tasks',body)[0]
            else:
                paths=payload.pop('paths')
                media=[]
                for start in range(0,len(paths),100):
                    imported=api.call('/api/media/analyze',{'paths':paths[start:start+100]})
                    if imported['errors']:
                        raise PipelineError(str(imported['errors']))
                    media.extend(imported['media'])
                task=api.call('/api/concat',{**payload,'clips':[{'media_id':m['id']} for m in media],
                                           'output_dir':str(work),'output_name':name})
        if kind=='restore' and task.get('engine_signature')!=self.doctor()['engine_signatures'][payload['mode']]:
            raise PipelineError('服务使用的模型与配置不同，拒绝误用任务')
        def save(current):
            self.state.setdefault('queue_tasks',{})[operation_key]={'id':current['id'],'kind':kind,'state':current['state'],
                                                                 'message':current['message'],'output':current.get('output'),
                                                                 'encoder':current.get('encoder'),'target':current.get('target')}
            self.save()
        save(task)
        if task['state'] in ('paused','failed','cancelled'):
            api.call('/api/tasks/'+task['id']+'/resume',{})
        return api.wait(task['id'],save)

    def publish(self,operation_key,params,temp,desired,expected,boundaries=None):
        info=self.backend('verify',path=str(temp),expected=expected,boundaries=boundaries or [],
                          full_decode=self.config['validation'].get('full_decode',False))
        desired=Path(desired)
        desired.parent.mkdir(parents=True,exist_ok=True)
        checksum=digest(temp)
        inputs=list(params.get('inputs',[]))
        inputs += [params[k] for k in ('input','normalization_input') if k in params]
        for source in inputs:
            if fingerprint(source['path'])!=source:
                raise PipelineError('处理期间输入发生变化，拒绝发布本次成品：'+source['path'])
        for number in range(1,10001):
            candidate=desired if number==1 else desired.with_name(f'{desired.stem} ({number}){desired.suffix}')
            if candidate.exists():
                continue
            record={'state':'publishing','params':params,'path':str(candidate),'sha256':checksum,
                    'expected':expected,'boundaries':boundaries or [],'info':info}
            self.state['operations'][operation_key]=record
            self.save()  # Journal the destination before publishing, to recover the rename window.
            try:
                if os.name=='nt':
                    os.rename(temp,candidate)
                else:
                    os.link(temp,candidate)
                    Path(temp).unlink()
            except FileExistsError:
                continue
            record.update(state='verified',info={**info,'path':str(candidate),'name':candidate.name})
            self.save()
            return record
        raise PipelineError('同名文件过多')

    def params(self,settings):
        env=self.doctor()
        return {'settings':settings,'subtitle_policy':self.config['subtitle_policy'],
                'processing_revision':env['processing_revision'],
                'ffmpeg_signature':env.get('ffmpeg_signature'),'adapter_revision':key({p.name:digest(p) for p in (ROOT/'integration').glob('*.py')})}

    def subtitle_preflight(self,infos):
        if self.config['subtitle_policy']=='drop':
            if any(i['subtitles'] for i in infos):
                warning='用户配置 subtitle_policy=drop；成品不保留软字幕，原片保留'
                self.state['warnings']=list(dict.fromkeys(self.state['warnings']+[warning]))
                print('[字幕说明]',warning,flush=True)
            return
        signatures=[]
        attachments=[]
        for info in infos:
            signatures.append([(s['codec_name'],s.get('tags',{}).get('language','und'),s.get('extradata_hash')) for s in info['subtitles']])
            attachments.append([(s.get('codec_name'),s.get('tags',{}),s.get('extradata_hash')) for s in info['attachments']])
        if len({key(s) for s in signatures})>1:
            raise PipelineError('各集字幕数量、语言、编码或样式不同，无法可靠拼接全部字幕；默认停止，可统一字幕后重跑或显式 subtitle_policy=drop')
        if len({key(a) for a in attachments})>1:
            raise PipelineError('各集字体/附件不同，无法证明完整保留；默认停止，请统一附件后重跑')

    def restore(self):
        settings=dict(self.config['restore'])
        params=self.params(settings)
        params['engine_signature']=self.doctor()['engine_signatures'][settings['mode']]
        self.state['restoration_requested']=True
        self.save()
        for index,number in enumerate(self.expected(),1):
            row=self.state['episodes'][str(number)]
            original=row.get('download',{})
            try:
                if original.get('state')!='verified':
                    raise PipelineError('下载/输入未验证，不进入修复')
                if fingerprint(original['path'])!=original['fingerprint']:
                    self.verify_input(row,Path(original['path']))
                    original=row['download']
                info=original['info']
                op_params={**params,'input':original['fingerprint']}
                operation_key=key({'stage':'restore',**op_params})
                print(f'[修复 {index}/{len(self.expected())}] 第 {number:03d} 集',flush=True)
                result=self.cached(operation_key,op_params)
                if not result:
                    row['restore']={'state':'running','params':op_params,'operation_key':operation_key}
                    self.save()
                    task=self.queue(operation_key,{'path':info['path'],**settings},'restore')
                    work=Path(task['output']).parent
                    extension='mkv' if info['attachments'] or self.config['subtitle_policy']=='preserve' and any(s['codec_name']!='mov_text' for s in info['subtitles']) else 'mp4'
                    temp_dir=Path(self.config['restored_dir'])/safe_name(self.state['title'])
                    temp_dir.mkdir(parents=True,exist_ok=True)
                    temp=temp_dir/('.'+operation_key+'.partial.'+extension)
                    processed=self.backend('inspect',path=task['output'])
                    target=task['target']
                    expected={'target':target,'duration':info['duration'],
                              'tolerance':max(.15,2/float(__import__('fractions').Fraction(info['fps']))),
                              'audio':len(info['audio']),'audio_metadata':info['audio'],
                              'subtitles':len(info['subtitles']) if self.config['subtitle_policy']=='preserve' else 0,
                              'attachments':len(info['attachments'])}
                    self.backend('mux',info=info,processed=task['output'],output=str(temp),
                                 subtitle_policy=self.config['subtitle_policy'],duration=processed['duration'])
                    result=self.publish(operation_key,op_params,temp,temp_dir/f'{number:03d}_修复.{extension}',expected)
                row['restore']={**result,'operation_key':operation_key}
                self.save()
                self.clean_queue_cache(operation_key)
            except (PipelineError,OSError,ValueError) as exc:
                row['restore']={'state':'failed','params':params,'reason':str(exc)}
                self.save()
                print(f'[单集失败] 第 {number:03d} 集修复：{exc}',flush=True)

    def selected(self,source,allow_incomplete=False):
        if source=='auto':
            source='restored' if self.state.get('restoration_requested') else 'original'
        field='restore' if source=='restored' else 'download'
        infos=[]
        missing=[]
        for number in self.expected():
            row=self.state['episodes'][str(number)]
            record=row.get(field,{})
            try:
                if record.get('state')!='verified':
                    raise PipelineError(record.get('reason','未完成'))
                current=fingerprint(record['path'])
                if field=='restore':
                    params=self.params(self.config['restore'])
                    params['engine_signature']=self.doctor()['engine_signatures'][self.config['restore']['mode']]
                    params['input']=fingerprint(row['download']['path'])
                    if record.get('params')!=params or current['sha256']!=record['sha256']:
                        raise PipelineError('修复参数、模型或输入变化，请先重跑修复阶段')
                elif current!=record['fingerprint']:
                    raise PipelineError('原片变化，请先重新验证输入')
                info=self.backend('verify',path=record['path'],expected=record.get('expected',{}))
                infos.append({**info,'episode':number,'input_fingerprint':current})
            except (PipelineError,OSError) as exc:
                missing.append({'episode':number,'reason':str(exc)})
        self.state['missing_episodes']=missing
        self.save()
        if missing and not allow_incomplete:
            raise PipelineError('存在缺集/失败，默认不拼接：'+', '.join(str(m['episode']) for m in missing))
        if not infos:
            raise PipelineError('没有可拼接的已验证单集')
        return infos,missing

    def concat(self,source='auto',allow_incomplete=False,output_name=None):
        infos,missing=self.selected(source,allow_incomplete)
        self.subtitle_preflight(infos)
        settings=self.config['concat']
        plan=self.backend('plan',clips=infos,fps=settings.get('fps','max'),target=settings.get('target'))
        params=self.params(settings)
        params.update(inputs=[i['input_fingerprint'] for i in infos],episodes=[i['episode'] for i in infos],
                      target=plan['target'],fps=plan['fps'],audio_keys=plan['audio_keys'])
        # Configuration changes and incomplete/full versions cannot share a result.
        params.update(missing=[m['episode'] for m in missing],output_name=output_name)
        operation_key=key({'stage':'concat',**params})
        result=self.cached(operation_key,params)
        if result:
            self.state['concat']={**result,'complete':not missing,'episodes':params['episodes']}
            self.save()
            return result
        self.state['concat']={'state':'running','params':params,'complete':False}
        self.save()
        normalize=(not plan['copy_compatible'] or settings['method']=='encode' or
                   any([i['width'],i['height']]!=plan['target'] or __import__('fractions').Fraction(i['fps'])!=__import__('fractions').Fraction(plan['fps']) for i in infos))
        prepared=[]
        if normalize:
            print(f"[拼接预检] 统一为 {plan['target']}、{plan['fps']} fps、AAC 48kHz 立体声；按语言补齐缺失音轨，画面等比补黑边",flush=True)
        else:
            print('[拼接预检] 音视频格式、音轨布局及时间基准兼容，使用流复制',flush=True)
        for index,info in enumerate(infos,1):
            if not normalize:
                prepared.append(info)
                continue
            norm_params={k:v for k,v in params.items() if k not in ('inputs','episodes','missing','output_name')}
            norm_params['normalization_input']=info['input_fingerprint']
            norm_key=key({'stage':'normalize',**norm_params})
            norm=self.cached(norm_key,norm_params)
            if not norm:
                extension='mkv' if info['attachments'] or self.config['subtitle_policy']=='preserve' and any(s['codec_name']!='mov_text' for s in info['subtitles']) else 'mp4'
                folder=self.folder/'normalized'/norm_key
                folder.mkdir(parents=True,exist_ok=True)
                temp=folder/('clip.partial.'+extension)
                print(f'[统一格式 {index}/{len(infos)}] 第 {info["episode"]:03d} 集',flush=True)
                normalized=self.backend('normalize',info=info,output=str(temp),**plan,
                                        subtitle_policy=self.config['subtitle_policy'],crf=settings.get('crf',18))
                expected={'target':plan['target'],'duration':info['duration'],
                          'tolerance':max(.15,2/float(__import__('fractions').Fraction(plan['fps']))),
                          'audio':len(plan['audio_keys']),'subtitles':len(info['subtitles']) if self.config['subtitle_policy']=='preserve' else 0,
                          'attachments':len(info['attachments'])}
                norm=self.publish(norm_key,norm_params,temp,folder/('clip.'+extension),expected)
            prepared.append(norm['info'])
        # Existing concat API accepts up to 50 clips; build validated groups for larger seasons.
        level=0
        while len(prepared)>50:
            next_level=[]
            for offset in range(0,len(prepared),50):
                chunk=prepared[offset:offset+50]
                if len(chunk)==1:
                    next_level.append(chunk[0])
                else:
                    group_key=key({'parent':operation_key,'level':level,'offset':offset})
                    group_extension='mkv' if chunk[0]['attachments'] or self.config['subtitle_policy']=='preserve' and any(s['codec_name']!='mov_text' for s in chunk[0]['subtitles']) else 'mp4'
                    group=self.join(group_key,params,chunk,self.folder/'groups'/f'{group_key}.{group_extension}')
                    next_level.append(group['info'])
            prepared=next_level
            level+=1
        extension='mkv' if prepared[0]['attachments'] or self.config['subtitle_policy']=='preserve' and any(s['codec_name']!='mov_text' for s in prepared[0]['subtitles']) else 'mp4'
        suffix='_本地分集_拼接' if self.state['source']['type']=='local' else '_全部已上线集数_拼接'
        name=output_name or safe_name(self.state['title'])+suffix
        if Path(name).name!=name or re.search(r'[<>:"/\\|?*\x00-\x1f]',name) or len(name.encode('utf-16-le'))//2>110 or name.endswith((' ','.')) or re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)',name,re.I):
            raise PipelineError('输出文件名无效，请使用不含扩展名的短名称')
        if missing:
            name+='_部分集数'
        result=self.join(operation_key,params,prepared,Path(self.config['concat_dir'])/(name+'.'+extension))
        self.state['concat']={**result,'complete':not missing,'episodes':params['episodes']}
        self.save()
        print('[本次集数全部完成]' if not missing else '[仅部分集数完成，仍有缺集]',flush=True)
        return result

    def join(self,operation_key,params,infos,desired):
        cached=self.cached(operation_key,params)
        if cached:
            return cached
        duration=sum(i['duration'] for i in infos)
        boundaries=[]
        elapsed=0
        for info in infos[:-1]:
            elapsed+=info['duration']
            boundaries.append(elapsed)
        if len(infos)==1:
            processed=infos[0]['path']
        else:
            task=self.queue(operation_key,{'paths':[i['path'] for i in infos],'method':'smart'},'concat')
            processed=task['output']
        desired=Path(desired)
        desired.parent.mkdir(parents=True,exist_ok=True)
        temp=desired.parent/('.'+operation_key+'.partial'+desired.suffix)
        first=infos[0]
        expected={'target':[first['width'],first['height']],'duration':duration,
                  'tolerance':max(.15,2*len(infos)/float(__import__('fractions').Fraction(first['fps']))),
                  'audio':len(first['audio']),'audio_metadata':first['audio'],
                  'subtitles':len(first['subtitles']) if self.config['subtitle_policy']=='preserve' else 0,
                  'attachments':len(first['attachments'])}
        self.backend('mux',info=first,processed=processed,sources=infos,output=str(temp),
                     subtitle_policy=self.config['subtitle_policy'],duration=duration)
        result=self.publish(operation_key,params,temp,desired,expected,boundaries)
        self.clean_queue_cache(operation_key)
        return result

    def summary(self):
        numbers=self.expected()
        counts={field:sum(self.state['episodes'][str(n)].get(field,{}).get('state')=='verified' for n in numbers)
                for field in ('download','restore')}
        print(f"[统计] 发现 {len(numbers)} 集，输入已验证 {counts['download']}，修复已验证 {counts['restore']}",flush=True)
        print('[任务清单] '+str(self.path),flush=True)
        final=self.state.get('concat',{})
        if final.get('state')=='verified':
            print('[成品] '+final['path'],flush=True)
        failed=[{'episode':n,'stage':field,'reason':self.state['episodes'][str(n)].get(field,{}).get('reason')}
                for n in numbers for field in ('download','restore') if self.state['episodes'][str(n)].get(field,{}).get('state')=='failed']
        self.state['counts']={'discovered':len(numbers),**counts,'failed':len(failed)}
        self.state['failures']=failed
        self.save()
        return bool(failed)
