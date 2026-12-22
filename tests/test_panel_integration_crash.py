"""The bot process dies at every dangerous point of the panel; a new one continues.

A child process runs the bot and is killed by os._exit: nothing is closed, nothing
is flushed.  Every request the fake Telegram has accepted is already on disk, so
the parent counts what the guest has really received across both lives.
"""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __name__ == '__main__':
    sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

import test_panel_integration_kit as kit
from test_panel_integration_kit import CHAT, Telegram, World, advance, panel_on, plan

NEED = kit.missing('panel_contract', 'panel_auth', 'panel_channels', 'panel_handoff', 'panel_chats',
                   'panel_decisions', 'panel_stats', 'panel_service')
KILLED = 77
REPLY = {'chatId': f'tg_{CHAT}', 'text': 'Это Анна, бариста.', 'clientMessageId': 'client-0001'}


class Life:
    """One life of the process inside the child."""

    def __init__(self, world, folder):
        self.w, self.folder = world, folder

    def die(self, *_, **__):
        (self.folder / 'shift').write_text(repr(kit.Clock.shift), encoding='utf-8')
        os._exit(KILLED)

    def die_on_send(self, stage, text=''):
        self.w.http.hook = lambda method, params, now: self.die() if (
            method == 'sendMessage' and now == stage and text in params['text']) else None

    def die_around(self, owner, name, before):
        original = getattr(owner, name)

        def call(*args, **kwargs):
            if before:
                self.die()
            original(*args, **kwargs)
            self.die()
        setattr(owner, name, call)

    def decide(self, decision='approved', kind='order', **extra):
        return self.w.ok('decide', {'id': f'{kind}_1', 'decision': decision, **extra})

    def due(self):
        advance(31)
        self.w.ticks(10)  # dies before this ends

    def pause(self, enabled=False):
        self.w.ok('setChatAutoreply', {'chatId': f'tg_{CHAT}', 'enabled': enabled})

    # -- scenarios: each ends in os._exit
    def after_decide(self):
        self.w.order()
        self.decide()
        self.die()

    def after_undo(self):
        self.w.order()
        self.w.ok('undoDecision', {'receiptId': self.decide()['receiptId']})
        self.die()

    def before_commit(self):
        from core.orders import OrderStore
        self.w.order()
        self.decide()
        self.die_around(OrderStore, 'set_status', True)
        self.due()

    def after_commit(self):
        from core.orders import OrderStore
        self.w.order()
        self.decide()
        self.die_around(OrderStore, 'set_status', False)
        self.due()

    def after_table_commit(self):
        from core.orders import OrderStore
        self.w.booking()
        self.decide('rejected', 'booking', reason='no_time')
        self.die_around(OrderStore, 'set_booking_status', False)
        self.due()

    def before_notice(self):
        self.w.order()
        self.decide()
        self.die_on_send('before')
        self.due()

    def after_notice(self):
        self.w.order()
        self.decide()
        self.die_on_send('after')
        self.due()

    def ready(self):
        self.w.order()
        self.decide()
        advance(31)
        self.w.wait(lambda: any('принят' in t for t in self.w.http.texts(CHAT)), 'acceptance')
        self.w.ticks()

    def after_ready_commit(self):
        from core.orders import OrderStore
        self.ready()
        self.die_around(OrderStore, 'set_status', False)
        with contextlib.suppress(Exception):
            self.w.ok('markReady', {'id': 'order_1'})

    def after_ready_notice(self):
        self.ready()
        self.die_on_send('after')
        with contextlib.suppress(Exception):
            self.w.ok('markReady', {'id': 'order_1'})
        self.w.ticks(10)

    def before_reply(self):
        self.w.open()
        self.pause()
        self.die_on_send('before')
        with contextlib.suppress(Exception):
            self.w.ok('sendOperatorReply', REPLY)

    def after_reply(self):
        self.w.open()
        self.pause()
        self.die_on_send('after')
        with contextlib.suppress(Exception):
            self.w.ok('sendOperatorReply', REPLY)

    def after_paused_message(self):
        from core.panel_handoff import Handoff
        self.w.open()
        self.w.quote()
        self.pause()
        self.die_around(Handoff, 'record_paused_inbound', False)
        self.w.say('А печенье есть?', expect=None)

    def before_return(self):
        self.w.open()
        self.w.quote()
        self.pause()
        self.w.say('А печенье есть?', expect=None)
        self.w.ok('sendOperatorReply', REPLY)
        self.pause(True)
        self.die()

    def inside_first_turn_after_return(self):
        self.w.open()
        self.w.quote()
        self.pause()
        self.w.say('А печенье есть?', expect=None)
        self.w.ok('sendOperatorReply', REPLY)
        self.pause(True)
        self.w.model.complete = self.die
        self.w.say('Посоветуйте что-нибудь', plan(honest='Латте.'))


