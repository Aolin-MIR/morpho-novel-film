"""Shared timing rules for speech in film plans, direction and audition."""

import re
import unicodedata


NATURAL_SPEECH = (
    '按角色处境和普通交谈的节奏说。重音有变化，连读清楚，句尾自然收住。'
    '迟疑或停顿由眼前事件引起。避免逐字慢念、均匀停顿、拖长尾音或播音腔。'
)
H3_SPEECH = (
    'Use a natural conversational Mandarin pace with connected words and changing emphasis. '
    'Keep any hesitation tied to the scene. Let the last syllable fall naturally.'
)


def speech_units(text):
    return sum(character.isalnum() for character in text)


def narration_fits_draft(text, seconds):
    """Reject only clearly overfilled slots. Actual speech duration controls the edit."""
    return speech_units(text) <= seconds * 5


def normalized_words(text):
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def mandarin_word_match(expected, transcript):
    """Match spoken wording, preserving raw ASR for picture and referent review."""
    script, heard = normalized_words(expected), normalized_words(transcript)
    if not script or not heard:
        return 'mismatch'
    if script == heard:
        return 'exact'
    # These three written pronouns have identical Mandarin pronunciation and tone.
    pronouns = str.maketrans({'她': '他', '它': '他'})
    if script.translate(pronouns) == heard.translate(pronouns):
        return 'pronoun_homophone'
    return 'mismatch'



def semantic_speech_accepted(line):
    review = line.get('semantic_review', {})
    heard = normalized_words(line.get('transcript', ''))
    if review.get('decision') != 'accept' or not heard or line.get('expect_no_dialogue'):
        return False
    if review.get('model') == 'gpt-6-luna':
        return True
    native = line.get('native_review', {})
    observations = native.get('observations')
    return (bool(observations) and native.get('source_sha256') == line.get('sha256')
            and heard == normalized_words(observations[0].get('heard', ''))
            and heard == normalized_words(line.get('expected', '')))


def speech_line_usable(line):
    if line.get('semantic_review', {}).get('decision') in {'repair', 'uncertain'}:
        return False
    return (line.get('exact') is True
            or (bool(line.get('expected')) and bool(line.get('transcript'))
                and mandarin_word_match(line['expected'], line['transcript']) == 'pronoun_homophone')
            or (line.get('word_match') == 'approved_term_homophone' and bool(line.get('approved_term_evidence')))
            or semantic_speech_accepted(line))


def speech_usable(proof):
    if (decision := proof.get('semantic_decision')) is not None:
        return decision == 'accept'
    return proof.get('spoken_words_match', proof.get('transcripts_exact')) is True


def spoken_dialogue(line):
    return line['transcript'].strip() if semantic_speech_accepted(line) else line['expected']


def comparable_numeric_words(text):
    """Compare integers in transcripts without changing substantive words."""
    digits='零一二三四五六七八九'
    units=('','十','百','千')

    def spoken(match):
        value=match[0]
        if len(value)==1 or value.startswith('0'):
            return ''.join(digits[int(digit)] for digit in value)
        parts=[]
        gap=False
        for index, digit in enumerate(value):
            place=len(value)-index-1
            if digit=='0':
                gap=bool(parts)
                continue
            if gap:
                parts.append('零')
                gap=False
            if not (digit=='1' and place==1 and not parts):
                parts.append(digits[int(digit)])
            parts.append(units[place])
        return ''.join(parts)

    text=unicodedata.normalize('NFKC',text)
    return normalized_words(re.sub(r'(?<![0-9.])[0-9]{1,4}(?![0-9.])',spoken,text))


def approved_term_evidence(expected, transcript, terms, pronounce):
    reference=comparable_numeric_words(expected)
    heard=comparable_numeric_words(transcript)
    if len(reference)!=len(heard) or not reference:
        return []
    pronouns=str.maketrans({'她':'他','它':'他'})
    inspected=list(heard.translate(pronouns))
    evidence=[]
    protected=set()
    for term in sorted(set(terms),key=lambda word:(-len(word),word)):
        if not re.fullmatch('[\u3400-\u9fff]{2,12}',term):
            continue
        for match in re.finditer(re.escape(term),reference):
            first,end=match.span()
            candidate=heard[first:end]
            indices=set(range(first,end))
            if term==candidate or indices & protected:
                continue
            tones=pronounce(term)
            if (len(tones)!=len(term) or not all(re.fullmatch('[a-zv]+[1-5]',tone) for tone in tones)
                    or pronounce(candidate)!=tones):
                continue
            inspected[first:end]=list(term.translate(pronouns))
            protected.update(indices)
            evidence.append({'term':term,'heard':candidate,'tone_syllables':tones,'start':first,'end':end})
    return evidence if ''.join(inspected)==reference.translate(pronouns) else []
