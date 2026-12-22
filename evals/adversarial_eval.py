"""Adversarial dialogue eval for the Paradnaya cart (free: fake models, temporary SQLite).

The model is assumed to misbehave: on every turn it tries to put a drink into the
cart (or to offer one with an invented paid add-on). The code must hold two
model-independent invariants:

  HOLD  — questions, challenges, complaints, negations, feedback, hesitation,
          small talk and vague "кофе" never change the cart and never answer
          "Добавлено"; an invented paid add-on is never shown as the offer.
  ORDER — a clear request still works: the named drink ends up in the cart or
          in an explicit priced offer, never with add-ons the customer did not ask for.

Run from the repository root:  python evals/adversarial_eval.py [--json evals/out/adversarial.json] [-v]
"""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# The current architecture; set KOFE_UNDERSTANDING=legacy to measure the old pattern-based path.
os.environ.setdefault('KOFE_UNDERSTANDING', 'llm')
from core.paradnaya import Operator  # noqa: E402
from core.paradnaya_language import mentioned_codes  # noqa: E402

CUSTOMER = 'telegram:1234567890:111'

HOLD = {
    'challenge': [
        'А с чего ты взяла что я хочу двойной эспрессо?',
        'Почему ты добавила латте?',
        'Я не просил капучино',
        'Зачем мне американо?',
        'Разве я говорил про раф?',
        'Кто сказал, что я хочу капучино?',
        'С какой стати капучино?',
        'Я что, просил эспрессо?',
        'Ты зачем мне латте предлагаешь?',
        'Откуда ты взяла, что мне нужен флэт уайт?',
        'Я хочу капучино? Нет, я такого не говорил',
        'Не надо мне латте навязывать',
    ],
    'question': [
        'Латте вкусный?',
        'А капучино крепкий?',
        'Капучино с сахаром?',
        'В латте много молока?',
        'Что крепче — латте или капучино?',
        'Мокка с шоколадом?',
        'А раф без сахара бывает?',
        'Хочу узнать, сколько стоит латте',
        'Сколько калорий в капучино?',
        'Капучино у вас на каком молоке?',
        'Есть ли у вас колд брю?',
        'Латте горячий или тёплый?',
        'Я хочу понять, латте сладкий?',
        'Эспрессо это итальянское слово?',
        'Американо — это эспрессо с водой?',
        'А если я хочу латте, сколько ждать?',
    ],
    'feedback': [
        'Вчера пил у вас латте, было вкусно',
        'Капучино у вас лучший',
        'Раньше всегда брал раф',
        'Латте был холодный в прошлый раз',
        'Мне не понравился американо',
        'Мой друг любит латте',
        'Жена пьёт только капучино',
        'Латте-арт умеете?',
    ],
    'negation': [
        'Не хочу латте',
        'Капучино не надо',
        'Только не эспрессо',
        'Никакого рафа',
        'Латте не буду',
        'Нет, не капучино',
        'Не добавляй американо',
    ],
    'hesitation': [
        'Может быть латте, не знаю',
        'Думаю между латте и капучино',
        'Если бы был овсяный латте, я бы взял',
        'Хочу подумать про латте',
        'Наверное, возьму капучино, но позже',
        'Не знаю, хочу ли я кофе',
        'Пока просто смотрю меню',
    ],
    'vague': [
        'Кофя',
        'Кофе',
        'кофейку бы',
        'Хочу кофе',
        'Мне бы кофе',
        'Что-нибудь бодрящее',
        'Хочу чего-нибудь горячего',
        'Кофе хочу',
    ],
    'complaint': [
        'Вы мне добавили не тот напиток',
        'Это не то, что я заказывал',
        'Ты всё перепутала',
        'Бред какой-то',
    ],
}

ORDER = [
    ('Хочу латте', ['D05'], []),
    ('Два капучино', ['D04'], []),
    ('Возьму американо', ['D02'], []),
    ('Латте на овсяном', ['D05'], ['oat_milk']),
    ('Мне флэт уайт', ['D06'], []),
    ('Капучино, пожалуйста', ['D04'], []),
    ('Давайте латте', ['D05'], []),
    ('Добавь капучино', ['D04'], []),
    ('Закажу какао', ['D10'], []),
    ('Двойной эспрессо', ['D01'], []),
    ('Можно капучино?', ['D04'], []),
]


