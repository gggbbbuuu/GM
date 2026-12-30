"""
WebSocket-based HLS resolver for iplayer24.me / strims24.st / hls.st
Connects via WebSocket to receive the m3u8 playlist, writes to temp file,
and keeps updating it in a background thread for live playback.
A tiny HTTP server exposes the file so inputstream.adaptive gets a valid URL.
"""
import re, json, os, ssl, socket, struct, threading, time
from base64 import b64encode
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

try:
    import xbmc, xbmcvfs
    TEMP_DIR = xbmcvfs.translatePath('special://temp/')
except:
    TEMP_DIR = os.path.join(os.environ.get('TEMP', '/tmp'))

_active_threads = {}
_http_server = None
_http_port = 0


class _M3u8Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.lstrip('/')
        if not name.startswith('ws_hls_') or not name.endswith('.m3u8'):
            self.send_error(404)
            return
        filepath = os.path.join(TEMP_DIR, name)
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                data = f.read().encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(data)
        except FileNotFoundError:
            self.send_error(404)

    def log_message(self, *args):
        pass


def _ensure_http_server():
    global _http_server, _http_port
    if _http_server is not None:
        return _http_port
    srv = HTTPServer(('127.0.0.1', 0), _M3u8Handler)
    _http_port = srv.server_address[1]
    _http_server = srv
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return _http_port


_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36'


def _ws_connect(url, origin=None, timeout=10):
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == 'wss' else 80)
    path = parsed.path or '/'

    sock = socket.create_connection((host, port), timeout=timeout)
    if parsed.scheme == 'wss':
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        sock = ctx.wrap_socket(sock, server_hostname=host)

    key = b64encode(os.urandom(16)).decode()
    req = (
        f'GET {path} HTTP/1.1\r\n'
        f'Host: {host}\r\n'
        f'Upgrade: websocket\r\n'
        f'Connection: Upgrade\r\n'
        f'Sec-WebSocket-Key: {key}\r\n'
        f'Sec-WebSocket-Version: 13\r\n'
        f'User-Agent: {_UA}\r\n'
    )
    if origin:
        req += f'Origin: {origin}\r\n'
    req += '\r\n'
    sock.sendall(req.encode())

    resp = b''
    while b'\r\n\r\n' not in resp:
        chunk = sock.recv(4096)
        if not chunk:
            break
        resp += chunk

    if b'101' not in resp.split(b'\r\n')[0]:
        sock.close()
        return None
    return sock


def _ws_send(sock, message):
    data = message.encode('utf-8')
    mask = os.urandom(4)
    frame = bytearray([0x81])
    dlen = len(data)
    if dlen < 126:
        frame.append(0x80 | dlen)
    elif dlen < 65536:
        frame.append(0x80 | 126)
        frame.extend(struct.pack('!H', dlen))
    else:
        frame.append(0x80 | 127)
        frame.extend(struct.pack('!Q', dlen))
    frame.extend(mask)
    frame.extend(bytearray(b ^ mask[i % 4] for i, b in enumerate(data)))
    sock.sendall(frame)


def _ws_recv(sock, timeout=15):
    sock.settimeout(timeout)
    try:
        header = b''
        while len(header) < 2:
            chunk = sock.recv(2 - len(header))
            if not chunk:
                return None
            header += chunk
    except (socket.timeout, OSError):
        return None

    opcode = header[0] & 0x0F
    masked = bool(header[1] & 0x80)
    length = header[1] & 0x7F

    if length == 126:
        length = struct.unpack('!H', _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack('!Q', _recv_exact(sock, 8))[0]

    if masked:
        mask_key = _recv_exact(sock, 4)

    payload = _recv_exact(sock, length)
    if masked:
        payload = bytearray(b ^ mask_key[i % 4] for i, b in enumerate(payload))

    if opcode == 0x08:
        return None
    if opcode == 0x09:
        pong = bytearray([0x8A, 0x80]) + os.urandom(4)
        try:
            sock.sendall(pong)
        except:
            pass
        return _ws_recv(sock, timeout)

    return payload.decode('utf-8', errors='ignore')


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(n - len(buf), 65536))
        if not chunk:
            raise ConnectionError('Connection closed')
        buf.extend(chunk)
    return buf


