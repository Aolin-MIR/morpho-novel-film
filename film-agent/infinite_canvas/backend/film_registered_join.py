"""Produce a frame-accurate registration candidate from a real cut and source handles."""

from dataclasses import dataclass
from hashlib import sha256
from math import atan2, degrees, hypot
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path

import cv2
import numpy as np

from film_job_debug import record
from film_timeline_access import FPS
from media_segments import fingerprint

FRAMES = 12
CROP_LIMIT = 0.035
COST = 150
EDGES = ('postroll', 'preroll')
GUARDED = frozenset({'native_dialogue', 'subtitle_and_dialogue'})


class Unsuitable(ValueError):
    def __init__(self, reason, **evidence):
        super().__init__(reason)
        self.evidence = evidence


@dataclass(frozen=True)
class Span:
    path: Path
    start: int

    def shifted(self, frames):
        return Span(self.path, self.start + frames)


def command(arguments, *, data=None):
    try:
        return subprocess.run(arguments, input=data, capture_output=True, check=True, timeout=COST).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        diagnostic = (exc.stderr or b'').decode('utf-8', 'replace')[-2000:]
        record('registration-ffmpeg-error', argv=arguments, stderr=diagnostic)
        raise RuntimeError(f'对位候选解码或封装失败。{diagnostic}') from exc


def read(span, count, width, height):
    if count == 0:
        return np.empty((0,height,width,3),np.uint8)
    if span.start < 0:
        raise Unsuitable('no-source-handles', source_frame=span.start)
    data = command([
        'ffmpeg', '-nostdin', '-v', 'error', '-ss', f'{span.start/FPS:.9f}', '-i', str(span.path),
        '-an', '-frames:v', str(count), '-c:v', 'rawvideo', '-threads', '1', '-pix_fmt', 'bgr24',
        '-f', 'rawvideo', '-',
    ])
    if len(data) != count*width*height*3:
        raise Unsuitable('no-source-handles', source_frame=span.start, needed=count,
                         available=len(data)//(width*height*3))
    return np.frombuffer(data, np.uint8).reshape(count, height, width, 3)


def luma(frame):
    h, w = frame.shape[:2]
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY),
                      (min(w, 768), round(h*min(w, 768)/w)), interpolation=cv2.INTER_AREA)


def describe(gray, region):
    rows, cols = gray.shape
    x1,y1,x2,y2 = region
    mask = np.zeros(gray.shape, np.uint8)
    mask[round(y1*rows):round(y2*rows), round(x1*cols):round(x2*cols)] = 255
    points, features = cv2.SIFT_create(nfeatures=550).detectAndCompute(gray, mask)
    if features is None or len(points) < 10:
        raise Unsuitable('too-few-visible-features', features=len(points))
    return np.asarray([p.pt for p in points], np.float32), features


def matches(left, right):
    left_points,left_desc = left
    right_points,right_desc = right
    finder = cv2.BFMatcher(cv2.NORM_L2)

    def nearest(a, b):
        pairs = finder.knnMatch(a, b, k=2)
        return {m.queryIdx:m.trainIdx for pair in pairs if len(pair)==2
                for m,n in [pair] if m.distance < .77*n.distance}

    forward, backward = nearest(right_desc,left_desc), nearest(left_desc,right_desc)
    both = [(index,target) for index,target in forward.items() if backward.get(target)==index]
    if len(both) < 10:
        raise Unsuitable('too-few-shared-features', mutual=len(both))
    a, b = np.array(both).T
    return right_points[a], left_points[b]


def transform(left, right, regions):
    a,b = luma(left),luma(right)
    orig, target = matches(describe(a, regions[0]), describe(b, regions[1]))
    matrix, selected = cv2.estimateAffinePartial2D(orig,target,method=cv2.RANSAC,
                                                   ransacReprojThreshold=2.7,maxIters=1200)
    if matrix is None:
        raise Unsuitable('no-common-similarity')
    mask = selected.ravel().astype(bool)
    height,width = a.shape
    area = cv2.contourArea(cv2.convexHull(target[mask])) / (height*width) if mask.any() else 0
    projected = cv2.transform(orig[None,...],matrix)[0]
    residual = np.linalg.norm(projected-target,axis=1)
    scale = hypot(matrix[0,0],matrix[1,0])
    turn = degrees(atan2(matrix[1,0],matrix[0,0]))
    center = np.array([width/2,height/2])
    shift = np.linalg.norm(matrix[:,:2]@center+matrix[:,2]-center)/hypot(width,height)
    evidence = {'inliers':int(mask.sum()),'mutual_matches':len(orig),'area':round(area,4),
                'within_3px':round(float((residual<3).mean()),4),
                'scale':round(scale,5),'degrees':round(turn,3),'center_shift':round(float(shift),4)}
    if (mask.sum()<9 or area<.016 or (residual<3).mean()<.58
            or not .82 <= scale <= 1.21 or abs(turn)>10 or shift>.10):
        raise Unsuitable('inconsistent-geometry', **evidence)
    matrix[:,2] *= left.shape[1]/width
    return matrix,evidence


def warp(image, matrix, amount):
    h,w = image.shape[:2]
    identity=np.eye(2,3,dtype=np.float64)
    adjusted=identity+amount*(matrix-identity)
    pixels=cv2.warpAffine(image,adjusted,(w,h),borderMode=cv2.BORDER_REFLECT_101)
    valid=cv2.warpAffine(np.full((h,w),255,np.uint8),adjusted,(w,h))==255
    return pixels,valid


