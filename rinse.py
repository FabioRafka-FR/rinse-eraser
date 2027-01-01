#!/usr/bin/env python3
"""Rinse Eraser - proxy lokal yang membilas watermark dari respons LLM.

    python3 rinse.py --listen 8080 --upstream http://127.0.0.1:20128/v1

Arahkan client ke http://127.0.0.1:8080/v1 . Upstream bisa router lokal (xrouter,
9router), provider langsung, atau endpoint OpenAI-compatible apa pun: header auth
diteruskan apa adanya.
"""
import argparse
import http.server
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATTERNS = os.path.join(HERE, 'patterns.txt')
TEXT_FIELDS = ('content', 'reasoning_content', 'reasoning', 'text', 'refusal')

# Pola dari berkas kita sendiri tetap bisa ganas (backtracking eksponensial):
# satu pola berlebih = proxy menggantung diam-diam. Diukur, bukan ditebak.
REDOS_PROBES = ('a' * 20 + 'b', 'ab' * 10 + 'c', 'x' * 18 + '!')
REDOS_BUDGET = 0.05


def too_slow(rx):
    """True kalau pola menghabiskan lebih dari REDOS_BUDGET detik di input adversarial."""
    start = time.perf_counter()
    for probe in REDOS_PROBES:
        try:
            rx.search(probe)
        except Exception:
            return False
        if time.perf_counter() - start > REDOS_BUDGET:
            return True
    return False


# ---------------------------------------------------------------- pola & teks

class Patterns:
    """patterns.txt (+ patterns.local.txt kalau ada), reload otomatis kalau berubah.

    Pola pribadi taruh di patterns.local.txt: file itu tidak ikut di-commit.
    """

    def __init__(self, path):
        base = os.path.dirname(path) or '.'
        pack_dir = os.path.join(base, 'patterns.d')
        packs = sorted(os.path.join(pack_dir, n) for n in os.listdir(pack_dir)
                       if n.endswith('.txt')) if os.path.isdir(pack_dir) else []
        self.paths = [path, os.path.join(base, 'patterns.local.txt')] + packs
        self.stamps = None
        self.compiled = []
        self.reload()

    def reload(self):
        try:
            stamps = tuple((p, os.path.getmtime(p) if os.path.exists(p) else None)
                           for p in self.paths)
        except OSError:
            stamps = None
        if stamps == self.stamps and self.compiled:
            return
        compiled = []
        for path, mtime in stamps or ():
            if mtime is None:
                continue
            with open(path, encoding='utf-8') as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    try:
                        rx = re.compile(line)
                    except re.error as exc:
                        print(f'[rinse] pola dilewati: {line!r} ({exc})', file=sys.stderr)
                        continue
                    if too_slow(rx):
                        print(f'[rinse] pola dilewati (lambat/backtracking ganas): {line!r}',
                              file=sys.stderr)
                        continue
                    compiled.append(rx)
        self.compiled, self.stamps = compiled, stamps


def normalize(text):
    return unicodedata.normalize('NFKC', text)


def strip_invisible(text):
    return ''.join(ch for ch in text if unicodedata.category(ch) != 'Cf')


def probe_map(text):
    """Probe (NFKC, tanpa Cf) + peta indeks probe -> indeks baris asli.

    Zero-width bisa disisipkan di tengah 'OMOP', jadi pencocokan butuh teks
    ternormalisasi. Tapi teks asli tidak boleh ikut dinormalisasi: NFKC mengubah
    karakter yang sah (ﬁ -> fi, ① -> 1) dan membuang Cf memecah emoji ZWJ.
    shortcut: NFKC per karakter, bukan per string; combining mark lintas karakter
    tidak dikomposisi.
    """
    chars, origin = [], []
    for i, ch in enumerate(text):
        if unicodedata.category(ch) == 'Cf':
            continue
        for c in unicodedata.normalize('NFKC', ch):
            chars.append(c)
            origin.append(i)
    return ''.join(chars), origin


def watermark_spans(line, patterns):
    """Rentang [start, end) di baris ASLI yang tertutup pola watermark."""
    probe, origin = probe_map(line)
    spans = []
    for p in patterns:
        for m in p.finditer(probe):
            if m.end() > m.start():
                spans.append((origin[m.start()], origin[m.end() - 1] + 1))
    return spans


def is_watermark(line, patterns):
    return bool(watermark_spans(line, patterns))


