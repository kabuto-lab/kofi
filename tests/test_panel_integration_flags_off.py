"""Panel and WhatsApp switched off: the bot must be the earlier version, byte for byte.

core.telegram.main() itself runs in a separate process over a scripted set of dialogues (orders,
tables, cancellation, photos, staff, forwards, stale buttons, test scenarios, rejected and unknown
sends, a restart on the same state). Every Telegram request in order, everything the model was
given, every table of every database and the list of files are compared with the recording of the
earlier version. Clock and uuid4 are fixed; only SQLite's own CURRENT_TIMESTAMP columns of the
journal are left out.

Recording (only from a tree that is the released, or a later release whose behaviour change was
decided): python -B tests/test_panel_integration_flags_off.py --golden <tree>
"""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / 'panel_integration_v31.json'
V31 = 'released-baseline'
STATE_FILES = ['paradnaya-test.sqlite', 'paradnaya.sqlite', 'telegram.lock', 'telegram.sqlite3']
START = 1796720400  # 2026-12-08T09:00:00Z
MODES = ('verified', 'code')


def script(kit):
    """Steps of one run: ('text'|'press'|'raw'|'fail'|'wait', ...)."""
    A, B, C, S = 110001, 110002, 110003, kit.STAFF
    plan, add = kit.plan, kit.add
    checkout = {'op': 'checkout_request', 'evidence': 'оформите'}
    first = [
        ('text', A, '/start'), ('press', A, 'Заказать'), ('text', A, '/menu'),
        ('text', A, 'Добавьте капучино и латте', plan(add('D04', 'капучино'), add('D05', 'латте'), honest='Добавила оба напитка.')),
        ('text', A, '/cart'),
        ('text', A, 'Уберите капучино', plan({'op': 'remove_item', 'target': 'L1', 'evidence': 'Уберите капучино'}, honest='Убрала.')),
        ('text', A, kit.ORDER_TEXT, kit.ORDER_PLAN),
        ('raw', A, {'text': 'да', 'forward_date': 1, 'forward_sender_name': 'Кто-то'}),
        ('press', A, 'Подтвердить заказ'), ('press', A, 'Подтвердить заказ'), ('press', A, 'Обновить статус'),
        ('text', B, '/start'), ('press', B, 'mode:order'),
        ('text', B, kit.TABLE_TEXT, kit.TABLE_PLAN), ('text', B, 'да'), ('press', B, 'Обновить статус заявки'),
        ('text', S, '/staff'), ('press', S, 'm:o:p:staffview:1'), ('press', S, 'Принять'), ('press', S, 'Готов'),
        ('text', S, '/id'), ('text', A, '/orders'), ('text', A, 'Где мой заказ?', plan(honest='Смотрю.')),
        ('text', C, 'Покажите фото латте', plan(honest='Вот фото.', photo_codes=['D05'])),
        ('text', C, 'Покажите фото капучино, латте и флэт уайта', plan(honest='Вот фото.', photo_codes=['D04', 'D05', 'D06'])),
        ('text', C, 'Фото раф'), ('press', C, 'p:photo:D05'), ('press', C, 'p:drink:D04'),
        ('text', C, kit.ORDER_TEXT, kit.ORDER_PLAN), ('text', C, 'нет, подождите', plan(honest='Хорошо, жду.')),
        ('text', C, 'Расскажите анекдот'), ('text', C, '/hide_ai'), ('text', C, 'Вы бот?', plan(honest='Да, я автоматический помощник.')),
    ]
    second = [
        ('text', C, kit.ORDER_TEXT, kit.ORDER_PLAN), ('text', C, 'да'),
        ('text', C, 'Отмените заказ', plan({'op': 'cancel_request', 'order_id': None, 'evidence': 'Отмените заказ'}, honest='Проверьте отмену.')),
        ('text', C, 'да'), ('wait', 400),
        ('text', B, 'Отмените столик', plan(honest='Сейчас проверю.')), ('press', B, 'mode:test'), ('press', B, 'demo:page:1'),
        ('text', B, 'Здравствуйте', plan(honest='Добрый день!')), ('text', B, '/start'), ('press', B, 'mode:order'),
        ('fail', 'Корзина', 'reject'), ('text', A, '/cart'), ('fail', '', 'unknown'), ('text', A, '/menu'), ('text', A, '/menu'),
        ('raw', A, {'sticker': {'file_id': 'x'}}), ('raw', A, {'text': 'привет', 'chat': {'id': -5, 'type': 'group'}}),
        ('repeat',), ('press', A, 'p:confirm:' + '0' * 32), ('text', A, 'x' * 4500, plan(honest='Длинно.')),
        ('poll_error',), ('text', A, 'Спасибо!', plan(honest='Приходите!')),
    ]
    return first, second


