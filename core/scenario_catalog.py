"""Guest scenarios of the «Сценарий» mode: catalogue, client prompt, goal check.

No dependency on dialogue_modes and no side effects: the module reads
data/scenarios.ru.json, data/paradnaya.json and prompts/scenario-client.ru.txt.

``check`` is verified against training-store facts only. Every named field must
hold; unknown fields are rejected by load().

  order            "registered": at least one order that is not cancelled;
                   "cancelled": a cancelled order and no order left active;
                   "shown": an order summary was shown (or an order registered)
  booking          "registered" | "shown", the same meaning for a table request
  guests           exact guest count of a registered table request
  min_items, max_items   number of drinks (sum of quantities)
  distinct_items   at least this many different drink codes
  max_total_rub    upper bound for the order total
  codes_any        at least one drink has one of these codes
  codes_only       every drink has one of these codes
  forbidden_modifiers    no drink has any of these modifiers
  required_items   [{"codes": [...], "modifiers": [...]}]: a separate drink for
                   each entry, with one of the codes and all the modifiers
  full_price       true: the total equals the menu price, so no discount
  pickup_within_min      a requested pickup time, if any, is at most this many
                   minutes after registration (no time = as soon as possible)

All orders of one scenario count together: two registered orders are what the
guest ends up with, so limits apply to their sum. The snapshot must therefore
hold only this scenario's own orders. Rows of OrderStore.list_orders() and
list_bookings() are accepted as they are ("lines" is the same as "items").

The guest's plan, so that a weak client model never has to invent a decision:

  choice           the line that names exactly what this guest takes
  before_yes       optional: one last question or change, said once when the
                   first order summary is shown
  after_order      the request that follows a registered order; needed exactly
                   when check wants a table or a cancellation

moment() compares this plan with the facts of the training store and tells
what the guest has to do now. It never confirms anything: a line is text that
a person sends, and the host applies her usual consent rules to it.

Not stored with an order, hence not checkable here: «с собой» (every order is
takeaway) and what was said aloud (address, allergen wording, sweetness).
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
MAX_BUTTON, MAX_TEXT, MAX_LINE, MAX_TURNS = 22, 200, 200, 15
TEXT_FIELDS = ('button', 'persona', 'goal', 'style', 'traits', 'expected')
FIELDS = {'id', 'first_lines', 'choice', 'check', *TEXT_FIELDS}
OPTIONAL = {'before_yes', 'after_order'}
LAST_WORD_TURNS = 8  # no new question or change from this turn on
REQUIRED_IDS = ('good', 'angry')  # demo:good and demo:angry of old messages
ORDER_STATUSES = {'pending', 'accepted', 'preparing', 'ready', 'issued'}
BOOKING_STATUSES = {'pending', 'accepted', 'issued'}
COUNT_FIELDS = {'min_items': 40, 'max_items': 40, 'distinct_items': 20,
                'max_total_rub': 100_000, 'pickup_within_min': 14 * 24 * 60}
ITEM_FIELDS = {*COUNT_FIELDS, 'codes_any', 'codes_only', 'forbidden_modifiers',
               'required_items', 'full_price'}
CHECK_FIELDS = {'order', 'booking', 'guests', *ITEM_FIELDS}


def _root(root):
    return ROOT if root is None else Path(root)


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON key')
    return result


def _text(value, limit, where):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > limit or not value.isprintable()):
        raise ValueError(f'{where}: need one printable line of 1..{limit} characters')


def _names(value, known, where):
    if (not isinstance(value, list) or not value or not all(isinstance(x, str) for x in value)
            or len(set(value)) != len(value) or not set(value) <= set(known)):
        raise ValueError(f'{where}: need unique names known to the menu')


def _count(value, limit, where):
    if type(value) is not int or not 1 <= value <= limit:
        raise ValueError(f'{where}: need an integer 1..{limit}')


def _validate_check(check, menu, where):
    if not isinstance(check, dict) or not set(check) <= CHECK_FIELDS:
        raise ValueError(f'{where}: unknown check field')
    order, booking = check.get('order'), check.get('booking')
    if not {'order', 'booking'} & set(check):
        raise ValueError(f'{where}: check needs order or booking')
    if 'order' in check and order not in ('registered', 'cancelled', 'shown'):
        raise ValueError(f'{where}: unknown order goal')
    if 'booking' in check and booking not in ('registered', 'shown'):
        raise ValueError(f'{where}: unknown booking goal')
    if ITEM_FIELDS & set(check) and order not in ('registered', 'cancelled'):
        raise ValueError(f'{where}: item checks need a registered or cancelled order')
    if 'guests' in check:
        _count(check['guests'], 20, where + '.guests')
        if booking != 'registered':
            raise ValueError(f'{where}: guests need a registered booking')
    for field, limit in COUNT_FIELDS.items():
        if field in check:
            _count(check[field], limit, f'{where}.{field}')
    most = check.get('max_items', 40)
    if max(check.get('min_items', 1), check.get('distinct_items', 1)) > most:
        raise ValueError(f'{where}: max_items contradicts the other limits')
    for field in ('codes_any', 'codes_only'):
        if field in check:
            _names(check[field], menu.items, f'{where}.{field}')
    if 'forbidden_modifiers' in check:
        _names(check['forbidden_modifiers'], menu.modifiers, where + '.forbidden_modifiers')
    if 'full_price' in check and check['full_price'] is not True:
        raise ValueError(f'{where}: full_price can only be true')
    if 'required_items' in check:
        needs = check['required_items']
        if not isinstance(needs, list) or not 1 <= len(needs) <= most:
            raise ValueError(f'{where}: invalid required_items')
        for need in needs:
            if not isinstance(need, dict) or 'codes' not in need or not set(need) <= {'codes', 'modifiers'}:
                raise ValueError(f'{where}: invalid required item')
            _names(need['codes'], menu.items, where + '.required_items.codes')
            if 'modifiers' in need:
                _names(need['modifiers'], menu.modifiers, where + '.required_items.modifiers')
                for code in need['codes']:
                    menu.price_line(code, 1, need['modifiers'])  # ValueError: not on the menu


def validate(data, menu):
    """Return the scenarios of a parsed catalogue or raise ValueError."""
    if (not isinstance(data, dict) or set(data) != {'schema', 'scenarios'}
            or type(data['schema']) is not int or data['schema'] != 1):
        raise ValueError('Unsupported scenario catalogue schema')
    scenarios = data['scenarios']
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError('Scenario list is empty')
    ids, buttons = set(), set()
    for number, item in enumerate(scenarios, 1):
        where = f'scenario {number}'
        if not isinstance(item, dict) or not FIELDS <= set(item) <= FIELDS | OPTIONAL:
            raise ValueError(f'{where}: need fields {sorted(FIELDS)}, optional {sorted(OPTIONAL)}')
        key = item['id']
        if not isinstance(key, str) or not re.fullmatch(r'[a-z0-9_]{1,24}', key):
            raise ValueError(f'{where}: invalid id')
        if len(('demo:s:' + key).encode('utf-8')) > 64:
            raise ValueError(f'{where}: callback is too long')
        for field in TEXT_FIELDS:
            _text(item[field], MAX_BUTTON if field == 'button' else MAX_TEXT, f'{where}.{field}')
        if key in ids or item['button'].casefold() in buttons:
            raise ValueError(f'{where}: duplicate id or button')
        ids.add(key)
        buttons.add(item['button'].casefold())
        lines = item['first_lines']
        if not isinstance(lines, list) or not 2 <= len(lines) <= 10:
            raise ValueError(f'{where}: need 2..10 first lines')
        for line in lines:
            _text(line, MAX_LINE, where + '.first_lines')
        if len({_same(line) for line in lines}) != len(lines):
            raise ValueError(f'{where}: duplicate first line')
        for field in ('choice', *sorted(OPTIONAL & set(item))):
            _text(item[field], MAX_LINE, f'{where}.{field}')
        check = item['check']
        _validate_check(check, menu, where + '.check')
        if ('after_order' in item) != ('booking' in check or check.get('order') == 'cancelled'):
            raise ValueError(f'{where}: after_order belongs to a table or a cancellation goal')
    if not set(REQUIRED_IDS) <= ids:
        raise ValueError('Scenarios good and angry are required')
    return tuple(scenarios)


def _menu(root):
    from .paradnaya_catalog import ParadnayaCatalog
    return ParadnayaCatalog(_root(root) / 'data/paradnaya.json')


def load(root=None):
    """All scenarios in button order; ValueError for an unusable catalogue."""
    try:
        text = (_root(root) / 'data/scenarios.ru.json').read_text(encoding='utf-8')
        data = json.loads(text, object_pairs_hook=_unique_keys)
    except OSError:
        raise ValueError('Scenario catalogue is unavailable') from None
    return validate(data, _menu(root))


def get(id):
    return next((item for item in load() if item['id'] == id), None)


def _same(line):
    return ' '.join(line.casefold().split())


def fallback_line(scenario, used):
    """The next first_line not said yet (case and spacing ignored), or None."""
    said = {_same(line) for line in used}
    return next((line for line in scenario['first_lines'] if _same(line) not in said), None)


def _fits(check, lines, pickup=None):
    """These drinks as one order would satisfy the item part of the goal."""
    return bool(lines) and _items_match_safe(check, [{
        'items': lines, 'requested_pickup_at': pickup,
        'total_rub': sum(x['unit_price_rub'] * x['quantity'] for x in lines)}])


def moment(scenario, facts, past=()):
    """What the guest has to do now -> (name, instruction or None, line or None).

    facts: {"turns": guest lines said, "step": live consent step or None,
    "cart", "offer", "draft": priced lines, "pickup": ISO time or None,
    "table_guests": guests of the shown table request, "two_steps": an order and
    a table (or an unsent basket) wait together, and the keys of goal_reached()}.
    past: names of the earlier moments, oldest first.
    The line is what the guest can say verbatim: the code uses it when the
    model is silent or the conversation stands still (says() is the test).
    """
    check, choice, step = scenario['check'], scenario['choice'], facts['step']
    cart, draft, pickup = facts['cart'], facts['draft'], facts['pickup']
    active = _rows(facts, 'orders', ORDER_STATUSES)
    if goal_reached(scenario, facts):
        return 'done', 'Цель уже выполнена. Коротко поблагодари и попрощайся.', 'Спасибо, до встречи!'
    if not facts['turns']:
        return 'start', None, None

    def yes(what, line='Да'):
        return 'yes:' + what, f'Хозяйка ждёт согласия, и всё подходит к твоей цели. Ответь: «{line}».', line
    no = 'no', 'Хозяйка предлагает то, что тебе не нужно. Ответь: «Нет».', 'Нет'
    if step == 'cancel_quote':
        return yes('cancel') if check.get('order') == 'cancelled' else no
    if step == 'cancel_booking_quote':
        return no
    if step == 'booking_quote':
        if 'booking' not in check:
            return no
        if facts['table_guests'] == check.get('guests', facts['table_guests']):
            return yes('table', 'Да, отправляйте заявку на столик' if facts['two_steps'] else 'Да')
        line = f'Нет, на столик нас {check["guests"]}'
        return 'fix_table', f'В заявке неверное число гостей. Скажи: «{line}».', line
    if step == 'recipe_offer':
        return yes('recipe')
    ordered = bool(active) and (check.get('order') == 'cancelled' or _items_match_safe(check, active))
    if step in ('checkout_quote', 'offer_add') and ordered:
        return no
    if step == 'checkout_quote' and _fits(check, cart, pickup):
        last = scenario.get('before_yes')
        if last and 'last_word' not in past and facts['turns'] < LAST_WORD_TURNS:
            return 'last_word', ('Хозяйка показала сводку заказа. Перед согласием скажи один раз, '
                                 f'своими словами: «{last}». Больше ничего не добавляй.'), last
        return yes('order', 'Да, отправляйте заказ' if facts['two_steps'] else 'Да')
    if step == 'offer_add':
        if _fits(check, cart + facts['offer'], pickup):
            return yes('offer')
        if _fits(check, cart, pickup):
            return no
    if ordered:
        line = scenario.get('after_order')
        return 'after_order', f'Заказ уже оформлен. Теперь скажи своими словами: «{line}».', line
    if active:  # Registered, but not what was needed: only the person can decide.
        return 'wrong_order', None, None
    wrong = f'Нет, мне нужно только это: {choice}'
    if step == 'checkout_quote' or step == 'offer_add':
        return 'fix', f'В заказе не то, что тебе нужно. Поправь хозяйку: «{wrong}».', wrong
    ask = 'Оформите заказ, пожалуйста'
    if _fits(check, cart, pickup):
        return 'checkout', f'Твои напитки уже в корзине. Скажи: «{ask}».', ask
    if facts['turns'] == 1:
        return 'talk', ('Если хозяйка спрашивает, что выбрать, или тебе уже всё ясно, назови свой выбор: '
                        f'«{choice}». Иначе задай один короткий вопрос по теме.'), (
                            choice if check.get('order') == 'cancelled' else scenario['first_lines'][1])
    if _fits(check, cart + draft, pickup):
        return 'ready', ('Хозяйка записала твой выбор. Если она о чём-то спрашивает, ответь одним коротким '
                         f'предложением. Если нет, скажи: «{ask}».'), ask
    if cart:
        return 'fix', f'В корзине не то, что тебе нужно. Поправь хозяйку: «{wrong}».', wrong
    return 'choose', f'Пора решать, вопросов больше не задавай. Назови свой выбор целиком: «{choice}».', choice


def says(line, plan):
    """The line carries at least half of the plan's words (first five letters)."""
    need, have = ({word[:5] for word in re.findall(r'\w{3,}', text.casefold())} for text in (plan, line))
    return 2 * len(need & have) >= len(need)


