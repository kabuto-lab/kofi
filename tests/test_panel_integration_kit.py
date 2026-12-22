"""Puppets shared by tests/test_panel_integration*.py; contains no tests itself.

A whole bot process on a fake Telegram: the same objects and the same order as
core.telegram.main(), a scripted model, a temporary state folder, a clock that
moves only when a test says so (real time plus a shift), and the real HTTP of
the operator panel on a free local port.  No network, no paid calls, nothing is
sent to people.  Written from the contract (INTERFACES.md), not from the panel
modules: the only things taken from the modules are names of entry points.
"""
import contextlib
import copy
import datetime as _dtm
import hashlib
import http.client
import importlib
import importlib.util
import json
import os
import secrets
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time
import uuid
from datetime import timedelta, timezone
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BOT, CHAT, OTHER, STAFF = 777, 100001, 100002, 100009
API = '/kofe-operator/api/v1/'
PANEL_MODULES = ('panel_contract', 'panel_auth', 'panel_channels', 'panel_handoff', 'panel_chats',
                 'panel_decisions', 'panel_stats', 'panel_service', 'whatsapp')
CLOSED = {'ready_to_checkout': False, 'open_question': False}
READY = {'ready_to_checkout': True, 'open_question': False}
# The only way to the first admin key: its SHA-256 in the environment of the bot.
ADMIN_KEY = 'kofe_' + secrets.token_urlsafe(32)
SENDS = {'sendMessage', 'sendPhoto', 'sendMediaGroup'}


def missing(*names):
    """Modules of other streams that are not in this tree yet."""
    return [n for n in names if not (ROOT / 'core' / (n + '.py')).is_file()]


# ------------------------------------------------------------------ clock

_REAL, _time, _monotonic = _dtm.datetime, time.time, time.monotonic


class Clock:
    """shift: seconds added to the real clock; frozen: a fixed epoch instead of the real clock."""
    shift = 0.0
    frozen = None

    @classmethod
    def epoch(cls):
        return (_time() if cls.frozen is None else cls.frozen) + cls.shift

    @classmethod
    def mono(cls):
        return (_monotonic() if cls.frozen is None else 1000.0) + cls.shift


class _Meta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _REAL)

    def __subclasscheck__(cls, sub):
        return issubclass(sub, _REAL)


class VDatetime(_REAL, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None):
        return _REAL.fromtimestamp(Clock.epoch(), tz)

    @classmethod
    def utcnow(cls):
        return _REAL.fromtimestamp(Clock.epoch(), timezone.utc).replace(tzinfo=None)


def advance(seconds):
    Clock.shift += seconds


@contextlib.contextmanager
def virtual_clock(shift=0.0, frozen=None):
    """Every core module, present or imported later by name, reads Clock."""
    core = Path(sys.modules['core'].__file__).parent if 'core' in sys.modules else ROOT / 'core'
    for path in sorted(core.glob('*.py')):
        if path.stem not in {'__init__', '__main__'}:
            with contextlib.suppress(Exception):
                importlib.import_module('core.' + path.stem)
    Clock.shift, Clock.frozen = float(shift), frozen
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(_dtm, 'datetime', VDatetime))
        stack.enter_context(patch.object(time, 'time', Clock.epoch))
        stack.enter_context(patch.object(time, 'monotonic', Clock.mono))
        for name, module in list(sys.modules.items()):
            if name == 'core' or name.startswith('core.'):
                if getattr(module, 'datetime', None) is _REAL:
                    stack.enter_context(patch.object(module, 'datetime', VDatetime))
                for attr, real, fake in (('time', _time, Clock.epoch), ('monotonic', _monotonic, Clock.mono)):
                    if getattr(module, attr, None) is real:
                        stack.enter_context(patch.object(module, attr, fake))
        yield


# ------------------------------------------------------------------ model

def plan(*ops, workflow=CLOSED, honest='Хорошо.', **extra):
    value = {'plan_version': 1, 'reply': 'Служебная метка.', 'operations': list(ops), 'answers': [],
             'workflow': dict(workflow), 'customer_reply': honest}
    value.update(extra)
    return value


def add(code, evidence, quantity=1):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': quantity, 'recipe': [], 'evidence': evidence}]}


ORDER_TEXT = 'Латте, оформите'
ORDER_PLAN = plan(add('D05', 'Латте'), {'op': 'checkout_request', 'evidence': 'оформите'},
                  workflow=READY, honest='Проверьте заказ.')
TABLE_TEXT = 'Столик на двоих через 2 часа'
TABLE_PLAN = {'act': 'book_table', 'reply': 'Оформлю заявку.', 'guests': 2, 'guests_evidence': 'на двоих',
              'time': {'kind': 'table', 'text': 'через 2 часа', 'value': {'kind': 'relative', 'minutes': 120}},
              'customer_reply': 'Заявка на столик готова к отправке.'}


