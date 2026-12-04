"""A listening proxy between gpette and a model server (LM Studio, Ollama, any HTTP API):
every request and its answer, with times, appended to a .jsonl file.

    python debug_tools/lm_proxy.py <listen port> <target base url> <out file>
    python debug_tools/lm_proxy.py 1299 http://127.0.0.1:1234 lm.jsonl

Then point gpette at the proxy ([llm] lmstudio_host = "http://127.0.0.1:1299/v1") and
read the file: one JSON object per line, {t, secs, path, status, request, response}.

Use it when a model call fails and you need the exact request gpette sent. It does not
show what the model wrote when the server could not parse it; for LM Studio that is in
`lms log stream --source runtime` (look for "unparsed").
"""
import json
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, TARGET, OUT = int(sys.argv[1]), sys.argv[2].rstrip('/'), sys.argv[3]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _forward(self, body):
        t0 = time.time()
        req = urllib.request.Request(TARGET + self.path, data=body, method=self.command,
                                     headers={'Content-Type': self.headers.get('Content-Type') or 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                status, data = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, data = e.code, e.read()
        with open(OUT, 'a', encoding='utf-8') as f:
            f.write(json.dumps({'t': t0, 'secs': round(time.time() - t0, 3), 'path': self.path, 'status': status,
                                'request': (body or b'').decode('utf-8', 'replace'),
                                'response': data.decode('utf-8', 'replace')}) + '\n')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._forward(None)

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        self._forward(self.rfile.read(n))


ThreadingHTTPServer(('127.0.0.1', PORT), H).serve_forever()
