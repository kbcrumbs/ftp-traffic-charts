#!/usr/bin/env python3
"""ftpstream: serve the FTP Traffic Charts page with live log updates.

Run it on the FTP server (Python 3.7+, standard library only), as a user that
can read the logs (the adm group, usually); it does not need root:

    sudo -u ftpstream python3 ftpstream.py                       # default log locations
    sudo -u ftpstream python3 ftpstream.py /var/log/xferlog /var/log/vsftpd.log

then from your own machine:

    ssh -L 8470:localhost:8470 you@ftp-server
    open http://localhost:8470

or, to open it straight from other machines on the network, with a password:

    sudo -u ftpstream FTPSTREAM_AUTH='admin:some-password' python3 ftpstream.py --host 0.0.0.0
    open http://ftp-server:8470

It only reads the logs and listens on 127.0.0.1 unless told otherwise. Put the page next to this
script as index.html (or pass --page). Rotated files (xferlog.1, xferlog.2.gz,
...) are loaded as history; the current files are followed for new lines, and
log rotation is handled.

To also show uploads still in progress, name the folder they arrive in. An
upload counts as unfinished while its name starts with a dot (.report.csv),
and as done once it is renamed:

    sudo -u ftpstream python3 ftpstream.py --watch /srv/ftp/inbound

To open it over the internet, by the server's public address, use HTTPS so the
password and the page are encrypted (see the Set up tab for making a certificate):

    sudo -u ftpstream FTPSTREAM_AUTH='admin:some-password' python3 ftpstream.py \
        --host 0.0.0.0 --tls-cert /etc/ftpstream/cert.pem --tls-key /etc/ftpstream/key.pem
"""
import argparse, base64, collections, hmac, glob, gzip, json, os, re, ssl, threading, time, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

DEFAULT_LOGS = ['/var/log/xferlog', '/var/log/vsftpd.log',
                '/var/log/proftpd/xferlog', '/var/log/pureftpd.log']
RING = 50000          # recent lines kept for reconnecting browsers
POLL = 0.5            # seconds between checks of the log files
BOOT = uuid.uuid4().hex[:8]
SCAN = 1.0            # seconds between scans of the --watch folders
IGNORE = {'.ftpquota', '.htaccess', '.message', '.DS_Store', '.listing'}

lock = threading.Condition()
ring = collections.deque(maxlen=RING)   # (seq, name, line)
seq = 0
incoming = {'on': False, 'files': []}    # latest scan of the --watch folders
inc_ver = 0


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


class Watcher:
    """Lists the unfinished uploads (names starting with a dot) in some folders."""
    def __init__(self, dirs, recursive, stall):
        self.dirs, self.recursive, self.stall = dirs, recursive, stall
        self.seen = {}                        # path -> {'first': t, 'samples': deque[(t, size)]}

    def _walk(self, d):
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_file(follow_symlinks=False):
                            if e.name.startswith('.') and e.name not in IGNORE:
                                yield e.path, e.stat(follow_symlinks=False)
                        elif self.recursive and e.is_dir(follow_symlinks=False) and not e.name.startswith('.'):
                            yield from self._walk(e.path)
                    except OSError:
                        continue
        except OSError:
            return

    def scan(self):
        now, files, alive = time.time(), [], set()
        for d in self.dirs:
            for path, st in self._walk(d):
                alive.add(path)
                s = self.seen.get(path)
                if s is None:
                    s = self.seen[path] = {'first': now, 'samples': collections.deque()}
                smp = s['samples']
                smp.append((now, st.st_size))
                while len(smp) > 2 and now - smp[0][0] > 8:
                    smp.popleft()
                t0, z0 = smp[0]
                rate = (st.st_size - z0) / (now - t0) if now - t0 > 0.5 else 0
                rel = os.path.relpath(path, d)
                files.append({'dir': d, 'path': rel, 'size': st.st_size, 'rate': max(0, round(rate)),
                              'age': round(now - s['first']), 'idle': round(max(0, now - st.st_mtime)),
                              'stalled': now - st.st_mtime > self.stall})
        for gone in set(self.seen) - alive:
            del self.seen[gone]
        files.sort(key=lambda f: -f['age'])
        return files[:200]


def watch_loop(watcher):
    global incoming, inc_ver
    last = None
    while True:
        files = watcher.scan()
        if files or last:                     # sizes move while anything is arriving; one more when it empties
            with lock:
                incoming = {'on': True, 'dirs': watcher.dirs, 'files': files}
                inc_ver += 1
                lock.notify_all()
        last = files
        time.sleep(SCAN)


