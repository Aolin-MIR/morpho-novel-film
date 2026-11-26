"""Review a specific narrative question against a named version of the cut."""
import os
from pathlib import Path

from film_edge_repair import sample
from film_edges import write_receipt
from film_timeline_access import FPS, extract_continuous
from media_segments import fingerprint


REVIEW_ARCHIVE = Path('/mnt/AIRHDD/user_workspace/liaolin2/morpho-film-screenings')


def review_source(agent, name):
    source = (agent.WORKSPACE / name).resolve(strict=True)
    if source.is_relative_to(agent.WORKSPACE) and source.is_file():
        return source
    if (source.is_relative_to(REVIEW_ARCHIVE) and source.is_file()
            and source.stat().st_uid == os.getuid()):
        return source
    raise ValueError('剪辑证据须来自个人工作区或个人展映归档。')


def bind(agent, inputs):
    if (set(inputs) - {'source', 'frames', 'question', 'dialogue'}
            or not {'source', 'frames', 'question'} <= inputs.keys()):
        raise ValueError('请指定剪辑版本、实际帧区间和一个关键情节问题。')
    frames = inputs['frames']
    question = inputs['question']
    if (not isinstance(frames, list) or len(frames) != 2
            or any(type(value) is not int for value in frames)
            or not 0 <= frames[0] < frames[1] <= frames[0] + 30 * FPS
            or not isinstance(question, str) or not 0 < len(question.strip()) <= 500):
        raise ValueError('事件审看只接受一个可定位、最长30秒的区间。')
    source = review_source(agent, inputs['source'])
    speech = inputs.get('dialogue')
    if speech is not None:
        if (not isinstance(speech, dict) or set(speech) != {'source_frames', 'text'}
                or not isinstance(speech['text'], str) or not speech['text'].strip()
                or not isinstance(speech['source_frames'], list) or len(speech['source_frames']) != 2
                or any(type(value) is not int for value in speech['source_frames'])
                or not frames[0] <= speech['source_frames'][0] < speech['source_frames'][1] <= frames[1]):
            raise ValueError('附带的同期台词核查须完整落在该事件内。')
    return {**inputs, 'source': str(source), 'source_sha256': fingerprint(source)}


def validate_assessment(report, points):
    finding = report.get('finding')
    observations = report.get('observations')
    if (finding not in {'supported', 'contradicted', 'uncertain'}
            or not isinstance(observations, list) or not 1 <= len(observations) <= 8
            or any(not isinstance(item, dict) or type(item.get('frame')) is not int
                   or item['frame'] not in points or not isinstance(item.get('visible'), str)
                   or not item['visible'].strip() for item in observations)
            or any(not isinstance(report.get(key), str) or not report[key].strip()
                   for key in ('uncertain', 'misread', 'next'))):
        raise ValueError('事件审看须区分指定实帧可见事实、不确定项、可能的误读及下一步。')
    return {key: report[key] for key in ('finding', 'observations', 'uncertain', 'misread', 'next')}


def cut_frame_count(agent, source):
    picture = next(row for row in agent.probe(source)['streams'] if row['codec_type'] == 'video')
    frames = picture.get('nb_frames', '')
    if picture.get('avg_frame_rate') != f'{FPS}/1' or not str(frames).isdigit() or int(frames) <= 0:
        raise ValueError('证据须落在帧数可核对的24fps成片时间线上。')
    return int(frames)


def run(agent, inputs, out):
    from local_story_gateway import active_model, generate_json
    from media_harness_shared.frames import STABLE_OCCLUSION_REVIEW

    source = review_source(agent, inputs['source'])
    digest = fingerprint(source)
    if digest != inputs['source_sha256']:
        raise ValueError('成片已更换，须重新绑定当前版本。')
    start, stop = inputs['frames']
    if stop > cut_frame_count(agent, source):
        raise ValueError('所请求的事件区间超过本版成片。')
    clip = out / 'event.mp4'
    extract_continuous(source, start, stop, clip)
    if cut_frame_count(agent, clip) != stop - start or fingerprint(source) != digest:
        raise ValueError('事件证据没有覆盖指定版本的完整源帧。')
    points = sorted({start + round((stop - start - 1) * index / 7) for index in range(8)})
    evidence = {'source': str(source), 'source_sha256': digest, 'frames': [start, stop],
                'fps': FPS, 'clip': str(clip), 'clip_sha256': fingerprint(clip),
                'sampled_source_frames': points, 'question': inputs['question']}
    pending = out / 'event-review.json'
    write_receipt(pending, {**evidence, 'state': 'continuous_clip_ready'})
    if speech := inputs.get('dialogue'):
        from verify_dsw_film_dialogue import verify
        begin, finish = [(frame - start) / FPS for frame in speech['source_frames']]
        evidence['audio'] = verify(clip, speech['text'], begin, finish, None, on_dsw=True)
    agent.configure_text()
    with agent.film_experience.applying('review'):
        raw = generate_json(
            STABLE_OCCLUSION_REVIEW + '\n你在核查同一版成片的一项关键因果。图片按实际帧号顺序排列。只判断提问涉及的行为、关系或结果。'
            '把确实看到的事情、可能误读及仍缺连续画面或声音的部分分开。若样本不足，选 uncertain 并写需核的精确范围。'
            '同期转写只证明能听见什么；不能单凭抽帧和转写宣称嘴型完全同步或批准成片。'
            '返回 JSON {\"finding\":\"supported|contradicted|uncertain\",\"observations\":[{\"frame\":实际帧号,'
            '\"visible\":\"可见事实\"}],\"uncertain\":\"仍缺什么或写无\",\"misread\":\"可能的具体误读或写无\",'
            '\"next\":\"需要的最小后续动作或写无\"}。'
            + agent.json_text({'question': inputs['question'], 'source_frames': points,
                               'audio': evidence.get('audio')}), 3500,
            images=[sample(clip, (frame - start) / FPS) for frame in points],
        )
    assessment = validate_assessment(raw, points)
    write_receipt(pending, {**evidence, **assessment, 'model': active_model(visual=True), 'state': 'scoped_event_review'})
    return {'artifact': str(pending), 'artifact_sha256': fingerprint(pending), 'finding': assessment['finding'],
            'evidence_clips': {'event': {'clip': str(clip), 'sha256': evidence['clip_sha256']}}}