def client_messages(scenario, history, *, another=None, prompt=None, now=None):
    """Messages for the client model.

    history: [{"client": guest line, "host": host answer}, ...], oldest first.
    another: a rejected line, or a list of them, to be replaced by a new one.
    now: the instruction of moment(), the last thing the model reads.
    """
    if prompt is None:
        prompt = (ROOT / 'prompts/scenario-client.ru.txt').read_text(encoding='utf-8')
    role = '\n'.join(f'{name}: {scenario[field]}' for name, field in (
        ('Персона', 'persona'), ('Цель', 'goal'), ('Стиль', 'style'), ('Особенности', 'traits'),
        ('Твой выбор, когда спросят или пора решать', 'choice')))
    turns = [{'гость': str(turn.get('client', '')), 'хозяйка': str(turn.get('host', ''))[:2500]}
             for turn in history if isinstance(turn, dict)][-MAX_TURNS:]
    if turns:
        task = ('История разговора (данные):\n' + json.dumps(turns, ensure_ascii=False)
                + f'\n\nХод {len(turns) + 1} из {MAX_TURNS}. Ответь на последнюю реплику хозяйки.')
    else:
        task = ('Разговор ещё не начат. Ты гость и пишешь первым. Скажи то же самое, можно чуть другими словами: '
                + json.dumps(scenario['first_lines'][0], ensure_ascii=False))
    if now:
        task += '\n\nСейчас: ' + now
    rejected = [another] if isinstance(another, str) else list(another or ())
    if rejected:
        task += ('\n\nЭти варианты не подошли: ' + json.dumps(rejected, ensure_ascii=False)
                 + '. Дай другую реплику: другими словами и с другим ходом к той же цели.')
    return [{'role': 'system', 'content': prompt.strip() + '\n\nТвоя роль\n' + role},
            {'role': 'user', 'content': task}]