class _HlsState:
    def __init__(self):
        self.header = ''
        self.segments = []
        self.top = -1

    def parse_full(self, m3u8_text):
        lines = m3u8_text.split('\n')
        hdr = []
        base = 0
        i = 0
        for i, ln in enumerate(lines):
            if ln.startswith('#EXTINF') or ln == '#EXT-X-DISCONTINUITY':
                break
            if ln.startswith('#EXT-X-MEDIA-SEQUENCE:'):
                base = int(ln[22:]) if ln[22:].strip().isdigit() else 0
            hdr.append(ln)
        else:
            i = len(lines)
        self.header = '\n'.join(hdr) + '\n'
        self.segments = []
        cur = ''
        for ln in lines[i:]:
            if not ln:
                continue
            cur += ln + '\n'
            if not ln.startswith('#'):
                self.segments.append(cur)
                cur = ''
        self.top = base + len(self.segments)

    def apply_delta(self, delta):
        if not delta.get('add') or self.top != (delta['seq'] + delta['win'] - len(delta['add'])):
            return False
        self.header = delta.get('hdr', self.header)
        for seg in delta['add']:
            self.segments.append(seg)
        while len(self.segments) > delta['win']:
            self.segments.pop(0)
        self.top = delta['seq'] + delta['win']
        return True

    def build(self):
        return self.header + ''.join(self.segments)


def _updater_thread(token, ws_url, origin, referer, filepath):
    state = _HlsState()
    ws_bases = [ws_url]
    if 'l2.hls.st' not in ws_url:
        ws_bases.append('wss://l2.hls.st/ws')
    ws_idx = 0
    fails = 0

    while token in _active_threads:
        sock = None
        try:
            url = ws_bases[ws_idx % len(ws_bases)]
            sock = _ws_connect(url, origin=origin)
            if not sock:
                raise ConnectionError('WS connect failed')
            fails = 0

            _ws_send(sock, json.dumps({"subscribe": token, "ref": referer or ""}))

            while token in _active_threads:
                msg = _ws_recv(sock, timeout=20)
                if msg is None:
                    break
                if msg.startswith('{'):
                    if state.top < 0:
                        break
                    try:
                        delta = json.loads(msg)
                    except:
                        break
                    if not state.apply_delta(delta):
                        break
                else:
                    state.parse_full(msg)

                try:
                    tmp = filepath + '.tmp'
                    with open(tmp, 'w', encoding='utf-8') as f:
                        f.write(state.build())
                    if os.path.exists(filepath):
                        os.remove(filepath)
                    os.rename(tmp, filepath)
                except:
                    pass
        except:
            fails += 1
            if fails >= 2 and len(ws_bases) > 1:
                ws_idx += 1
                fails = 0
        finally:
            if sock:
                try:
                    sock.close()
                except:
                    pass
        if token in _active_threads:
            time.sleep(2)


def resolve_ws_hls(html, referer):
    token_m = re.search(r'''var\s+TOKEN\s*=\s*["']([a-f0-9]+)["']''', html)
    if not token_m:
        return None
    token = token_m.group(1)

    ws_m = re.search(r'''var\s+WS_BASE\s*=\s*["'](wss?:[^"']+)["']''', html)
    ws_url = ws_m.group(1).replace('\\/', '/') if ws_m else 'wss://l2.hls.st/ws'

    origin_m = re.search(r'''https?://[^/]*(?:iplayer24|hls\.st|strims24)[^/]*''', html)
    origin = origin_m.group(0) if origin_m else referer.rstrip('/')

    filepath = os.path.join(TEMP_DIR, f'ws_hls_{token}.m3u8')

    if token in _active_threads:
        _active_threads.pop(token, None)
        time.sleep(0.5)

    sock = _ws_connect(ws_url, origin=origin)
    if not sock:
        for fb in ['wss://l2.hls.st/ws']:
            if fb != ws_url:
                sock = _ws_connect(fb, origin=origin)
                if sock:
                    ws_url = fb
                    break
    if not sock:
        return None

    try:
        _ws_send(sock, json.dumps({"subscribe": token, "ref": referer or ""}))
        m3u8 = None
        for _ in range(10):
            msg = _ws_recv(sock, timeout=10)
            if msg and not msg.startswith('{'):
                m3u8 = msg
                break
            elif msg is None:
                break
        sock.close()
    except:
        try:
            sock.close()
        except:
            pass
        return None

    if not m3u8 or '#EXTINF' not in m3u8:
        return None

    with open(filepath, 'w', encoding='utf-8') as f:
        f.write(m3u8)

    _active_threads[token] = True
    t = threading.Thread(target=_updater_thread,
                         args=(token, ws_url, origin, referer, filepath),
                         daemon=True)
    t.start()

    port = _ensure_http_server()
    return f'http://127.0.0.1:{port}/ws_hls_{token}.m3u8'
