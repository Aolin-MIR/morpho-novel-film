"""Read frame-addressed film timelines and extract continuous original audio/video evidence."""
from functools import lru_cache
import json
from math import ceil, floor
from pathlib import Path
import re
import subprocess
from xml.etree import ElementTree

from media_segments import fingerprint


FPS = 24
SHA = re.compile(r'[0-9a-f]{64}')


def local_resource(text, root):
    if text.startswith('E:/'):
        return Path('/mnt/e') / text[3:]
    path = Path(text)
    return path if path.is_absolute() else root / path


def interval(start, stop, length):
    if type(start) is not int or type(stop) is not int or not 0 <= start < stop <= length:
        raise ValueError('时间线帧区间无效。')
    return [start, stop]


def align(spans, start, stop, at):
    for span in spans:
        a, b = span['timeline_frames']
        left, right = max(start, a), min(stop, b)
        if left < right:
            result = {**span, 'timeline_frames': [at + left - start, at + right - start]}
            if 'source_frames' in span:
                source_start = span['source_frames'][0]
                result['source_frames'] = [source_start + left - a, source_start + right - a]
            yield result


def mlt_index(project):
    """Expand registered nested MLT edit exports and keep opaque mixes protected."""
    hashes = {}

    def digest(path):
        path = path.resolve(strict=True)
        if path not in hashes:
            hashes[path] = fingerprint(path)
        return hashes[path]

    def producer_map(root, folder):
        nodes = {node.get('id'): node for node in list(root) if node.get('id')}
        files = {}
        for identifier, node in nodes.items():
            resource = node.findtext('./property[@name="resource"]')
            if resource and node.tag in {'chain', 'producer'}:
                files[identifier] = local_resource(resource, folder)
        return nodes, files

    def entries(node, files, *, audio_gaps=False):
        at = 0
        for item in node:
            if item.tag == 'blank':
                length = item.get('length', '')
                if not audio_gaps or not length.isdigit() or int(length) <= 0:
                    raise ValueError('当前 MLT 存在未明确归属的时间线空白。')
                at += int(length)
                continue
            if item.tag != 'entry':
                continue
            start, end = int(item.get('in')), int(item.get('out')) + 1
            path = files[item.get('producer')]
            yield path, start, end, at
            at += end - start

    @lru_cache(maxsize=None)
    def index(path, visited):
        path = path.resolve(strict=True)
        if path in visited:
            raise ValueError('MLT 工程嵌套出现循环引用。')
        visited = (*visited, path)
        root = ElementTree.parse(path).getroot()
        profile = root.find('profile')
        if profile is None or (profile.get('frame_rate_num'), profile.get('frame_rate_den')) != ('24', '1'):
            raise ValueError('当前工程索引支持24帧时间线。')
        nodes, files = producer_map(root, path.parent)
        top = nodes[root.get('producer')]
        audio_protection = []
        if top.tag == 'tractor':
            tracks = top.findall('track')

            def audio_only(track):
                if track.get('hide') == 'video':
                    return True
                if track.get('hide') == 'audio':
                    return False
                playlist = nodes[track.get('producer')]
                items = playlist.findall('entry')
                return bool(items) and all(nodes[item.get('producer')].findtext(
                    './property[@name="set.test_image"]') == '1' for item in items)

            visual_tracks = [nodes[tr.get('producer')] for tr in tracks if not audio_only(tr)]
            if len(visual_tracks) != 1:
                raise ValueError('MLT 含多个实际画面轨，须绑定其已合成的编辑层。')
            pictures = visual_tracks[0]
            for track in tracks:
                if not audio_only(track):
                    continue
                for file, start, stop, at in entries(nodes[track.get('producer')], files, audio_gaps=True):
                    audio_protection.append({'kind': 'locked_mix', 'timeline_frames': [at, at + stop - start],
                                             'source_frames': [start, stop], 'source_locator': str(file),
                                             'source_sha256': digest(file)})
        elif top.tag == 'playlist':
            pictures = top
        else:
            raise ValueError('当前 MLT 的主时间线结构无法读取。')
        metadata_path = path.with_suffix('.json') if path.with_suffix('.json').is_file() else path.with_name('时间线.json')
        details = json.loads(metadata_path.read_text()) if metadata_path.is_file() else {}
        cuts = {item['timeline_frame']: item for item in details.get('cuts', [])}
        picture, protected = [], audio_protection.copy()
        for file, start, stop, at in entries(pictures, files):
            end = at + stop - start
            nested = next((candidate for candidate in (file.with_suffix('.mlt'),
                          file.with_name(file.stem + '-剪辑工程.mlt')) if candidate.is_file()), None)
            original = cuts.get(at)
            if nested and not original:
                nested_picture, nested_protected, inner_length = index(nested, visited)
                interval(start, stop, inner_length)
                picture.extend(align(nested_picture, start, stop, at))
                protected.extend(align(nested_protected, start, stop, at))
                continue
            locator = Path(original['source']) if original else file
            source_start, source_stop = original['source_frames'] if original else (start, stop)
            source_sha = digest(locator)
            if source_stop - source_start != stop - start or (original and original['source_sha256'] != source_sha):
                raise ValueError('来源帧或源文件与剪辑记录不一致。')
            picture.append({'timeline_frames': [at, end], 'source_frames': [source_start, source_stop],
                            'source_locator': str(locator), 'source_sha256': source_sha,
                            'prepared_locator': str(file), 'prepared_sha256': digest(file),
                            'transform': original.get('picture_treatment', '') if original else ''})
            if original:
                sound = original.get('sound')
                if sound == 'native':
                    protected.append({'kind':'native_dialogue','timeline_frames':[at,end],
                                      'source_frames':[source_start,source_stop], 'source_sha256':source_sha})
                elif sound:
                    start_audio = original['sound_start_frame']
                    protected.append({'kind':'locked_effect','timeline_frames':[at,end],
                                      'source_frames':[start_audio,start_audio+end-at],
                                      'source_locator': sound, 'source_sha256':digest(Path(sound))})
        if not picture:
            raise ValueError('工程没有有效视频轨。')
        length = picture[-1]['timeline_frames'][1]
        for line in details.get('subtitle', []):
            start = max(0, floor(line['start'] * FPS))
            end = min(length, ceil(line['end'] * FPS))
            if start < end:
                protected.append({'kind':'subtitle_and_dialogue','timeline_frames':[start,end],
                                  'text':line['text'],'source_sha256':line.get('source_sha256')})
        return picture, protected, length

    picture, protected, length = index(project, ())
    return {'fps':FPS, 'frames':length, 'picture':picture, 'protected': protected,
            'engine':'mlt', 'project_sha256':digest(project)}


