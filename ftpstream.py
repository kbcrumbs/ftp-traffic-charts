#!/usr/bin/env python3
"""ftpstream: serve the FTP Traffic Charts page with live log updates.

Run it on the FTP server (Python 3.7+, standard library only):

    sudo python3 ftpstream.py                       # default log locations
    sudo python3 ftpstream.py /var/log/xferlog /var/log/vsftpd.log

then from your own machine:

    ssh -L 8470:localhost:8470 you@ftp-server
    open http://localhost:8470

or, to open it straight from other machines on the network, with a password:

    sudo FTPSTREAM_AUTH='admin:some-password' python3 ftpstream.py --host 0.0.0.0
    open http://ftp-server:8470

It only reads the logs and listens on 127.0.0.1 unless told otherwise. Put the page next to this
script as index.html (or pass --page). Rotated files (xferlog.1, xferlog.2.gz,
...) are loaded as history; the current files are followed for new lines, and
log rotation is handled.
"""
import argparse, base64, collections, hmac, glob, gzip, json, os, re, threading, time, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

DEFAULT_LOGS = ['/var/log/xferlog', '/var/log/vsftpd.log',
                '/var/log/proftpd/xferlog', '/var/log/pureftpd.log']
RING = 50000          # recent lines kept for reconnecting browsers
POLL = 0.5            # seconds between checks of the log files
BOOT = uuid.uuid4().hex[:8]

lock = threading.Condition()
ring = collections.deque(maxlen=RING)   # (seq, name, line)
seq = 0


class Follower:
    """Follows one log file by path, surviving rotation and truncation."""
    def __init__(self, path):
        self.path, self.name = path, os.path.basename(path)
        self.fh, self.ino, self.off, self.buf = None, None, 0, b''

    def _open(self):
        try:
            fh = open(self.path, 'rb')
        except OSError:
            return False
        self.fh, self.ino, self.off, self.buf = fh, os.fstat(fh.fileno()).st_ino, 0, b''
        return True

    def start(self):
        if self._open():                      # history covers what is on disk now
            self.fh.seek(0, 2)
            self.off = self.fh.tell()

    def _drain(self):
        data = self.fh.read()
        if not data:
            return []
        self.off += len(data)
        data = self.buf + data
        lines = data.split(b'\n')
        self.buf = lines.pop()
        return [l.decode('utf-8', 'replace').rstrip('\r') for l in lines if l.strip()]

    def poll(self):
        out = []
        if self.fh is None:
            if not self._open():
                return out
        out += self._drain()
        try:
            st = os.stat(self.path)
        except OSError:
            return out                        # moved away, new file not there yet
        if st.st_ino != self.ino or st.st_size < self.off:
            out += self._drain()              # finish the old file, then switch
            self.fh.close()
            if self._open():
                out += self._drain()
        return out

    def head(self):
        """Text of the current file up to what has already been streamed."""
        if self.fh is None:
            return ''
        with open(self.path, 'rb') as f:
            if os.fstat(f.fileno()).st_ino != self.ino:
                return ''
            return f.read(self.off - len(self.buf)).decode('utf-8', 'replace')


def rotated(path):
    """xferlog.1, xferlog.2.gz, xferlog-20261201 ... oldest first."""
    found = [p for p in glob.glob(glob.escape(path) + '[.-]*') if p != path]
    def key(p):
        m = re.search(r'[.-](\d+)(?:\.gz)?$', p)
        n = int(m.group(1)) if m else 0
        return -n if n < 10000 else n         # .1 .2 are newest-first; dates are oldest-first
    return sorted(found, key=key)


def read_any(p):
    try:
        opener = gzip.open if p.endswith('.gz') else open
        with opener(p, 'rb') as f:
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def tail_loop(followers):
    global seq
    while True:
        for fo in followers:
            lines = fo.poll()
            if lines:
                with lock:
                    for l in lines:
                        seq += 1
                        ring.append((seq, fo.name, l))
                    lock.notify_all()
        time.sleep(POLL)


