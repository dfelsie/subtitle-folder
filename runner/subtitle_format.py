"""Format timestamped words into readable, non-overlapping SRT captions."""
import math
import re
import textwrap


def timestamp(milliseconds):
    hours, remaining = divmod(milliseconds, 3600000)
    minutes, remaining = divmod(remaining, 60000)
    seconds, ms = divmod(remaining, 1000)
    return f'{hours:02}:{minutes:02}:{seconds:02},{ms:03}'


def format_srt(words):
    """Keep every recognized word, with up to two 42-character lines per cue.

    Raw token ends can extend into the next word. Use the next cue's start as
    the upper bound, and combine tiny sentence fragments before padding pauses.
    """
    normalized = []
    for item in words:
        text = item['word'].strip()
        if not text:
            continue
        start, end = float(item['startTime']), float(item['endTime'])
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
            raise ValueError('Invalid FluidAudio word timestamps')
        if normalized and start < normalized[-1]['start'] - .001:
            raise ValueError('FluidAudio words have backwards timestamps')
        normalized.append(dict(text=text, start=start, end=end))
    groups, current = [], []

    def joined(group):
        return ' '.join(w['text'] for w in group)

    def fits(text):
        return len(textwrap.wrap(text, 42, break_long_words=False, break_on_hyphens=False)) <= 2

    for word in normalized:
        if current:
            gap = word['start'] - current[-1]['end']
            elapsed = current[-1]['end'] - current[0]['start']
            sentence_end = bool(re.search(r'[.!?][\"\u201d\u2019\')]*$', current[-1]['text']))
            if (gap > .8 or not fits(joined(current + [word]))
                    or (word['start'] - current[0]['start'] >= 5.5)
                    or (sentence_end and elapsed >= 1.0 and len(joined(current)) >= 12)):
                groups.append(current)
                current = []
        current.append(word)
    if current:
        groups.append(current)

    # Avoid one-word flashes left at a hard line/span boundary when they can be
    # joined to a neighboring cue without sacrificing the reading layout.
    index = 0
    while index < len(groups):
        group = groups[index]
        if group[-1]['end'] - group[0]['start'] < .8:
            if (index + 1 < len(groups) and groups[index+1][0]['start']-group[-1]['end'] <= .8
                    and groups[index+1][-1]['end']-group[0]['start'] <= 6
                    and fits(joined(group+groups[index+1]))):
                groups[index:index+2] = [group+groups[index+1]]
                continue
            if (index and group[0]['start']-groups[index-1][-1]['end'] <= .8
                    and group[-1]['end']-groups[index-1][0]['start'] <= 6
                    and fits(joined(groups[index-1]+group))):
                groups[index-1:index+1] = [groups[index-1]+group]
                index -= 1
                continue
        index += 1

    cues = []
    for index, group in enumerate(groups):
        start = round(group[0]['start']*1000)
        text = joined(group)
        # Add a little reading time in pauses, capped at six seconds and at the
        # next cue. Never move words earlier or overlap adjacent captions.
        natural_end = round(group[-1]['end']*1000)
        desired = min(6000, max(1000, math.ceil(len(text)/20*1000)))
        end = max(natural_end, start+desired)
        if index+1 < len(groups):
            end = min(end, round(groups[index+1][0]['start']*1000))
        if end <= start:
            raise ValueError('Word timing cannot produce a positive subtitle span')
        lines = textwrap.wrap(text, 42, break_long_words=False, break_on_hyphens=False)
        cues.append(f'{index+1}\n{timestamp(start)} --> {timestamp(end)}\n'+'\n'.join(lines))
    return '\n\n'.join(cues) + ('\n' if cues else '')
