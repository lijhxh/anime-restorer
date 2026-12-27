"""Compatible parsing entry point; use main.py for the full workflow."""
import argparse
import sys
from main import main as unified_main

def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8',line_buffering=True)
    ap = argparse.ArgumentParser(description='页面解析入口，默认等待用户手动验证')
    ap.add_argument('--url',required=True)
    ap.add_argument('--out',default='result.json')
    ap.add_argument('--list-episodes',action='store_true')
    ap.add_argument('--resolve',action='store_true')
    ap.add_argument('--headless',action='store_true')
    ap.add_argument('--profile')
    ap.add_argument('--chrome')
    ap.add_argument('--cookies',help='输入带域名 Cookie 数组；不再自动导出 Cookie')
    ap.add_argument('--manual-timeout',type=int,default=300)
    args = ap.parse_args(argv)
    command = ['parse','--url',args.url,'--out',args.out,'--manual-timeout',str(args.manual_timeout)]
    for name in ('profile','chrome','cookies'):
        if getattr(args,name):
            command += ['--'+name,getattr(args,name)]
    if args.resolve:
        command += ['--resolve']
    if args.headless:
        command += ['--headless']
    return unified_main(command)

if __name__=='__main__':
    raise SystemExit(main())
