"""Run with the compiled NetworkFailureTests executable as the only argument."""
import http.server
import struct
import subprocess
import sys
import threading
import time


class Media(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", "10000000")
        self.end_headers()
        try:
            for index in range(5 if self.path == "/broken" else 140):
                self.wfile.write(struct.pack(">4sIQII8x", b"GSA1", 8, index * 100000, 48000, 2))
                time.sleep(0.1)
        except ConnectionError:
            pass


if __name__ == "__main__":
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Media) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            subprocess.run([sys.argv[1], "--loopback", str(server.server_port)], check=True, timeout=30)
        finally:
            server.shutdown()
            worker.join()
