from functools import partial
from http.server import SimpleHTTPRequestHandler, HTTPServer
import mimetypes
from pathlib import Path

class CORSRequestHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        # we don't need to set the CORS policies because we don't use anymore SharedArrayBuffer
        # self.send_header('Access-Control-Allow-Origin', '*')
        # self.send_header('Cross-Origin-Opener-Policy', 'same-origin')
        # self.send_header('Cross-Origin-Embedder-Policy', 'credentialless')
        # self.send_header('Cross-Origin-Embedder-Policy', 'require-corp')
        super().end_headers()

if __name__ == '__main__':
    port = 8000
    pyodide_dir = Path(__file__).resolve().parent.parent / "pyodide"
    serve_dir = pyodide_dir if pyodide_dir.is_dir() else Path.cwd()
    server_address = ('127.0.0.1', port)
    mimetypes.add_type('application/javascript', '.js')
    handler = partial(CORSRequestHandler, directory=str(serve_dir))
    httpd = HTTPServer(server_address, handler)
    print(f"Serving {serve_dir} on http://127.0.0.1:{port}")
    httpd.serve_forever()