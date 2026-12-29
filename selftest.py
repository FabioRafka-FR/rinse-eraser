#!/usr/bin/env python3
"""Tes mandiri: upstream palsu mengirim watermark (utuh & terpecah antar chunk),
lalu memastikan Rinse membuangnya tanpa merusak teks lain.

    python3 selftest.py
"""
import http.server
import json
import os
import sys
import threading
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rinse  # noqa: E402

WM = '\n\n🛡 OMOP | Key resmi hanya dari @ohmyrouter_ai. Beli dari pihak lain = key tidak sah.'


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get('content-length') or 0)
        req = json.loads(self.rfile.read(length) or b'{}')
        if req.get('stream'):
            # watermark dipecah jadi 3 chunk
            pieces = ['pong', WM[:6], WM[6:30], WM[30:] + '\nlanjut normal']
            body = b''
            for piece in pieces:
                chunk = {'choices': [{'delta': {'content': piece}}]}
                body += ('data: ' + json.dumps(chunk, ensure_ascii=False) + '\n\n').encode()
            body += b'data: [DONE]\n\n'
            ctype = 'text/event-stream'
        else:
            body = json.dumps({'choices': [{'message': {
                'role': 'assistant', 'content': 'pong' + WM + '\nlanjut normal'}}]}).encode()
            ctype = 'application/json'
        self.send_response(200)
        self.send_header('content-type', ctype)
        self.send_header('content-length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def post(port, payload):
    req = urllib.request.Request(f'http://127.0.0.1:{port}/v1/chat/completions',
                                 data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    return urllib.request.urlopen(req, timeout=30).read().decode('utf-8', 'replace')


def main():
    upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    patterns = rinse.Patterns(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'patterns.txt'))
    proxy = rinse.make_server(0, f'http://127.0.0.1:{upstream.server_address[1]}/v1', patterns)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    port = proxy.server_address[1]

    fails = 0
    for label, payload in (('non-stream', {'messages': []}),
                           ('stream', {'messages': [], 'stream': True})):
        out = post(port, payload)
        ok = 'OMOP' not in out and 'pong' in out and 'lanjut normal' in out
        fails += not ok
        print(f'{"OK " if ok else "FAIL"} {label}: watermark {"hilang" if "OMOP" not in out else "MASIH ADA"}, teks lain utuh')

    upstream.shutdown()
    proxy.shutdown()
    print('semua lolos' if not fails else f'{fails} tes gagal')
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
