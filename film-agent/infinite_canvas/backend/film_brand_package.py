"""Attach the confirmed Readify masters to an already approved movie."""
from copy import deepcopy
from fractions import Fraction
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from film_edges import write_receipt
from media_segments import concat_segments, fingerprint
from media_harness_shared.frames import decoded_frame_hashes as frame_hashes

FPS = 24
SECONDS = 4
BRAND_FRAMES = FPS * SECONDS
RATE = 48000
ROLES = ('opening', 'closing')
VERSION = 'readify-page-light-v1'


def masters(workspace):
    folder = workspace / 'book-video' / 'media' / 'brand'
    manifest = (folder / 'readify-masters.json').resolve(strict=True)
    if not manifest.is_relative_to(workspace):
        raise ValueError('Readify 母版清单须位于个人工作区。')
    record = json.loads(manifest.read_bytes())
    if record.get('version') != VERSION or record.get('duration_seconds') != SECONDS:
        raise ValueError('Readify 母版须使用已确认的翻页光迹版，片头和片尾均为四秒。')
    assets = {}
    for role in ROLES:
        path = (folder / f'readify-{role}.mp4').resolve(strict=True)
        digest = record.get(f'{role}_sha256')
        if (not path.is_relative_to(workspace) or not isinstance(digest, str)
                or not re.fullmatch('[0-9a-f]{64}', digest) or fingerprint(path) != digest):
            raise ValueError(f'Readify {role} 母版与确认指纹不一致。')
        assets[role] = {'path': str(path), 'sha256': digest}
    return {'version': VERSION, 'duration_seconds': SECONDS,
            'manifest_sha256': fingerprint(manifest), **assets}


def ffmpeg(*args, timeout=900):
    return subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-y', *map(str, args)],
                          check=True, capture_output=True, text=True, timeout=timeout).stdout.strip()


def time_frames(value):
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError('封装时间线须采用数值时码。')
    # Existing MP4 duration receipts are rounded to milliseconds per cut.
    return round(value * FPS)


def streams(info):
    picture = [s for s in info['streams'] if s['codec_type'] == 'video']
    audio = [s for s in info['streams'] if s['codec_type'] == 'audio']
    if len(picture) != 1 or len(audio) != 1:
        raise ValueError('封装素材必须有一轨画面和一轨声音。')
    video, sound = picture[0], audio[0]
    if (Fraction(video['avg_frame_rate']) != FPS or Fraction(video['r_frame_rate']) != FPS
            or video['codec_name'] != 'h264' or video['pix_fmt'] != 'yuv420p'):
        raise ValueError('Readify 封装须使用 24fps H.264 YUV420p 影片。')
    return video, sound


def timeline_for_package(data, brand, source_frames, destination):
    clips = data['segments']
    if not clips or 'brand' in data or any(str(row.get('shot_id', '')).startswith('readify-') for row in clips):
        raise ValueError('封装需要未添加品牌包装的实际正片时间线。')
    result = deepcopy(data)
    cursor = 0
    for row in result['segments']:
        start, end = (time_frames(row[key]) for key in ('timeline_in', 'timeline_out'))
        if start != cursor or end <= start or end-start != time_frames(row['cut'][1]-row['cut'][0]):
            raise ValueError(f'正片镜头 {row.get("shot_id")} 的帧范围与剪辑不一致。')
        row.update(timeline_in=(start+BRAND_FRAMES)/FPS, timeline_out=(end+BRAND_FRAMES)/FPS)
        cursor = end
    if cursor != source_frames:
        raise ValueError(f'正片时间线的 {cursor} 帧与视频的 {source_frames} 帧不一致。')
    for name in ('music', 'effects'):
        for row in result.get('mix', {}).get(name, []):
            row['start'] += SECONDS
    if 'speech_windows' in result:
        result['speech_windows'] = [[a+SECONDS, b+SECONDS] for a, b in result['speech_windows']]
    tail = source_frames + BRAND_FRAMES
    def clip(role, first, last):
        item = brand[role]
        return {'source': item['path'], 'sha256': item['sha256'], 'shot_id': f'readify-{role}',
                'timeline_in': first/FPS, 'timeline_out': last/FPS, 'cut': [0, SECONDS],
                'intent': 'Readify 翻页光迹片头' if role == 'opening' else 'Readify 翻页光迹片尾',
                'native_dialogue': False, 'source_type': 'brand', 'brand_role': role}
    result['segments'] = [clip('opening', 0, BRAND_FRAMES), *result['segments'],
                          clip('closing', tail, tail+BRAND_FRAMES)]
    result['media'] = str(destination)
    if rows:=result.get('viewer_captions'):
        result['viewer_captions']=[[a+SECONDS,b+SECONDS,text,role] for a,b,text,role in rows]
    return result


