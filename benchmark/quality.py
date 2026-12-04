"""Continuity-prefix quality audit for chapter sequences."""
import functools
import re
import unicodedata

RULES = dict(min_nonspace_chars=500, max_abnormal_ratio=0.002, max_bad_chars=2,
             max_bad_ratio=0.001, max_abnormal_run=7, max_symbol_only_run=79)
COMMON = set('，。！？；：、…—―–“”‘’（）《》〈〉【】〔〕［］｛｝「」『』·•～﹏￥％＋＝－×÷℃°′″→←↑↓※☆★○●◎◇◆□■△▲▽▼♥♡♬♪⊙∠∥∆∞≥≤∩∣∪∈∑∏√∫≠≈⊥∀')


@functools.lru_cache(maxsize=65536)
def regular(char):
    n = ord(char)
    normalized = unicodedata.normalize('NFKC', char)
    if normalized != char:
        return all(regular(c) for c in normalized)
    return (char.isascii() and (char.isalnum() or char in r'''.,!?;:'"()[]{}<>-/\_+=%&@#$*~`|^''')
            or 0x3400 <= n <= 0x9fff or 0x20000 <= n <= 0x323af or 0xf900 <= n <= 0xfaff
            or char in COMMON or 0x00c0 <= n <= 0x052f and unicodedata.category(char).startswith('L')
            or 0xff10 <= n <= 0xff19 or 0xff21 <= n <= 0xff3a or 0xff41 <= n <= 0xff5a)


def quality(text):
    compact = ''.join(text.split())
    size = len(compact)
    abnormal = bad = run = longest = 0
    for c in compact:
        unusual = not regular(c)
        abnormal += unusual
        bad += c == '\ufffd' or unicodedata.category(c) in ('Cc', 'Cs', 'Co', 'Cn')
        run = run + 1 if unusual else 0
        longest = max(longest, run)
    bad += sum(unicodedata.category(c) == 'Cc' and c not in '\n\r\t' and c.isspace() for c in text)
    reasons = []
    if size < RULES['min_nonspace_chars']:
        reasons.append('too_short')
    if abnormal / max(size, 1) > RULES['max_abnormal_ratio']:
        reasons.append('abnormal_symbol_ratio')
    if bad > RULES['max_bad_chars'] or bad / max(size, 1) > RULES['max_bad_ratio']:
        reasons.append('replacement_control_or_invalid_unicode')
    if longest > RULES['max_abnormal_run']:
        reasons.append('abnormal_symbol_run')
    if re.search(r'(?:[^\w]|_){80,}', compact):
        reasons.append('large_symbol_only_block')
    return reasons
