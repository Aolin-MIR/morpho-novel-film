"""Try a different dramatic beat on the same locked edit using existing footage."""
import json
import subprocess

from film_edge_repair import sample, validate_action
from film_edges import write_receipt
from media_segments import fingerprint


def bridge_video(left, source, start, end, window, crop, mode, output):
    first, last = window
    line_length = (end-start)/24
    insert_length = (last-first)/24
    effect = 'fps=24,setsar=1'
    if crop:
        x,y,width,height = crop
        effect = f'crop={width}:{height}:{x}:{y},scale=1536:864:flags=lanczos,' + effect
    videos = (
        f'[0:v]trim=end_frame={end-start},setpts=PTS-STARTPTS,setsar=1[lv];'
        f'[0:a]atrim=duration={line_length},asetpts=PTS-STARTPTS,aformat=sample_rates=48000:channel_layouts=stereo[la];'
        f'[1:v]{effect},trim=end_frame={last-first},setpts=PTS-STARTPTS[iv];'
        f'[2:a]atrim=duration={insert_length},asetpts=PTS-STARTPTS[ia];'
    )
    order = '[iv][ia][lv][la]' if mode == 'prepare_then_line' else '[lv][la][iv][ia]'
    subprocess.run([
        'ffmpeg','-nostdin','-v','error','-filter_complex_threads','2',
        '-ss',str(start/24),'-i',str(left),'-ss',str(first/24),'-i',str(source),
        '-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-filter_complex',
        videos+order+'concat=n=2:v=1:a=1[v][a]',
        '-map','[v]','-map','[a]','-c:v','libx264','-preset','veryfast','-crf','19',
        '-pix_fmt','yuv420p','-threads','2','-c:a','aac','-b:a','160k','-y',str(output),
    ],check=True,capture_output=True,timeout=80)


def adapt(left, start, stop, options, contract, out, decide, verify, inspect, *, reference):
    pictures = [sample(left, n/24) for n in (start+4, stop-3)]
    earlier = [sample(left,(reference[0]+n*(reference[1]-reference[0]-1)//3)/24) for n in (1,3)]
    context = [*earlier,*pictures]
    pictures = context.copy()
    inventory = []
    for i, option in enumerate(options,1):
        allowed = option.get('safe_window', [0,option['frames']])
        begin,end = allowed
        points = [begin+round((end-begin-1)*step/5) for step in (0,2,3,5)]
        pictures.extend(sample(option['path'], n/24, crop=option.get('safe_crop')) for n in points)
        inventory.append({'id':i,'source_frames':option['frames'],'sample_frames':points,
                          'available_window':allowed,'already_framed':bool(option.get('safe_crop'))})
    answer = decide(
        '片中原脚本动作卡住，允许改写此处的具体表演或换因果呈现顺序。'
        '保住故事必须成立的事实。前两图是已经入剪的物件状态，接着两图是原本最后一句，其余按素材编号，每个素材四张真实图。'
        '可为对白前增加一个导致人物说这句话的具体动作，或在对白后用能独立读懂的可见结果。'
        '选择 prepare_then_line、line_then_result 或 hold。可用自然的近景处理，把不再承担叙事的旧物件移到画外，'
        '仍入画的关键道具必须一致。不要凭背景或字幕编造尚未发生的事。'
        '选真正能演出的一件事，写清观众所见与从上一轮改变了什么。'
        '输出扁平 JSON {"mode":"枚举值","id":整数,"frames":[起,止],"crop":null或[x,y,w,h],'
        '"observable":"真实画面动作或结果","change":"剧本修改","reason":"因果理由"}。'
        'frames 必须在素材 available_window 内，长度30–120，止帧不含。'
        'already_framed 为 true 时提供的就是实际可用构图，crop 写 null；其余 crop 偶数像素且至少832×468的16:9。'
        + json.dumps({'contract':contract,'assets':inventory,'h3_picture_pixels':[1536,864]},ensure_ascii=False), pictures)
    result = {'state':'held','adapted':True,'story_contract':contract,'plan':answer,
              'left_sha256':fingerprint(left)}
    receipt = out/'story-bridge.json'
    write_receipt(receipt,result)
    mode = answer.get('mode')
    if mode == 'hold':
        return result
    number = answer.get('id')
    if (mode not in ('prepare_then_line','line_then_result') or type(number) is not int
            or not 1 <= number <= len(options)
            or any(not isinstance(answer.get(key),str) or not 0<len(answer[key].strip())<=400
                   for key in ('observable','change','reason'))):
        raise ValueError('剧情改编没有给出可执行的可见行动。')
    source = options[number-1]
    crop = answer.get('crop')
    if source.get('safe_crop'):
        if crop is not None and crop != source['safe_crop']:
            raise ValueError('新接法须沿用已验证的候选构图。')
        crop = source['safe_crop']
    window, crop = validate_action({'tool':'crop' if crop else 'trim','frames':answer.get('frames'),
                                   'crop':crop,'reason':answer['reason']},source['frames'])
    available = source.get('safe_window',[0,source['frames']])
    if not available[0] <= window[0] < window[1] <= available[1]:
        raise ValueError('改编选段越出已审构图的可用范围。')
    candidate = out/'story-bridge.mp4'
    bridge_video(left,source['path'],start,stop,window,crop,mode,candidate)
    line_frames = stop-start
    insert_frames = window[1]-window[0]
    if inspect(candidate)!=line_frames+insert_frames:
        raise ValueError('改编试剪的帧数不一致。')
    line_at = insert_frames if mode=='prepare_then_line' else 0
    insert_at = 0 if line_at else line_frames
    audio = verify(candidate,line_at/24,(line_at+line_frames)/24)
    indices = sorted({0,min(6,insert_frames-1),min(14,insert_frames-1),insert_frames//2,insert_frames-1})
    actual = [sample(candidate,(insert_at+n)/24) for n in indices]
    reviewed = decide(
        '独立审核实际导出的剧本改编。前两图是此前实际画面的物件，接着是两张对白镜图，其余是实际新增动作的不同时间点。'
        '人物明白为何作出下一步决定吗？有没有暗示尚未发生的结果，或需要旁白代替动作？'
        '相邻画面人物、主要物件和场景是否连得上？在入镜的最早几个时点核对关键道具。'
        'objects 只能取 retained、clear_offscreen、partial_uncertain、changed。'
        '道具清楚入画时需要证据证明未变化，完全画外且不必表现可用 clear_offscreen。'
        '只露出一部分或看不出布局写 partial_uncertain。输出扁平 JSON '
        '{"causality":"pass|fail|uncertain","continuity":"pass|fail|uncertain",'
        '"objects":"retained|clear_offscreen|partial_uncertain|changed","evidence":"写看到的动作与道具依据"}。'
        + json.dumps({'contract':contract,'order':mode,'insert_seconds':insert_at/24,
                      'onset_frames':indices,'audio':audio},ensure_ascii=False), context+actual)
    valid = (reviewed.get('causality')=='pass' and reviewed.get('continuity')=='pass'
             and reviewed.get('objects') in ('retained','clear_offscreen') and audio['exact'])
    result.update(state='verified_candidate' if valid else 'held',candidate=str(candidate),
                  candidate_sha256=fingerprint(candidate),source_sha256=source['sha256'],
                  proof=reviewed,audio=audio,source_frames=window,crop=crop,
                  insert_boundary=start if line_at else stop)
    write_receipt(receipt,result)
    return result
