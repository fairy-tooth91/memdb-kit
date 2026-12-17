#!/usr/bin/env python3
"""공개 전 점검 — 패키지 전체에서 만든 사람의 회사 · 제품 · 고객 · 사람 · 내부 경로 정보가 0건인가.

금지 낱말은 이 파일에 **해시(sha256 앞 20자)로만** 둔다 — 낱말 자체를 공개 저장소에 싣지 않기 위해서다.
  - 낱말 하나 확인:   python3 tests/test_scrub.py --check 낱말
  - 목록에 더할 해시: python3 tests/test_scrub.py --hash 낱말      (나온 값을 아래 알맞은 집합에 넣는다)
일반 꼴(메일 주소 · 사설/공인 IPv4 · 내부 일감 번호 꼴 · 홈 아래 내부 경로)은 정규식으로 그대로 둔다.

실행: python3 tests/test_scrub.py -v   (DB 필요 없음)
"""

import hashlib
import os
import re
import sys
import unittest

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def h(word):
    return hashlib.sha256(word.encode('utf-8')).hexdigest()[:20]


# 영숫자 낱말 하나(대소문자 무시) — 회사 · 제품 · 고객 이름, 내부 도구 이름, 내부 임시 폴더 번호
BANNED_TOKENS = {
    'b9092c2c24d7bf4535f5', '4a1be785a6bcb1c56a56', '43b2fb063343d36b1f80', '922fdda377cfef2c31f1',
    '3f74887914e3cde250d0', 'cc37389379b6a4e4a80b', '914a6a23646dd021eb17', '60c8ae5a0c637d8411db',
    '153abd95c930e45bc99e', '5eab565ecf5fd249455a',
}
# 영숫자 낱말 하나(대소문자 그대로) — 대문자로 쓰는 제품 약칭(소문자 낱말은 흔한 변수 이름이라 막지 않는다)
BANNED_TOKENS_CS = {
    '360bf3a8254ab93fc69e', '8a6420021ade45a0fa4c', '4881e0e39e2e29ed0b5d',
}
# 이웃한 두 조각(점 · 빗금 · 하이픈으로 이은 것, 소문자) — 경로 · ltree · 도구 이름
BANNED_PAIRS = {
    '2b2f558d2f00e01e28e5', '42fc340f1b81397bd711', '2f043e6787b3edcab2ae', 'd43a64145451ad6193ae',
    'c86f1a95c5f83a1497e5', 'edbf27dc4962f1456e0f', 'e6694cdbb8870909be05', '32a59ec93142c475c2ca',
    '7c07f0ced9d79f65db46', '1d7060dc849507322bd0', '47a08e1c1600a37b4334', '9f5b2056520aecd5354a',
    '962542df54c1370078fe', '2dc1e91a20db02a3e2c3', '0142848dbba59c0662fa', 'c75ef1a3d0ed36d293d0',
    '6c935237796a10c29e94', 'fa36c06e8e21f5f1cf29',
}
# 한글 낱말(조사가 붙어도 걸리게 한글 덩어리의 부분 문자열로 본다)
BANNED_HANGUL = {
    '8ce3a38c30f58968b45b', 'a7c2e67499cb8fe2202a', 'db158caeafb70933b353', 'a0454e4e38e267329910',
}
HANGUL_MAX = 8

# 일반 꼴
IPV4_OK = {'127.0.0.1', '0.0.0.0'}
PATTERNS = [
    ('메일 주소', re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}')),
    ('IPv4', re.compile(r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])')),
    ('내부 일감 번호 꼴(#3xxxx)', re.compile(r'(?<![\w&])#3\d{4}(?!\d)')),
    ('root 홈 경로', re.compile('/' + 'root' + '/')),     # 이 파일 자신에 걸리지 않게 이어 붙임
    ('개인 홈 경로', re.compile(r'/home/[a-z][a-z0-9_-]*/')),
]
SKIP_DIRS = {'.git', '__pycache__', '.venv', 'venv', 'node_modules'}
TEXT_EXT = {'', '.py', '.sh', '.md', '.sql', '.json', '.example', '.txt', '.conf', '.cfg', '.toml', '.yml', '.yaml'}

