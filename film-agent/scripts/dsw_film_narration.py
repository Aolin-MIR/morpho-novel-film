"""Record film narration with the approved audiobook reference service."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

WORKSPACE = Path('/mnt/AIRSSD/user_workspace/liaolin2')
sys.path.append(str(WORKSPACE))

from media_harness_shared.atomic_files import write_text
from media_harness_shared.narration import NarratorSocket
from media_harness_shared.voice_policy import require_allowed_voice


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('timeline', type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    source = args.timeline.resolve(strict=True)
    output = args.output.resolve()
    artifacts = WORKSPACE/'morpho-personal/film-agent/artifacts'
    if not source.is_relative_to(artifacts) or not output.is_relative_to(source.parent):
        raise ValueError('旁白素材必须保存在本次电影任务内。')
    config = json.loads(source.read_text(encoding='utf-8'))
    if config.get('speaker'):
        require_allowed_voice(config['speaker'])
        raise ValueError('电影旁白须绑定已审有声剧参考编号。')
    voice = require_allowed_voice(config['voice_reference'])
    cues = config['cues']
    if any(not re.fullmatch('[a-z][a-z0-9-]{0,48}', cue['id']) for cue in cues):
        raise ValueError('旁白段落编号不合法。')
    output.mkdir(parents=True, exist_ok=True)
    receipt = output/'voice-reference.json'
    records = json.loads(receipt.read_text()) if receipt.is_file() else {'voice':voice,'files':{}}
    if records['voice']!=voice:
        raise ValueError('此录音目录绑定了另一套已审音色。')
    pending=[]
    for cue in cues:
        path=output/(cue['id']+'.wav')
        before=records['files'].get(path.name,{})
        if (not path.is_file() or before.get('text')!=cue['text']
                or sha256(path.read_bytes()).hexdigest()!=before.get('sha256')):
            pending.append(cue)
    client = NarratorSocket(quality='bounded')
    for pos in range(0,len(pending),4):
        group=pending[pos:pos+4]
        audio=client.synthesize_batch([{'kind':'tts','text':cue['text'],
                                         'voice':{'name':voice,'rate':config['rate']}} for cue in group])
        for cue,wav in zip(group,audio,strict=True):
            path=output/(cue['id']+'.wav')
            target=path.with_suffix('.part')
            target.write_bytes(wav)
            target.replace(path)
            records['files'][path.name]={'text':cue['text'],'sha256':sha256(wav).hexdigest()}
            write_text(receipt,json.dumps(records,ensure_ascii=False)+'\n')


if __name__ == '__main__':
    main()
