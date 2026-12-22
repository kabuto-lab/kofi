"""Durable, customer-scoped carts and cafe orders; no network side effects."""
import copy
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


class OrderConflict(ValueError):
    """The cart or confirmation no longer matches the reviewed version."""


class OrderStore:
    TRANSITIONS = {
        "pending": {"accepted", "cancelled"},
        "accepted": {"preparing", "ready", "cancelled"},
        "preparing": {"ready", "cancelled"},
        "ready": {"issued"},
        "issued": set(),
        "cancelled": set(),
    }

    def __init__(self, path, staff_ids=()):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.staff_ids = frozenset(int(value) for value in staff_ids)
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS order_sessions (
                customer_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                quote_key TEXT,
                quote TEXT
            );
            CREATE TABLE IF NOT EXISTS cafe_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id TEXT NOT NULL,
                confirmation_key TEXT NOT NULL,
                status TEXT NOT NULL,
                lines TEXT NOT NULL,
                total_rub INTEGER NOT NULL,
                notes TEXT NOT NULL,
                created_at TEXT NOT NULL,
                accepted_at TEXT,
                pickup_at TEXT,
                requested_pickup_at TEXT,
                state_version INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                UNIQUE(customer_id, confirmation_key)
            );
            CREATE INDEX IF NOT EXISTS cafe_orders_customer ON cafe_orders(customer_id, id);
            CREATE TABLE IF NOT EXISTS order_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL REFERENCES cafe_orders(id),
                actor_id TEXT NOT NULL,
                previous_status TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS customer_cancellations (
                token TEXT PRIMARY KEY,
                customer_id TEXT NOT NULL,
                order_id INTEGER NOT NULL REFERENCES cafe_orders(id),
                policy TEXT NOT NULL,
                order_status TEXT NOT NULL,
                order_version INTEGER NOT NULL,
                order_updated_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                consumed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS booking_quotes (
                token TEXT PRIMARY KEY,
                customer_id TEXT NOT NULL,
                guests INTEGER NOT NULL,
                starts_at TEXT NOT NULL,
                notes TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                consumed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS table_bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id TEXT NOT NULL,
                confirmation_key TEXT NOT NULL,
                status TEXT NOT NULL,
                guests INTEGER NOT NULL,
                starts_at TEXT NOT NULL,
                notes TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                state_version INTEGER NOT NULL DEFAULT 0,
                UNIQUE(customer_id, confirmation_key)
            );
            CREATE INDEX IF NOT EXISTS table_bookings_customer ON table_bookings(customer_id, id);
            CREATE TABLE IF NOT EXISTS booking_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER NOT NULL REFERENCES table_bookings(id),
                actor_id TEXT NOT NULL,
                previous_status TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS booking_cancellations (
                token TEXT PRIMARY KEY,
                customer_id TEXT NOT NULL,
                booking_id INTEGER NOT NULL REFERENCES table_bookings(id),
                policy TEXT NOT NULL,
                booking_status TEXT NOT NULL,
                booking_version INTEGER NOT NULL,
                booking_updated_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                consumed_at TEXT
            );
        """)
        # Additive migrations preserve existing records and older readers/writers.
        # The write lock also makes simultaneous startup against an old schema safe.
        with self._transaction():
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(cafe_orders)")}
            if "requested_pickup_at" not in columns:
                self.db.execute("ALTER TABLE cafe_orders ADD COLUMN requested_pickup_at TEXT")
            if "state_version" not in columns:
                self.db.execute("ALTER TABLE cafe_orders ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    @staticmethod
    def _customer(customer_id):
        if not isinstance(customer_id, str) or not customer_id or len(customer_id) > 180:
            raise ValueError("Invalid customer ID")
        return customer_id

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _aware_time(value):
        if not isinstance(value, str):
            raise ValueError("An aware ISO timestamp is required")
        try:
            result = datetime.fromisoformat(value)
            if result.utcoffset() is None:
                raise ValueError("Timezone is required")
        except (ValueError, OverflowError):
            raise ValueError("An aware ISO timestamp is required") from None
        return result

    @classmethod
    def _requested_pickup(cls, value):
        if value is None or value == "":
            return None
        return cls._aware_time(value).astimezone(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _validate_lines(lines, total_rub):
        if not isinstance(lines, list) or not 1 <= len(lines) <= 20:
            raise ValueError("Invalid order lines")
        total = 0
        cups = 0
        for line in lines:
            if not isinstance(line, dict):
                raise ValueError("Invalid order line")
            quantity, price = line.get("quantity"), line.get("unit_price_rub")
            # one line may hold the whole order (40 cups).
            if type(quantity) is not int or not 1 <= quantity <= 40:
                raise ValueError("Invalid order quantity")
            if type(price) is not int or not 0 <= price <= 100_000:
                raise ValueError("Invalid unit price")
            cups += quantity
            total += quantity * price
        if cups > 40:
            raise ValueError("Order cannot exceed 40 drinks")
        if type(total_rub) is not int or total_rub != total:
            raise ValueError("Order total does not match lines")
        return total

    def _row_session(self, customer_id):
        return self.db.execute("SELECT * FROM order_sessions WHERE customer_id=?", (customer_id,)).fetchone()

    def get_session(self, customer_id):
        customer_id = self._customer(customer_id)
        row = self._row_session(customer_id)
        state = json.loads(row["state"]) if row else {"cart": [], "history": [], "notes": ""}
        state.setdefault("requested_pickup_at", None)
        state["version"] = row["version"] if row else 0
        state["quote_key"] = row["quote_key"] if row else None
        return state

    def save_session(self, customer_id, state, expected_version=None, expected_dialogue_revision=None):
        """Save session; cart, notes or requested pickup changes invalidate quotes."""
        customer_id = self._customer(customer_id)
        if not isinstance(state, dict) or not isinstance(state.get("cart", []), list):
            raise ValueError("Invalid session")
        clean = copy.deepcopy(state)
        clean.pop("version", None)
        clean.pop("quote_key", None)
        clean.setdefault("cart", [])
        clean.setdefault("history", [])
        clean.setdefault("notes", "")
        clean["requested_pickup_at"] = self._requested_pickup(clean.get("requested_pickup_at"))
        if not isinstance(clean["notes"], str) or len(clean["notes"]) > 2000:
            raise ValueError("Invalid notes")
        with self._transaction():
            current = self.get_session(customer_id)
            if expected_version is not None and current["version"] != expected_version:
                raise OrderConflict("Cart version changed")
            if expected_dialogue_revision is not None:
                actual=current.get("dialogue_state",{}).get("revision",0)
                if actual!=expected_dialogue_revision:raise OrderConflict("Dialogue revision changed")
            changed = (clean["cart"] != current["cart"] or clean["notes"] != current.get("notes", "")
                       or clean["requested_pickup_at"] != current.get("requested_pickup_at"))
            version = current["version"] + int(changed)
            self.db.execute("""
                INSERT INTO order_sessions(customer_id,state,version) VALUES(?,?,?)
                ON CONFLICT(customer_id) DO UPDATE SET
                    state=excluded.state, version=excluded.version,
                    quote_key=CASE WHEN ? THEN NULL ELSE order_sessions.quote_key END,
                    quote=CASE WHEN ? THEN NULL ELSE order_sessions.quote END
            """, (customer_id, self._json(clean), version, changed, changed))
            return self.get_session(customer_id)

    def _write_structural(self, customer_id, state, version=None, clear_quote=False):
        """Inside an existing transaction only; additive session JSON."""
        clean=copy.deepcopy(state);clean.pop('version',None);clean.pop('quote_key',None)
        version=state.get('version',0) if version is None else version
        self.db.execute("""INSERT INTO order_sessions(customer_id,state,version) VALUES(?,?,?)
            ON CONFLICT(customer_id) DO UPDATE SET state=excluded.state,version=excluded.version,
              quote_key=CASE WHEN ? THEN NULL ELSE order_sessions.quote_key END,
              quote=CASE WHEN ? THEN NULL ELSE order_sessions.quote END""",
            (customer_id,self._json(clean),version,clear_quote,clear_quote))
        return self.get_session(customer_id)

    def save_plan_with_quote(self, customer_id, state, expected_version,
                             expected_dialogue_revision=None, *, force_new=False):
        """Commit plan cart/time, reviewed quote and pending consent atomically."""
        from .paradnaya_state import propose
        customer_id=self._customer(customer_id)
        if not isinstance(state,dict):raise ValueError('Invalid plan session')
        clean=copy.deepcopy(state)
        lines=clean.get('cart',[])
        if not isinstance(lines,list) or not all(isinstance(x,dict) for x in lines):
            raise ValueError('Invalid plan cart')
        total=sum(x.get('quantity',0)*x.get('unit_price_rub',0) for x in lines)
        self._validate_lines(lines,total)
        notes=clean.get('notes','')
        if not isinstance(notes,str) or len(notes)>2000:raise ValueError('Invalid notes')
        pickup=self._requested_pickup(clean.get('requested_pickup_at'))
        now=self._now()
        if pickup and self._aware_time(pickup)<=self._aware_time(now):
            raise OrderConflict('Requested pickup time has passed')
        clean['requested_pickup_at']=pickup
        with self._transaction():
            current=self.get_session(customer_id)
            if current['version']!=expected_version:raise OrderConflict('Cart version changed')
            if (expected_dialogue_revision is not None and
                    current.get('dialogue_state',{}).get('revision',0)!=expected_dialogue_revision):
                raise OrderConflict('Dialogue revision changed')
            changed=(lines!=current['cart'] or notes!=current.get('notes','') or
                     pickup!=current.get('requested_pickup_at'))
            version=current['version']+int(changed)
            quote=self._json({'version':version,'lines':lines,'total_rub':total,
                              'notes':notes,'requested_pickup_at':pickup})
            row=self._row_session(customer_id)
            key=row['quote_key'] if not force_new and row and row['quote_key'] and row['quote']==quote else uuid.uuid4().hex
            clean['version']=version;clean['last_action']='quote'
            clean=propose(clean,'checkout_quote',{'quote_key':key},now=now,
                          prepared_receipt={'turn_id':clean.get('dialogue_state',{}).get('current_turn')})
            self._write_structural(customer_id,clean,version=version,clear_quote=True)
            self.db.execute('UPDATE order_sessions SET quote_key=?,quote=? WHERE customer_id=?',
                            (key,quote,customer_id))
            return self.get_session(customer_id),key

    def propose_pending_action(self, customer_id, kind, payload, *, ttl=300, prepared_receipt=None,
                               action_id=None, now=None):
        from .paradnaya_state import propose
        customer_id=self._customer(customer_id)
        with self._transaction():
            state=propose(self.get_session(customer_id),kind,payload,ttl=ttl,
                          prepared_receipt=prepared_receipt,action_id=action_id,now=now)
            return self._write_structural(customer_id,state)

    def ack_pending_delivery(self, customer_id, action_id, receipt, *, now=None):
        from .paradnaya_state import ack_delivered
        customer_id=self._customer(customer_id)
        if not isinstance(receipt,dict):raise OrderConflict('Invalid delivery receipt')
        ids=receipt.get('message_ids')
        if ids is not None:
            if not isinstance(ids,list) or not ids or not all(type(x) is int and x>0 for x in ids):
                raise OrderConflict('Invalid delivery receipt')
            date=receipt.get('date')
            receipt={'message_id':ids[-1]}
            if type(date) is int and date>0:receipt['date']=date
        with self._transaction():
            state=ack_delivered(self.get_session(customer_id),action_id,receipt,now=now)
            return self._write_structural(customer_id,state)

    def consume_pending_action(self, customer_id, action_id, *, now=None):
        """For non-transactional UI intents; order/offer have atomic wrappers."""
        from .paradnaya_state import consume
        customer_id=self._customer(customer_id)
        with self._transaction():
            state,action=consume(self.get_session(customer_id),action_id,now=now)
            self._write_structural(customer_id,state)
            return action

    def invalidate_pending_action(self, customer_id, reason='new_turn'):
        from .paradnaya_state import invalidate_on
        customer_id=self._customer(customer_id)
        with self._transaction():
            state=invalidate_on(self.get_session(customer_id),reason)
            return self._write_structural(customer_id,state)

    def consume_pending_offer(self, customer_id, action_id, priced_cart, pickup=None,
                              expected_version=None, *, now=None, prepare_checkout=False):
        from .paradnaya_state import consume,sync_cart,propose
        if type(prepare_checkout) is not bool:raise ValueError('Invalid checkout option')
        customer_id=self._customer(customer_id)
        if not isinstance(priced_cart,list) or not all(isinstance(x,dict) for x in priced_cart):
            raise ValueError('Invalid order lines')
        self._validate_lines(priced_cart,sum(x.get('quantity',0)*x.get('unit_price_rub',0) for x in priced_cart))
        def quantities(lines):
            result={}
            from .paradnaya_state import _safe_line
            for x in lines:
                x=_safe_line(x)
                key=(x['code'],tuple(sorted(x.get('modifiers',[]))))
                result[key]=result.get(key,0)+x['quantity']
            return result
        with self._transaction():
            before=self.get_session(customer_id)
            if expected_version is not None and before['version']!=expected_version:
                raise OrderConflict('Cart version changed')
            state,action=consume(before,action_id,now=now)
            if action['kind']!='offer_add':raise OrderConflict('Pending action kind changed')
            items=action['payload'].get('items')
            if not isinstance(items,list) or not items:raise OrderConflict('Pending offer has no items')
            if quantities(before['cart']+items)!=quantities(priced_cart):
                raise OrderConflict('Cart does not match pending offer')
            target_pickup=action['payload'].get('requested_pickup_at')
            if pickup is not None and self._requested_pickup(pickup)!=self._requested_pickup(target_pickup):
                raise OrderConflict('Pickup does not match pending offer')
            if target_pickup and self._aware_time(target_pickup)<=self._aware_time(now or self._now()):
                raise OrderConflict('Requested pickup time has passed')
            state['cart']=copy.deepcopy(priced_cart);state['last_action']='cart'
            state.pop('offer',None);state.pop('selection_draft',None)
            state['dialogue_state']['draft']=[];state['dialogue_state']['unresolved']=[]
            if target_pickup:state['requested_pickup_at']=self._requested_pickup(target_pickup)
            state['version']=before['version']+1
            state=sync_cart(state)
            if prepare_checkout:
                # Offer consume and the new financial consent are one atomic
                # transition. A quote never inherits the offer delivery ACK.
                key=uuid.uuid4().hex
                quote=self._json({'version':state['version'],'lines':state['cart'],
                    'total_rub':sum(x['quantity']*x['unit_price_rub'] for x in state['cart']),
                    'notes':state.get('notes',''),'requested_pickup_at':state.get('requested_pickup_at')})
                state['last_action']='quote'
                state=propose(state,'checkout_quote',{'quote_key':key},now=now or self._now(),
                    prepared_receipt={'turn_id':state.get('dialogue_state',{}).get('current_turn')})
                self._write_structural(customer_id,state,version=state['version'],clear_quote=True)
                self.db.execute('UPDATE order_sessions SET quote_key=?,quote=? WHERE customer_id=?',(key,quote,customer_id))
                return self.get_session(customer_id)
            return self._write_structural(customer_id,state,version=state['version'],clear_quote=True)

    def prepare_recipe_offer(self, customer_id, line_id, priced_line, expected_version,
                             expected_dialogue_revision=None):
        """Prepare one exact cart-line change; no cart or financial effect."""
        from .paradnaya_state import sync_cart,resolve_target,propose
        customer_id=self._customer(customer_id)
        with self._transaction():
            state=sync_cart(self.get_session(customer_id))
            if state['version']!=expected_version:raise OrderConflict('Cart version changed')
            if expected_dialogue_revision is not None and state['dialogue_state']['revision']!=expected_dialogue_revision:
                raise OrderConflict('Dialogue revision changed')
            line=resolve_target(state,line_id,'cart')
            if priced_line.get('code')!=line['code'] or priced_line.get('quantity')!=line['quantity']:
                raise OrderConflict('Recipe offer cannot add or replace a drink')
            self._validate_lines([priced_line],priced_line['quantity']*priced_line['unit_price_rub'])
            payload={'target':line_id,'before_cart':copy.deepcopy(state['cart']),
                     'item':copy.deepcopy(priced_line)}
            state=propose(state,'recipe_offer',payload,
                prepared_receipt={'turn_id':state['dialogue_state'].get('current_turn')})
            state['last_action']='offer_recipe';state.pop('offer',None)
            # The displayed recipe question replaces the old financial scope.
            # Its subsequent Yes can only change this recipe, never register
            # the previously quoted basket. An open choice (selection_open,
            # draft, unresolved) is not this offer's question and stays open.
            return self._write_structural(customer_id,state,clear_quote=True)

    @staticmethod
    def _choice_closed(state):
        """OWNER quote_conditions: no draft, unresolved slot or open question."""
        from .paradnaya_state import has_selection_open
        data=state.get('dialogue_state',{})
        return not data.get('draft') and not data.get('unresolved') and not has_selection_open(state)

    def consume_recipe_offer(self, customer_id, action_id, *, prepare_checkout=False, now=None):
        """Consume ACKed recipe consent and update exactly one row atomically.

        Any new financial quote has a fresh identity and no inherited ACK.
        prepare_checkout prepares that quote only when the whole choice is
        closed; otherwise the open question survives (rebound to the new cart
        revision) and no financial scope exists. Callers inspect quote_key.
        Model code has no access to this commit path.
        """
        from .paradnaya_state import consume,resolve_target,sync_cart,propose,has_selection_open,mark_selection_open
        if type(prepare_checkout) is not bool:raise ValueError('Invalid checkout option')
        customer_id=self._customer(customer_id)
        with self._transaction():
            before=self.get_session(customer_id);state,action=consume(before,action_id,now=now)
            if action['kind']!='recipe_offer':raise OrderConflict('Pending action kind changed')
            payload=action['payload']
            if before['cart']!=payload.get('before_cart'):raise OrderConflict('Recipe offer cart changed')
            line=resolve_target(before,payload.get('target'),'cart')
            position=next(i for i,x in enumerate(before['dialogue_state']['cart']) if x['line_id']==line['line_id'])
            item=copy.deepcopy(payload.get('item'))
            if not isinstance(item,dict) or item.get('code')!=line['code'] or item.get('quantity')!=line['quantity']:
                raise OrderConflict('Recipe offer changed identity')
            state['cart'][position]=item
            total=sum(x['quantity']*x['unit_price_rub'] for x in state['cart'])
            self._validate_lines(state['cart'],total)
            # Keep stable recipient identity even after recipes converge.
            slot=state['dialogue_state']['cart'][position]
            slot.update({k:item[k] for k in ('code','quantity','modifiers','unit_price_rub','volume_ml') if k in item})
            state['version']=before['version']+int(state['cart']!=before['cart'])
            state['last_action']='cart';state.pop('offer',None)
            marker=before.get('selection_open') if has_selection_open(before) else None
            state=sync_cart(state)
            if marker:
                # Recipe edits keep stable line IDs; the unanswered question is
                # still about the same rows and must not be closed silently.
                state=mark_selection_open(state,collection=marker['collection'],version=state['version'])
            if prepare_checkout and self._choice_closed(state):
                key=uuid.uuid4().hex;stamp=now or self._now()
                quote=self._json({'version':state['version'],'lines':state['cart'],'total_rub':total,
                    'notes':state.get('notes',''),'requested_pickup_at':state.get('requested_pickup_at')})
                pickup=state.get('requested_pickup_at')
                if pickup and self._aware_time(pickup)<=self._aware_time(stamp):raise OrderConflict('Requested pickup time has passed')
                state['last_action']='quote'
                state=propose(state,'checkout_quote',{'quote_key':key},now=stamp,
                    prepared_receipt={'turn_id':state['dialogue_state'].get('current_turn')})
                self._write_structural(customer_id,state,version=state['version'],clear_quote=True)
                self.db.execute('UPDATE order_sessions SET quote_key=?,quote=? WHERE customer_id=?',(key,quote,customer_id))
                return self.get_session(customer_id)
            return self._write_structural(customer_id,state,version=state['version'],clear_quote=True)

    @staticmethod
    def _consume_structural(state,kind,key_name,key,now):
        """Validate pending consent in the same transaction as committed effect."""
        from .paradnaya_state import consume
        pending=state.get('dialogue_state',{}).get('pending_action')
        if pending is None:return state  # Legacy callers retain established path.
        if pending.get('kind')!=kind or pending.get('payload',{}).get(key_name)!=key:
            raise OrderConflict('Pending action does not match confirmation')
        state,_=consume(state,pending['id'],now=now)
        return state

    def prepare_confirmation(self, customer_id, expected_version, lines, total_rub, notes="", *, force_new=False):
        """Bind the confirm button to the saved, exactly priced cart and notes."""
        customer_id = self._customer(customer_id)
        self._validate_lines(lines, total_rub)
        if not isinstance(notes, str) or len(notes) > 2000:
            raise ValueError("Invalid notes")
        with self._transaction():
            row = self._row_session(customer_id)
            state = self.get_session(customer_id)
            if row is None or state["version"] != expected_version or state["cart"] != lines or state.get("notes", "") != notes:
                raise OrderConflict("Cart no longer matches quote")
            quote = self._json({"version": expected_version, "lines": lines, "total_rub": total_rub,
                                "notes": notes, "requested_pickup_at": state.get("requested_pickup_at")})
            if not force_new and row["quote_key"] and row["quote"] == quote:
                return row["quote_key"]
            key = uuid.uuid4().hex
            self.db.execute("UPDATE order_sessions SET quote_key=?,quote=? WHERE customer_id=?", (key, quote, customer_id))
            return key

    def _invalidate_structural_pending(self, customer_id, kinds):
        from .paradnaya_state import invalidate_on
        state=self.get_session(customer_id);pending=state.get('dialogue_state',{}).get('pending_action')
        if isinstance(pending,dict) and pending.get('kind') in kinds:
            self._write_structural(customer_id,invalidate_on(state,'withdrawn'))

    def invalidate_confirmation(self, customer_id):
        """Withdraw an uncommitted quote; keep the cart and committed receipts."""
        customer_id = self._customer(customer_id)
        with self._transaction():
            self._invalidate_structural_pending(customer_id,{'checkout_quote'})
            result = self.db.execute("""UPDATE order_sessions SET quote_key=NULL,quote=NULL
                WHERE customer_id=? AND quote_key IS NOT NULL""", (customer_id,))
            return bool(result.rowcount)

    @staticmethod
    def _order(row):
        if row is None:
            return None
        result = dict(row)
        result["lines"] = json.loads(result["lines"])
        result.pop("confirmation_key", None)
        result["number"] = result["id"]
        return result

    def create_order(self, customer_id, confirmation_key, cart_version, lines, total_rub, notes=""):
        """Commit once; retries of a committed key return that original order."""
        customer_id = self._customer(customer_id)
        if not isinstance(confirmation_key, str) or not re_full_key(confirmation_key):
            raise OrderConflict("Invalid confirmation")
        with self._transaction():
            existing = self.db.execute("SELECT * FROM cafe_orders WHERE customer_id=? AND confirmation_key=?", (customer_id, confirmation_key)).fetchone()
            if existing:
                return self._order(existing)
            self._validate_lines(lines, total_rub)
            row = self._row_session(customer_id)
            state = self.get_session(customer_id)
            requested_pickup = self._requested_pickup(state.get("requested_pickup_at"))
            quote = self._json({"version": cart_version, "lines": lines, "total_rub": total_rub,
                                "notes": notes, "requested_pickup_at": requested_pickup})
            if (row is None or row["quote_key"] != confirmation_key or row["quote"] != quote
                    or state["version"] != cart_version or state["cart"] != lines
                    or state.get("notes", "") != notes):
                raise OrderConflict("Confirmation expired after cart changed")
            if requested_pickup and self._aware_time(requested_pickup) <= self._aware_time(self._now()):
                # A reviewed quote may be confirmed later; a past pickup time is never registered.
                raise OrderConflict("Requested pickup time has passed")
            now = self._now()
            state=self._consume_structural(state,'checkout_quote','quote_key',confirmation_key,now)
            cur = self.db.execute("""INSERT INTO cafe_orders(
                customer_id,confirmation_key,status,lines,total_rub,notes,created_at,updated_at,requested_pickup_at)
                VALUES(?,?,'pending',?,?,?,?,?,?)""", (customer_id, confirmation_key, self._json(lines), total_rub, notes, now, now, requested_pickup))
            order_id = cur.lastrowid
            state.update(cart=[], notes="", requested_pickup_at=None, version=cart_version + 1,
                         quote_key=None, last_order_id=order_id)
            state.pop("version")
            state.pop("quote_key")
            if 'dialogue_state' in state:
                from .paradnaya_state import sync_cart
                state=sync_cart(state)
                state['dialogue_state']['draft']=[];state['dialogue_state']['unresolved']=[]
                state.pop('selection_draft',None)
            self.db.execute("UPDATE order_sessions SET state=?,version=?,quote_key=NULL,quote=NULL WHERE customer_id=?", (self._json(state), cart_version + 1, customer_id))
            self.db.execute("INSERT INTO order_events(order_id,actor_id,previous_status,status,created_at) VALUES(?,?,NULL,'pending',?)", (order_id, customer_id, now))
            return self._order(self.db.execute("SELECT * FROM cafe_orders WHERE id=?", (order_id,)).fetchone())

    def get_order(self, customer_id, order_id):
        customer_id = self._customer(customer_id)
        if type(order_id) is not int or order_id < 1:
            return None
        return self._order(self.db.execute("SELECT * FROM cafe_orders WHERE customer_id=? AND id=?", (customer_id, order_id)).fetchone())

    def get_confirmed_order(self, customer_id, confirmation_key):
        """Resolve a retried confirm button before reading the now-cleared cart."""
        customer_id = self._customer(customer_id)
        return self._order(self.db.execute("SELECT * FROM cafe_orders WHERE customer_id=? AND confirmation_key=?", (customer_id, confirmation_key)).fetchone())

    def list_orders(self, customer_id, limit=20):
        customer_id = self._customer(customer_id)
        limit = max(1, min(int(limit), 100))
        return [self._order(row) for row in self.db.execute("SELECT * FROM cafe_orders WHERE customer_id=? ORDER BY id DESC LIMIT ?", (customer_id, limit))]

    def _check_customer_cancel(self, row, now, policy):
        if policy not in {"within_5_minutes", "after_5_minutes"}:
            raise ValueError("Unknown cancellation policy")
        if row is None or row["status"] not in {"pending", "accepted"}:
            raise OrderConflict("Order cannot be cancelled by this customer")
        elapsed = self._aware_time(now) - self._aware_time(row["created_at"])
        if elapsed < timedelta(0):
            raise OrderConflict("Order clock is not yet valid")
        if (policy == "within_5_minutes" and elapsed > timedelta(minutes=5)
                or policy == "after_5_minutes" and elapsed < timedelta(minutes=5)):
            raise OrderConflict("Order cancellation window is not open")

    def prepare_customer_cancel(self, customer_id, order_id, policy="within_5_minutes"):
        """Create a stable confirmation for this customer's cancellable order."""
        customer_id = self._customer(customer_id)
        if type(order_id) is not int or order_id < 1:
            raise OrderConflict("Order is unavailable")
        with self._transaction():
            order = self.db.execute("SELECT * FROM cafe_orders WHERE customer_id=? AND id=?", (customer_id, order_id)).fetchone()
            now = self._now()
            self._check_customer_cancel(order, now, policy)
            existing = self.db.execute("""SELECT token FROM customer_cancellations
                WHERE customer_id=? AND order_id=? AND policy=? AND order_status=?
                AND order_version=? AND order_updated_at=? AND consumed_at IS NULL""",
                (customer_id, order_id, policy, order["status"], order["state_version"], order["updated_at"])).fetchone()
            if existing:
                return existing["token"]
            token = uuid.uuid4().hex
            self.db.execute("""INSERT INTO customer_cancellations(
                token,customer_id,order_id,policy,order_status,order_version,order_updated_at,created_at)
                VALUES(?,?,?,?,?,?,?,?)""", (token, customer_id, order_id, policy, order["status"],
                order["state_version"], order["updated_at"], now))
            return token

    def confirm_customer_cancel(self, customer_id, key, policy="within_5_minutes"):
        """Cancel once after explicit confirmation; never performs payment/refund actions."""
        customer_id = self._customer(customer_id)
        if not isinstance(key, str) or not re_full_key(key):
            raise OrderConflict("Cancellation confirmation is unavailable")
        with self._transaction():
            confirmation = self.db.execute("SELECT * FROM customer_cancellations WHERE token=? AND customer_id=?",
                                           (key, customer_id)).fetchone()
            if confirmation is None or confirmation["policy"] != policy:
                raise OrderConflict("Cancellation confirmation is unavailable")
            order = self.db.execute("SELECT * FROM cafe_orders WHERE customer_id=? AND id=?",
                                    (customer_id, confirmation["order_id"])).fetchone()
            if confirmation["consumed_at"] is not None:
                if order is not None and order["status"] == "cancelled":
                    return self._order(order)
                raise OrderConflict("Cancellation outcome no longer matches")
            now = self._now()
            self._check_customer_cancel(order, now, policy)
            if (order["status"] != confirmation["order_status"]
                    or order["state_version"] != confirmation["order_version"]
                    or order["updated_at"] != confirmation["order_updated_at"]):
                raise OrderConflict("Order changed; review cancellation again")
            state=self._consume_structural(self.get_session(customer_id),'cancel_quote','cancel_key',key,now)
            if 'dialogue_state' in state:self._write_structural(customer_id,state)
            self.db.execute("UPDATE cafe_orders SET status='cancelled',state_version=state_version+1,updated_at=? WHERE id=?",
                            (now, order["id"]))
            self.db.execute("UPDATE customer_cancellations SET consumed_at=? WHERE token=?", (now, key))
            self.db.execute("INSERT INTO order_events(order_id,actor_id,previous_status,status,created_at) VALUES(?,?,?,'cancelled',?)",
                            (order["id"], customer_id, order["status"], now))
            return self._order(self.db.execute("SELECT * FROM cafe_orders WHERE id=?", (order["id"],)).fetchone())

    def invalidate_customer_cancellations(self, customer_id):
        """Withdraw pending cancellation consent, preserving committed receipts."""
        customer_id = self._customer(customer_id)
        with self._transaction():
            self._invalidate_structural_pending(customer_id,{'cancel_quote'})
            result = self.db.execute("""DELETE FROM customer_cancellations
                WHERE customer_id=? AND consumed_at IS NULL""", (customer_id,))
            return result.rowcount

    @staticmethod
    def _booking(row):
        if row is None:
            return None
        result = dict(row)
        result.pop("confirmation_key", None)
        result["number"] = result["id"]
        result["kind"] = "table"
        return result

    def _booking_fields(self, guests, starts_at, notes, now):
        # This is an intake limit, never a statement about cafe seating capacity.
        if type(guests) is not int or not 1 <= guests <= 20:
            raise ValueError("Booking guest count must be between 1 and 20")
        if not isinstance(notes, str) or len(notes) > 2000:
            raise ValueError("Invalid booking notes")
        starts_at = self._requested_pickup(starts_at)
        if starts_at is None or self._aware_time(starts_at) <= self._aware_time(now):
            raise OrderConflict("Booking time must be in the future")
        return starts_at

    def prepare_booking(self, customer_id, guests, starts_at, notes="", *, force_new=False):
        """Quote a table request without reserving or claiming any seat capacity."""
        customer_id = self._customer(customer_id)
        now = self._now()
        starts_at = self._booking_fields(guests, starts_at, notes, now)
        with self._transaction():
            existing = self.db.execute("""SELECT token FROM booking_quotes
                WHERE customer_id=? AND guests=? AND starts_at=? AND notes=?
                AND active=1 AND consumed_at IS NULL""", (customer_id, guests, starts_at, notes)).fetchone()
            if existing and not force_new:
                return existing["token"]
            self.db.execute("UPDATE booking_quotes SET active=0 WHERE customer_id=? AND active=1", (customer_id,))
            token = uuid.uuid4().hex
            self.db.execute("INSERT INTO booking_quotes(token,customer_id,guests,starts_at,notes,created_at) VALUES(?,?,?,?,?,?)",
                            (token, customer_id, guests, starts_at, notes, now))
            return token

    def invalidate_booking_quotes(self, customer_id):
        """Withdraw pending proposals without changing any registered booking."""
        customer_id = self._customer(customer_id)
        with self._transaction():
            self._invalidate_structural_pending(customer_id,{'booking_quote'})
            result = self.db.execute("""UPDATE booking_quotes SET active=0
                WHERE customer_id=? AND active=1 AND consumed_at IS NULL""", (customer_id,))
            return result.rowcount

    def create_booking(self, customer_id, key):
        """Register a pending table request once after the exact quote is confirmed."""
        customer_id = self._customer(customer_id)
        if not isinstance(key, str) or not re_full_key(key):
            raise OrderConflict("Booking confirmation is unavailable")
        with self._transaction():
            existing = self.db.execute("SELECT * FROM table_bookings WHERE customer_id=? AND confirmation_key=?", (customer_id, key)).fetchone()
            if existing:
                return self._booking(existing)
            quote = self.db.execute("SELECT * FROM booking_quotes WHERE token=? AND customer_id=? AND active=1 AND consumed_at IS NULL", (key, customer_id)).fetchone()
            if quote is None:
                raise OrderConflict("Booking changed; review its details again")
            now = self._now()
            self._booking_fields(quote["guests"], quote["starts_at"], quote["notes"], now)
            state=self._consume_structural(self.get_session(customer_id),'booking_quote','booking_key',key,now)
            if 'dialogue_state' in state:self._write_structural(customer_id,state)
            cursor = self.db.execute("""INSERT INTO table_bookings(
                customer_id,confirmation_key,status,guests,starts_at,notes,created_at,updated_at)
                VALUES(?,?,'pending',?,?,?,?,?)""", (customer_id, key, quote["guests"], quote["starts_at"], quote["notes"], now, now))
            booking_id = cursor.lastrowid
            self.db.execute("UPDATE booking_quotes SET consumed_at=?,active=0 WHERE token=?", (now, key))
            self.db.execute("INSERT INTO booking_events(booking_id,actor_id,previous_status,status,created_at) VALUES(?,?,NULL,'pending',?)",
                            (booking_id, customer_id, now))
            return self._booking(self.db.execute("SELECT * FROM table_bookings WHERE id=?", (booking_id,)).fetchone())

    def get_booking(self, customer_id, booking_id):
        customer_id = self._customer(customer_id)
        if type(booking_id) is not int or booking_id < 1:
            return None
        return self._booking(self.db.execute("SELECT * FROM table_bookings WHERE customer_id=? AND id=?", (customer_id, booking_id)).fetchone())

    def list_bookings(self, customer_id, limit=20):
        customer_id = self._customer(customer_id)
        limit = max(1, min(int(limit), 100))
        return [self._booking(row) for row in self.db.execute("SELECT * FROM table_bookings WHERE customer_id=? ORDER BY id DESC LIMIT ?", (customer_id, limit))]

    def list_booking_queue(self, actor_id, limit=50):
        self._staff(actor_id)
        limit = max(1, min(int(limit), 100))
        return [self._booking(row) for row in self.db.execute("SELECT * FROM table_bookings WHERE status IN ('pending','accepted') ORDER BY starts_at,id LIMIT ?", (limit,))]

    def set_booking_status(self, actor_id, booking_id, status, *, expected=None):
        """expected: apply only from this status, checked in the same transaction."""
        self._staff(actor_id)
        transitions = {"pending": {"accepted", "cancelled"}, "accepted": {"issued", "cancelled"},
                       "issued": set(), "cancelled": set()}
        if type(booking_id) is not int or status not in transitions:
            raise ValueError("Invalid booking status")
        with self._transaction():
            row = self.db.execute("SELECT * FROM table_bookings WHERE id=?", (booking_id,)).fetchone()
            if row is None:
                raise LookupError("Booking not found")
            previous = row["status"]
            if status == previous:
                return self._booking(row)
            if expected is not None and previous != expected:
                raise OrderConflict("Booking status changed")
            if status not in transitions[previous]:
                raise OrderConflict("Invalid booking status transition")
            now = self._now()
            self.db.execute("UPDATE table_bookings SET status=?,updated_at=?,state_version=state_version+1 WHERE id=?", (status, now, booking_id))
            self.db.execute("INSERT INTO booking_events(booking_id,actor_id,previous_status,status,created_at) VALUES(?,?,?,?,?)",
                            (booking_id, str(actor_id), previous, status, now))
            return self._booking(self.db.execute("SELECT * FROM table_bookings WHERE id=?", (booking_id,)).fetchone())

    def prepare_booking_cancel(self, customer_id, booking_id, policy="within_5_minutes"):
        customer_id = self._customer(customer_id)
        if type(booking_id) is not int or booking_id < 1:
            raise OrderConflict("Booking is unavailable")
        with self._transaction():
            booking = self.db.execute("SELECT * FROM table_bookings WHERE customer_id=? AND id=?", (customer_id, booking_id)).fetchone()
            now = self._now()
            self._check_customer_cancel(booking, now, policy)
            existing = self.db.execute("""SELECT token FROM booking_cancellations
                WHERE customer_id=? AND booking_id=? AND policy=? AND booking_status=?
                AND booking_version=? AND booking_updated_at=? AND consumed_at IS NULL""",
                (customer_id, booking_id, policy, booking["status"], booking["state_version"], booking["updated_at"])).fetchone()
            if existing:
                return existing["token"]
            token = uuid.uuid4().hex
            self.db.execute("""INSERT INTO booking_cancellations(
                token,customer_id,booking_id,policy,booking_status,booking_version,booking_updated_at,created_at)
                VALUES(?,?,?,?,?,?,?,?)""", (token, customer_id, booking_id, policy, booking["status"],
                booking["state_version"], booking["updated_at"], now))
            return token

    def confirm_booking_cancel(self, customer_id, key, policy="within_5_minutes"):
        customer_id = self._customer(customer_id)
        if not isinstance(key, str) or not re_full_key(key):
            raise OrderConflict("Booking cancellation confirmation is unavailable")
        with self._transaction():
            confirmation = self.db.execute("SELECT * FROM booking_cancellations WHERE token=? AND customer_id=?", (key, customer_id)).fetchone()
            if confirmation is None or confirmation["policy"] != policy:
                raise OrderConflict("Booking cancellation confirmation is unavailable")
            booking = self.db.execute("SELECT * FROM table_bookings WHERE customer_id=? AND id=?", (customer_id, confirmation["booking_id"])).fetchone()
            if confirmation["consumed_at"] is not None:
                if booking is not None and booking["status"] == "cancelled":
                    return self._booking(booking)
                raise OrderConflict("Booking cancellation outcome no longer matches")
            now = self._now()
            self._check_customer_cancel(booking, now, policy)
            if (booking["status"] != confirmation["booking_status"]
                    or booking["state_version"] != confirmation["booking_version"]
                    or booking["updated_at"] != confirmation["booking_updated_at"]):
                raise OrderConflict("Booking changed; review cancellation again")
            state=self._consume_structural(self.get_session(customer_id),'cancel_booking_quote','cancel_booking_key',key,now)
            if 'dialogue_state' in state:self._write_structural(customer_id,state)
            self.db.execute("UPDATE table_bookings SET status='cancelled',state_version=state_version+1,updated_at=? WHERE id=?", (now, booking["id"]))
            self.db.execute("UPDATE booking_cancellations SET consumed_at=? WHERE token=?", (now, key))
            self.db.execute("INSERT INTO booking_events(booking_id,actor_id,previous_status,status,created_at) VALUES(?,?,?,'cancelled',?)", (booking["id"], customer_id, booking["status"], now))
            return self._booking(self.db.execute("SELECT * FROM table_bookings WHERE id=?", (booking["id"],)).fetchone())

    def invalidate_booking_cancellations(self, customer_id):
        """Withdraw pending cancellation consent without changing booking status."""
        customer_id = self._customer(customer_id)
        with self._transaction():
            self._invalidate_structural_pending(customer_id,{'cancel_booking_quote'})
            result = self.db.execute("""DELETE FROM booking_cancellations
                WHERE customer_id=? AND consumed_at IS NULL""", (customer_id,))
            return result.rowcount

    def _staff(self, actor_id):
        if type(actor_id) is not int or actor_id not in self.staff_ids:
            raise PermissionError("Staff access required")

    def list_queue(self, actor_id, limit=50):
        self._staff(actor_id)
        limit = max(1, min(int(limit), 100))
        return [self._order(row) for row in self.db.execute("SELECT * FROM cafe_orders WHERE status NOT IN ('issued','cancelled') ORDER BY id LIMIT ?", (limit,))]

    def set_status(self, actor_id, order_id, status, *, expected=None):
        """expected: apply only from this status, checked in the same transaction."""
        self._staff(actor_id)
        if type(order_id) is not int or status not in self.TRANSITIONS:
            raise ValueError("Invalid order status")
        with self._transaction():
            row = self.db.execute("SELECT * FROM cafe_orders WHERE id=?", (order_id,)).fetchone()
            if row is None:
                raise LookupError("Order not found")
            previous = row["status"]
            if status == previous:
                return self._order(row)
            if expected is not None and previous != expected:
                raise OrderConflict("Order status changed")
            if status not in self.TRANSITIONS[previous]:
                raise OrderConflict("Invalid order status transition")
            now = self._now()
            accepted_at, pickup_at = row["accepted_at"], row["pickup_at"]
            if status == "accepted":
                accepted_at = now
                planned = self._aware_time(now) + timedelta(minutes=15)
                if row["requested_pickup_at"]:
                    planned = max(planned, self._aware_time(row["requested_pickup_at"]))
                pickup_at = planned.astimezone(ZoneInfo("Europe/Moscow")).isoformat(timespec="seconds")
            self.db.execute("UPDATE cafe_orders SET status=?,accepted_at=?,pickup_at=?,updated_at=?,state_version=state_version+1 WHERE id=?", (status, accepted_at, pickup_at, now, order_id))
            self.db.execute("INSERT INTO order_events(order_id,actor_id,previous_status,status,created_at) VALUES(?,?,?,?,?)", (order_id, str(actor_id), previous, status, now))
            return self._order(self.db.execute("SELECT * FROM cafe_orders WHERE id=?", (order_id,)).fetchone())

    def close(self):
        self.db.close()


def re_full_key(value):
    return len(value) == 32 and all(char in "0123456789abcdef" for char in value)