_TOK = re.compile(r'[A-Za-z0-9]+')
_COMPOUND = re.compile(r'[A-Za-z0-9_./-]+')
_HANGUL = re.compile(r'[가-힣]+')


def files():
    for root, dirs, names in os.walk(KIT):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for n in sorted(names):
            fp = os.path.join(root, n)
            if os.path.splitext(n)[1] in TEXT_EXT and not os.path.islink(fp):
                yield fp


def line_hits(line):
    """한 줄에서 걸린 것 [(종류, 글)]."""
    out = []
    for t in _TOK.findall(line):
        if h(t.lower()) in BANNED_TOKENS:
            out.append(('금지 낱말', t))
        if h(t) in BANNED_TOKENS_CS:
            out.append(('금지 낱말(대문자)', t))
    for t in _COMPOUND.findall(line):
        low = t.lower()
        for sep in './-':
            parts = low.split(sep)
            for a, b in zip(parts, parts[1:]):
                if a and b and h(a + sep + b) in BANNED_PAIRS:
                    out.append(('금지 경로 · 이름', a + sep + b))
    for run in _HANGUL.findall(line):
        for i in range(len(run)):
            for j in range(i + 2, min(len(run), i + HANGUL_MAX) + 1):
                if h(run[i:j]) in BANNED_HANGUL:
                    out.append(('금지 한글 낱말', run[i:j]))
    for name, rx in PATTERNS:
        for m in rx.finditer(line):
            if name == 'IPv4' and m.group(0) in IPV4_OK:
                continue
            out.append((name, m.group(0)))
    return out


def scan():
    hits = []
    for fp in files():
        try:
            with open(fp, encoding='utf-8') as f:
                lines = f.read().splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for n, ln in enumerate(lines, 1):
            for kind, txt in line_hits(ln):
                hits.append(f'{os.path.relpath(fp, KIT)}:{n}: {kind}: {txt}')
    return hits


class Scrub(unittest.TestCase):
    def test_zero_hits(self):
        hits = scan()
        self.assertEqual(hits, [], f'{len(hits)}건\n' + '\n'.join(hits[:50]))

    def test_scanner_catches(self):
        """검사기 자체 확인 — 일반 꼴이 실제로 걸리는가(금지 낱말은 해시라 여기 적지 않는다)."""
        # 예시 글도 이 파일 자신이 걸리지 않게 이어 붙인다
        self.assertTrue(line_hits('mail me: someone' + '@' + 'example.org'))
        self.assertTrue(line_hits('server 10.1.2' + '.3 down'))
        self.assertFalse(line_hits('host=127.0.0.1 port=5432'))
        self.assertTrue(line_hits('see #3' + '1234 for details'))
        self.assertFalse(line_hits('see #12345 · #41111 for details'))
        self.assertTrue(line_hits('cd /ro' + 'ot/x'))
        self.assertGreater(len(list(files())), 15)

    def test_hash_sets_are_hashes(self):
        for s in (BANNED_TOKENS, BANNED_TOKENS_CS, BANNED_PAIRS, BANNED_HANGUL):
            for x in s:
                self.assertRegex(x, r'^[0-9a-f]{20}$')


def main():
    if len(sys.argv) >= 3 and sys.argv[1] in ('--hash', '--check'):
        w = sys.argv[2]
        if sys.argv[1] == '--hash':
            print(h(w) if w != w.lower() or not _TOK.fullmatch(w) else h(w.lower()))
            return 0
        found = [name for name, s, ww in (('BANNED_TOKENS', BANNED_TOKENS, w.lower()),
                                          ('BANNED_TOKENS_CS', BANNED_TOKENS_CS, w),
                                          ('BANNED_PAIRS', BANNED_PAIRS, w.lower()),
                                          ('BANNED_HANGUL', BANNED_HANGUL, w)) if h(ww) in s]
        print(f'{w}: ' + (', '.join(found) if found else '목록에 없음'))
        return 0
    unittest.main()


if __name__ == '__main__':
    sys.exit(main())
