"""Submit a DSW production and register automatic take, film and project readback."""
import argparse
import json
from pathlib import Path
import re
import subprocess

from dispatch_dsw_film_batch import register_readback
from readback_dsw_film import REMOTE, SSH


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request',type=Path)
    parser.add_argument('destination',type=Path)
    args=parser.parse_args()
    request=args.request.read_bytes()
    json.loads(request)
    output=args.destination.expanduser().resolve()
    output.mkdir(parents=True,exist_ok=True)
    launch=[*(arg for arg in SSH if arg!='-n'),'python3',REMOTE+'/code/scripts/dsw_film_agent.py','start-film']
    ident=subprocess.check_output(launch,input=request,timeout=60,text=False).decode().strip()
    if not re.fullmatch(r'[0-9a-f]{24}',ident):
        raise ValueError('DSW 没有返回项目编号。')
    manifests=Path.home()/'.config/morpho-film/readback.d'
    manifests.mkdir(parents=True,exist_ok=True)
    register_readback(manifests/f'film-project-{ident}.json',ident,str(output/'影片交付.json'))
    print(ident,output)


if __name__=='__main__':
    main()