def dump(path):
    db = sqlite3.connect(str(path))
    try:
        schema = [list(r) for r in db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]
        tables = {}
        for kind, name, _, _ in schema:
            if kind != 'table':
                continue
            cursor = db.execute(f'SELECT * FROM "{name}" ORDER BY rowid')
            columns = [c[0] for c in cursor.description]
            hidden = {'created_at', 'updated_at'} if Path(path).name == 'telegram.sqlite3' else set()
            tables[name] = [[None if c in hidden else v for c, v in zip(columns, row)] for row in cursor]
        return {'schema': schema, 'tables': tables}
    finally:
        db.close()


def drive(tree, mode, state, out):
    """Child process: the bot's own main() of `tree` on the script above."""
    sys.path[:0] = [str(tree), str(HERE)]
    import test_panel_integration_kit as kit
    import core.paradnaya
    bot = kit.bot_module(tree)  # as `python -m core.telegram`
    assert Path(bot.__file__).resolve().is_relative_to(Path(tree).resolve())
    model, result = kit.Puppet(), {'mode': mode, 'calls': [], 'models': [], 'exit': [], 'stages': []}

    class Bot(kit.Telegram):
        """Feeds the script through getUpdates, one update a poll, then stops the process."""
        steps = []
        update_id = 7000

        def __init__(self, token):
            super().__init__(first_id=Bot.first_id)

        def request(self, method, params, files=None):
            if method in {'getMe', 'getWebhookInfo', 'getUpdates'}:
                self.calls.append({'method': method, 'params': dict(params), 'message_id': None, 'files': []})
            if method != 'getUpdates':
                return super().request(method, params, files)
            while Bot.steps:
                kind, *rest = Bot.steps.pop(0)
                kit.advance(7)
                if kind == 'fail':
                    self.fail.append(tuple(rest))
                elif kind == 'wait':
                    kit.advance(rest[0])
                elif kind == 'poll_error':
                    raise bot.TelegramError('getUpdates', 502)
                elif kind == 'repeat':
                    return [Bot.last]
                else:
                    return [self.make(kind, *rest)]
            raise KeyboardInterrupt

        def make(self, kind, chat, value, answer=None):
            Bot.update_id += 1
            model.arm(answer)
            sender = {'id': chat, 'is_bot': False, 'first_name': 'Гость'}
            base = {'message_id': Bot.update_id, 'chat': {'id': chat, 'type': 'private'}, 'from': sender,
                    'date': int(kit.Clock.epoch())}
            if kind == 'press':
                data, message_id = self.buttons.get((chat, value)) or Bot.known.get((chat, value)) or (value, 1)
                Bot.last = {'update_id': Bot.update_id, 'callback_query': {
                    'id': f'q{Bot.update_id}', 'data': data, 'from': sender,
                    'message': {**base, 'message_id': message_id, 'from': {'id': kit.BOT, 'is_bot': True}}}}
            else:
                Bot.last = {'update_id': Bot.update_id, 'message': {**base, **(value if kind == 'raw' else {'text': value})}}
            return Bot.last
    Bot.known, Bot.last, Bot.first_id = {}, None, 5000
    live = []

    class Recorded(Bot):
        METHODS = Bot.METHODS

        def __init__(self, token):
            super().__init__(token)
            live.append(self)

    with kit.virtual_clock(frozen=START), kit.uuid_counter(), \
            patch.object(bot, 'TelegramHTTP', Recorded), \
            patch.object(core.paradnaya.Provider, 'from_env', classmethod(lambda cls: model)), \
            patch.object(time, 'sleep', lambda seconds: None):
        for steps in script(kit):
            Bot.steps = list(steps)
            # The folder must hold only what the earlier makes: no new files with the flags off.
            result['exit'].append(bot.main(['--catalog', str(Path(tree) / 'data/paradnaya.json'), '--state-dir', str(state)]))
            Bot.known.update(live[-1].buttons)
            Bot.first_id = live[-1].next_id
            result['calls'] += live[-1].calls
            result['stages'].append({'files': sorted(p.name for p in Path(state).iterdir()),
                                     'db': {p.name: dump(p) for p in sorted(Path(state).iterdir())
                                            if p.suffix in {'.sqlite', '.sqlite3'}}})
    result['models'] = model.seen
    result['modules'] = sorted(m for m in sys.modules if re.fullmatch(r'core\.(panel_\w+|whatsapp)', m))
    Path(out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding='utf-8')