def registered_frames(left, right, regions):
    """Solve on successive real frames. Never extrapolate an unsupported motion fit."""
    cv2.setNumThreads(2)
    fitted=[]
    for i in sorted({0,len(left)//3,len(left)*2//3,len(left)-1}):
        try:
            matrix,evidence=transform(left[i],right[i],regions)
        except Unsuitable as exc:
            raise Unsuitable(str(exc), transition_frame=i, **exc.evidence) from exc
        fitted.append((i,matrix,evidence))
    h,w=left.shape[1:3]
    border=np.float64([[0,0],[0,h],[w,0],[w,h]])
    corners=[cv2.transform(border[None,...],matrix)[0] for _,matrix,_ in fitted]
    for (first,*_), (last,*_), before, after in zip(fitted,fitted[1:],corners,corners[1:]):
        delta=float(np.linalg.norm(after-before,axis=1).max()/hypot(w,h))
        if delta>(last-first)*.009:
            raise Unsuitable('motion-out-of-phase', frames=[first,last], corner_delta=round(delta,5))
    output=[]
    for i,(a,b) in enumerate(zip(left,right,strict=True)):
        p=i/(len(left)-1)
        p=p*p*(3-2*p)
        if i in (0,len(left)-1):
            output.append(a if i==0 else b)
            continue
        (first,m1,_),(last,m2,_)=next((x,y) for x,y in zip(fitted,fitted[1:]) if x[0]<=i<=y[0])
        fit=m1+(m2-m1)*((i-first)/(last-first))
        p_left,mask_l=warp(a,cv2.invertAffineTransform(fit),p)
        p_right,mask_r=warp(b,fit,1-p)
        gap=~(mask_l|mask_r)
        if float(gap.mean())>CROP_LIMIT:
            raise Unsuitable('insufficient-picture-at-frame-edges', transition_frame=i,
                             missing=round(float(gap.mean()),4))
        weight=np.where(mask_r & ~mask_l,1.0,np.where(mask_l & ~mask_r,0.0,p)).astype(np.float32)
        output.append(np.round(p_left*(1-weight[...,None])+p_right*weight[...,None]).astype(np.uint8))
    return output,[{'transition_frame':i,'matrix':matrix.round(5).tolist(),**metrics}
                   for i,matrix,metrics in fitted]


def check_handle(base, edge, cut, source, width, height):
    where = cut-1 if edge=='postroll' else cut
    origin = source.start-1 if edge=='postroll' else source.start+FRAMES
    current = read(Span(base,where),1,width,height)[0]
    raw = read(Span(source.path,origin),1,width,height)[0]
    left,right = luma(current),luma(raw)
    difference=float(np.abs(left.astype(np.float32)-right).mean()/255)
    if difference > .035:
        raise Unsuitable('source-framing-or-grade-differs-from-edit', decoded_luma_delta=round(difference,4))
    return round(difference,5)


def protects(start, stop, spans):
    return [p for p in spans if p['kind'] in GUARDED
            and p['timeline_frames'][0]<stop and start<p['timeline_frames'][1]]


def audio(reference, start, stop):
    return command(['ffmpeg','-v','error','-nostdin','-ss',f'{start/FPS:.9f}','-i',str(reference),
                    '-map','0:a:0','-t',f'{(stop-start)/FPS:.9f}','-c:a','pcm_s16le','-ar','48000',
                    '-f','s16le','-'])


def encode(base, frames, start, stop, preview_start, preview_stop, output, width, height):
    """Write a short review copy with the base mix still in sync and bit-identical as PCM."""
    head=read(Span(base,preview_start),start-preview_start,width,height)
    tail=read(Span(base,stop),preview_stop-stop,width,height)
    picture=np.concatenate((head,np.asarray(frames),tail))
    original_audio=audio(base,preview_start,preview_stop)
    with TemporaryDirectory(prefix='join-',dir=output.parent) as directory:
        directory=Path(directory)
        wav=directory/'excerpt.wav'
        raw_video=directory/'picture.mp4'
        command(['ffmpeg','-v','error','-nostdin','-ss',f'{preview_start/FPS:.9f}','-i',str(base),
                 '-t',f'{len(picture)/FPS:.9f}','-map','0:a:0','-c:a','pcm_s16le','-ar','48000',str(wav)])
        command(['ffmpeg','-v','error','-nostdin','-f','rawvideo','-pix_fmt','bgr24','-s',f'{width}x{height}',
                 '-framerate',str(FPS),'-i','-','-an','-c:v','libx264','-threads','2',
                 '-preset','fast','-crf','17','-pix_fmt','yuv420p',str(raw_video)],data=picture.tobytes())
        staged=directory/'candidate.mov'
        command(['ffmpeg','-v','error','-nostdin','-i',str(raw_video),'-i',str(wav),'-map','0:v:0','-map','1:a:0',
                 '-c','copy','-movflags','+faststart',str(staged)])
        proposed_audio=audio(staged,0,len(picture))
        if proposed_audio!=original_audio:
            raise RuntimeError('连续候选的音轨未逐样本保留。')
        staged.replace(output)
    return {'sha256':fingerprint(output),'audio_pcm_sha256':sha256(original_audio).hexdigest(),
            'audio_pcm_bytes':len(original_audio),'video_frames':len(picture)}
