"""Shared harness of the WhatsApp tests: the real channel (its threads, HTTP
and SQLite files) against the fake bridge; a puppet model and a virtual clock
(datetime patched in every core module, as in test_consent_timing)."""
import contextlib
import copy
import datetime as _dtm
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import core.whatsapp as wa
from core.paradnaya import Operator
from core.provider import ProviderError
from core.telegram import Adapter
from fake_bridge import FakeBridge

ROOT = Path(__file__).resolve().parents[1]
SECRET = 'test-bridge-secret-0123456789abcdef0123'
GUEST = '79990000001'
C = 'whatsapp:' + GUEST
CLOSED = {'ready_to_checkout': False, 'open_question': False}
READY = {'ready_to_checkout': True, 'open_question': False}
_REAL = _dtm.datetime
CLOCK = {'base': None, 'offset': 0.0}


class _Meta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _REAL)

    def __subclasscheck__(cls, sub):
        return issubclass(sub, _REAL)


class VDatetime(_REAL, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None):
        value = CLOCK['base'] + timedelta(seconds=CLOCK['offset'])
        return value.astimezone(tz) if tz is not None else value.astimezone().replace(tzinfo=None)

    @classmethod
    def utcnow(cls):
        return (CLOCK['base'] + timedelta(seconds=CLOCK['offset'])).replace(tzinfo=None)


def now():
    return VDatetime.now(timezone.utc).timestamp()


def advance(seconds):
    CLOCK['offset'] += seconds


def P(*ops, workflow=CLOSED, honest='Хорошо.', **extra):
    value = {'plan_version': 1, 'reply': 'Служебная метка.', 'operations': list(ops), 'answers': [],
             'workflow': dict(workflow), 'customer_reply': honest}
    value.update(extra)
    return value


def add(code, evidence):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': 1, 'recipe': [], 'evidence': evidence}]}


def checkout(evidence):
    return {'op': 'checkout_request', 'evidence': evidence}


def table(gev='на двоих', tev='через 2 часа'):
    return {'act': 'book_table', 'reply': 'Оформлю заявку.', 'guests': 2, 'guests_evidence': gev,
            'time': {'kind': 'table', 'text': tev, 'value': {'kind': 'relative', 'minutes': 120}},
            'customer_reply': 'Заявка на столик готова к отправке.'}


class Puppet:
    """Plans by guest text (the last user line); no plan = the model is down."""

    def __init__(self):
        self.plans, self.calls, self.latency = {}, 0, 0.0

    def arm(self, text, plan):
        self.plans[text] = copy.deepcopy(plan)

    def complete(self, messages, *args, **kwargs):
        text = ' '.join(str(m.get('content')) for m in messages)
        if '"draft_reply"' in text:
            raise ProviderError('no repair')
        self.calls += 1
        if self.latency:
            time.sleep(self.latency)
        for key, plan in self.plans.items():
            if key in str(messages[-1].get('content')):
                return copy.deepcopy(plan)
        raise ProviderError('no scripted answer')


class Base(unittest.TestCase):
    panel = 'off'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(('KOFE_', 'OPENROUTER'))}
        env.update(KOFE_UNDERSTANDING='llm', KOFE_SEMANTIC_GUARDS='observe', KOFE_TYPING='off',
                   KOFE_REPLY_MODE='verified', KOFE_OPERATOR_API=self.panel, KOFE_BRIDGE_SECRET=SECRET,
                   KOFE_BRIDGE_BOT_PORT='0')
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        CLOCK['base'], CLOCK['offset'] = _REAL.now(timezone.utc).replace(microsecond=0), 0.0
        stack.enter_context(patch.object(_dtm, 'datetime', VDatetime))
        for name, module in list(sys.modules.items()):
            if (name == 'core' or name.startswith('core.')) and getattr(module, 'datetime', None) is _REAL:
                stack.enter_context(patch.object(module, 'datetime', VDatetime))
        self.state = Path(self.tmp.name)
        self.model = Puppet()
        self.main = Operator(ROOT / 'data/paradnaya.json', self.state / 'paradnaya.sqlite', llm=self.model, staff_ids=[900])
        self.addCleanup(self.main.close)
        self.bridge = FakeBridge(SECRET, clock=now).start()
        self.addCleanup(self.bridge.stop)
        os.environ['KOFE_BRIDGE_PORT'] = str(self.bridge.port)
        self.telegram = SimpleNamespace(stopping=False, bot_id=None)
        self.channel = None
        self.addCleanup(lambda: self.channel and self.channel.stop())
        self.start()

    def start(self):
        self.channel = wa.start_whatsapp(adapter=self.telegram, operator=self.main, state_dir=self.state,
                                         catalog_path=ROOT / 'data/paradnaya.json', services=[])
        self.channel._bridge.pause = lambda seconds: None
        self.bridge.bot_port = self.channel.port

    def rows(self, query, *args):
        db = sqlite3.connect(self.state / 'whatsapp.sqlite3', timeout=10)
        try:
            return db.execute(query, args).fetchall()
        finally:
            db.close()

    def settle(self, timeout=20):
        """Until every accepted message is handled."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.rows('SELECT 1 FROM wa_inbound WHERE done=0'):
                return
            time.sleep(0.01)
        self.fail('the channel did not finish the queue')

    def say(self, text, plan=None, *, phone=GUEST, step=5, **fields):
        """One guest message and what the guest got in return (joined texts)."""
        advance(step)
        if plan is not None:
            self.model.arm(text, plan)
        before = len(self.bridge.texts(phone))
        self.last = self.bridge.guest(phone, text, **fields)
        self.settle()
        return '\n'.join(self.bridge.texts(phone)[before:])

    def outcomes(self):
        return [row[0] for row in self.rows('SELECT state FROM updates ORDER BY update_id')]

    def orders(self, customer=C):
        return [(x['id'], x['status'], x['total_rub']) for x in self.main.store.list_orders(customer)]

    def bookings(self, customer=C):
        return [(x['id'], x['status'], x['guests']) for x in self.main.store.list_bookings(customer)]

    def session(self, customer=C):
        return self.main.store.get_session(customer)

    def quote(self, text='Латте, оформите', **fields):
        code, name = ('D04', 'Капучино') if text.startswith('Капучино') else ('D05', 'Латте')
        return self.say(text, P(add(code, name), checkout('оформите'), workflow=READY, honest='Проверьте заказ.'), **fields)

    def ask_table(self, text='Столик на двоих через 2 часа', **fields):
        return self.say(text, table(), **fields)
