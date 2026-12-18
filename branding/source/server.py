import http.server, os, base64, urllib.parse
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
ROOT = os.path.dirname(os.path.abspath(__file__))
class H(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k): super().__init__(*a, directory=ROOT, **k)
    def do_POST(self):
        name = os.path.basename(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["name"][0])
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if name.endswith(".png"): data = base64.b64decode(data.split(b",", 1)[1])
        open(os.path.join(OUT, name), "wb").write(data)
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
http.server.ThreadingHTTPServer(("127.0.0.1", 8123), H).serve_forever()