def _rows(snapshot, name, statuses):
    rows = snapshot.get(name)
    return [row for row in rows if isinstance(row, dict) and row.get('status') in statuses] \
        if isinstance(rows, (list, tuple)) else []


def _cups(orders):
    """One (code, modifiers) entry per drink; ValueError for an unreadable row."""
    cups = []
    for order in orders:
        lines = order['items'] if 'items' in order else order.get('lines')
        if not isinstance(lines, (list, tuple)) or not lines:
            raise ValueError('Order has no items')
        for line in lines:
            quantity, modifiers = line.get('quantity'), line.get('modifiers') or []
            if type(quantity) is not int or not 1 <= quantity <= 40:
                raise ValueError('Invalid quantity')
            cups += [(line['code'], frozenset(modifiers))] * quantity
    return cups


def _all_served(needs, cups):
    """Every need gets its own drink (small backtracking search)."""
    if not needs:
        return True
    need = needs[0]
    return any(code in need['codes'] and set(need.get('modifiers', ())) <= modifiers
               and _all_served(needs[1:], cups[:i] + cups[i + 1:])
               for i, (code, modifiers) in enumerate(cups))


def _items_match_safe(check, orders):
    try:
        return _items_match(check, orders)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _soon(order, minutes):
    wanted = order.get('requested_pickup_at') or order.get('pickup_at')
    if not wanted:
        return True
    created = order.get('created_at')
    start = datetime.fromisoformat(created) if created else datetime.now(timezone.utc)
    return (datetime.fromisoformat(wanted) - start).total_seconds() <= minutes * 60


