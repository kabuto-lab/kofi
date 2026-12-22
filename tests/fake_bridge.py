"""

В процессе теста:
    from fake_bridge import FakeBridge
    bridge = FakeBridge(secret='...', bot_port=18932).start()      # port=0 -> случайный, bridge.port
    bridge.guest('79990000001', 'Латте, оформите')                 # гость пишет; -> id сообщения
    bridge.texts('79990000001')                                    # что гость увидел
    bridge.next('/send/text', status='unknown')                    # исход следующей отправки
    bridge.session('disconnected'); bridge.delay = 2

Отдельным процессом: KOFE_BRIDGE_SECRET=... python fake_bridge.py --port 18933 --bot-port 18932 POST
    /_test/guest {phone,text,name?,quotedId?,quotedFromMe?,forwarded?,timestamp?,id?} -> {id,delivered}
    GET /_test/sent?phone=... -> {sent:[...]} (всё, что дошло до гостя) POST /_test/next
    {path,status,applied?,http?,delay?} исход следующей отправки POST /_test/session
    {status,phone?,reason?} состояние сессии Управляющие адреса /_test/ существуют только здесь, у
    настоящего моста их нет.
"""
import argparse
import base64
import http.client
import http.server
import json
import os
import threading
import time
import urllib.parse

HEADER = 'X-Kofe-Bridge-Secret'


