"""Splice at existing H.264 boundaries and protect all untouched intervals."""
from fractions import Fraction
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from media_segments import concat_segments
from media_harness_shared.frames import decoded_frame_hashes
from media_harness_shared.media_io import probe_json

FPS = 24
PICTURE_FORMAT = ('width', 'height', 'pix_fmt', 'field_order')


def square_pixels(track_info):
    return track_info.get('sample_aspect_ratio') in (None, 'N/A', '1:1')
COLOR_OPTIONS = {
    'color_range': '-color_range', 'color_space': '-colorspace',
    'color_transfer': '-color_trc', 'color_primaries': '-color_primaries',
    'chroma_location': '-chroma_sample_location',
}


def ffmpeg(*args):
    return subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-y', *map(str, args)],
        check=True, capture_output=True, timeout=900,
    ).stdout


def track(path):
    return next(s for s in probe_json(path)['streams'] if s['codec_type'] == 'video')


def keyframe_boundaries(path, track_info, frames):
    if (track_info['codec_name'] != 'h264' or Fraction(track_info['avg_frame_rate']) != FPS
            or Fraction(track_info['start_time']) != 0
            or Fraction(track_info['time_base']) * int(track_info['duration_ts']) != Fraction(frames, FPS)):
        raise ValueError('定点替换需要从零开始、帧时钟明确的 24fps H.264 底片。')
    command = ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
               '-show_entries', 'packet=pts,flags', '-of', 'json', str(path)]
    raw = subprocess.run(command, check=True, capture_output=True, timeout=900)
    packets = json.loads(raw.stdout)['packets']
    scale = Fraction(track_info['time_base']) * FPS
    pts = sorted(int(item['pts']) * scale for item in packets)
    if pts != list(range(frames)):
        raise ValueError('实际码流时间戳有缺帧、重帧或偏移。')
    indices = sorted(int(int(item['pts']) * scale) for item in packets if 'K' in item['flags'])
    if not indices or indices[0] != 0:
        raise ValueError('底片缺少可独立解码的开场关键帧。')
    return [*indices, frames]

def stage_base(base, boundaries, work):
    cuts = boundaries[1:-1]
    pattern = work / 'base-%d.mp4'
    if cuts:
        ffmpeg('-i', base, '-map', '0:v:0', '-c:v', 'copy', '-f', 'segment',
               '-segment_times', ','.join(f'{frame/FPS:.9f}' for frame in cuts),
               '-segment_time_delta', '0.00005', '-reset_timestamps', '1',
               '-segment_format_options', 'video_track_timescale=24000', pattern)
    else:
        ffmpeg('-i', base, '-map', '0:v:0', '-c:v', 'copy', '-video_track_timescale', 24000,
               work / 'base-0.mp4')
    parts = [work / f'base-{i}.mp4' for i in range(len(boundaries)-1)]
    expected = [b-a for a, b in zip(boundaries, boundaries[1:])]
    if [int(track(path)['nb_frames']) for path in parts] != expected:
        raise ValueError('实际分段包与底片关键帧位置不一致。')
    return parts, expected


def encode_replacement(source, target, source_frames, profile):
    start, stop = source_frames
    color = [x for key, option in COLOR_OPTIONS.items() if profile.get(key) not in (None, 'unknown', 'unspecified')
             for x in (option, profile[key])]
    ffmpeg('-threads', 2, '-i', source,
           '-vf', f'trim=start_frame={start}:end_frame={stop},setpts=PTS-STARTPTS',
           '-c:v', 'libx264', '-preset', 'fast', '-crf', 17, '-pix_fmt', profile['pix_fmt'],
           '-bf', profile.get('has_b_frames', 2), '-threads', 2, '-an',
           '-video_track_timescale', 24000, *color, target)


def stream_hash(path, selector):
    return ffmpeg('-i', path, '-map', selector, '-c', 'copy', '-f', 'hash', '-hash', 'sha256', '-').strip()


def replace_picture(base, source, timeline_frames, source_frames, frames, output):
    """Keep unchanged decoded frames and original audio/subtitle packets exactly."""
    first, last = timeline_frames
    q0, q1 = source_frames
    profile, insert = track(base), track(source)
    if (int(profile['nb_frames']) != frames or not 0 <= first < last <= frames
            or not 0 <= q0 < q1 <= int(insert['nb_frames']) or last-first != q1-q0
            or Fraction(insert['avg_frame_rate']) != FPS
            or not square_pixels(profile) or not square_pixels(insert)
            or any(profile.get(key) != insert.get(key) for key in PICTURE_FORMAT)):
        raise ValueError('替换素材的帧数、画幅、像素格式和帧率须与实际底片一致。')
    keys = keyframe_boundaries(base, profile, frames)
    left = max(key for key in keys if key <= first)
    right = min(key for key in keys if key >= last)
    if (left, right) != (first, last):
        raise ValueError(f'选定区间 [{first}, {last}) 不在两个可拼接边界上。'
                         f'相邻边界为 [{left}, {right})，须重新选定修改范围。')
    boundaries = sorted({0, first, last, frames})
    with TemporaryDirectory(prefix='film-gop-', dir=output.parent) as name:
        work = Path(name)
        pieces, lengths = stage_base(base, boundaries, work)
        at = boundaries.index(first)
        patch = work / 'changed.mp4'
        native_insert = (q0 == 0 and q1 == int(insert['nb_frames']) and insert['codec_name'] == 'h264'
                         and insert['start_time'] == '0.000000')
        if native_insert:
            ffmpeg('-i', source, '-map', '0:v:0', '-c:v', 'copy',
                   '-video_track_timescale', 24000, patch)
        else:
            encode_replacement(source, patch, source_frames, profile)
        if int(track(patch)['nb_frames']) != last-first:
            raise ValueError('局部替换片段的帧数与选定区间不相等。')
        pieces[at] = patch
        video = work / 'picture.mp4'
        concat_segments(pieces, video, durations=[n / FPS for n in lengths])
        pending = work / 'verified.mp4'
        ffmpeg('-i', video, '-i', base, '-map', '0:v:0', '-map', '1:a?', '-map', '1:s?',
               '-c', 'copy', '-movflags', '+faststart', pending)
        before, after, replacement = (decoded_frame_hashes(path) for path in (base, pending, patch))
        if (len(before) != frames or len(after) != frames
                or after != before[:first] + replacement + before[last:]):
            raise ValueError('实际返修超出指定画格，或替换画格与准备好的素材不同。')
        if native_insert and replacement != decoded_frame_hashes(source):
            raise ValueError('同规格整段替换未保持源片解码画格。')
        counts = {'audio': 0, 'subtitle': 0}
        for row in probe_json(base)['streams']:
            kind = row['codec_type']
            if kind not in counts:
                continue
            selector = f'0:{kind[0]}:{counts[kind]}'
            counts[kind] += 1
            if stream_hash(base, selector) != stream_hash(pending, selector):
                raise ValueError('画面返修改变了原音轨或字幕。')
        final = track(pending)
        if (int(final['nb_frames']) != frames or final['start_time'] != profile['start_time']
                or Fraction(final['duration_ts']) * Fraction(final['time_base']) != Fraction(frames, FPS)
                or any(final.get(key) != profile.get(key) for key in (*PICTURE_FORMAT, *COLOR_OPTIONS))):
            raise ValueError('画面返修改变了底片的帧时钟或显示规格。')
        keyframe_boundaries(pending,final,frames)
        pending.replace(output)
    return {'encoding': 'copy' if native_insert else 'replacement-only', 'changed_frames': [first, last],
            'exact_outside_frames': frames-(last-first)}
