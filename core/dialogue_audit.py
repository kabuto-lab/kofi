"""Private, bounded diagnostic transcript in the existing Telegram SQLite file.

This is evidence of handling and delivery, not conversational model memory.
Only confirmed HTTP receipts count as delivered; an interrupted attempt remains
uncertain and must never be resent automatically.
"""
from __future__ import annotations

import json
import collections
import datetime
import decimal
import math
import sqlite3
from pathlib import Path
import os
import re


def scrub(value, limit=20000):
    """Keep useful conversation text while excluding common credential shapes."""
    if not isinstance(value, str):
        return ""
    for key in ("KOFE_TELEGRAM_TOKEN", "KOFE_LLM_API_KEY"):
        secret = os.environ.get(key)
        if secret:
            value = value.replace(secret, "[REDACTED]")
    patterns = [
        r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b",
        r"\bsk-[A-Za-z0-9_-]{15,}\b",
        r"\bBearer\s+\S+",
        r"\b(?:authorization|api[_ -]?key|token|password|пароль|cvv|cvc|код\s+из\s+смс|код\s+из\s+sms)\s*[:=]?\s*\S+",
        r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)",
    ]
    for pattern in patterns:
        value = re.sub(pattern, "[REDACTED]", value, flags=re.I)
    return value[:limit] + ("…[truncated]" if len(value) > limit else "")


def _bounded(value, depth=0, keys=12):
    """JSON-safe, size-bounded copy of a small code-built trace."""
    if depth > 3:
        return None
    if isinstance(value, dict):
        return {scrub(str(k), 40): _bounded(v, depth + 1) for k, v in list(value.items())[:keys]}
    if isinstance(value, (list, tuple)):
        return [_bounded(v, depth + 1) for v in list(value)[:12]]
    if isinstance(value, bool) or value is None or type(value) is int:
        return value
    return scrub(str(value), 120)


RENDER_KEYS = 40


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


PLAN_OPS = frozenset({"add_items", "change_quantity", "replace_item", "modify_recipe",
                      "remove_item", "set_pickup", "catalog_question", "checkout_request",
                      "cancel_request", "stage_draft", "clarify", "accept_pending",
                      "cart_total", "order_status", "offer_add", "offer_recipe"})

SEMANTIC_MECHANISMS=frozenset(('transport_input','mode_router','mode_decorate','operator_entry','pending_greeting','consent_lexicon','pending_router','pending_revoke','provider_extract','context_projection','catalog_guidance','model_contract','schema_dispatch','injection','speech_classifier','purchase_veto','quote_literal','drink_lexer','code_reference_proof','quantity_proof','recipe_proof','remove_replace_proof','estimate_domain_parser','dialogue_domain_parsers','plan_scoped_veto','plan_target','plan_item_recipient','plan_validate_semantics','plan_validate_state','draft_carry','time_parser','executor_plan','repair_reply','intent_semantics','intent_executor','reply_clean','reply_facts','reply_compose','photo_lexer','catalog_and_cart','state_transactions','pending_attach','delivery_memory','offline_entry','offline_router','offline_conversation','unused_helpers'))