def clean_line(line, patterns):
    """Buang watermark dari satu baris; teks lain di baris yang sama dipertahankan apa adanya."""
    spans = sorted(watermark_spans(line, patterns))
    if not spans:
        return line
    merged = [list(spans[0])]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    out, last = [], 0
    for start, end in merged:
        out.append(line[last:start])
        last = end
    out.append(line[last:])
    return ''.join(out)


def clean_text(text, patterns):
    if not isinstance(text, str) or not text:
        return text
    kept = []
    for ln in text.split('\n'):
        cl = clean_line(ln, patterns)
        if cl.strip() or not ln.strip():  # baris WM kosong dibuang, baris asli kosong tetap
            kept.append(cl)
    return '\n'.join(kept)


def text_slots(obj):
    """(kunci, indeks, teks) untuk tiap field teks: string, atau part list multimodal.

    indeks None = field string biasa; angka = posisi di list `content`/`reasoning_content`.
    """
    for name in TEXT_FIELDS:
        val = obj.get(name)
        if isinstance(val, str) and val:
            yield name, None, val
        elif isinstance(val, list):
            for i, part in enumerate(val):
                if isinstance(part, dict) and isinstance(part.get('text'), str) and part['text']:
                    yield name, i, part['text']
                elif isinstance(part, str) and part:
                    yield name, i, part


def set_slot(obj, name, idx, value):
    """Tulis balik hasil pembersihan ke posisi yang sama dengan text_slots()."""
    if idx is None:
        obj[name] = value
    elif isinstance(obj[name][idx], dict):
        obj[name][idx]['text'] = value
    else:
        obj[name][idx] = value


class LineFilter:
    """Menahan baris terakhir yang belum utuh, supaya watermark yang terpecah
    antar chunk streaming tetap dicocokkan dalam keadaan lengkap.

    Baris yang sangat panjang tanpa newline tidak boleh ditahan seluruhnya:
    awalan dilepas setelah TAIL karakter, dan potongan tidak pernah diambil di
    tengah kandidat watermark (match yang mau terpotong menahan cut-nya).
    """

    TAIL = 256

    def __init__(self, patterns):
        self.patterns = patterns
        self.buf = ''

    def feed(self, piece):
        self.buf += piece
        lines = self.buf.split('\n')
        self.buf = lines.pop()
        out = []
        for line in lines:
            cl = clean_line(line, self.patterns)
            if cl.strip() or not line.strip():
                out.append(cl + '\n')
        cut = len(self.buf) - self.TAIL
        if cut > 0:
            for start, _end in watermark_spans(self.buf, self.patterns):
                if start < cut:
                    cut = start
            if cut > 0:
                out.append(clean_line(self.buf[:cut], self.patterns))
                self.buf = self.buf[cut:]
        return ''.join(out)

    def flush(self):
        rest, self.buf = self.buf, ''
        return clean_text(rest, self.patterns) or ''


# ------------------------------------------------------------------- belajar

class Learner:
    """Kumpulkan baris yang berulang di banyak respons -> kandidat pola baru."""

    def __init__(self, path, threshold=3):
        self.path = path
        self.threshold = threshold
        self.lock = threading.Lock()
        self.count = {}
        self.reported = set()

    def end_request(self, lines):
        with self.lock:
            for line in lines:
                line = line.strip()
                if len(line) < 12:
                    continue
                self.count[line] = self.count.get(line, 0) + 1
                if self.count[line] >= self.threshold and line not in self.reported:
                    self.reported.add(line)
                    with open(self.path, 'a', encoding='utf-8') as fh:
                        # kandidat langsung jadi pola: escape, kalau tidak '(' atau '*' di
                        # baris asli jadi regex rusak / backtracking ganas.
                        fh.write(re.escape(line) + '\n')
                    print(f'[rinse] kandidat WM: {line[:90]}', file=sys.stderr)


# -------------------------------------------------------------------- proxy