def make_handler(followers, page, auth):
    want = ('Basic ' + base64.b64encode(auth.encode()).decode()) if auth else None

    class H(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        timeout = 60                          # drop connections that never send a request

        def log_message(self, *a):
            pass

        def authorized(self):
            if not want:
                return True
            got = self.headers.get('Authorization', '')
            if hmac.compare_digest(got.encode(), want.encode()):
                return True
            time.sleep(1)                     # slows down password guessing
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
            if u.path == '/incoming':
                with lock:
                    body = json.dumps(incoming).encode()
                return self.send(200, 'application/json', body)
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
                with lock:
                    inc, iv = incoming, inc_ver
                self.wfile.write(b'retry: 3000\n\n' + self.inc_event(inc))
                self.wfile.flush()
                while True:
                    with lock:
                        if seq == last and inc_ver == iv:
                            lock.wait(15)
                        out = [r for r in ring if r[0] > last]
                        inc = incoming if inc_ver != iv else None
                        iv = inc_ver
                    if inc is not None:          # no id: line, so a reconnect still resumes the log by its own id
                        self.wfile.write(self.inc_event(inc))
                    if out:
                        chunk = ''.join(f'id: {BOOT}:{s}\ndata: {json.dumps({"f": f, "l": l})}\n\n'
                                        for s, f, l in out)
                        last = out[-1][0]
                        self.wfile.write(chunk.encode())
                    elif inc is None:
                        self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        @staticmethod
        def inc_event(inc):
            return f'event: incoming\ndata: {json.dumps(inc)}\n\n'.encode()
    return H


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass                                  # failed handshakes, scanners, dropped connections: not worth a traceback


def main():
    import sys
    sys.stdout.reconfigure(line_buffering=True)   # so systemd's journal gets each message straight away
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description='Live FTP traffic charts from xferlog / vsftpd.log')
    ap.add_argument('logs', nargs='*', help='log files to follow (default: the usual locations that exist)')
    ap.add_argument('--port', type=int, default=8470)
    ap.add_argument('--host', default='127.0.0.1',
                    help='address to listen on (default 127.0.0.1; 0.0.0.0 for every network interface)')
    ap.add_argument('--auth', default=os.environ.get('FTPSTREAM_AUTH', ''), metavar='USER:PASSWORD',
                    help='require this sign-in (better: set FTPSTREAM_AUTH, which other users cannot see in ps)')
    ap.add_argument('--page', default=os.path.join(here, 'index.html'))
    ap.add_argument('--watch', action='append', default=[], metavar='DIR',
                    help='folder uploads arrive in; files there whose names start with a dot are shown as '
                         'uploads in progress (repeat for more folders)')
    ap.add_argument('--watch-recursive', action='store_true', help='also look in the folders under each --watch folder')
    ap.add_argument('--stall', type=int, default=300, metavar='SECONDS',
                    help='mark an unfinished upload as stalled when it has not grown for this long (default 300)')
    ap.add_argument('--tls-cert', metavar='PEM', help='serve HTTPS with this certificate (use with --tls-key)')
    ap.add_argument('--tls-key', metavar='PEM', help='private key for --tls-cert')
    a = ap.parse_args()
    if bool(a.tls_cert) != bool(a.tls_key):
        ap.error('--tls-cert and --tls-key go together')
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
    dirs = [os.path.abspath(d) for d in a.watch]
    for d in dirs:
        if not os.path.isdir(d):
            print(f'warning: cannot see the folder {d} yet (will keep trying)')
    if dirs:
        global incoming
        incoming = {'on': True, 'dirs': dirs, 'files': []}
        threading.Thread(target=watch_loop, args=(Watcher(dirs, a.watch_recursive, a.stall),), daemon=True).start()
    srv = QuietServer((a.host, a.port), make_handler(followers, a.page, a.auth))
    srv.daemon_threads = True
    scheme = 'http'
    if a.tls_cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            ctx.load_cert_chain(a.tls_cert, a.tls_key)
        except (OSError, ssl.SSLError) as e:
            ap.error(f'cannot load the certificate or key: {e}')
        # the handshake runs in each connection's own thread, so a slow client can't hold up the others
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
        scheme = 'https'
    print(f'Following {", ".join(logs)}')
    if dirs:
        print(f'Watching {", ".join(dirs)} for unfinished uploads (names starting with a dot)')
    if a.host in ('127.0.0.1', 'localhost', '::1'):
        print(f'Open {scheme}://localhost:{a.port} (through: ssh -L {a.port}:localhost:{a.port} you@this-server)')
    else:
        print(f'Open {scheme}://<this-server>:{a.port}' + (' and sign in' if a.auth else ''))
        if not a.auth:
            print('warning: no password set, so anyone who can reach this port sees account names, '
                  'IP addresses and file names. Set FTPSTREAM_AUTH=user:password.')
        if scheme == 'http':
            print('warning: plain HTTP, so the password and the page cross the network unencrypted. '
                  'Fine on a trusted LAN; over the internet use --tls-cert and --tls-key.')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