def sanitize_semantic_guard(value):
    """Closed, bounded observer projection: no evidence, nonce or client text."""
    from .paradnaya_semantic import ERROR_MECHANISM,INTENT_REASONS
    if not isinstance(value,dict) or value.get('schema_version')!=1 or value.get('mode') not in {'enforce','observe'}:return {}
    reasons=set(ERROR_MECHANISM)|set(INTENT_REASONS)|{'question','negation','challenge','complaint','hesitation','feedback','vague','injection','legacy_reply_changed','non_consent_turn','legacy_greeting_normalized','legacy_text_mode_selection','bare_consent_without_offer'}
    result={'schema_version':1,'mode':value['mode'],'would_block':[],'fact_errors':[],'reply_edits':[]}
    events=value.get('would_block',[])
    if isinstance(events,list):
        for event in events[:50]:
            if not isinstance(event,dict) or event.get('mechanism_id') not in SEMANTIC_MECHANISMS or event.get('reason') not in reasons:continue
            index=event.get('operation_index');kind=event.get('effect_kind')
            if index is not None and (type(index) is not int or not 0<=index<12):continue
            if kind is not None and kind not in PLAN_OPS|{'accept_pending'}:continue
            result['would_block'].append({'mechanism_id':event['mechanism_id'],'reason':event['reason'],
                'operation_index':index,'effect_kind':kind,'blocked_by_fact':event.get('blocked_by_fact') is True})
    facts=value.get('fact_errors',[])
    allowed_facts=PLAN_REASONS|{'plan_reference_recipe','plan_pending_kind','plan_pending_reference','plan_notes','plan_guests'}
    if isinstance(facts,list):result['fact_errors']=[x for x in facts[:20] if isinstance(x,str) and x in allowed_facts]
    edits=value.get('reply_edits',[])
    kinds={'money','unsupported_effect','append_cart','append_quote','orphan_consent','photo_delivery'}
    edit_reasons={'unsupported_money','unbound_money','unsupported_finance','unexecuted_transaction','unexecuted_cart_effect','false_identity','unsupported_health','no_pending','no_photo_payload','canonical_result'}
    if isinstance(edits,list):result['reply_edits']=[{'kind':x['kind'],'reason':x['reason']} for x in edits[:50] if isinstance(x,dict) and x.get('kind') in kinds and x.get('reason') in edit_reasons]
    for key in ('would_block_count','legacy_schema_skipped'):
        if _plan_number(value.get(key),100000):result[key]=value[key]
    result['truncated']=value.get('truncated') is True
    if value.get('observer_error')=='legacy_validation_failed':result['observer_error']='legacy_validation_failed'
    return result
PLAN_RECIPES = frozenset({"oat_milk", "extra_espresso", "no_syrup", "no_added_sugar", "warm",
                         "syrup:vanilla", "syrup:caramel", "syrup:salted_caramel",
                         "syrup:hazelnut", "syrup:coconut", "syrup:chocolate"})


PLAN_REASONS = frozenset(('pending_ack_invalid', 'pending_action', 'pending_already_consumed', 'pending_expired', 'pending_id', 'pending_not_current', 'pending_not_delivered', 'pending_schema', 'pending_stale_revision', 'pending_ttl', 'plan:unknown_target', 'plan_ambiguous_target', 'plan_assistant_source', 'plan_cancel_evidence', 'plan_catalog', 'plan_checkout_evidence', 'plan_code_evidence', 'plan_collection', 'plan_conflicting_pickup', 'plan_conflicting_target', 'plan_conflicting_transaction', 'plan_contract', 'plan_cups_limit', 'plan_deleted_target', 'plan_duplicate_cancel', 'plan_duplicate_checkout', 'plan_duplicate_reference', 'plan_empty_checkout', 'plan_evidence', 'plan_execution_conflict', 'plan_fields', 'plan_injection', 'plan_input', 'plan_invalid_operation', 'plan_items', 'plan_no_choice', 'plan_operations', 'plan_order_evidence', 'plan_order_id', 'plan_photos', 'plan_photos_target', 'plan_protected_speech', 'plan_quantity_dropped', 'plan_quantity_evidence', 'plan_question_quantity', 'plan_question_topic', 'plan_recipe_evidence', 'plan_recipe_fields', 'plan_recipient_ambiguous', 'plan_recipient_count', 'plan_recipient_recipe', 'plan_recipient_order', 'plan_reference_code', 'plan_remove_evidence', 'plan_reply', 'plan_speech_act', 'plan_stale_generation', 'plan_stale_revision', 'plan_stale_turn', 'plan_target', 'plan_time', 'plan_time_evidence', 'plan_unknown_operation', 'plan_unknown_reason', 'plan_unresolved', 'plan_version', 'plan_view', 'proposal:invalid_or_unevidenced', 'provider_unavailable', 'state_collection', 'state_counter_schema', 'state_cup_limit', 'state_invalid_generation', 'state_invalid_line', 'state_invalid_recipe', 'state_invalid_revision', 'state_invalid_source', 'state_invalid_time', 'state_invalid_turn', 'state_invalidate_reason', 'state_line_limit', 'state_not_object', 'state_repair_options', 'state_schema_version', 'state_shown_target', 'state_target_ambiguous', 'state_target_expired', 'state_target_stale', 'state_unresolved_schema'))
PLAN_EFFECTS = frozenset(('arrival:notice', 'booking:form', 'booking:prepare', 'cancel:prepare', 'cart:add', 'cart:modify', 'cart:quantity', 'cart:remove', 'cart:replace', 'estimate', 'notes:set', 'offer:from_draft', 'offer:prepare', 'order:cancel', 'order:cancelled', 'order:create', 'order:created', 'pickup:set', 'quote:prepare', 'selection:draft', 'recipe:prepare', 'status:read'))
HOST_CALLBACK_ACTIONS = frozenset('p:' + action for action in (
    'menu', 'info', 'cart', 'checkout', 'clear', 'drink', 'photo', 'add', 'remove',
    'confirm', 'orders', 'order', 'cancel', 'bookconfirm', 'bookcancel',
    'recipe', 'catalog', 'hide_ai', 'bookings', 'staffqueue', 'staff', 'staffview'))