class Puppet:
    """One scripted answer per guest turn; never a network call. `gate` blocks a turn in progress."""

    def __init__(self):
        self.answer, self.used = None, 0
        self.calls, self.seen = 0, []
        self.gate = None
        self.entered = threading.Event()
        self.usage_records = []

    def arm(self, value):
        self.answer, self.used = copy.deepcopy(value), 0

    def complete(self, messages, *args, **kwargs):
        from core.provider import ProviderError
        text = json.dumps(messages, ensure_ascii=False, default=str)
        self.calls += 1
        self.seen.append(text)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(20)
        if '\\"draft_reply\\"' in text or '"draft_reply"' in text:
            honest = self.answer.get('customer_reply') if isinstance(self.answer, dict) else None
            if not honest:
                raise ProviderError('no repair')
            return {'reply': 'repair', 'customer_reply': honest}
        self.used += 1
        if self.answer is None or self.used > 1:
            raise ProviderError('no scripted answer')
        return copy.deepcopy(self.answer)


# ------------------------------------------------------------------ Telegram

class Telegram:
    """Fake Bot API. Thread-safe: the panel sends from its own threads.

    fail: list of (substring of the text, outcome) used once each; outcome is
    'reject' (explicit 4xx), 'unknown' (timeout) or 'delivered_unknown' (the
    guest got it, the answer was lost).
    log: a JSONL file that survives os._exit.  hook(method, params, stage).
    """
    METHODS = frozenset({"getMe", "getWebhookInfo", "getUpdates", "sendMessage", "sendPhoto",
                         "sendMediaGroup", "answerCallbackQuery", "sendChatAction"})

    def __init__(self, log=None, first_id=5000):
        self.lock = threading.RLock()
        self.calls, self.next_id, self.fail = [], first_id, []
        self.log, self.hook, self.buttons, self.updates = log, None, {}, []

    def _record(self, method, params, files, message_id):
        row = {'method': method, 'params': copy.deepcopy(params), 'message_id': message_id,
               'files': [[f[0], f[1], hashlib.sha256(f[2]).hexdigest(), f[3]] for f in files or []]}
        self.calls.append(row)
        if self.log:
            with open(self.log, 'a', encoding='utf-8') as out:
                out.write(json.dumps(row, ensure_ascii=False) + '\n')
                out.flush()
                os.fsync(out.fileno())
        for line in ((params.get('reply_markup') or {}).get('inline_keyboard') or []):
            for button in line:
                self.buttons[(params.get('chat_id'), button['text'])] = (button['callback_data'], message_id)
                self.buttons[(params.get('chat_id'), button['callback_data'])] = (button['callback_data'], message_id)

    def request(self, method, params, files=None):
        TelegramError = bot_module().TelegramError
        if method not in self.METHODS:
            raise ValueError('Unsupported Telegram method')
        if self.hook:
            self.hook(method, params, 'before')
        with self.lock:
            if method == 'getMe':
                return {'id': BOT, 'is_bot': True, 'username': 'panel_test_bot'}
            if method == 'getWebhookInfo':
                return {'url': ''}
            if method == 'getUpdates':
                ready, self.updates = self.updates, []
                return ready
            if method in {'answerCallbackQuery', 'sendChatAction'}:
                self._record(method, params, files, None)
                return True
            outcome = None
            for rule in list(self.fail):
                if method in SENDS and rule[0] in str(params.get('text') or params.get('caption') or ''):
                    self.fail.remove(rule)
                    outcome = rule[1]
                    break
            if outcome == 'reject':
                raise TelegramError(method, 403)
            if outcome == 'unknown':
                raise TelegramError(method, uncertain=True)
            count = len(json.loads(params['media'])) if method == 'sendMediaGroup' else 1
            ids = [self.next_id + i + 1 for i in range(count)]
            self.next_id += count
            self._record(method, params, files, ids[-1])
        if self.hook:
            self.hook(method, params, 'after')
        if outcome == 'delivered_unknown':
            raise TelegramError(method, uncertain=True)
        result = [{'message_id': i, 'date': int(Clock.epoch())} for i in ids]
        return result if method == 'sendMediaGroup' else result[0]

    def texts(self, chat=None, since=0):
        with self.lock:
            return [c['params'].get('text') or c['params'].get('caption') or '' for c in self.calls[since:]
                    if c['method'] in SENDS and (chat is None or c['params'].get('chat_id') == chat)]


# ------------------------------------------------------------------ the bot process

def bot_module(tree=ROOT):
    """core/telegram.py as the server runs it: `python -m core.telegram` makes it __main__,
    and every `from .telegram import ...` of another module loads a SECOND copy of it."""
    name = 'core.running_telegram'
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(tree) / 'core/telegram.py')
        module = sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