def verify_clock(path, probe, frames):
    video, sound = streams(probe(path))
    duration = Fraction(frames, FPS)
    if (Fraction(video['start_time']) != 0 or int(video['nb_frames']) != frames
            or Fraction(video['duration_ts']) * Fraction(video['time_base']) != duration
            or int(sound['sample_rate']) != RATE or sound['channels'] != 2
            or Fraction(sound['start_time']) != 0
            or abs(Fraction(sound['duration']) - duration) >= Fraction(1, FPS)):
        raise ValueError('成片的帧数、时长或声音起止与时间线不一致。')
    timestamps = subprocess.run(
        ['ffprobe', '-v', 'error', '-threads', '2', '-select_streams', 'v:0',
         '-show_entries', 'frame=best_effort_timestamp', '-of', 'json', str(path)],
        check=True, capture_output=True, text=True, timeout=900)
    pts = [int(row['best_effort_timestamp']) for row in json.loads(timestamps.stdout)['frames']]
    time_base = Fraction(video['time_base'])
    if len(pts) != frames or any(at*time_base != Fraction(i, FPS) for i, at in enumerate(pts)):
        raise ValueError('封装后视频逐帧时间戳存在缺帧、重复或偏移。')


def picture_proof(hashes):
    return {'frames': len(hashes), 'frame_hashes_sha256': sha256(bytes.fromhex(''.join(hashes))).hexdigest()}