PLAN_REASONS = PLAN_REASONS|{'plan_reference_recipe','plan_pending_kind','plan_pending_reference','plan_pending_same_turn','plan_notes','plan_guests','plan_booking_id'}


def _plan_number(value, maximum=2147483647):
    return type(value) is int and 0 <= value <= maximum


def _plan_line(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    code = value.get("code")
    if isinstance(code, str) and re.fullmatch(r"D(?:0[1-9]|1\d|20)", code):
        result["code"] = code
    quantity = value.get("quantity")
    if _plan_number(quantity, 40):
        result["quantity"] = quantity
    recipe = value.get("recipe", value.get("modifiers", []))
    if isinstance(recipe, list):
        result["recipe"] = [x for x in recipe[:20] if isinstance(x, str) and x in PLAN_RECIPES]
    return result


def sanitize_plan_trace(value):
    """Closed audit projection, not a second copy of raw model JSON.

    Never retain evidence, questions, notes, callback/pending ids, arbitrary keys
    or text in this projection.  Existing bounded input/reply fields remain the
    only transcript.  Counts are clipped; nested recipes survive deliberately.
    """
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("version", "plan_version", "slot_version", "generation", "revision_before", "revision_after"):
        if _plan_number(value.get(key)):
            result[key] = value[key]
    if isinstance(value.get("status"), str) and value["status"] in {"applied", "draft", "rejected", "question", "prepared", "unresolved"}:
        result["status"] = value["status"]
    operations = value.get("operations", [])
    if isinstance(operations, list):
        result["operations"] = []
        remaining_items = 20
        for operation in operations[:20]:
            if not isinstance(operation, dict):
                continue
            name = operation.get("op")
            clean = {"op": name if isinstance(name, str) and name in PLAN_OPS else "unknown"}
            target = operation.get("target")
            if isinstance(target, str) and re.fullmatch(r"(?:(?:cart|draft):)?[LD][1-9]\d{0,8}", target):
                clean["target"] = target
            if _plan_number(operation.get("quantity"), 40):
                clean["quantity"] = operation["quantity"]
            items = operation.get("items")
            if isinstance(items, list):
                clean["items"] = [_plan_line(x) for x in items[:remaining_items] if isinstance(x, dict)]
                remaining_items -= len(clean["items"])
            replacement = operation.get("with")
            if isinstance(replacement, dict):
                clean["with"] = _plan_line(replacement)
            for key in ("add", "remove"):
                if isinstance(operation.get(key), list):
                    clean[key] = [x for x in operation[key][:20] if isinstance(x, str) and x in PLAN_RECIPES]
            result["operations"].append(clean)
    for key, allowed in (("errors", PLAN_REASONS), ("effects", PLAN_EFFECTS)):
        values = value.get(key, [])
        if isinstance(values, list):
            result[key] = [x for x in values[:30] if isinstance(x, str) and x in allowed]
            unknown = sum(not isinstance(x, str) or x not in allowed for x in values[:30])
            if unknown:
                result["unknown_" + key] = unknown
    return result


def sanitize_host_trace(value):
    """Explicit nested execution projection; never persist opaque consent ids.

    Generic depth clipping would erase the nested plan/guard. A separate bounded
    allowlist keeps useful facts without treating arbitrary keys as audit data.
    """
    if not isinstance(value, dict):
        return {}
    result = {}
    path = value.get('path')
    if isinstance(path, str) and path in {
            'text', 'callback', 'llm_first', 'llm_fallback', 'pending',
            'dialogue', 'conversation', 'legacy', 'shadow'}:
        result['path'] = path
    effects = value.get('effects')
    if isinstance(effects, list):
        result['effects'] = [x for x in effects[:30] if isinstance(x, str) and x in PLAN_EFFECTS]
    if isinstance(value.get('plan'), dict):
        result['plan'] = sanitize_plan_trace(value['plan'])
    if isinstance(value.get('semantic_guard'), dict):
        result['semantic_guard'] = sanitize_semantic_guard(value['semantic_guard'])
    understanding = value.get('understanding')
    if isinstance(understanding, dict):
        clean = {}
        acts = {'plan', 'unavailable', 'smalltalk', 'question', 'confirm', 'decline',
                'challenge', 'complaint', 'unclear', 'choose', 'modify', 'remove',
                'set_quantity', 'checkout', 'cancel_order', 'cancel_booking',
                'book_table', 'notes', 'set_time'}
        if isinstance(understanding.get('act'), str) and understanding['act'] in acts:
            clean['act'] = understanding['act']
        if isinstance(understanding.get('errors'), list):
            clean['errors'] = [x for x in understanding['errors'][:30]
                               if isinstance(x, str) and x in PLAN_REASONS]
        if understanding.get('veto') is None or isinstance(understanding.get('veto'), str) and understanding['veto'] in {
                'question', 'negation', 'challenge', 'complaint', 'hesitation',
                'feedback', 'vague', 'injection'}:
            clean['veto'] = understanding.get('veto')
        for key in ('latency_ms', 'usage_records'):
            if _plan_number(understanding.get(key)):
                clean[key] = understanding[key]
        for key in ('model_called', 'long_reply'):
            if type(understanding.get(key)) is bool:
                clean[key] = understanding[key]
        if understanding.get('cost_usd') is None:
            clean['cost_usd'] = None
        else:
            try:
                cost = decimal.Decimal(str(understanding['cost_usd']))
                if cost.is_finite() and 0 <= cost <= 1000000:
                    clean['cost_usd'] = str(cost)
            except decimal.InvalidOperation:
                pass
        result['understanding'] = clean
    return result


def sanitize_client_trace(value):
    """The synthetic client is a different speaker, not the host model plan."""
    if not isinstance(value, dict):
        return {}
    result = {}
    if isinstance(value.get('path'), str) and value['path'] in {'client_question', 'client_generation_failed'}:
        result['path'] = value['path']
    if value.get('client') == 'angry':
        result['client'] = 'angry'
    if value.get('client_model') == 'nemotron':
        result['client_model'] = 'nemotron'
    if isinstance(value.get('client_question'), str):
        result['client_question'] = scrub(value['client_question'], 240)
    return result


def sanitize_slot_snapshot(value):
    """Preserve usable slot ids/recipes while omitting pending payloads and ids."""
    if not isinstance(value, dict):
        return {}
    result = {key: value[key] for key in ("schema_version", "generation", "revision")
              if _plan_number(value.get(key))}
    for key in ("cart", "draft", "discussed"):
        rows = value.get(key, [])
        result[key] = []
        if not isinstance(rows, list):
            continue
        for row in rows[:20]:
            clean = _plan_line(row)
            line_id = row.get("line_id") if isinstance(row, dict) else None
            if isinstance(line_id, str) and re.fullmatch(r"[LD][1-9]\d{0,8}", line_id):
                clean["line_id"] = line_id
            if isinstance(row, dict) and isinstance(row.get("source_kind"), str) and row["source_kind"] in {"customer", "assistant"}:
                clean["source_kind"] = row["source_kind"]
            result[key].append(clean)
    result["unresolved"] = []
    if isinstance(value.get("unresolved"), list):
        for issue in value["unresolved"][:20]:
            if not isinstance(issue, dict):
                continue
            slot = issue.get("slot")
            if (isinstance(slot, str) and re.fullmatch(r"[A-Za-z0-9_:.-]{1,100}", slot)
                    and scrub(slot, 100) == slot and _plan_number(issue.get("attempts"), 10000)):
                result["unresolved"].append({"slot": slot, "attempts": issue["attempts"]})
    pending = value.get("pending")
    result["pending"] = None
    kinds = {"offer_add", "checkout_quote", "cancel_quote", "booking_quote", "cancel_booking_quote", "recipe_offer"}
    if (isinstance(pending, dict) and isinstance(pending.get("kind"), str)
            and pending["kind"] in kinds and _plan_number(pending.get("revision"))):
        result["pending"] = {"kind": pending["kind"], "revision": pending["revision"],
                             "delivered": pending.get("delivered") is True}
    return result


def callback_action(value):
    # Never retain confirmation/cancellation tokens, even though chat-scoped.
    if isinstance(value, str) and value.startswith('demo:host:'):
        return 'demo:host:' + callback_action(value[len('demo:host:'):])
    scope = re.match(r'^m:([ot]):', value or '')
    if scope:
        return 'm:' + scope[1] + ':' + callback_action(value[scope.end():])
    match = re.match(r"^([a-z_]{1,32}):([a-z_]{1,32})(?::|$)", value or "")
    return ":".join(match.groups()) if match else "callback"


def state_summary(operator, customer):
    """Allowlist state, without history, free notes or internal quote keys."""
    store = getattr(operator, "store", None)
    getter = getattr(store, "get_session", None)
    if not callable(getter):
        return {}
    state = getter(customer)
    if not isinstance(state, dict):
        return {}
    result = {}
    for key in ("focus_code", "last_action", "requested_pickup_at"):
        if isinstance(state.get(key), str):
            result[key] = scrub(state[key], 100)
    cart = []
    for line in state.get("cart", [])[:20]:
        if not isinstance(line, dict):
            continue
        clean = {}
        if isinstance(line.get("code"), str):
            clean["code"] = scrub(line["code"], 30)
        for key in ("quantity", "unit_price_rub", "volume_ml"):
            if type(line.get(key)) is int:
                clean[key] = line[key]
        clean["modifiers"] = [scrub(x, 60) for x in line.get("modifiers", [])[:20] if isinstance(x, str)]
        cart.append(clean)
    result["cart"] = cart
    try:
        from .paradnaya_state import public_snapshot
        result["structural"] = sanitize_slot_snapshot(public_snapshot(state))
    except (ImportError, ValueError, TypeError, KeyError):
        pass  # Old readers/sessions keep their original audit representation.
    # Pending steps decide what a following "да" does; record them without tokens.
    offer = state.get("offer")
    if isinstance(offer, dict):
        items = offer.get("items") if isinstance(offer.get("items"), list) else [offer]
        result["offer"] = [scrub(x.get("code", ""), 10) for x in items[:5] if isinstance(x, dict)]
    result["quote_ready"] = bool(state.get("quote_key"))
    if isinstance(state.get("booking_form"), dict):
        result["booking_form"] = sorted(scrub(k, 20) for k in state["booking_form"])[:5]
    if state.get("pending_time_target"):
        result["time_target_question"] = True
    result["total_rub"] = sum(x.get("quantity", 0) * x.get("unit_price_rub", 0) for x in cart)
    for key, method in (("last_order_id", "get_order"), ("last_booking_id", "get_booking")):
        number = state.get(key)
        lookup = getattr(store, method, None)
        if type(number) is int and callable(lookup):
            row = lookup(customer, number)
            if row:
                result[key] = number
                result[key.replace("_id", "_status")] = scrub(row.get("status", ""), 40)
    return result


class DialogueAudit:
    """Uses Journal's connection/transactions, with additive backward-safe schema."""

    def __init__(self, db, retention_days=30, per_chat=2000, total=50000):
        if min(retention_days, per_chat, total) < 1:
            raise ValueError("Invalid audit retention")
        self.db = db
        self.retention_days, self.per_chat, self.total = retention_days, per_chat, total
        db.executescript("""
            CREATE TABLE IF NOT EXISTS dialogue_audit (
                update_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                input_kind TEXT NOT NULL,
                input_text TEXT NOT NULL,
                input_message_id INTEGER,
                state_before TEXT NOT NULL DEFAULT '{}',
                state_after TEXT NOT NULL DEFAULT '{}',
                intended TEXT NOT NULL DEFAULT '{}',
                delivered TEXT NOT NULL DEFAULT '[]',
                attempted TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'processing',
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS dialogue_audit_chat_time ON dialogue_audit(chat_id, created_at, update_id);
            CREATE INDEX IF NOT EXISTS dialogue_audit_time ON dialogue_audit(created_at, update_id);
        """)
        with db:
            db.execute("UPDATE dialogue_audit SET status='uncertain',reason='interrupted_processing_no_automatic_retry',updated_at=CURRENT_TIMESTAMP WHERE status='processing'")
        self.prune()

    def prune(self, chat_id=None):
        with self.db:
            self.db.execute("DELETE FROM dialogue_audit WHERE created_at < datetime('now', ?)", (f"-{self.retention_days} days",))
            if chat_id is not None:
                self.db.execute("DELETE FROM dialogue_audit WHERE chat_id=? AND update_id NOT IN (SELECT update_id FROM dialogue_audit WHERE chat_id=? ORDER BY created_at DESC,update_id DESC LIMIT ?)", (chat_id, chat_id, self.per_chat))
            self.db.execute("DELETE FROM dialogue_audit WHERE update_id NOT IN (SELECT update_id FROM dialogue_audit ORDER BY created_at DESC,update_id DESC LIMIT ?)", (self.total,))

    def begin(self, update_id, chat_id, text, *, callback=False, message_id=None):
        with self.db:
            self.db.execute("INSERT INTO dialogue_audit(update_id,chat_id,input_kind,input_text,input_message_id) VALUES(?,?,?,?,?)",
                            (update_id, chat_id, "callback" if callback else "message",
                             callback_action(text) if callback else scrub(text, 12000),
                             message_id if type(message_id) is int else None))
        self.prune(chat_id)

    def before(self, update_id, value):
        with self.db:
            self.db.execute("UPDATE dialogue_audit SET state_before=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(value), update_id))

    def plan(self, update_id, response, after):
        intended = {"text": scrub(response["text"]), "photo_ids": [scrub(x, 80) for x in response.get("photo_ids", [])[:10]],
                    "mode": scrub(response["mode"], 100), "action": after.get("last_action", "")}
        trace = response.get("trace")
        if isinstance(trace, dict):
            # Which handler answered, what the model proposed and what actually changed.
            intended["trace"] = _bounded(trace)
            render = trace.get("render")
            if isinstance(render, dict) and render.get("schema") == 2:
                # the verified voice record (voice_path, violations, repair, latency, usage) is kept whole for
                # the observe summary; it is built by code from codes and numbers only. Schema 1 keeps the
                # 12-key bound above byte for byte.
                intended["trace"]["render"] = _bounded(render, 0, RENDER_KEYS)
            if isinstance(trace.get("plan"), dict):
                intended["trace"]["plan"] = sanitize_plan_trace(trace["plan"])
            if isinstance(trace.get('semantic_guard'),dict):
                intended['trace']['semantic_guard']=sanitize_semantic_guard(trace['semantic_guard'])
            if isinstance(trace.get('host'), dict):
                intended['trace']['host'] = sanitize_host_trace(trace['host'])
            if isinstance(trace.get('synthetic_client'), dict):
                intended['trace']['synthetic_client'] = sanitize_client_trace(trace['synthetic_client'])
            if 'host_callback_action' in trace:
                action = trace['host_callback_action']
                if isinstance(action, str) and action in HOST_CALLBACK_ACTIONS:
                    intended['trace']['host_callback_action'] = action
                else:
                    intended['trace'].pop('host_callback_action', None)
        if isinstance(response.get('_model_reply_raw'),str):
            intended['model_reply_raw']=scrub(response['_model_reply_raw'],6000)
        if isinstance(response.get('_customer_reply_raw'),str):
            # the raw guest-facing model text, private audit only.
            intended['customer_reply_raw']=scrub(response['_customer_reply_raw'],6000)
        if isinstance(response.get('_host_model_reply_raw'), str):
            intended['host_model_reply_raw'] = scrub(response['_host_model_reply_raw'], 6000)
        with self.db:
            self.db.execute("UPDATE dialogue_audit SET intended=?,state_after=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(intended), encoded(after), update_id))

    def memory_failed(self, update_id):
        """Record a failed memory write without retrying any delivered message."""
        with self.db:
            row = self.db.execute('SELECT intended FROM dialogue_audit WHERE update_id=?', (update_id,)).fetchone()
            if row is None:
                return
            intended = json.loads(row[0])
            intended['delivery_memory'] = {'status': 'failed', 'automatic_resend': False}
            self.db.execute('UPDATE dialogue_audit SET intended=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?',
                            (encoded(intended), update_id))

    def attempt(self, update_id, kind, index, photo_id=None):
        item = {"kind": kind, "index": index}
        if photo_id is not None:
            item["photo_id"] = scrub(photo_id, 80)
        with self.db:
            previous = json.loads(self.db.execute("SELECT attempted FROM dialogue_audit WHERE update_id=?", (update_id,)).fetchone()[0])
            self.db.execute("UPDATE dialogue_audit SET attempted=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(previous + [item]), update_id))

    def receipt(self, update_id, receipt, *, text=None, photo_id=None):
        item = dict(receipt)
        if text is not None:
            item["text"] = scrub(text)
        if photo_id is not None:
            item["photo_id"] = scrub(photo_id, 80)
        with self.db:
            previous = json.loads(self.db.execute("SELECT delivered FROM dialogue_audit WHERE update_id=?", (update_id,)).fetchone()[0])
            self.db.execute("UPDATE dialogue_audit SET delivered=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(previous + [item]), update_id))

    def finish(self, update_id, status, reason="", after=None):
        # Called inside Journal.finish transaction so delivery and dedup agree.
        if after is None:
            self.db.execute("UPDATE dialogue_audit SET status=?,reason=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (status, reason, update_id))
        else:
            self.db.execute("UPDATE dialogue_audit SET status=?,reason=?,state_after=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (status, reason, encoded(after), update_id))

    def read(self, chat_id, limit=100):
        """Read one explicitly selected chat; never silently export all customers."""
        limit = max(1, min(int(limit), self.per_chat))
        rows = self.db.execute("SELECT update_id,input_kind,input_text,input_message_id,state_before,state_after,intended,delivered,attempted,status,reason,created_at,updated_at FROM dialogue_audit WHERE chat_id=? ORDER BY update_id DESC LIMIT ?", (chat_id, limit)).fetchall()
        fields = ("update_id", "input_kind", "input_text", "input_message_id", "state_before", "state_after", "intended", "delivered", "attempted", "status", "reason", "created_at", "updated_at")
        result = []
        for row in reversed(rows):
            value = dict(zip(fields, row))
            for key in ("state_before", "state_after", "intended", "delivered", "attempted"):
                value[key] = json.loads(value[key])
            result.append(value)
        return result


def _summary_load(value,default):
 try:return json.loads(value) if value else default
 except (ValueError,TypeError):return default

def _summary_quantile(values,p):
 if not values:return None
 values=sorted(values);pos=(len(values)-1)*p;lo=math.floor(pos);hi=math.ceil(pos)
 return values[lo]+(values[hi]-values[lo])*(pos-lo)

def summarize_dialogues(path,since,chat_id=None,limit=50000):
 path=Path(path).resolve(strict=True)
 if path.as_posix().startswith('/var/lib/kofe/') and chat_id is None:raise ValueError('Production analysis requires one explicit own-test chat_id')
 if not 1<=limit<=50000:raise ValueError('Bounded limit1..50000 required')
 stamp=datetime.datetime.fromisoformat(since)
 if stamp.utcoffset() is None:raise ValueError('since requires UTC offset')
 params=[stamp.astimezone(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')];where='created_at>=?'
 if chat_id is not None:
  if type(chat_id) is not int or chat_id<=0:raise ValueError('Positive explicit chat id required')
  where+=' AND chat_id=?';params.append(chat_id)
 db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);db.execute('PRAGMA query_only=ON')
 try:
  rows=db.execute('SELECT chat_id,input_text,state_before,state_after,intended,delivered,status FROM dialogue_audit WHERE '+where+' ORDER BY created_at,update_id LIMIT ?',(*params,limit+1)).fetchall()
 finally:db.close()
 clipped=len(rows)>limit;rows=rows[:limit];statuses=collections.Counter();rejects=collections.Counter();latencies=[];costs=[];unknown_cost=0;clarify=collections.Counter();loops=0;empty_choice=0;draft_choice=0;typed_choices=0;mismatch=0;checkout=0;new_orders=set();before_ids={};plan_rows=0
 for chat,text,before,after,intended,delivered,status in rows:
  before=_summary_load(before,{});after=_summary_load(after,{});intended=_summary_load(intended,{});trace=intended.get('trace',{});trace=trace.get('host',trace) if isinstance(trace.get('host'),dict) else trace;u=trace.get('understanding',{});plan=trace.get('plan',{});statuses[status]+=1
  if plan:plan_rows+=1
  errors=plan.get('errors',[]) or u.get('errors',[])
  for reason in errors:
   if isinstance(reason,str):rejects[reason[:80]]+=1
  ms=u.get('latency_ms')
  if type(ms) in {int,float} and math.isfinite(ms) and ms>=0:latencies.append(ms/1000)
  cost=u.get('cost_usd')
  if cost is not None:
   try:
    value=decimal.Decimal(str(cost))
    if value.is_finite() and value>=0:costs.append(value)
    else:unknown_cost+=1
   except decimal.InvalidOperation:unknown_cost+=1
  elif u.get('usage_records',0):unknown_cost+=1
  operations=plan.get('operations',[])
  choice=u.get('act')=='choose' or any(isinstance(x,dict) and x.get('op') in {'add_items','replace_item'} for x in operations)
  if choice:
   typed_choices+=1
   if not after.get('cart') and not after.get('offer') and not after.get('structural',{}).get('pending'):
    if after.get('structural',{}).get('draft'):draft_choice+=1
    else:empty_choice+=1
  is_clarification=bool(errors) or u.get('act')=='unclear' or plan.get('status')=='unresolved'
  if is_clarification:
   key=(chat,intended.get('text',''))
   clarify[key]+=1
   if clarify[key]==2:loops+=1
  body=intended.get('text','').casefold()
  asks=('?' in body and ('добавить' in body or 'подтвердите' in body or 'отправить заказ' in body or 'оформить заказ' in body))
  pending=(after.get('offer') or after.get('quote_ready') or after.get('last_action') in {'quote','cancel_quote','booking_quote','cancel_booking_quote'} or after.get('structural',{}).get('pending'))
  if asks and not pending:mismatch+=1
  if u.get('act')=='checkout' or any(isinstance(x,dict) and x.get('op')=='checkout_request' for x in operations):checkout+=1
  order_id=after.get('last_order_id')
  if type(order_id) is int and order_id!=before.get('last_order_id'):new_orders.add((chat,order_id))
 total_cost=sum(costs,decimal.Decimal(0)) if costs else None
 return {'schema':'kofe-observation-summary/v1','since':since,'rows':len(rows),'truncated':clipped,'statuses':dict(statuses),'plan_rows':plan_rows,'validator_rejections':dict(rejects),'repeated_identical_clarifications':loops,'typed_choice_attempts':typed_choices,'empty_cart_after_typed_choice':empty_choice,'preserved_nonexecuting_draft_after_choice':draft_choice,'prose_pending_mismatches':mismatch,'checkout_request_turns':checkout,'new_registered_orders':len(new_orders),'orders_per_checkout_request':len(new_orders)/checkout if checkout else None,'latency_p50_s':_summary_quantile(latencies,.5),'latency_p95_s':_summary_quantile(latencies,.95),'known_cost_usd':str(total_cost) if total_cost is not None else None,'costed_turns':len(costs),'unknown_cost_turns':unknown_cost,'cost_per_costed_turn_usd':str(total_cost/len(costs)) if costs else None,'limits':['Choice/clarification metrics use typed trace, not an independent user-intent judge.','Prose mismatch is a bounded diagnostic heuristic, not semantic proof.','Registration is not staff acceptance, payment or actual drink delivery.','No zero provider cost/latency inferred from absent data.']}


def summary_output_targets(database, prefix):
    """Resolve immutable reports without ever replacing the input DB."""
    database = Path(database).resolve(strict=True)
    prefix = Path(prefix).absolute()
    targets = (prefix.with_suffix('.json'), prefix.with_suffix('.md'))
    for target in targets:
        if target.resolve() == database or (target.exists() and target.samefile(database)):
            raise ValueError('Output cannot replace input database')
        if target.exists():
            raise ValueError('Immutable summary output exists; choose another prefix')
    return targets