def make_handler(upstream, patterns, learner):
    upstream = upstream.rstrip('/')

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, fmt, *args):
            if os.environ.get('RINSE_VERBOSE'):
                super().log_message(fmt, *args)

        def _send_chunk(self, blob):
            if blob:
                self.wfile.write(b'%x\r\n' % len(blob) + blob + b'\r\n')
            else:
                self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()

        def _proxy(self):
            patterns.reload()
            length = int(self.headers.get('content-length') or 0)
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ('host', 'content-length', 'connection')}
            headers['accept-encoding'] = 'identity'  # teks polos supaya bisa dibaca
            req = urllib.request.Request(upstream + self.path, data=body,
                                         headers=headers, method=self.command)
            try:
                resp = urllib.request.urlopen(req, timeout=600)
            except urllib.error.HTTPError as exc:
                resp = exc
            except Exception as exc:
                self.send_error(502, f'upstream tidak terjangkau: {exc}')
                return

            ctype = resp.headers.get('content-type', 'application/json')
            self.send_response(getattr(resp, 'status', 200) or 200)
            self.send_header('content-type', ctype)
            self.send_header('transfer-encoding', 'chunked')
            self.end_headers()

            seen = set()
            if 'event-stream' in ctype:
                filters = {}
                arg_filters = {}
                for raw in resp:
                    text = raw.decode('utf-8', 'replace')
                    if not text.startswith('data:'):
                        self._send_chunk(raw)
                        continue
                    data = text[5:].strip()
                    if data == '[DONE]':
                        for name, lf in filters.items():
                            left = lf.flush()
                            if left:
                                self._send_chunk(('data: ' + json.dumps(
                                    {'choices': [{'delta': {name: left}}]},
                                    ensure_ascii=False) + '\n\n').encode())
                        for idx, lf in arg_filters.items():
                            left = lf.flush()
                            if left:
                                self._send_chunk(('data: ' + json.dumps(
                                    {'choices': [{'delta': {'tool_calls': [
                                        {'index': idx, 'function': {'arguments': left}}]}}]},
                                    ensure_ascii=False) + '\n\n').encode())
                        self._send_chunk(raw)
                        continue
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        self._send_chunk(raw)
                        continue
                    for choice in obj.get('choices', []):
                        delta = choice.get('delta') or {}
                        for name, idx, text in text_slots(delta):
                            seen.update(text.split('\n'))
                            if idx is None:
                                lf = filters.setdefault(name, LineFilter(patterns.compiled))
                                delta[name] = lf.feed(text)
                            else:
                                # part list: jangan di-buffer, tipe part bisa berubah di tengah stream
                                set_slot(delta, name, idx, clean_text(text, patterns.compiled))
                        for tc in delta.get('tool_calls') or []:
                            fn = tc.get('function') or {}
                            if fn.get('arguments'):
                                idx = tc.get('index', 0)
                                lf = arg_filters.setdefault(idx, LineFilter(patterns.compiled))
                                fn['arguments'] = lf.feed(fn['arguments'])
                    self._send_chunk(('data: ' + json.dumps(obj, ensure_ascii=False)
                                      + '\n\n').encode())
            else:
                payload = resp.read()
                try:
                    obj = json.loads(payload)
                    for choice in obj.get('choices', []):
                        msg = choice.get('message') or {}
                        for name, idx, text in text_slots(msg):
                            seen.update(text.split('\n'))
                            set_slot(msg, name, idx, clean_text(text, patterns.compiled))
                        if isinstance(choice.get('text'), str) and choice['text']:
                            seen.update(choice['text'].split('\n'))
                            choice['text'] = clean_text(choice['text'], patterns.compiled)
                        for tc in msg.get('tool_calls') or []:
                            fn = tc.get('function') or {}
                            if fn.get('arguments'):
                                fn['arguments'] = clean_text(fn['arguments'], patterns.compiled)
                    payload = json.dumps(obj, ensure_ascii=False).encode()
                except ValueError:
                    payload = strip_invisible(payload.decode('utf-8', 'replace')).encode()
                self._send_chunk(payload)

            self._send_chunk(b'')
            if learner:
                learner.end_request(ln for ln in seen if not is_watermark(ln, patterns.compiled))

        do_GET = do_POST = _proxy

    return Handler


def make_server(port, upstream, patterns, learner=None):
    return http.server.ThreadingHTTPServer(
        ('127.0.0.1', port), make_handler(upstream, patterns, learner))


def main(argv=None):
    ap = argparse.ArgumentParser(description='Rinse Eraser - bilas watermark dari respons LLM')
    ap.add_argument('--listen', type=int, default=8080, help='port lokal (default 8080)')
    ap.add_argument('--upstream', required=True, help='base URL upstream, mis. http://127.0.0.1:20128/v1')
    ap.add_argument('--patterns', default=DEFAULT_PATTERNS, help='file pola (default patterns.txt)')
    ap.add_argument('--learn', metavar='FILE', help='catat baris berulang sebagai kandidat pola')
    args = ap.parse_args(argv)

    patterns = Patterns(args.patterns)
    learner = Learner(args.learn) if args.learn else None
    server = make_server(args.listen, args.upstream, patterns, learner)
    print(f'[rinse] http://127.0.0.1:{args.listen}/v1  ->  {args.upstream.rstrip("/")}'
          f'  ({len(patterns.compiled)} pola)', file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == '__main__':
    sys.exit(main())