def make_handler(followers, page, auth):
    want = ('Basic ' + base64.b64encode(auth.encode()).decode()) if auth else None

    class H(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *a):
            pass

        def authorized(self):
            if not want:
                return True
            got = self.headers.get('Authorization', '')
            if hmac.compare_digest(got.encode(), want.encode()):
                return True
            body = b'Sign in to see the FTP traffic charts.\n'
            self.send_response(401)
            self.send_header('WWW-Authenticate', 'Basic realm="FTP traffic", charset="UTF-8"')
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False

        def send(self, code, ctype, body):
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.authorized():
                return
            u = urlparse(self.path)
            if u.path in ('/', '/index.html'):
                try:
                    with open(page, 'rb') as f:
                        return self.send(200, 'text/html; charset=utf-8', f.read())
                except OSError:
                    return self.send(404, 'text/plain', f'Put the page at {page} (or pass --page).\n'.encode())
            if u.path == '/history':
                return self.history()
            if u.path == '/events':
                return self.events(parse_qs(u.query).get('since', [''])[0])
            self.send(404, 'text/plain', b'not found\n')

        def history(self):
            files = []
            with lock:                        # files and "since" must match exactly
                since = f'{BOOT}:{seq}'
                for fo in followers:
                    for p in rotated(fo.path):
                        t = read_any(p)
                        if t:
                            files.append({'name': os.path.basename(p), 'text': t})
                    t = fo.head()
                    if t:
                        files.append({'name': fo.name, 'text': t})
            body = json.dumps({'now': time.strftime('%Y-%m-%dT%H:%M:%S'),
                               'since': since, 'files': files}).encode()
            self.send(200, 'application/json', body)

        def events(self, since):
            since = self.headers.get('Last-Event-ID') or since
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            boot, _, n = since.partition(':')
            try:
                last = int(n)
            except ValueError:
                last = -1
            with lock:
                oldest = ring[0][0] if ring else seq + 1
                ok = boot == BOOT and last >= 0 and last <= seq and last >= oldest - 1
            try:
                if not ok:                    # restarted or too far behind: reload
                    self.wfile.write(b'event: reset\ndata: {}\n\n')
                    self.wfile.flush()
                    return
                self.wfile.write(b'retry: 3000\n\n')
                self.wfile.flush()
                while True:
                    with lock:
                        if seq == last:
                            lock.wait(15)
                        out = [r for r in ring if r[0] > last]
                    if out:
                        chunk = ''.join(f'id: {BOOT}:{s}\ndata: {json.dumps({"f": f, "l": l})}\n\n'
                                        for s, f, l in out)
                        last = out[-1][0]
                        self.wfile.write(chunk.encode())
                    else:
                        self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
    return H


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description='Live FTP traffic charts from xferlog / vsftpd.log')
    ap.add_argument('logs', nargs='*', help='log files to follow (default: the usual locations that exist)')
    ap.add_argument('--port', type=int, default=8470)
    ap.add_argument('--host', default='127.0.0.1',
                    help='address to listen on (default 127.0.0.1; 0.0.0.0 for every network interface)')
    ap.add_argument('--auth', default=os.environ.get('FTPSTREAM_AUTH', ''), metavar='USER:PASSWORD',
                    help='require this sign-in (better: set FTPSTREAM_AUTH, which other users cannot see in ps)')
    ap.add_argument('--page', default=os.path.join(here, 'index.html'))
    a = ap.parse_args()
    if a.auth and ':' not in a.auth:
        ap.error('--auth / FTPSTREAM_AUTH must look like user:password')
    logs = a.logs or [p for p in DEFAULT_LOGS if os.path.exists(p)]
    if not logs:
        ap.error('no logs found in the usual places; pass their paths')
    followers = [Follower(p) for p in logs]
    for fo in followers:
        fo.start()
        if fo.fh is None:
            print(f'warning: cannot read {fo.path} yet (will keep trying)')
    threading.Thread(target=tail_loop, args=(followers,), daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(followers, a.page, a.auth))
    srv.daemon_threads = True
    print(f'Following {", ".join(logs)}')
    if a.host in ('127.0.0.1', 'localhost', '::1'):
        print(f'Open http://localhost:{a.port} (through: ssh -L {a.port}:localhost:{a.port} you@this-server)')
    else:
        print(f'Open http://<this-server>:{a.port}' + (' and sign in' if a.auth else ''))
        if not a.auth:
            print('warning: no password set, so anyone who can reach this port sees account names, '
                  'IP addresses and file names. Set FTPSTREAM_AUTH=user:password.')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