def native_index(data, resolve_source):
    picture, protected = [], []
    frames = round(data['segments'][-1]['timeline_out'] * FPS)
    for row in data['segments']:
        at = [round(row[key]*FPS) for key in ('timeline_in','timeline_out')]
        start = round(row['cut'][0] * FPS)
        picture.append({'timeline_frames':at,'source_frames':[start,start+at[1]-at[0]],
                        'source_locator':row['source'],'source_sha256':row['sha256'],
                        'transform':row.get('crop')})
        if row.get('native_dialogue') or row.get('dialogue_receipt'):
            protected.append({'kind':'native_dialogue','timeline_frames':at,
                              'source_sha256':row['sha256'],'receipt':row.get('dialogue_receipt')})
        if voice := row.get('voiceover'):
            source = resolve_source(voice['source'])
            protected.append({'kind':'voiceover','timeline_frames':at,'source_locator':str(source),
                              'source_sha256':fingerprint(source), 'delay_ms':voice['delay_ms']})
    for key, kind in (('music','music'),('effects','effect')):
        for row in data.get('mix', {}).get(key, []):
            source = resolve_source(row['source'])
            protected.append({'kind':kind,'timeline_frames':[max(0,floor(row['start']*FPS)),
                              min(frames,ceil((row['start']+row['duration'])*FPS))],
                              'source_locator':str(source),'source_sha256':fingerprint(source),
                              'mix_parameters':{key: value for key,value in row.items() if key != 'source'}})
    return {'fps':FPS,'frames':frames,'picture':picture,'protected':protected,'engine':'morpho'}


def validate_index(data, frames):
    if data['fps'] != FPS or data['frames'] != frames or not data['picture']:
        raise ValueError('时间线与已登记工作剪的帧数不一致。')
    cursor = 0
    for entry in data['picture']:
        start, end = interval(*entry['timeline_frames'], frames)
        source_in, source_out = entry['source_frames']
        if start != cursor or source_in < 0 or source_out - source_in != end - start or not SHA.fullmatch(entry['source_sha256']):
            raise ValueError('画面时间线有缺口、重叠或缺少原片指纹。')
        cursor = end
    if cursor != frames:
        raise ValueError('画面时间线没有覆盖整条工作剪。')
    for entry in data['protected']:
        interval(*entry['timeline_frames'], frames)


def cut_context(data, cut):
    if type(cut) is not int:
        raise ValueError('切点必须用整帧定位。')
    pair = next(((a, b) for a, b in zip(data['picture'], data['picture'][1:])
                 if a['timeline_frames'][1] == cut == b['timeline_frames'][0]), None)
    if pair is None:
        raise ValueError('该帧未登记为实际切点。')
    return {'frame':cut, 'seconds':cut/FPS, 'outgoing':pair[0], 'incoming':pair[1]}


def extract_continuous(media, start, stop, path):
    duration = (stop-start) / FPS
    subprocess.run([
        'ffmpeg','-v','error','-xerror','-nostdin','-y','-ss',str(start/FPS),
        '-i',str(media),'-t',str(duration),'-map','0:v:0','-map','0:a:0',
        '-vf',f'trim=end_frame={stop-start},setpts=PTS-STARTPTS',
        '-c:v','libx264','-preset','veryfast','-crf','20','-threads','2',
        '-c:a','aac','-b:a','192k','-movflags','+faststart',str(path),
    ],check=True,capture_output=True,timeout=60)