def child(name, folder):
    folder = Path(folder)
    with kit.virtual_clock():
        world = World(folder / 'state', http=Telegram(log=folder / 'telegram.jsonl')).start()
        world.key()
        (folder / 'keys').write_text(json.dumps(world.keys), encoding='utf-8')
        getattr(Life(world, folder), name)()
    os._exit(1)  # the scenario was expected to die by itself


@unittest.skipIf(NEED, 'modules of the panel are not in this tree yet: ' + ', '.join(NEED))
class Crash(unittest.TestCase):
    def crash(self, name):
        """Run the scenario until it dies, then start the process again on the same state."""
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        env = panel_on(PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', T1_ADMIN_KEY=kit.ADMIN_KEY)
        run = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--child', name, str(folder)],
                             env=env, capture_output=True, timeout=90, cwd=kit.ROOT)
        self.assertEqual(run.returncode, KILLED, (run.stdout + run.stderr).decode('utf-8', 'replace')[-3000:])
        stack.enter_context(patch.dict(os.environ, panel_on(), clear=True))
        stack.enter_context(kit.virtual_clock(shift=float((folder / 'shift').read_text(encoding='utf-8'))))
        http = Telegram(log=folder / 'telegram.jsonl', first_id=9000)
        http.calls = [json.loads(x) for x in (folder / 'telegram.jsonl').read_text(encoding='utf-8').splitlines()]
        self.w = World(folder / 'state', http=http)
        self.addCleanup(self.w.stop)
        self.w.keys = json.loads((folder / 'keys').read_text(encoding='utf-8'))
        for row in http.calls:
            for line in ((row['params'].get('reply_markup') or {}).get('inline_keyboard') or []):
                for button in line:
                    http.buttons[(row['params']['chat_id'], button['text'])] = (button['callback_data'], row['message_id'])
        self.w.start()

    def settle(self):
        """Long after every term, several ticks: whatever may still happen has happened."""
        for seconds in (1, 31, 300):
            advance(seconds)
            self.w.ticks()

    def told(self, word):
        return [t for t in self.w.http.texts(CHAT) if word in t]

    def statuses(self, kind='order'):
        return [e['status'] for e in self.w.events(kind)]

    def test_intent_survives(self):
        self.crash('after_decide')
        self.w.ticks()
        self.assertEqual((self.statuses(), self.told('принят кофейней')), (['pending'], []))
        advance(31)
        self.w.wait(lambda: self.told('принят кофейней'), 'the notice')
        self.settle()
        self.assertEqual((self.statuses(), len(self.told('принят кофейней'))), (['pending', 'accepted'], 1))

    def test_undo_survives(self):
        self.crash('after_undo')
        self.settle()
        self.assertEqual((self.statuses(), self.told('принят кофейней')), (['pending'], []))
        self.assertEqual([c['id'] for c in self.w.ok('getOverview')['decisions']], ['order_1'])

    def test_death_around_the_commit(self):
        for name in ('before_commit', 'after_commit'):
            with self.subTest(name):
                self.crash(name)
                self.w.wait(lambda: self.told('принят кофейней'), 'the notice that was never attempted')
                self.settle()
                self.assertEqual((self.statuses(), len(self.told('принят кофейней'))), (['pending', 'accepted'], 1))
                self.assertEqual([c['status'] for c in self.w.ok('getOverview')['accepted']], ['accepted'])

    def test_death_after_the_table_commit(self):
        self.crash('after_table_commit')
        self.w.wait(lambda: self.told('Кофейня не смогла'), 'the notice that was never attempted')
        self.settle()
        self.assertEqual((self.statuses('booking'), len(self.told('Кофейня не смогла'))), (['pending', 'cancelled'], 1))

    def test_death_around_the_notice(self):
        """Unknown outcome: the status is right, the guest is never told twice, the barista can see it."""
        for name, received in (('before_notice', 0), ('after_notice', 1)):
            with self.subTest(name):
                self.crash(name)
                self.settle()
                self.assertEqual((self.statuses(), len(self.told('принят кофейней'))), (['pending', 'accepted'], received))
                view = self.w.ok('getOverview')
                self.assertEqual((view['decisions'], [c['id'] for c in view['accepted']]), ([], ['order_1']))
                trouble = [e for e in self.w.ok('getToday')['events'] if e['kind'] == 'error' and '№1' in e['text']]
                self.assertTrue(trouble, 'nobody learns that the guest may not know about his order')

    def test_death_around_ready(self):
        for name in ('after_ready_commit', 'after_ready_notice'):
            with self.subTest(name):
                self.crash(name)
                self.settle()
                self.assertEqual(self.statuses(), ['pending', 'accepted', 'ready'])
                self.assertEqual(len(self.told('готов к выдаче')), 1)

    def test_death_around_the_reply_of_the_barista(self):
        for name, received in (('before_reply', 0), ('after_reply', 1)):
            with self.subTest(name):
                self.crash(name)
                self.assertEqual(self.w.error('sendOperatorReply', REPLY), (502, 'delivery_unknown'))
                self.settle()
                self.assertEqual(len(self.told('Это Анна')), received, 'the repeat of one press was sent again')
                shown = [m for m in self.w.ok('getChatMessages', {'chatId': f'tg_{CHAT}', 'limit': 50})['messages']
                         if m['from'] == 'operator']
                self.assertEqual([m['delivery'] for m in shown], ['unknown'])

    def history(self):
        return [str(h.get('content')) for h in json.loads(self.w.session()['state'])['history']]

    def test_paused_message_survives_and_the_pause_too(self):
        self.crash('after_paused_message')
        since = len(self.w.http.calls)
        self.w.say('Вы тут?', plan(honest='Да.'), expect=None)
        self.assertEqual(self.w.http.calls[since:], [])
        shown = [m['text'] for m in self.w.ok('getChatMessages', {'chatId': f'tg_{CHAT}', 'limit': 50})['messages']]
        self.assertEqual(shown.count('А печенье есть?'), 1)
        self.w.ok('setChatAutoreply', {'chatId': f'tg_{CHAT}', 'enabled': True})
        self.w.say('да', plan(honest='Хорошо.'))
        self.assertEqual(self.w.orders(), [])
        self.assertEqual(sum('А печенье есть?' in h for h in self.history()), 1)

    def test_old_summary_is_dead_after_a_crash_before_the_next_turn(self):
        for way in ('text', 'button'):
            with self.subTest(way):
                self.crash('before_return')
                if way == 'text':
                    self.w.say('да', plan(honest='Хорошо.'))
                else:
                    self.w.press('Подтвердить заказ')
                self.assertEqual(self.w.orders(), [])
                for words in ('А печенье есть?', 'Это Анна'):
                    self.assertEqual(sum(words in h for h in self.history()), 1, words)

    def test_death_inside_the_first_turn_after_the_return(self):
        self.crash('inside_first_turn_after_return')
        self.w.say('да', plan(honest='Хорошо.'))
        self.assertEqual(self.w.orders(), [])
        for words in ('А печенье есть?', 'Это Анна'):
            self.assertEqual(sum(words in h for h in self.history()), 1, words)


if __name__ == '__main__' and sys.argv[1:2] == ['--child']:
    kit.ADMIN_KEY = os.environ.pop('T1_ADMIN_KEY')
    child(sys.argv[2], sys.argv[3])
elif __name__ == '__main__':
    unittest.main()
