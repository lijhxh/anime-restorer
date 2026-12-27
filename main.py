"""Standard-library CLI for the two existing Windows projects."""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from integration.common import ROOT, PipelineError, load_config, lock, read_json, run_process
from integration.pipeline import Pipeline, source_key

def parser():
    ap=argparse.ArgumentParser(description='输入播放页下载全部已上线集数；显式选择修复、拼接或完整流程')
    ap.add_argument('url',nargs='?',help='动漫播放页网址；无参数时提示粘贴')
    ap.add_argument('--config',default=str(ROOT/'pipeline.config.json'))
    ap.add_argument('--stage',choices=['download','restore','concat','all'],default='download')
    ap.add_argument('--local',help='本地分集目录，文件应有真实集号，例如 001.mp4')
    ap.add_argument('--manifest',help='任务清单路径；也用于恢复已下载的任务')
    ap.add_argument('--resolution',choices=['original','1080p','1440p','4k','custom'])
    ap.add_argument('--custom-edge',type=int)
    ap.add_argument('--mode',choices=['balanced','detailed','game'])
    ap.add_argument('--concat-source',choices=['auto','original','restored'],default='auto')
    ap.add_argument('--skip-restore',action='store_true',help='完整流程直接拼接已验证原片，不进行 AI 修复')
    ap.add_argument('--allow-incomplete',action='store_true',help='显式生成部分集数成品，退出码仍为 2')
    ap.add_argument('--drop-subtitles',action='store_true',help='显式允许输出丢弃软字幕；原片保留')
    ap.add_argument('--allow-stream-loss',action='store_true',help='显式允许原爬虫只保存 HLS 默认音轨、丢弃外部字幕')
    ap.add_argument('--output-name',help='拼接成品名称，不含路径或扩展名')
    ap.add_argument('--status',action='store_true',help='读取任务清单，不提交新任务')
    ap.add_argument('--doctor',action='store_true',help='检查两套解释器、依赖、FFmpeg、模型和 GPU')
    return ap

def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8',line_buffering=True)
    args=parser().parse_args(argv)
    pipeline=None
    try:
        config_path=Path(args.config)
        if not config_path.is_file() and config_path==ROOT/'pipeline.config.json':
            config_path=ROOT/'pipeline.config.example.json'
        config=load_config(config_path)
        for field,value in [('resolution',args.resolution),('custom_edge',args.custom_edge),('mode',args.mode)]:
            if value is not None:
                config['restore'][field]=value
        if args.drop_subtitles:
            config['subtitle_policy']='drop'
        if args.allow_stream_loss:
            config['allow_stream_loss']=True
        if args.url and args.local:
            raise PipelineError('网址与 --local 只能指定一个来源')
        if args.status:
            if not args.manifest:
                raise PipelineError('--status 需要 --manifest')
            state=read_json(args.manifest)
            print(json.dumps({k:state.get(k) for k in ('title','scope','counts','failures','missing_episodes','concat')},ensure_ascii=False,indent=2))
            return 0
        if args.doctor:
            folder=Path(config['state_dir'])/'doctor'
            with lock(folder/'doctor.lock'):
                pipeline=Pipeline(config,folder/'manifest.json')
                print(json.dumps(pipeline.doctor(),ensure_ascii=False,indent=2))
                codes=[run_process([config[prefix+'_python'],'-m','pip','check'],
                                   config['crawler_project'] if prefix=='crawler' else ROOT) for prefix in ('crawler','restore')]
                codes.append(run_process([config['crawler_python'],Path(config['crawler_project'])/'main.py','doctor'],config['crawler_project']))
                return 0 if not any(codes) and pipeline.doctor()['ready'] else 2
        if args.manifest and Path(args.manifest).exists():
            source=read_json(args.manifest).get('source',{})
            if not args.url and not args.local:
                if source.get('type')=='url':
                    args.url=source['value']
                else:
                    args.local=source.get('value')
        if not args.url and not args.local:
            try:
                args.url=input('请粘贴动漫播放页网址（默认只下载全部已上线集数）：').strip().strip('"\'')
            except EOFError:
                raise PipelineError('没有收到网址，请运行 python main.py "播放页网址"') from None
        if args.local and args.stage=='download':
            raise PipelineError('本地视频请使用 --stage restore、concat 或 all')
        identifier=source_key(args.url,args.local)
        manifest=Path(args.manifest) if args.manifest else Path(config['state_dir'])/identifier/'manifest.json'
        print('[统一流程] 阶段：'+args.stage,flush=True)
        print('[原始下载目录] '+config['download_dir'],flush=True)
        with lock(manifest.with_suffix('.lock')):
            pipeline=Pipeline(config,manifest)
            pipeline.source(args.url,args.local)
            if args.local:
                pipeline.local(args.local)
            elif args.stage in ('download','all'):
                pipeline.download(args.url)
            elif not pipeline.expected():
                raise PipelineError('没有已发现的集数，请先执行下载阶段，或提供 --local')
            if args.stage in ('restore','all') and not args.skip_restore:
                pipeline.restore()
            if args.stage in ('concat','all'):
                source='original' if args.skip_restore else args.concat_source
                try:
                    pipeline.concat(source,args.allow_incomplete,args.output_name)
                except (PipelineError,OSError,ValueError) as exc:
                    pipeline.state['concat']={'state':'failed','complete':False,'reason':str(exc)}
                    pipeline.save()
                    raise
            failed=pipeline.summary()
            return 2 if failed or pipeline.state.get('missing_episodes') else 0
    except KeyboardInterrupt:
        if pipeline:
            pipeline.state['run_state']='interrupted'
            pipeline.save()
        print('[中断] 已保存清单和本次任务 ID；重跑同一命令继续。服务中其他任务不受影响。',flush=True)
        return 130
    except (PipelineError,OSError,ValueError,KeyError) as exc:
        if pipeline:
            pipeline.state['run_state']='incomplete'
            pipeline.state['last_error']=str(exc)
            pipeline.save()
            pipeline.summary()
        print('[失败] '+str(exc),flush=True)
        return 2

if __name__=='__main__':
    raise SystemExit(main())