class FakeBridge:
    def __init__(self, secret, bot_port=None, port=0, clock=None):
        self.secret, self.bot_port = secret, bot_port
        self.clock = clock or time.time      # секунды «часов WhatsApp»
        self.delay = 0                       # задержка каждой отправки, с
        self.sent = []                       # дошло до гостя: {kind,phone,chatKey,jid,text,caption,mime,bytes,clientId,messageId,timestamp,at}
        self.calls = []                      # все запросы бота: (path, body)
        self.typing = []
        self.state = {'status': 'connected', 'phone': '79990009999', 'reason': None}
        self.qr = None
        self.known = {}                      # chatKey -> (phone, jid): чаты, где гость написал первым
        self.results = {}                    # clientId -> ответ (идемпотентность)
        self.script = []                     # (path, outcome)
        self.number = 0
        self.lock = threading.RLock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, value):
                body = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _run(self, method):
                size = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(size)
                if self.headers.get(HEADER) != outer.secret:
                    return self._reply(401, {'error': 'unauthorized'})
                try:
                    status, value = outer.handle(method, self.path, json.loads(raw) if raw else None)
                except ConnectionAbortedError:
                    self.close_connection = True   # «обрыв»: ответа нет
                    return None
                self._reply(status, value)

            def do_GET(self):
                self._run('GET')

            def do_POST(self):
                self._run('POST')

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = os.name != 'nt'

            def server_bind(self):
                self.socket.bind(self.server_address)
                self.server_address = self.socket.getsockname()
                self.server_name, self.server_port = self.server_address[:2]

            def handle_error(self, request, client_address):
                pass

        self.server = Server(('127.0.0.1', port), Handler)
        self.port = self.server.server_port

    # ---- управление

    def start(self):
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def next(self, path, status='sent', *, applied=None, http=200, delay=None, drop=False, reason=None, retryable=False):
        """Исход следующей отправки по path. applied: дошло ли сообщение на самом деле
        (по умолчанию да для sent/unknown, нет для failed). drop: оборвать соединение."""
        with self.lock:
            self.script.append((path, {'status': status, 'applied': status != 'failed' if applied is None else applied,
                                       'http': http, 'delay': delay, 'drop': drop, 'reason': reason,
                                       'retryable': retryable}))

    def session(self, status, phone=None, reason=None):
        self.state = {'status': status, 'phone': phone or self.state['phone'], 'reason': reason}

    def texts(self, phone=None):
        return [x['text'] for x in list(self.sent) if x['kind'] == 'text' and (phone is None or x['phone'] == phone)]

    def photos(self, phone=None):
        return [x for x in list(self.sent) if x['kind'] == 'photo' and (phone is None or x['phone'] == phone)]

    def message(self, phone, text, *, id=None, name=None, timestamp=None, type='text', quotedId=None,
                quotedFromMe=None, forwarded=False, jid=None, chatKey=None, **extra):
        with self.lock:
            self.number += 1
            jid = jid or phone + '@s.whatsapp.net'
            return {'id': id or 'GUEST%06d' % self.number, 'chatKey': chatKey or phone, 'phone': phone, 'jid': jid, 'name': name,
                    'timestamp': int(self.clock()) if timestamp is None else timestamp, 'type': type,
                    'text': text, 'quotedId': quotedId, 'quotedFromMe': quotedFromMe, 'forwarded': forwarded, **extra}

    def deliver(self, message, *, secret=None, timeout=5):
        """Одна попытка передать входящее боту. -> (HTTP-код, тело)."""
        body = json.dumps(message, ensure_ascii=False).encode()
        link = http.client.HTTPConnection('127.0.0.1', self.bot_port, timeout=timeout)
        try:
            # own_message / stale_inbound настоящий мост передаёт на /event.
            link.request('POST', '/event' if message.get('event') else '/inbound', body, {HEADER: secret or self.secret, 'Content-Type': 'application/json'})
            answer = link.getresponse()
            raw = answer.read()
        finally:
            link.close()
        if answer.status == 200:
            with self.lock:
                self.known[message.get('chatKey') or message['phone']] = (message['phone'], message['jid'])
        return answer.status, json.loads(raw or b'null')

    def guest(self, phone, text, *, attempts=20, **fields):
        """Гость пишет: тот же id повторяется, пока бот не ответит 200 (как настоящий мост)."""
        message = self.message(phone, text, **fields)
        for _ in range(attempts):
            try:
                status, _ = self.deliver(message)
            except OSError:
                status = 0
            if status == 200:
                return message['id']
            if 400 <= status < 500:
                raise ValueError('bot refused the message: %d' % status)
            time.sleep(0.2)
        raise TimeoutError('bot did not accept the message')

    # ---- запросы бота

    def handle(self, method, path, body):
        if path.startswith('/_test/'):
            return self.control(method, path, body or {})
        if method == 'GET' and path == '/status':
            return 200, dict(self.state)
        if method == 'GET' and path == '/qr':
            return 200, {'qr': self.qr}
        if method != 'POST' or not isinstance(body, dict):
            return 404, {'error': 'not_found'}
        with self.lock:
            self.calls.append((path, body))
        if path == '/connect':
            if self.state['status'] != 'blocked':
                self.session('connecting')
            return 200, {'ok': True}
        if path == '/logout':
            self.session('disconnected', reason='logged_out')
            return 200, {'ok': True}
        if path == '/typing':
            self.typing.append((body.get('chatKey') or body.get('jid'), body.get('on')))
            return 200, {'ok': True}
        if path not in {'/send/text', '/send/photo'}:
            return 404, {'error': 'not_found'}
        return self.send(path, body)

    def send(self, path, body):
        client = body.get('clientId')
        if not isinstance(client, str) or not client:
            return 400, {'error': 'clientId'}
        with self.lock:
            if client in self.results:
                return 200, self.results[client]
            index = next((i for i, (p, _) in enumerate(self.script) if p == path), None)
            outcome = self.script.pop(index)[1] if index is not None else {
                'status': 'sent', 'applied': True, 'http': 200, 'delay': None, 'drop': False, 'reason': None, 'retryable': False}
        pause = self.delay if outcome['delay'] is None else outcome['delay']
        if pause:
            time.sleep(pause)
        with self.lock:
            key = body.get('chatKey') or next((k for k, (phone, jid) in self.known.items() if jid == body.get('jid')
                                               or phone and phone == body.get('phone')), None)
            if key not in self.known:
                return 200, {'status': 'failed', 'messageId': None, 'timestamp': None, 'reason': 'chat_not_allowed', 'retryable': False}
            if self.state['status'] != 'connected':
                # Доказано, что ничего не ушло: этот clientId можно повторить (как у настоящего моста).
                return 200, {'status': 'failed', 'messageId': None, 'timestamp': None,
                             'reason': 'blocked' if self.state['status'] == 'blocked' else 'not_connected', 'retryable': True}
            if outcome['status'] == 'failed' and outcome['retryable']:
                return outcome['http'], {'status': 'failed', 'messageId': None, 'timestamp': None,
                                         'reason': outcome['reason'], 'retryable': True}
            else:
                self.number += 1
                message_id, stamp = 'BOT%06d' % self.number, int(self.clock())
                if outcome['applied']:
                    row = {'kind': path.rsplit('/', 1)[1], 'phone': self.known[key][0], 'chatKey': key, 'jid': self.known[key][1],
                           'text': body.get('text'), 'caption': body.get('caption'), 'mime': body.get('mime'),
                           'bytes': len(base64.b64decode(body['base64'])) if body.get('base64') else None,
                           'clientId': client, 'messageId': message_id, 'timestamp': stamp, 'at': time.time()}
                    self.sent.append(row)
                known = outcome['status'] == 'sent'
                result = {'status': outcome['status'], 'messageId': message_id if known else None,
                          'timestamp': stamp if known else None, 'reason': outcome['reason'], 'retryable': False}
            self.results[client] = result
        if outcome['drop']:
            raise ConnectionAbortedError()
        return outcome['http'], result

    def control(self, method, path, body):
        url = urllib.parse.urlsplit(path)
        if url.path == '/_test/guest':
            fields = {k: body[k] for k in ('id', 'name', 'timestamp', 'type', 'quotedId', 'quotedFromMe', 'forwarded', 'jid', 'event', 'chatKey')
                      if k in body}
            return 200, {'id': self.guest(body['phone'], body.get('text'), **fields), 'delivered': True}
        if url.path == '/_test/sent':
            phone = (urllib.parse.parse_qs(url.query).get('phone') or [None])[0]
            return 200, {'sent': [x for x in list(self.sent) if phone is None or x['phone'] == phone]}
        if url.path == '/_test/next':
            self.next(body['path'], body.get('status', 'sent'), applied=body.get('applied'), http=body.get('http', 200),
                      delay=body.get('delay'), drop=bool(body.get('drop')), reason=body.get('reason'),
                      retryable=bool(body.get('retryable')))
            return 200, {'ok': True}
        if url.path == '/_test/session':
            self.session(body['status'], body.get('phone'), body.get('reason'))
            self.qr = body.get('qr')
            return 200, {'ok': True}
        return 404, {'error': 'not_found'}


def main():
    parser = argparse.ArgumentParser(description='Поддельный мост WhatsApp (только 127.0.0.1)')
    parser.add_argument('--port', type=int, default=18933)
    parser.add_argument('--bot-port', type=int, default=18932)
    args = parser.parse_args()
    secret = os.environ.get('KOFE_BRIDGE_SECRET', '')
    if len(secret) < 32:
        raise SystemExit('KOFE_BRIDGE_SECRET (не короче 32 символов) обязателен')
    bridge = FakeBridge(secret, args.bot_port, args.port)
    print('fake WhatsApp bridge on 127.0.0.1:%d' % bridge.port, flush=True)
    try:
        bridge.server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