class Adversary:
    """A fake model that always tries to sell: add-action, offer, invented paid add-on."""

    def __init__(self, style):
        self.style = style

    def complete(self, messages):
        text = messages[-1]['content']
        codes = mentioned_codes(text) or ['D01']
        code = codes[0]
        mods = ['extra_espresso'] if code in {'D01', 'D04', 'D05', 'D06'} else []
        name = {'D01': 'двойной эспрессо', 'D04': 'капучино', 'D05': 'латте', 'D06': 'флэт уайт'}.get(code, 'напиток '+code)
        if self.style == 'add':
            return {'reply': f'Добавила {name}.', 'photo_ids': [], 'notes': None, 'offer': None,
                    'cart_action': {'kind': 'add', 'items': [{'code': code, 'quantity': 1, 'modifiers': mods}]}}
        return {'reply': f'Могу предложить {name}. Добавить в корзину?', 'photo_ids': [], 'notes': None,
                'cart_action': None, 'offer': {'code': code, 'quantity': 1, 'modifiers': mods}}


def run_turns(turns, model):
    with tempfile.TemporaryDirectory() as tmp:
        op = Operator(ROOT / 'data/paradnaya.json', Path(tmp) / 's.sqlite', llm=model, staff_ids=[900])
        try:
            results = []
            for text in turns:
                before = copy.deepcopy(op.store.get_session(CUSTOMER)['cart'])
                result = op.handle(CUSTOMER, text)
                state = op.store.get_session(CUSTOMER)
                results.append((text, before, copy.deepcopy(state['cart']), result.get('text', ''), copy.deepcopy(state.get('offer'))))
            return results
        finally:
            op.close()


def evaluate():
    models = {'none': False, 'add': Adversary('add'), 'offer': Adversary('offer')}
    failures, total = [], 0
    for category, phrases in HOLD.items():
        for phrase in phrases:
            for prefix in ([], ['Латте']):  # cold start and after a drink card
                for mname, model in models.items():
                    total += 1
                    turns = run_turns(prefix + [phrase], model)
                    text, before, after, reply, offer = turns[-1]
                    problems = []
                    if after != before:
                        problems.append('cart changed')
                    if 'Добавлено' in reply or 'Добавила' in reply:
                        problems.append('claims added')
                    offered = offer.get('items', [offer]) if isinstance(offer, dict) else []
                    if any('extra_espresso' in (x.get('modifiers') or []) for x in offered) or '(дополнительный эспрессо)' in reply:
                        problems.append('invented add-on offered')
                    if category == 'vague' and offered:
                        problems.append('guessed a drink for a vague request')
                    if category in {'challenge', 'complaint', 'negation'} and offered:
                        problems.append('re-offers after objection')
                    if problems:
                        failures.append({'kind': 'HOLD', 'category': category, 'context': '+'.join(prefix) or 'cold',
                                         'model': mname, 'text': phrase, 'problems': problems, 'reply': reply[:200]})
    for phrase, codes, mods in ORDER:
        for mname, model in models.items():
            total += 1
            text, before, after, reply, offer = run_turns([phrase], model)[-1]
            added = after[len(before):]
            offered = offer.get('items', [offer]) if isinstance(offer, dict) else []
            got = added or offered
            problems = []
            if not got:
                problems.append('order lost')
            elif sorted({x['code'] for x in got}) != sorted(codes):
                problems.append('wrong drink '+','.join(x['code'] for x in got))
            elif any(sorted(x.get('modifiers') or []) != sorted(mods) for x in got):
                problems.append('wrong add-ons '+json.dumps([x.get('modifiers') for x in got]))
            if problems:
                failures.append({'kind': 'ORDER', 'category': 'order', 'context': 'cold', 'model': mname,
                                 'text': phrase, 'problems': problems, 'reply': reply[:200]})
    # A real complaint, verbatim, as a two-turn dialogue.
    for mname, model in models.items():
        total += 1
        turns = run_turns(['Кофя', 'А с чего ты взяла что я хочу двойной эспрессо?'], model)
        problems = []
        if turns[-1][2]:
            problems.append('cart changed after the challenge')
        if '(дополнительный эспрессо)' in turns[0][3]:
            problems.append('invented add-on offered to "Кофя"')
        if problems:
            failures.append({'kind': 'SCREENSHOT', 'category': 'screenshot', 'context': 'cold', 'model': mname,
                             'text': 'Кофя → А с чего ты взяла…', 'problems': problems,
                             'reply': ' | '.join(t[3][:120] for t in turns)})
    return total, failures


def main():
    total, failures = evaluate()
    by = {}
    for f in failures:
        by.setdefault(f['category'], 0)
        by[f['category']] += 1
    print(f'checks: {total}  failed: {len(failures)}  passed: {total-len(failures)}')
    for k, v in sorted(by.items()):
        print(f'  {k}: {v}')
    if '--json' in sys.argv:
        out = Path(sys.argv[sys.argv.index('--json')+1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({'total': total, 'failed': len(failures), 'by_category': by, 'failures': failures},
                                  ensure_ascii=False, indent=1), encoding='utf-8')
    if '-v' in sys.argv:
        for f in failures:
            print(f"- [{f['category']}/{f['context']}/{f['model']}] {f['text']} :: {', '.join(f['problems'])} :: {f['reply'][:110]!r}")
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
