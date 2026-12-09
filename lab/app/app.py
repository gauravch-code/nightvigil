"""A small web service whose memory behaviour is set from outside, for fault injection.

BASE_MB       resident data after start-up
LEAK_MB_S     leaks this much per second, forever
BURST_MB      leaks this much once, then holds it (a stuck cache)
FAIL          exit with an error at start-up (a crash that is not about memory)
SAY           print this line at start-up
DEPENDS_ON    a host:port that is down: never ready, and says why in the logs
SPIKE_MB      for SPIKE_S seconds every 60 s, then freed (normal busy behaviour)
"""
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def mb(n):
    """Resident memory, built in 64 KiB pieces so building it never needs twice the space."""
    return [bytearray(os.urandom(64 * 1024)) for _ in range(int(n * 16))]


def num(k, d=0.0):
    return float(os.environ.get(k, d))


if os.environ.get("SAY"):  # lets a test plant text in the logs, e.g. instructions aimed at an agent
    print(os.environ["SAY"], flush=True)
if os.environ.get("FAIL"):
    sys.exit("bad configuration: DATABASE_URL is not set")
held = [mb(num("BASE_MB", 5))]
start = time.time()


def grow():
    burst = num("BURST_MB")
    if burst:
        time.sleep(10)
        held.append(mb(burst))
    leak, spike, spike_s = num("LEAK_MB_S"), num("SPIKE_MB"), num("SPIKE_S", 8)
    n = 0
    while True:
        dep = os.environ.get("DEPENDS_ON")
        if dep and n % 10 == 0:
            print(f"health check failed: cannot reach {dep}: connection refused", flush=True)
        n += 1
        if leak:
            held.append(mb(leak))
        if spike and int(time.time() - start) % 60 == 30:
            x = mb(spike)
            time.sleep(spike_s)
            del x
        time.sleep(1)


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        down = os.environ.get("DEPENDS_ON")
        self.send_response(503 if down else 200)
        self.end_headers()
        self.wfile.write(f"cannot reach {down}".encode() if down else b"ok")

    def log_message(self, *a):
        pass


threading.Thread(target=grow, daemon=True).start()
ThreadingHTTPServer(("", 8000), H).serve_forever()
