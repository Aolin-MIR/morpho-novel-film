"""Shared FFmpeg preparation of one always independently cuttable video segment."""
from pathlib import Path
from fractions import Fraction
from math import isclose
from tempfile import TemporaryDirectory
import argparse
import json
import re
import shutil
import subprocess
import sys

DSW_WORKSPACE = Path('/mnt/AIRSSD/user_workspace/liaolin2')
MODULE = Path(__file__).resolve()
if MODULE.is_relative_to(DSW_WORKSPACE):
    sys.path.insert(0, str(DSW_WORKSPACE))
elif MODULE.parents[3].name == 'morpho-novel-film':
    sys.path.insert(0, str(MODULE.parents[4] / 'book-video-agent'))

from media_harness_shared.media_io import (
    encoded_stream_sha256, file_sha256 as fingerprint, probe_json, probe_media_file, verify_media_transition,
)


def last_video_frame_boundary(streams):
    video=next(stream for stream in streams if stream['codec_type']=='video')
    return int(video['nb_frames'])/24


def rounded_last_frame(streams, container_duration, end):
    """Decide whether this is the actual last video frame boundary rounded by ffprobe."""
    video=next((s for s in streams if s.get('codec_type')=='video'),None)
    if not video:
        return False
    try:
        exact=Fraction(video['duration_ts'])*Fraction(video['time_base'])
    except (KeyError,ValueError,ZeroDivisionError,TypeError):
        return False
    actual=float(exact)
    return isclose(end,actual,rel_tol=0,abs_tol=1e-9) and 0<actual-container_duration<=0.0000005



def native_full_picture(video, width, height, start, duration):
    """Only copy full-frame, square-pixel H.264 on the production frame clock."""
    try:
        clock = Fraction(video['time_base'])
        length = int(video['nb_frames']) / 24
        return (start == 0 and isclose(duration, length, rel_tol=0, abs_tol=.0000005)
                and clock * int(video['duration_ts']) == Fraction(int(video['nb_frames']), 24)
                and Fraction(video['start_time']) == 0
                and Fraction(video['r_frame_rate']) == Fraction(video['avg_frame_rate']) == 24
                and (video['width'], video['height']) == (width, height)
                and video['codec_name'] == 'h264' and video['pix_fmt'] == 'yuv420p'
                and video.get('sample_aspect_ratio') in (None,'N/A','1:1')
                and video.get('field_order') in (None,'unknown','progressive'))
    except (KeyError, ValueError, TypeError, ZeroDivisionError):
        return False


def prepare_segment(path, target, width, height, cut=None, narration=None, picture_filter=None, threads=None, normalize_clip=True, narration_mix=None, narration_bed=None, *, working_audio=False):
    info = probe_json(path, run=subprocess.run, text=True)
    video=next((s for s in info['streams'] if s['codec_type']=='video'),None)
    if video is None:
        raise ValueError('素材没有视频轨道。')
    duration=float(info.get('format',{}).get('duration',0))
    if not 0<duration<=60:raise ValueError('镜头时长无效或超过 60 秒。')
    start = 0
    if cut is not None:
        start, end = cut
        if (not 0 <= start < end
                or end > duration and not rounded_last_frame(info['streams'],duration,end)):
            raise ValueError('剪辑时间超出镜头范围。')
        duration = end - start
    has_audio=any(s['codec_type']=='audio' for s in info['streams'])
    command=['ffmpeg','-v','error','-nostdin','-y','-ss',str(start),'-i',str(path)]
    if not has_audio:command+=['-f','lavfi','-i','anullsrc=r=48000:cl=stereo']
    if narration:
        voice, delay, tempo = narration
        command += ['-i', str(voice)]
        if narration_bed:
            command += ['-i', str(narration_bed)]
    copy_picture = not picture_filter and native_full_picture(video,width,height,start,duration)
    command += ['-map','0:v:0','-map','0:a:0' if has_audio else '1:a:0']
    if copy_picture:
        command += ['-c:v','copy']
    else:
        shape=f'scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24'
        if picture_filter:
            shape+=','+picture_filter
        if working_audio:
            shape+=f',trim=end_frame={round(duration*24)}'
        command += ['-vf',shape,'-c:v','libx264','-preset','veryfast','-crf','20','-pix_fmt','yuv420p']
    command += ['-c:a','alac' if working_audio else 'aac','-ar','48000','-ac','2',
                '-video_track_timescale','24000']
    if not working_audio:
        command += ['-t',str(duration)]
    command += [str(target)]
    if narration:
        bed = '0:a:0' if has_audio else '1:a:0'
        voice_track = '1:a:0' if has_audio else '2:a:0'
        if narration_bed:
            bed = '2:a:0' if has_audio else '3:a:0'
        from film_voice_mix import filter_voice

        timbre=filter_voice(narration_mix) if narration_mix else ''
        mix = (f'[{bed}]aformat=channel_layouts=stereo[bed];[{voice_track}]aformat=channel_layouts=mono,'
               f'{timbre}pan=stereo|c0=0.707*c0|c1=0.707*c0,atempo={tempo:.6f},adelay={delay}:all=1,'
               f'apad=whole_dur={duration:g},asplit=2[vo][control];'
               '[bed][control]sidechaincompress=threshold=0.035:ratio=2:attack=18:release=230:mix=0.55[shaped];'
               '[shaped][vo]amix=inputs=2:duration=first:normalize=0,apad=pad_dur=0.005,alimiter=limit=0.85:attack=5:level=false,atrim=start=0.005,asetpts=PTS-STARTPTS[mix]')
        command[command.index('-map') + 3] = '[mix]'
        if working_audio:
            mix=mix.removesuffix('[mix]')+f',apad,atrim=end_sample={round(duration*48000)}[mix]'
        command[-1:-1] = ['-filter_complex', mix]
    else:
        audio_filters=[]
        if cut is not None and has_audio and normalize_clip:
            audio_filters.append('loudnorm=I=-16:TP=-1.5:LRA=11')
        if working_audio:
            audio_filters.extend(('aresample=48000','apad',f'atrim=end_sample={round(duration*48000)}'))
        if audio_filters:
            command[-1:-1]=['-af',','.join(audio_filters)]
    if threads:
        command[1:1] = ['-filter_threads', str(threads), '-filter_complex_threads', str(threads)]
        command[command.index('-i'):command.index('-i')] = ['-threads', str(threads)]
        command[-1:-1] = ['-threads', str(threads)]
    subprocess.run(command,capture_output=True,check=True,timeout=180)
    evidence={'picture':'stream-copy' if copy_picture else 'explicit-format-or-cut',
              'audio':'lossless-working' if working_audio else 'aac'}
    if copy_picture:
        source=probe_media_file(path,role='source')
        result=probe_media_file(target,role='intermediate')
        picture_only=lambda item: {**item,'streams':{**item['streams'],'audio':[]}}
        evidence['picture_transition']=verify_media_transition(picture_only(source),picture_only(result))
        source_video=[line for line in encoded_stream_sha256(path) if ',v,' in line]
        output_video=[line for line in encoded_stream_sha256(target) if ',v,' in line]
        if not source_video or source_video!=output_video:
            raise ValueError('同规格原镜的画面码流在准备阶段发生变化。')
        evidence['picture_stream']=source_video[0]
    return evidence