def package(agent, inputs, out, *, mix_picture=None):
    source = agent.personal_file(inputs['media'])
    timeline = agent.personal_file(inputs['timeline'])
    brand = masters(agent.WORKSPACE)
    source_sha = inputs['media_sha256']
    if (brand != inputs['brand'] or fingerprint(source) != source_sha
            or fingerprint(timeline) != inputs['timeline_sha256']):
        raise ValueError('待封装正片、时轴或 Readify 母版在入队后已变更。')
    data = json.loads(timeline.read_text(encoding='utf-8'))
    if agent.personal_file(data['media']) != source:
        raise ValueError('待封装时间线未绑定本次审过的正片。')
    video, body_audio = streams(agent.probe(source))
    body_frames = int(video['nb_frames'])
    video_offset = int(video['start_pts']) * Fraction(video['time_base'])
    if not 0 <= video_offset < Fraction(1, FPS):
        raise ValueError('正片画面首帧偏离剪辑零点超过一帧。')
    width, height = video['width'], video['height']
    bookends = [Path(brand[role]['path']) for role in ROLES]
    for path in bookends:
        track, sound = streams(agent.probe(path))
        if (Fraction(track['start_time']) != 0 or int(track['nb_frames']) != BRAND_FRAMES
                or Fraction(track['duration']) != SECONDS or Fraction(sound['duration']) != SECONDS):
            raise ValueError(f'Readify 母版 {path.name} 不是完整的四秒音视频。')

    movie = out / 'film.mp4'
    record = timeline_for_package(data, brand, body_frames, movie)
    total = body_frames + 2*BRAND_FRAMES
    with TemporaryDirectory(prefix='readify-', dir=out) as work:
        folder = Path(work)
        brand_video = [folder / f'{role}.mp4' for role in ROLES]
        vf = (f'scale={width}:{height}:force_original_aspect_ratio=decrease,'
              f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1')
        for path, target in zip(bookends, brand_video, strict=True):
            ffmpeg('-filter_threads', 2, '-threads', 2, '-i', path, '-map', '0:v:0',
                   '-vf', vf, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', 16,
                   '-pix_fmt', 'yuv420p', '-threads', 2, '-video_track_timescale', 24000, target)
        body = folder / 'body.mp4'
        ffmpeg('-i', source, '-map', '0:v:0', '-c:v', 'copy',
               '-bsf:v', 'setts=pts=PTS-STARTPTS:dts=DTS-STARTPTS',
               '-avoid_negative_ts', 'disabled', '-video_track_timescale', 24000, body)
        picture = folder / 'picture.mp4'
        concat_segments([brand_video[0], body, brand_video[1]], picture,
                        durations=[SECONDS, body_frames/FPS, SECONDS])
        tracks = []
        for index, frames in enumerate((BRAND_FRAMES, body_frames, BRAND_FRAMES), 1):
            begin = round(video_offset*RATE) if index == 2 else 0
            end = begin + frames * (RATE//FPS)
            tracks.append(f'[{index}:a:0]aresample={RATE}:first_pts=0,aformat=channel_layouts=stereo,'
                          f'apad=whole_len={end},atrim=start_sample={begin}:end_sample={end},asetpts=N/SR/TB[a{index}]')
        graph = ';'.join(tracks) + ';[a1][a2][a3]concat=n=3:v=0:a=1[sound]'
        pending = folder / 'film.mp4'
        ffmpeg('-i', picture, '-i', bookends[0], '-i', source, '-i', bookends[1],
               '-filter_complex_threads', 2, '-filter_complex', graph, '-map', '0:v:0',
               '-map', '[sound]', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '320k',
               '-movie_timescale', RATE, '-movflags', '+faststart', pending)
        caption_receipt={}
        if rows:=record.get('viewer_captions'):
            from film_captions import write_srt
            captions=out/'captions.srt'
            write_srt(rows,captions)
            muxed=folder/'film-with-captions.mp4'
            ffmpeg('-i',pending,'-i',captions,'-map','0:v:0','-map','0:a:0','-map','1:s:0',
                   '-c:v','copy','-c:a','copy','-c:s','mov_text','-metadata:s:s:0','language=zho',
                   '-disposition:s:0','default','-movie_timescale',RATE,'-movflags','+faststart',muxed)
            pending=muxed
            caption_receipt={'captions':str(captions),'captions_sha256':fingerprint(captions)}
        verify_clock(pending, agent.probe, total)
        boundaries = (0, BRAND_FRAMES, BRAND_FRAMES+body_frames, total)
        actual = frame_hashes(pending)
        if len(actual) != total:
            raise ValueError('成片解码帧数与封装时轴不一致。')
        ffmpeg('-i', pending, '-map', '0:a:0', '-vn', '-f', 'null', '-')
        evidence = {}
        for role, path, begin, end in zip(('opening', 'body', 'closing'),
                 [brand_video[0], source, brand_video[1]], boundaries[:-1], boundaries[1:], strict=True):
            expected = mix_picture if role == 'body' and mix_picture is not None else picture_proof(frame_hashes(path))
            observed = picture_proof(actual[begin:end])
            if observed != expected:
                raise ValueError(f'{role} 封装后解码画面与对应来源不一致。')
            evidence[role] = {'frames': [begin, end], 'frame_hashes_sha256': observed['frame_hashes_sha256']}
        if masters(agent.WORKSPACE) != brand or fingerprint(source) != source_sha or fingerprint(timeline) != inputs['timeline_sha256']:
            raise ValueError('封装验证期间正片、时间线或母版发生变化。')
        digest = fingerprint(pending)
        pending.replace(movie)
    payload = {'version': VERSION, 'masters': brand, 'body_sha256': source_sha,
               'body_timeline_sha256': inputs['timeline_sha256'], 'film_sha256': digest,
               'fps': FPS, 'frames': total, 'sample_rate': RATE,
               'source_audio_anchor_samples': round(video_offset*RATE), 'timeline': evidence,
               'body_picture_verification': 'mix-receipt' if mix_picture is not None else 'independent-decode',
               'audio': {'body_codec': body_audio['codec_name'], 'delivery_codec': 'aac', 'delivery_bitrate': 320000}}
    record['brand'] = payload
    final_timeline = out / 'timeline.json'
    write_receipt(final_timeline, record)
    proof = out / 'readify-package.json'
    write_receipt(proof, payload)
    return {'artifact': str(movie), 'artifact_sha256': digest, 'duration': total/FPS,
            'timeline': str(final_timeline), 'timeline_sha256': fingerprint(final_timeline),
            'verification': str(proof), 'verification_sha256': fingerprint(proof), **caption_receipt}