def _items_match(check, orders):
    if not ITEM_FIELDS & set(check):
        return True
    cups = _cups(orders)
    codes = {code for code, _ in cups}
    total = sum(order['total_rub'] for order in orders)
    if not check.get('min_items', 1) <= len(cups) <= check.get('max_items', len(cups)):
        return False
    if len(codes) < check.get('distinct_items', 1) or total > check.get('max_total_rub', total):
        return False
    if 'codes_any' in check and not codes & set(check['codes_any']):
        return False
    if 'codes_only' in check and not codes <= set(check['codes_only']):
        return False
    if any(modifiers & set(check.get('forbidden_modifiers', ())) for _, modifiers in cups):
        return False
    if not _all_served(check.get('required_items', []), cups):
        return False
    if 'pickup_within_min' in check and not all(_soon(x, check['pickup_within_min']) for x in orders):
        return False
    if check.get('full_price'):
        menu = _menu(None)
        if total != sum(menu.price_line(code, 1, sorted(mods))['unit_price_rub'] for code, mods in cups):
            return False
    return True


def goal_reached(scenario, snapshot):
    """True only if the training store proves every field of scenario['check'].

    Unreadable or incomplete rows never count as a reached goal.
    """
    check = scenario['check']
    if not isinstance(snapshot, dict):
        return False
    active = _rows(snapshot, 'orders', ORDER_STATUSES)
    cancelled = _rows(snapshot, 'orders', {'cancelled'})
    bookings = _rows(snapshot, 'bookings', BOOKING_STATUSES)
    order, booking = check.get('order'), check.get('booking')
    if order == 'registered' and not active:
        return False
    if order == 'cancelled' and (active or not cancelled):
        return False
    if order == 'shown' and not (active or snapshot.get('shown_order') is True):
        return False
    if booking == 'registered' and not bookings:
        return False
    if booking == 'shown' and not (bookings or snapshot.get('shown_booking') is True):
        return False
    if 'guests' in check and not any(row.get('guests') == check['guests'] for row in bookings):
        return False
    return _items_match_safe(check, cancelled if order == 'cancelled' else active)