def record(tree, mode):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        sys.path.insert(0, str(HERE))
        from test_panel_integration_kit import STAFF, environment
        env = environment(KOFE_REPLY_MODE=mode, KOFE_STAFF_IDS=str(STAFF), KOFE_TELEGRAM_TOKEN='1:' + 'x' * 30,
                          PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
        out = Path(tmp) / 'out.json'
        run = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--drive', str(tree), mode,
                              str(Path(tmp) / 'state'), str(out)], cwd=tree, env=env, capture_output=True, timeout=180)
        if run.returncode or not out.is_file():
            raise AssertionError('driver failed: ' + (run.stdout + run.stderr).decode('utf-8', 'replace')[-3000:])
        value = json.loads(out.read_text(encoding='utf-8'))
        value['stdout'] = [x for x in run.stdout.decode('utf-8', 'replace').splitlines() if x.strip()]
        return value


def sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode('utf-8', 'surrogatepass')).hexdigest()[:16]


def digest(value):
    """Small enough to keep in the tree, detailed enough to name the first difference."""
    return {'exit': value['exit'], 'stdout': value['stdout'],
            'calls': [[c['method'], c['params'].get('chat_id'), str(c['params'].get('text') or c['params'].get('caption') or '')[:40], sha(c)]
                      for c in value['calls']],
            'models': [sha(m) for m in value['models']],
            'stages': [{'files': s['files'], 'db': {n: {'schema': sha(d['schema']), 'tables': {t: [len(r), sha(r)] for t, r in d['tables'].items()}}
                                                   for n, d in s['db'].items()}} for s in value['stages']]}


class FlagsOff(unittest.TestCase):
    maxDiff = 4000

    @classmethod
    def setUpClass(cls):
        cls.golden = json.loads(GOLDEN.read_text(encoding='utf-8'))
        cls.now = {mode: record(HERE.parent, mode) for mode in MODES}

    def test_telegram_calls_are_v31(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                got = digest(self.now[mode])
                want = self.golden['modes'][mode]
                for i, (a, b) in enumerate(zip(want['calls'], got['calls'])):
                    self.assertEqual(a, b, f'request {i} differs from v31')
                self.assertEqual(len(want['calls']), len(got['calls']))
                self.assertEqual(want['models'], got['models'], 'the model was given something else than in v31')
                self.assertEqual((want['exit'], want['stdout']), (got['exit'], got['stdout']))

    def test_databases_are_v31(self):
        for mode in MODES:
            for i, (a, b) in enumerate(zip(self.golden['modes'][mode]['stages'], digest(self.now[mode])['stages'])):
                with self.subTest(mode=mode, run=i):
                    self.assertEqual(a, b)

    def test_no_new_files_and_no_panel_code(self):
        for mode in MODES:
            self.assertEqual([s['files'] for s in self.now[mode]['stages']], [STATE_FILES] * 2)

    def test_script_really_covers_the_bot(self):
        """A comparison of two empty runs would prove nothing."""
        for mode in MODES:
            value = self.now[mode]
            tables = value['stages'][-1]['db']['paradnaya.sqlite']['tables']
            self.assertGreaterEqual(len(tables['cafe_orders']), 2, mode)
            self.assertGreaterEqual(len(tables['table_bookings']), 1, mode)
            states = {r[2] for r in value['stages'][-1]['db']['telegram.sqlite3']['tables']['updates']}
            self.assertLessEqual({'sent', 'ignored', 'failed', 'uncertain'}, states, mode)
            methods = {c['method'] for c in value['calls']}
            self.assertLessEqual({'sendMessage', 'sendPhoto', 'sendMediaGroup', 'answerCallbackQuery', 'sendChatAction'}, methods, mode)

    def test_live_v31_tree_when_it_is_at_hand(self):
        """The recording itself is checked against the released tree on the machine that has it."""
        found = [p / V31 for p in HERE.parents if (p / V31 / 'core/telegram.py').is_file()]
        if not found:
            self.skipTest('the v31 tree is not on this machine')
        for mode in MODES:
            with self.subTest(mode=mode):
                live = record(found[0], mode)
                for key in ('calls', 'models', 'stages', 'exit', 'stdout'):
                    self.assertEqual(live[key], self.now[mode][key], key)


if __name__ == '__main__' and sys.argv[1:2] == ['--drive']:
    drive(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5])
elif __name__ == '__main__' and sys.argv[1:2] == ['--golden']:
    tree = Path(sys.argv[2]).resolve()
    value = {'tree': tree.name, 'modes': {mode: digest(record(tree, mode)) for mode in MODES}}
    GOLDEN.write_text(json.dumps(value, ensure_ascii=False, indent=0) + '\n', encoding='utf-8', newline='\n')
    print(GOLDEN, GOLDEN.stat().st_size)
elif __name__ == '__main__':
    unittest.main()
