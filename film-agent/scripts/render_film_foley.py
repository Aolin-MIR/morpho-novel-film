"""Render nonverbal Foley: impact, room air and ocean foam as separate editable stems."""
import argparse
import json
from hashlib import sha256
from pathlib import Path
import wave

import numpy as np

RATE = 48000


def colored_noise(rng, count, low, high):
    noise = rng.normal(0., 1., count)
    freq = np.fft.rfftfreq(count, 1 / RATE)
    mask = (1 - np.exp(-(freq / low) ** 2)) * np.exp(-(freq / high) ** 2)
    result = np.fft.irfft(np.fft.rfft(noise) * mask, n=count)
    return result / max(.001, result.std())


def time_axis(seconds):
    return np.arange(round(seconds * RATE)) / RATE


def faded(t, duration, fade_in, fade_out):
    return np.minimum(1., t / fade_in) * np.minimum(1., np.maximum(0., duration - t) / fade_out)


def ocean(rng, seconds):
    t = time_axis(seconds)
    count = len(t)
    swells = np.maximum(0., .47 + .32 * np.sin(2.35 * t - .73) +
                        .21 * np.sin(3.41 * t + .45 * np.sin(.57 * t))) ** 1.7
    foam = np.maximum(0., .37 + .35 * np.sin(2.35 * (t - .33) - .73) +
                      .18 * np.sin(4.82 * t)) ** 2
    low = colored_noise(rng, count, 45, 300) * (.065 + .085 * swells)
    airy = colored_noise(rng, count, 210, 1210) * (.025 + .100 * swells)
    hiss = colored_noise(rng, count, 1650, 5900) * (.009 + .16 * foam)
    return np.tanh(low + airy + hiss) * faded(t, seconds, .3, 1.25)


def interior(rng, seconds):
    t = time_axis(seconds)
    count = len(t)
    breeze = .71 + .19 * np.sin(.56 * t) + .10 * np.sin(1.53 * t + .27 * np.sin(.9 * t))
    air = (.026 * colored_noise(rng, count, 90, 240) +
           .017 * colored_noise(rng, count, 380, 1550)) * breeze
    return air * faded(t, seconds, .24, 1.3)


def wet_steps(rng, seconds, beats):
    t = time_axis(seconds)
    data = interior(rng, seconds) * .51
    step_time = time_axis(.33)
    n = step_time.size
    for i, at in enumerate(beats):
        left = i % 2 == 0
        impact = np.minimum(1, step_time / .006) * np.exp(-step_time / (.053 if left else .043))
        cloth = np.minimum(1, step_time / .035) * np.exp(-step_time / .12)
        spray = np.minimum(1, step_time / .018) * np.exp(-step_time / .052)
        part = impact * (.11 * colored_noise(rng, n, 62, 270) + .10 * colored_noise(rng, n, 285, 750))
        part += .036 * cloth * colored_noise(rng, n, 560, 1450)
        part += .042 * spray * colored_noise(rng, n, 2100, 4800)
        start = round(at * RATE)
        if start < 0 or start + n > t.size:
            raise ValueError('Footstep extends past the requested stem.')
        data[start:start+n] += part * (.75 + .25 * rng.random())
    return np.tanh(data) * faded(t, seconds, .04, .25)