def concat_segments(paths, output, *, durations=None):
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='morpho-concat-', dir=output.parent) as work:
        root = Path(work)
        for index, path in enumerate(paths):
            (root / f'{index:04d}.mp4').symlink_to(path.resolve(strict=True))
        manifest = root / 'concat.txt'
        lines = []
        if durations is not None and (len(durations) != len(paths) or any(d <= 0 for d in durations)):
            raise ValueError('Explicit clip durations must cover all timeline segments.')
        for index in range(len(paths)):
            lines.append(f"file '{index:04d}.mp4'\n")
            if durations is not None:
                lines.append(f'duration {durations[index]:.9f}\n')
        manifest.write_text(''.join(lines))
        target = root / 'film.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'concat', '-safe', '1', '-i',
                        str(manifest), '-c', 'copy', '-movflags', '+faststart', str(target)],
                       capture_output=True, check=True, timeout=180)
        target.replace(output)


def encode_request(workspace, request):
    work = workspace / 'cpu-edit'
    media = workspace / 'output'
    cache = work / 'segments'
    cache.mkdir(exist_ok=True)
    key = request['key']
    if not re.fullmatch('[0-9a-f]{64}', key):
        raise ValueError('Invalid cache key.')
    output = cache / (key + '.mp4')
    if not output.exists():
        source = (workspace / request['source']).resolve(strict=True)
        if not (source.is_relative_to(media) or source.is_relative_to(work / 'staged')):
            raise ValueError('Source lies outside personal media directories.')
        if fingerprint(source) != request['source_sha256']:
            raise ValueError('Remote source differs from its approved local take.')
        voice = request['voice']
        if voice:
            path = (work / 'staged' / (voice[0] + '.wav')).resolve(strict=True)
            if not path.is_relative_to(work / 'staged') or fingerprint(path) != voice[0]:
                raise ValueError('Remote voice fingerprint mismatch.')
            voice = (path, *voice[1:])
        with TemporaryDirectory(prefix='encode-', dir=cache) as name:
            candidate = Path(name) / 'segment.mp4'
            prepare_segment(source, candidate, 1280, 720, request['cut'], voice, request['filter'], threads=2)
            candidate.replace(output)
    with output.open('rb') as stream:
        shutil.copyfileobj(stream, sys.stdout.buffer)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workspace', type=Path)
    args = parser.parse_args()
    root = args.workspace.resolve(strict=True)
    if not root.is_relative_to(DSW_WORKSPACE) or root == DSW_WORKSPACE:
        raise ValueError('Remote CPU work requires the personal project directory.')
    try:
        encode_request(root, json.load(sys.stdin))
    except subprocess.CalledProcessError as exc:
        sys.stderr.buffer.write(exc.stderr or b'')
        raise