def environment(**extra):
    """Production modes, flags off unless a test turns them on, no secrets."""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith('KOFE_') and not k.upper().endswith(('API_KEY', 'TOKEN'))}
    env.update(KOFE_UNDERSTANDING='llm', KOFE_SEMANTIC_GUARDS='observe', KOFE_REPLY_MODE='verified',
               KOFE_EXPECTED_BOT_ID='', KOFE_EXPECTED_BOT_USERNAME='')
    env.update(extra)
    return env


def panel_on(**extra):
    return environment(KOFE_OPERATOR_API='on', KOFE_PANEL_PORT=str(free_port()),
                       KOFE_PANEL_ADMIN_KEY_SHA256=hashlib.sha256(ADMIN_KEY.encode()).hexdigest(), **extra)


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def rows(path, sql, *args):
    """Read-only look into a live SQLite file, as the contract allows."""
    db = sqlite3.connect(f'file:{Path(path).as_posix()}?mode=ro', uri=True, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(sql, args)]
    finally:
        db.close()


class World:
    """The bot process: same construction order as core.telegram.main()."""

    def __init__(self, state, *, model=None, http=None):
        self.state = Path(state)
        self.model, self.http = model or Puppet(), http or Telegram()
        self.adapter = None
        self.extensions = []
        self.keys = {}
        self.last_update = None

    # -- process
    def start(self):
        from core.paradnaya import Operator
        Adapter, start_extensions = bot_module().Adapter, bot_module().start_extensions
        catalog = ROOT / 'data/paradnaya.json'
        self.state.mkdir(parents=True, exist_ok=True)
        # The panel ticks once a second in production; a test must not wait for that.
        with contextlib.suppress(ImportError, AttributeError):
            service = importlib.import_module('core.panel_service')
            service.TICK_SECONDS = min(service.TICK_SECONDS, 0.05)
        # Values a module keeps for the life of one process; every World is a new process.
        with contextlib.suppress(ImportError, AttributeError):
            handoff = importlib.import_module('core.panel_handoff')
            handoff.RUN = uuid.uuid4().hex
            handoff.PANEL_DOWN.clear()
        self.port = int(os.environ.get('KOFE_PANEL_PORT') or 0)
        self.live = Operator(catalog, self.state / 'paradnaya.sqlite', llm=self.model)
        self.sandbox = Operator(catalog, self.state / 'paradnaya-test.sqlite', llm=self.model, staff_ids=[])
        self.adapter = Adapter(self.live, self.http, self.state / 'telegram.sqlite3', ROOT, test_operator=self.sandbox)
        self.extensions = start_extensions(self.adapter, self.live, self.state, catalog)
        self.adapter.startup()
        self.update_id = max([self.adapter.journal.offset, 1000])
        return self

    def stop(self):
        for service in reversed(self.extensions):
            service.stop()
        self.extensions = []
        if self.adapter is not None:
            self.adapter.journal.close()
            if self.adapter.handoff is not None:
                self.adapter.handoff.close()  # the connection of this, the Telegram, thread
            self.live.close()
            self.sandbox.close()
            self.adapter = None

    # -- guest
    def deliver(self, update):
        self.last_update = update
        since = len(self.http.calls)
        self.http.updates.append(update)
        status, = self.adapter.run_once(timeout=0)
        return status, since

    def turn(self, update, answer, chat, expect):
        self.model.arm(answer)
        status, since = self.deliver(update)
        if expect is not None and status != expect:
            raise AssertionError(f'update status {status!r}, expected {expect!r}')
        advance(2)  # the next guest message is written after this reply was read
        return self.http.texts(chat, since)

    def say(self, text, answer=None, *, chat=CHAT, expect='sent', name='Вера', **fields):
        self.update_id += 1
        message = {'message_id': self.update_id, 'chat': {'id': chat, 'type': 'private'}, 'text': text,
                   'from': {'id': chat, 'is_bot': False, 'first_name': name}, 'date': int(Clock.epoch()), **fields}
        return self.turn({'update_id': self.update_id, 'message': message}, answer, chat, expect)

    def press(self, label, answer=None, *, chat=CHAT, expect='sent', name='Вера'):
        """label: visible text or callback data of a button this chat has received."""
        data, message_id = self.http.buttons.get((chat, label)) or (label, self.http.next_id)
        self.update_id += 1
        query = {'id': f'q{self.update_id}', 'data': data, 'from': {'id': chat, 'is_bot': False, 'first_name': name},
                 'message': {'message_id': message_id, 'chat': {'id': chat, 'type': 'private'},
                             'from': {'id': BOT, 'is_bot': True}, 'date': int(Clock.epoch())}}
        return self.turn({'update_id': self.update_id, 'callback_query': query}, answer, chat, expect)

    def open(self, chat=CHAT):
        self.say('/start', chat=chat)
        self.press('mode:order', chat=chat)

    def quote(self, chat=CHAT):
        """A delivered order summary that waits for the guest's consent."""
        return self.say(ORDER_TEXT, ORDER_PLAN, chat=chat)

    def order(self, chat=CHAT):
        """A guest registers an order himself; returns its number."""
        if not self.http.texts(chat):
            self.open(chat)
        self.quote(chat)
        before = len(self.orders())
        self.say('да', chat=chat)
        found = self.orders()
        if len(found) != before + 1:
            raise AssertionError('the guest could not register an order')
        return found[-1]['id']

    def booking(self, chat=CHAT):
        if not self.http.texts(chat):
            self.open(chat)
        self.say(TABLE_TEXT, TABLE_PLAN, chat=chat)
        before = len(self.bookings())
        self.say('да', chat=chat)
        found = self.bookings()
        if len(found) != before + 1:
            raise AssertionError('the guest could not register a table request')
        return found[-1]['id']

    # -- evidence
    def orders(self):
        return rows(self.state / 'paradnaya.sqlite', 'SELECT * FROM cafe_orders ORDER BY id')

    def bookings(self):
        return rows(self.state / 'paradnaya.sqlite', 'SELECT * FROM table_bookings ORDER BY id')

    def events(self, kind='order'):
        table = {'order': 'order_events', 'booking': 'booking_events'}[kind]
        return rows(self.state / 'paradnaya.sqlite', f'SELECT * FROM {table} ORDER BY id')

    def session(self, chat=CHAT):
        found = rows(self.state / 'paradnaya.sqlite', 'SELECT * FROM order_sessions WHERE customer_id=?',
                     f'telegram:{BOT}:{chat}')
        return found[0] if found else None

    def guest_tables(self):
        """Everything only a guest's own consent may create or change."""
        path = self.state / 'paradnaya.sqlite'
        return {t: rows(path, f'SELECT * FROM {t} ORDER BY rowid') for t in
                ('cafe_orders', 'table_bookings', 'order_events', 'booking_events', 'customer_cancellations',
                 'booking_cancellations', 'booking_quotes')}

    # -- panel
    def key(self, role='operator', name='Бариста'):
        """The first admin comes from the hash in the environment, the rest from that admin."""
        if role == 'admin':
            return ADMIN_KEY
        if role not in self.keys:
            self.keys[role] = self.ok('issueKey', {'name': name, 'role': role}, role='admin')['key']
        return self.keys[role]

    def raw(self, method, path, body=None, headers=None, timeout=15):
        link = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
        try:
            link.request(method, path, body=body, headers=headers or {})
            answer = link.getresponse()
            return answer.status, answer.read(), dict(answer.getheaders())
        finally:
            link.close()

    def call(self, operation, payload=None, *, role='operator', key=None, ip=None, timeout=15):
        token = self.key(role) if key is None else key
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        if ip:
            headers['X-Real-IP'] = ip  # set by nginx; unknown keys are limited per address
        status, body, _ = self.raw('POST', API + operation, json.dumps(payload or {}, ensure_ascii=False).encode('utf-8'),
                                   headers, timeout)
        return status, json.loads(body)

    def ok(self, operation, payload=None, **kw):
        status, answer = self.call(operation, payload, **kw)
        if status != 200 or answer.get('ok') is not True or 'data' not in answer:
            raise AssertionError(f'{operation}: HTTP {status} {json.dumps(answer, ensure_ascii=False)[:400]}')
        return answer['data']

    def error(self, operation, payload=None, **kw):
        """(HTTP status, code); an answer without a short readable message is a defect."""
        status, answer = self.call(operation, payload, **kw)
        if status == 200 or answer.get('ok') is not False:
            raise AssertionError(f'{operation}: an error was expected, got {status} {json.dumps(answer, ensure_ascii=False)[:400]}')
        error = answer['error']
        if set(error) != {'code', 'message'} or not isinstance(error['message'], str) or not 1 <= len(error['message']) <= 300:
            raise AssertionError(f'{operation}: bad error body {error}')
        return status, error['code']

    def wait(self, check, what, timeout=30):  # only a failure waits that long; a loaded server needs it
        end = _monotonic() + timeout
        while _monotonic() < end:
            value = check()
            if value:
                return value
            time.sleep(0.02)
        raise AssertionError('timed out waiting for: ' + what)

    def ticks(self, seconds=0.35):
        """Real time for several ticks of the background thread."""
        service = sys.modules.get('core.panel_service')
        time.sleep(max(seconds, 4 * getattr(service, 'TICK_SECONDS', 1.0)))


def uuid_counter():
    """Deterministic uuid4 for byte comparisons."""
    state = {'n': 0}

    def next_uuid():
        state['n'] += 1
        return uuid.UUID(int=state['n'])
    return patch.object(uuid, 'uuid4', next_uuid)