def render_stem(material, seconds, identity, output):
    from film_score import FOLEY, foley_duration_limit

    if material not in FOLEY or not .08 <= seconds <= foley_duration_limit(material):
        raise ValueError('拟音须选择已登记的声音机制和真实时长。')
    rng=np.random.default_rng(int.from_bytes(sha256(identity.encode()).digest()[:8],'big'))
    t=time_axis(seconds)
    count=t.size
    if material=='sea':
        samples=ocean(rng,seconds)
    elif material=='room-air':
        samples=interior(rng,seconds)
    elif material=='outdoor-wind':
        swell=.3+.5*np.sin(1.9*t+.7)**2
        samples=.095*swell*colored_noise(rng,count,60,480)+.027*colored_noise(rng,count,450,3700)
    elif material=='insect-buzz':
        position = np.sin(2.3*t + rng.uniform(0, 2*np.pi))
        wing_rate = 198 + 31*position + 6*np.sin(13.7*t)
        phase = 2*np.pi*np.cumsum(wing_rate)/RATE
        flybys = .12 + .76*(.5 + .5*position)**2
        harmonics = sum(gain*np.sin(number*phase + number*.19)
                        for number, gain in ((1,.070),(2,.039),(3,.021),(5,.012)))
        samples = flybys * (harmonics + .008*colored_noise(rng,count,250,2600))
    elif material=='fabric-contact':
        touch = np.minimum(1,t/.028)*np.exp(-t/.19)
        crease = np.sin(38*t+.6*np.sin(15*t))**2
        samples = touch*(.035*colored_noise(rng,count,260,1800) +
                         .024*crease*colored_noise(rng,count,1100,5100))
    elif material=='dry-fabric-drag':
        movement = .42 + .58 * np.sin(2.7*t + .34*np.sin(7.7*t))**2
        grain = .056*colored_noise(rng,count,135,840) + .018*colored_noise(rng,count,940,3100)
        samples = movement*grain*faded(t,seconds,min(.19,seconds/5),min(.34,seconds/4))
    elif material=='low-engine':
        rpm = 38 + 2.3*np.sin(1.6*t) + 1.4*np.sin(.72*t+.5)
        phase = 2*np.pi*np.cumsum(rpm)/RATE
        mass = .13*np.sin(phase) + .07*np.sin(2*phase+.31) + .036*np.sin(3*phase+.59)
        breath = .026*colored_noise(rng,count,24,170)
        samples = (mass+breath)*(.72+.22*np.sin(2.35*t)**2)*faded(t,seconds,min(.36,seconds/4),min(.55,seconds/4))
    elif material=='paper':
        flutter=np.sin(16*t)+.43*np.sin(43*t+.7)
        samples=.12*colored_noise(rng,count,850,6100)*(.18+.82*(flutter>0))*np.exp(-4*t)
    elif material=='wet-step' and seconds>=.38:
        samples=wet_steps(rng,seconds,[.017])
    else:
        attack=np.minimum(1,t/.005)
        if material=='metal-contact':
            resonance=sum(a*np.sin(2*np.pi*f*t)*np.exp(-d*t)
                          for a,f,d in ((.13,618,13),(.065,1177,23),(.045,2080,32)))
            samples=attack*(resonance+.10*colored_noise(rng,count,770,6700)*np.exp(-32*t))
        elif material=='wood-contact':
            resonance=.14*np.sin(2*np.pi*143*t)*np.exp(-42*t)
            samples=attack*(resonance+.15*colored_noise(rng,count,80,980)*np.exp(-25*t))
        else:
            raise ValueError('湿地脚步至少需要0.38秒才能保留实际踩踏。')
    samples=samples*faded(t,seconds,min(.012,seconds/5),min(.1,seconds/4))
    staged=output.with_suffix('.part')
    with wave.open(str(staged),'wb') as stem:
        stem.setparams((1,2,RATE,0,'NONE','not compressed'))
        stem.writeframes(np.asarray(np.clip(samples,-.99,.99)*32767,dtype='<i2').tobytes())
    staged.replace(output)


def materialize_stem(material, seconds, source, output_dir):
    """Build and verify a real stem before it is eligible for a mix."""
    from film_edges import write_receipt

    identity=json.dumps([material,source,seconds],ensure_ascii=False,separators=(',',':'))
    path=output_dir/f'foley-{sha256(identity.encode()).hexdigest()[:24]}.wav'
    if not path.is_file():
        render_stem(material,seconds,identity,path)
    with wave.open(str(path),'rb') as stem:
        frames=stem.getnframes()
        if (stem.getnchannels(),stem.getsampwidth(),stem.getframerate(),frames)!=(1,2,RATE,round(seconds*RATE)):
            raise ValueError(f'生成拟音的格式或帧数与要求不符：{path.name}')
        samples=stem.readframes(frames)
        if len(samples)!=2*frames or not any(samples):
            raise ValueError(f'生成拟音没有可混音的完整波形：{path.name}')
    write_receipt(path.with_suffix('.generation.json'),
                  {'asset':material,'source':source,'duration_seconds':frames/RATE,
                   'codec':'pcm_s16le','sample_rate':RATE,'channels':1,'artifact':str(path),
                   'sha256':sha256(path.read_bytes()).hexdigest()})
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('material', choices=('sea', 'air', 'wet-steps'))
    parser.add_argument('seconds', type=float)
    parser.add_argument('output', type=Path)
    parser.add_argument('--beat', type=float, action='append', default=[])
    args = parser.parse_args()
    if not 1 <= args.seconds <= 60 or (args.material == 'wet-steps') != bool(args.beat):
        parser.error('Provide a 1–60 second duration and beats only for the footstep stem.')
    rng = np.random.default_rng(1996)
    if args.material == 'wet-steps':
        samples = wet_steps(rng, args.seconds, args.beat)
    else:
        samples = {'sea': ocean, 'air': interior}[args.material](rng, args.seconds)
    staged = args.output.with_suffix('.part')
    with wave.open(str(staged), 'wb') as output:
        output.setparams((1, 2, RATE, 0, 'NONE', 'not compressed'))
        output.writeframes(np.asarray(np.clip(samples, -.99, .99) * 32767, dtype='<i2').tobytes())
    staged.replace(args.output)


if __name__ == '__main__':
    main()
