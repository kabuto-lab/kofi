"""Pure, bounded dialogue slots and ACK-backed pending actions.

Legacy cart/order shapes remain intact. Callers persist returned sessions once;
no helper opens SQLite, invokes a model, sends a message or registers an order.
"""
from __future__ import annotations
import copy
import re
import uuid
from datetime import datetime, timedelta, timezone

SCHEMA_VERSION = 1
MAX_LINES = 20
MAX_CUPS = 40
PENDING_KINDS = frozenset({'offer_add', 'recipe_offer', 'checkout_quote', 'cancel_quote',
                           'booking_quote', 'cancel_booking_quote'})
BOUNDARIES = frozenset({'start', 'mode_change', 'reset', 'refusal', 'whole_order_refusal'})
# top-level session slots with provenance. They are not cart/notes/pickup, so writing them never bumps the
# session version, never touches pending or quotes.
CONVERSATION_BOUNDARIES = frozenset({'start', 'mode_change', 'reset'})
CONVERSATION_SLOTS = ('visit_mode', 'party_size', 'identity_used', 'shown_photo_codes', 'visit_time', 'single_photo_codes')
# a table request may wait beside a checkout quote (preorder to a visit). The checkout quote stays the single
# primary pending_action; the table request is a side action with its own id, ACK and scoped button.
SIDE_KINDS = frozenset({'booking_quote'})
MAX_SIDE = 2
# last_variant is NOT reset by a boundary: its only job is «no repeat in a row»,
# and the /start notice itself is a code phrase that must not repeat.
MAX_PARTY = 20

class StateConflict(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)

def _time(value=None):
    if value is None:return datetime.now(timezone.utc)
    if isinstance(value, str):
        try:value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except (ValueError,TypeError):raise StateConflict('state_invalid_time') from None
    if not isinstance(value,datetime) or value.utcoffset() is None:
        raise StateConflict('state_invalid_time')
    return value.astimezone(timezone.utc)

def _stamp(value=None):return _time(value).isoformat(timespec='seconds')
def _key(line):return (line.get('code'),tuple(sorted(line.get('modifiers',[]))))
def _revision(session):
    value=session.get('version',0)
    if type(value) is not int or value<0:raise StateConflict('state_invalid_revision')
    return value
def _generation(session):return session.get('conversation_generation',0)
def _touch(data):data['revision'] += 1

def _safe_line(line):
    if (not isinstance(line,dict) or not re.fullmatch(r'D[0-9]{2}',str(line.get('code','')))
            or type(line.get('quantity',1)) is not int or not 1<=line.get('quantity',1)<=40):
        raise StateConflict('state_invalid_line')
    mods=line.get('modifiers',line.get('recipe',[]))
    if (not isinstance(mods,list) or len(mods)>20 or
            not all(isinstance(x,str) and re.fullmatch(r'[a-z_]+(?::[a-z_]+)?',x) for x in mods)):
        raise StateConflict('state_invalid_recipe')
    result={'code':line['code'],'quantity':line.get('quantity',1),'modifiers':sorted(set(mods))}
    if isinstance(line.get('name'),str):result['name']=line['name'][:100]
    # Catalog-owned numeric fields may be kept but never synthesized here.
    for key in ('unit_price_rub','volume_ml'):
        if type(line.get(key)) is int:result[key]=line[key]
    return result

def _line_id(data):
    value='L'+str(data['next_line_id']);data['next_line_id']+=1;return value

def _source(data,source_turn=None,kind='customer'):
    if kind not in {'customer','assistant','legacy'}:raise StateConflict('state_invalid_source')
    turn=source_turn if source_turn is not None else data.get('current_turn')
    if turn is not None and (not isinstance(turn,(str,int)) or isinstance(turn,bool)):
        raise StateConflict('state_invalid_turn')
    return {'kind':kind,'turn_id':str(turn) if turn is not None else None,
            'generation':data['generation']}

def _slot(data,line,source_turn=None,kind='customer',line_id=None,now=None):
    result=_safe_line(line);result['line_id']=line_id or _line_id(data)
    result['source']=_source(data,source_turn,kind);result['generation']=data['generation']
    result['created_at']=_stamp(now);result['expires_at']=(_time(now)+timedelta(days=1)).isoformat(timespec='seconds')
    return result

def ensure_state(session,now=None):
    """Return a detached state; lazily adapts the earlier version JSON, never writes on read."""
    if not isinstance(session,dict):raise StateConflict('state_not_object')
    result=copy.deepcopy(session)
    generation=_generation(result)
    if type(generation) is not int or generation<0:raise StateConflict('state_invalid_generation')
    existing=result.get('dialogue_state')
    if existing is not None and (not isinstance(existing,dict) or existing.get('schema_version')!=SCHEMA_VERSION):
        raise StateConflict('state_schema_version')
    if existing is None:
        data={'schema_version':SCHEMA_VERSION,'generation':generation,'revision':0,
              'next_line_id':1,'turn_sequence':0,'current_turn':None,'cart':[],
              'draft':[],'discussed':[],'unresolved':[],'shown_order':[],
              'pending_action':None,'consumed_actions':[]}
        result['dialogue_state']=data
        for line in result.get('cart',[]):data['cart'].append(_slot(data,line,kind='legacy',now=now))
        draft=result.get('selection_draft')
        if isinstance(draft,dict) and draft.get('generation',generation)==generation:
            for line in draft.get('items',[])[:MAX_LINES]:
                # the earlier explicitly stored validated user-origin selections.
                data['draft'].append(_slot(data,line,kind='customer',now=now))
    else:
        data=existing
        for key,default in [('next_line_id',1),('turn_sequence',0),('revision',0),
                            ('cart',[]),('draft',[]),('discussed',[]),('unresolved',[]),
                            ('shown_order',[]),('pending_action',None),('consumed_actions',[])]:
            data.setdefault(key,copy.deepcopy(default))
        if data.get('generation')!=generation:
            data.update(generation=generation,draft=[],discussed=[],unresolved=[],
                        shown_order=[],pending_action=None,current_turn=None)
            data.pop('side_actions',None)
            _touch(data)
    for key in ('next_line_id','revision','turn_sequence'):
        if type(data.get(key)) is not int or data[key]<(1 if key=='next_line_id' else 0):
            raise StateConflict('state_counter_schema')
    for key in ('cart','draft','discussed'):
        if not isinstance(data[key],list) or len(data[key])>MAX_LINES:
            raise StateConflict('state_line_limit')
    return result

def begin_turn(session,turn_id=None):
    result=ensure_state(session);data=result['dialogue_state'];data['turn_sequence']+=1
    bound=str(turn_id) if turn_id is not None else 'T'+str(data['generation'])+':'+str(data['turn_sequence'])
    if not bound or len(bound)>100:raise StateConflict('state_invalid_turn')
    data['current_turn']=bound;_touch(data);return result,bound

def mark_selection_open(session,*,collection='cart',version=None):
    """Code-owned incomplete choice, bound to actual rows and business scope."""
    result=ensure_state(session)
    if collection not in {'cart','draft'}:raise StateConflict('state_collection')
    ids=[x['line_id'] for x in result['dialogue_state'][collection]]
    if ids:
        result['selection_open']={'generation':_generation(result),
            'revision':_revision(result) if version is None else version,
            'collection':collection,'line_ids':ids}
    else:result.pop('selection_open',None)
    return result

def has_selection_open(session):
    marker=session.get('selection_open')
    if not isinstance(marker,dict) or marker.get('generation')!=_generation(session) or marker.get('revision')!=_revision(session):return False
    collection=marker.get('collection')
    if collection not in {'cart','draft'}:return False
    ids=[x.get('line_id') for x in session.get('dialogue_state',{}).get(collection,[])]
    return bool(ids) and ids==marker.get('line_ids')

def sync_cart(session,source_turn=None):
    """Mirror catalog-priced legacy cart using stable IDs; quantity edits keep IDs."""
    result=ensure_state(session);data=result['dialogue_state'];old=data['cart'];available=list(old);new=[]
    if len(result.get('cart',[]))>MAX_LINES:raise StateConflict('state_line_limit')
    for line in result.get('cart',[]):
        clean=_safe_line(line)
        explicit=line.get('line_id')
        match=next((x for x in available if explicit and x['line_id']==explicit),None)
        if match is None:match=next((x for x in available if _key(x)==_key(clean)),None)
        if match:
            available.remove(match);slot=copy.deepcopy(match);slot.update(clean)
            if clean!={k:v for k,v in match.items() if k in clean}:slot['source']=_source(data,source_turn)
        else:slot=_slot(data,clean,source_turn)
        new.append(slot)
    if sum(x['quantity'] for x in new)>MAX_CUPS:raise StateConflict('state_cup_limit')
    if new!=old:data['cart']=new;_touch(data)
    return result

def shown(session,line_ids=None,collection='cart'):
    """Record ordinal mapping only when a caller renders the actual composition."""
    result=ensure_state(session);data=result['dialogue_state']
    if collection not in {'cart','draft','discussed'}:raise StateConflict('state_collection')
    valid={x['line_id'] for x in data[collection]};ids=list(line_ids) if line_ids is not None else [x['line_id'] for x in data[collection]]
    if len(ids)>MAX_LINES or len(ids)!=len(set(ids)) or any(x not in valid for x in ids):raise StateConflict('state_shown_target')
    data['shown_order']=ids;_touch(data);return result

def resolve_target(session,target,collection='cart',now=None):
    result=ensure_state(session);data=result['dialogue_state']
    if collection not in {'cart','draft','discussed'}:raise StateConflict('state_collection')
    lines=data[collection];matches=[]
    if isinstance(target,str) and re.fullmatch(r'L[1-9][0-9]*',target):matches=[x for x in lines if x['line_id']==target]
    elif type(target) is int:
        ids=data.get('shown_order',[])
        if 1<=target<=len(ids):matches=[x for x in lines if x['line_id']==ids[target-1]]
    elif isinstance(target,str) and target in {'this','that','last','sole','это','его','этот','вместо этого'}:
        ids=data.get('shown_order',[])
        if len(ids)==1:matches=[x for x in lines if x['line_id']==ids[0]]
    if len(matches)!=1:raise StateConflict('state_target_ambiguous')
    line=matches[0]
    if line.get('generation')!=data['generation']:raise StateConflict('state_target_stale')
    if collection in {'draft','discussed'} and line.get('expires_at') and _time(now)>=_time(line['expires_at']):
        raise StateConflict('state_target_expired')
    return copy.deepcopy(line)

def stage_draft(session,lines,unresolved=(),source_turn=None,replace=False,now=None):
    """Caller supplies validated catalog lines; draft is always non-executable."""
    result=ensure_state(session,now);data=result['dialogue_state']
    if not isinstance(lines,list) or len(lines)>MAX_LINES:raise StateConflict('state_line_limit')
    merged=[] if replace else copy.deepcopy(data['draft'])
    for line in lines:
        clean=_safe_line(line)
        match=next((x for x in merged if (line.get('line_id') and x['line_id']==line['line_id']) or _key(x)==_key(clean)),None)
        slot=_slot(data,clean,source_turn,now=now,line_id=match['line_id'] if match else None)
        if match:merged[merged.index(match)]=slot
        else:merged.append(slot)
    if len(merged)>MAX_LINES or sum(x['quantity'] for x in merged)>MAX_CUPS:raise StateConflict('state_cup_limit')
    data['draft']=merged;data['pending_action']=None
    result['selection_draft']={'generation':data['generation'],'items':[
        {'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in merged]}
    _touch(data)
    for issue in unresolved:
        result=add_unresolved(result,issue.get('slot','selection'),issue.get('question','Уточните позицию.'),options=issue.get('options'))
    return result

def record_discussed(session,lines,source_turn=None,now=None):
    result=ensure_state(session,now);data=result['dialogue_state']
    data['discussed']=[_slot(data,x,source_turn,'assistant',now=now) for x in lines[:MAX_LINES]]
    _touch(data);return result

def add_unresolved(session,slot,question,options=None):
    result=ensure_state(session);data=result['dialogue_state']
    if not isinstance(slot,str) or not slot or len(slot)>100 or not isinstance(question,str) or not question.strip():
        raise StateConflict('state_unresolved_schema')
    question=question.strip()[:500];matches=[x for x in data['unresolved'] if x['slot']==slot]
    previous=matches[0] if matches else None
    attempts=(previous.get('attempts',0)+1 if previous and previous['question'].casefold()==question.casefold() else 1)
    options=options or ['Уточнить эту позицию','Убрать эту позицию','Начать заново']
    if not isinstance(options,list) or not 1<=len(options)<=3 or not all(isinstance(x,str) and x.strip() for x in options):
        raise StateConflict('state_repair_options')
    issue={'slot':slot,'question':question,'attempts':attempts,'options':[x.strip()[:150] for x in options]}
    data['unresolved']=[x for x in data['unresolved'] if x['slot']!=slot][-19:]+[issue]
    _touch(data);return result

def repair_prompt(session,slot=None):
    data=ensure_state(session)['dialogue_state'];issues=[x for x in data['unresolved'] if slot is None or x['slot']==slot]
    if not issues:return ''
    issue=issues[-1]
    if issue['attempts']<2:return issue['question']
    lines=data['draft'] or data['cart'];summary=', '.join(x.get('name',x['code'])+' × '+str(x['quantity']) for x in lines) or 'позиции пока не выбраны'
    return 'Сейчас в составе: '+summary+'. '+issue['question']+' Варианты: '+'; '.join(issue['options'])+'.'

def propose(session,kind,payload,ttl=300,prepared_receipt=None,now=None,action_id=None):
    result=ensure_state(session,now);data=result['dialogue_state']
    if kind not in PENDING_KINDS or not isinstance(payload,dict):raise StateConflict('pending_schema')
    if type(ttl) is not int or not 1<=ttl<=3600:raise StateConflict('pending_ttl')
    key=action_id or uuid.uuid4().hex
    if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,100}',key):raise StateConflict('pending_id')
    if key in data.get('consumed_actions',[]):raise StateConflict('pending_already_consumed')
    data['pending_action']={'id':key,'kind':kind,'payload':copy.deepcopy(payload),
          'revision':_revision(result),'generation':data['generation'],'created_at':_stamp(now),
          'ttl':ttl,'prepared_receipt':copy.deepcopy(prepared_receipt),'delivered_ack':None}
    _touch(data);return result

def _pending(session,action_id,now=None):
    result=ensure_state(session,now);data=result['dialogue_state'];action=data.get('pending_action')
    if not isinstance(action,dict) or action.get('id')!=action_id:raise StateConflict('pending_not_current')
    if action.get('generation')!=data['generation'] or action.get('revision')!=_revision(result):raise StateConflict('pending_stale_revision')
    if _time(now)>=_time(action['created_at'])+timedelta(seconds=action['ttl']):raise StateConflict('pending_expired')
    return result,data,action

def ack_delivered(session,action_id,receipt,now=None):
    result,data,action=_pending(session,action_id,now)
    if not isinstance(receipt,dict) or type(receipt.get('message_id')) is not int or receipt['message_id']<=0:
        raise StateConflict('pending_ack_invalid')
    stamp=_stamp(now)
    # the guest's message.date is on Telegram's clock. When sendMessage returned its own date, delivery is the
    # later of the two clocks; a date more than 5 min ahead of the server is not trusted.
    date=receipt.get('date')
    if type(date) is int and date>0:
        server=_time(stamp).timestamp()
        if server<date<=server+300:
            stamp=datetime.fromtimestamp(date,timezone.utc).isoformat(timespec='seconds')
    action['delivered_ack']={'message_id':receipt['message_id'],'acknowledged_at':stamp}
    # a side action rendered in the same reply is delivered with it.
    for side in data.get('side_actions') or []:
        if isinstance(side,dict) and side.get('await_ack') and side.get('generation')==data['generation']:
            side['delivered_ack']=dict(action['delivered_ack']);side['await_ack']=False
    _touch(data);return result

def consume(session,action_id,now=None):
    result,data,action=_pending(session,action_id,now)
    ack=action.get('delivered_ack')
    if not isinstance(ack,dict) or type(ack.get('message_id')) is not int or ack['message_id']<=0:
        raise StateConflict('pending_not_delivered')
    consumed=copy.deepcopy(action);data['pending_action']=None
    data['consumed_actions']=(data.get('consumed_actions',[])+[action_id])[-50:]
    _touch(data);return result,consumed

def invalidate_on(session,reason):
    if not isinstance(reason,str) or not reason:raise StateConflict('state_invalidate_reason')
    result=ensure_state(session);data=result['dialogue_state']
    data['pending_action']=None
    if reason in BOUNDARIES:data.pop('side_actions',None)
    if reason in BOUNDARIES:
        result.pop('selection_open',None)
        generation=max(data['generation'],_generation(result))+1
        result['conversation_generation']=generation;data['generation']=generation
        data.update(draft=[],discussed=[],unresolved=[],shown_order=[],current_turn=None)
        result.pop('selection_draft',None)
        # Keep IDs monotonic, cart and registered order references intact.
        for line in data['cart']:line['generation']=generation
    if reason in CONVERSATION_BOUNDARIES:
        # conversation slots end with the conversation (start, a new dialogue mode, /clear); a refusal is the
        # same conversation.
        for key in CONVERSATION_SLOTS:result.pop(key,None)
    _touch(data);return result

def public_snapshot(session):
    """Allowlisted journal/model state; never expose tokens or pending payload."""
    data=ensure_state(session)['dialogue_state'];pending=data.get('pending_action')
    compact=lambda rows:[{'line_id':x['line_id'],'code':x['code'],'quantity':x['quantity'],
                         'modifiers':list(x['modifiers']),'source_kind':x['source']['kind']} for x in rows[:MAX_LINES]]
    value={'schema_version':SCHEMA_VERSION,'generation':data['generation'],'revision':data['revision'],
            'cart':compact(data['cart']),'draft':compact(data['draft']),'discussed':compact(data['discussed']),
            'unresolved':[{'slot':x['slot'],'attempts':x['attempts']} for x in data['unresolved'][:20]],
            'pending':({'kind':pending['kind'],'revision':pending['revision'],'delivered':bool(pending['delivered_ack'])} if pending else None)}
    side=[x for x in data.get('side_actions') or [] if isinstance(x,dict) and x.get('kind') in SIDE_KINDS]
    if side:value['side']=[{'kind':x['kind'],'delivered':bool(x.get('delivered_ack'))} for x in side[:MAX_SIDE]]
    return value


# ---------------------------------------------------------------------------
# side actions. A table request waits beside the primary checkout quote; it is committed only by its
# own scoped button or a closed consent naming it, always through promote_side -> the store's
# structural consume.
# ---------------------------------------------------------------------------
def propose_side(session,kind,payload,ttl=300,now=None,action_id=None):
    """Add (or refresh the display of) a side action; never commits anything.

    The same payload keeps its id and lifetime and is only marked for the
    next delivery ACK; a different payload of that kind replaces it."""
    result=ensure_state(session,now);data=result['dialogue_state']
    if kind not in SIDE_KINDS or not isinstance(payload,dict):raise StateConflict('pending_schema')
    if type(ttl) is not int or not 1<=ttl<=3600:raise StateConflict('pending_ttl')
    rows=[x for x in data.get('side_actions') or [] if isinstance(x,dict)]
    same=next((x for x in rows if x.get('kind')==kind and x.get('payload')==payload
               and x.get('generation')==data['generation'] and _time(now)<_time(x['created_at'])+timedelta(seconds=x['ttl'])),None)
    if same is not None:
        same['await_ack']=True
    else:
        key=action_id or uuid.uuid4().hex
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,100}',key):raise StateConflict('pending_id')
        if key in data.get('consumed_actions',[]):raise StateConflict('pending_already_consumed')
        rows=[x for x in rows if x.get('kind')!=kind]
        rows.append({'id':key,'kind':kind,'payload':copy.deepcopy(payload),'revision':_revision(result),
                     'generation':data['generation'],'created_at':_stamp(now),'ttl':ttl,
                     'delivered_ack':None,'await_ack':True})
    data['side_actions']=rows[-MAX_SIDE:]
    _touch(data);return result


def side_action(session,kind=None,action_id=None,now=None,*,delivered=False):
    """The live side action (kind and/or id), else None. Expired or stale
    rows are ignored; ``delivered=True`` also requires its delivery ACK."""
    data=session.get('dialogue_state') if isinstance(session,dict) else None
    if not isinstance(data,dict):return None
    for row in data.get('side_actions') or []:
        if not isinstance(row,dict) or row.get('kind') not in SIDE_KINDS:continue
        if kind is not None and row.get('kind')!=kind:continue
        if action_id is not None and row.get('id')!=action_id:continue
        try:
            if row.get('generation')!=data.get('generation') or _time(now)>=_time(row['created_at'])+timedelta(seconds=row['ttl']):continue
        except (StateConflict,KeyError,TypeError):continue
        ack=row.get('delivered_ack')
        if delivered and not (isinstance(ack,dict) and type(ack.get('message_id')) is int and ack['message_id']>0):continue
        return copy.deepcopy(row)
    return None


def drop_side(session,kind=None,action_id=None):
    result=ensure_state(session);data=result['dialogue_state']
    rows=data.get('side_actions') or []
    kept=[x for x in rows if isinstance(x,dict) and not ((kind is None or x.get('kind')==kind) and (action_id is None or x.get('id')==action_id))]
    if kept!=rows:
        if kept:data['side_actions']=kept
        else:data.pop('side_actions',None)
        _touch(data)
    return result


def promote_side(session,action_id,now=None):
    """Make a delivered side action the primary pending action for its commit.

    -> (session, previous primary or None). The side action keeps its id,
    payload and ACK; it is re-bound to the current revision because its scope
    is its own immutable quote (a table request does not depend on the cart).
    The caller restores the previous primary with restore_primary."""
    result=ensure_state(session,now);data=result['dialogue_state']
    row=side_action(result,action_id=action_id,now=now,delivered=True)
    if row is None:raise StateConflict('pending_not_current')
    previous=copy.deepcopy(data.get('pending_action'))
    row.pop('await_ack',None);row['revision']=_revision(result)
    data['pending_action']=row
    rest=[x for x in data.get('side_actions') or [] if isinstance(x,dict) and x.get('id')!=action_id]
    if rest:data['side_actions']=rest
    else:data.pop('side_actions',None)
    _touch(data);return result,previous


def restore_primary(session,action):
    """Put back the primary action saved by promote_side (only into an empty slot)."""
    result=ensure_state(session);data=result['dialogue_state']
    if (isinstance(action,dict) and data.get('pending_action') is None
            and action.get('generation')==data['generation'] and action.get('id') not in data.get('consumed_actions',[])):
        data['pending_action']=copy.deepcopy(action);_touch(data)
    return result


# ---------------------------------------------------------------------------
# conversation slots (visit_mode, party_size, variants, identity pool usage, shown photos). Every
# note_* helper mutates the given session dict IN PLACE and returns it; the caller persists it with
# its own write. None of them reads or changes cart, notes, pickup, pending or orders.
# ---------------------------------------------------------------------------
_W = r'[^\W\d_]'
_DINE_IN = re.compile(r'(?<!'+_W+r')(?:посид\w*|посижу|за\s+столик\w*|в\s+зале|у\s+вас\s+(?:попь\w*|выпь\w*)|'
                      r'не\s+с\s+собой|не\s+на\s*вынос|не\s+навынос|не\s+заберу|не\s+забер[её]м)(?!'+_W+r')', re.I)
_COLLECTIVE = {'двое':2,'трое':3,'четверо':4,'пятеро':5,'шестеро':6,'семеро':7,'восьмеро':8,'девятеро':9,'десятеро':10}
_TOGETHER = {'вдвоем':2,'втроем':3,'вчетвером':4,'впятером':5,'вшестером':6,'всемером':7,'ввосьмером':8,'вдевятером':9,'вдесятером':10}
_FOR = {'двоих':2,'троих':3,'четверых':4,'пятерых':5,'шестерых':6,'семерых':7,'восьмерых':8,'девятерых':9,'десятерых':10}
_PARTY = re.compile(
    r'(?<!'+_W+r')(?:'
    r'(?P<together>'+'|'.join(_TOGETHER)+r')'
    r'|на\s+(?P<forword>'+'|'.join(_FOR)+r')'
    r'|(?:нас|будет|будем|придет|придут|придем)\s+(?:будет\s+|всего\s+)?(?P<coll>'+'|'.join(_COLLECTIVE)+r')'
    r'|нас\s+(?:будет\s+|всего\s+)?(?P<usnum>\d{1,2})(?:\s*-?\s*(?:ро|ером|еро|человек\w*|гост\w*|персон\w*))?'
    r'|(?P<num>\d{1,2})\s*(?:-?\s*(?:ро|ером|еро)|\s*(?:человек\w*|гост\w*|персон\w*))'
    r'|компани\w*\s+из\s+(?P<company>\d{1,2})'
    r')(?!'+_W+r')', re.I)


def _turn_ref(turn):
    if turn is None:return None
    if not isinstance(turn,(str,int)) or isinstance(turn,bool):raise StateConflict('state_invalid_turn')
    return str(turn)[:100]


def _clip(text,limit=120):
    return re.sub(r'\s+',' ',text).strip()[:limit] if isinstance(text,str) else ''


def note_visit_mode(state,text,turn):
    """takeaway ONLY from the guest's own words (paradnaya_wording.takeaway_words).

    An explicit dine-in or negated takeaway («посидим», «не с собой») turns a
    previous takeaway back to unknown; anything else keeps the slot. The same
    per-turn hook also records an explicit party size (note_party_from_text),
    so one call at the start of a turn keeps both slots current. The model
    never sets these slots."""
    if not isinstance(state,dict) or not isinstance(text,str):return state
    from .paradnaya_wording import takeaway_words
    ref=_turn_ref(turn)
    if takeaway_words(text):
        cue=None
        try:
            from .paradnaya_wording import TAKEAWAY_RE
            match=TAKEAWAY_RE.search(text.casefold());cue=text[match.start():match.end()] if match else None
        except ImportError:pass
        state['visit_mode']={'value':'takeaway','source_turn':ref,'evidence':_clip(cue or text)}
    elif visit_mode(state)=='takeaway':
        match=_DINE_IN.search(text.casefold().replace('ё','е'))
        if match:state['visit_mode']={'value':'unknown','source_turn':ref,'evidence':_clip(text[match.start():match.end()])}
    note_party_from_text(state,text,turn)
    return state


def visit_mode(state):
    """'takeaway' | 'unknown' (absent or malformed slot = unknown)."""
    slot=state.get('visit_mode') if isinstance(state,dict) else None
    return 'takeaway' if isinstance(slot,dict) and slot.get('value')=='takeaway' else 'unknown'


def party_size_in_text(text):
    """(n, evidence) for an explicit party size of the guest: «нас пятеро»,
    «вдвоём», «на четверых», «нас 5ро», «5 человек»; None otherwise. Several
    different numbers in one message are ambiguous -> None. Drink counts
    («5 латте») and clock times («столик на 7») are not party sizes."""
    if not isinstance(text,str) or not text:return None
    low=text.casefold().replace('ё','е');found=[]
    for match in _PARTY.finditer(low):
        word=match.group('together') or match.group('forword') or match.group('coll')
        value=(_TOGETHER.get(word) or _FOR.get(word) or _COLLECTIVE.get(word)) if word else None
        if value is None:
            digits=match.group('usnum') or match.group('num') or match.group('company')
            value=int(digits) if digits else None
        if value is not None and 1<=value<=MAX_PARTY:found.append((value,_clip(text[match.start():match.end()])))
    values={x[0] for x in found}
    return found[-1] if len(values)==1 else None


def note_party_size(state,n,turn,evidence,*,confirmed=False):
    """Explicit party size with provenance. A different earlier value in the
    same conversation marks the slot ambiguous (``conflict``) unless the new
    value is itself a confirmed booking field (``confirmed=True``)."""
    if not isinstance(state,dict):return state
    if type(n) is not int or not 1<=n<=MAX_PARTY:raise StateConflict('state_party_size')
    if evidence is not None and not isinstance(evidence,str):raise StateConflict('state_party_size')
    old=state.get('party_size') if isinstance(state.get('party_size'),dict) else None
    previous=old.get('value') if old and type(old.get('value')) is int else None
    conflict=(not confirmed) and ((previous is not None and previous!=n) or bool(old and old.get('conflict') and previous!=n))
    state['party_size']={'value':n,'source_turn':_turn_ref(turn),'evidence':_clip(evidence or '')}
    if conflict:state['party_size'].update(conflict=True,previous=previous)
    return state


def note_party_from_text(state,text,turn):
    found=party_size_in_text(text)
    if found:note_party_size(state,found[0],turn,found[1])
    return state


def party_size(state):
    """Stored slot {'value','source_turn','evidence'[,'conflict','previous']} or None."""
    slot=state.get('party_size') if isinstance(state,dict) else None
    if isinstance(slot,dict) and type(slot.get('value')) is int and 1<=slot['value']<=MAX_PARTY:return copy.deepcopy(slot)
    return None


def known_party_size(state,text=None):
    """Party size known in THIS conversation: the slot, else the guest's own
    messages since conversation_boundary (+ the current ``text``).

    -> {'value','source_turn','evidence','source':'slot'|'history','conflict':bool} or None.
    Different values in the guest's messages are a conflict (confirm, never guess)."""
    slot=party_size(state)
    if slot:
        current=party_size_in_text(text) if text else None
        if current and current[0]!=slot['value']:
            return {'value':current[0],'source_turn':'current','evidence':current[1],'source':'history','conflict':True}
        slot['source']='slot';slot['conflict']=bool(slot.get('conflict'));return slot
    history=state.get('history') if isinstance(state,dict) else None
    history=history if isinstance(history,list) else []
    boundary=state.get('conversation_boundary',0) if isinstance(state,dict) else 0
    if type(boundary) is not int or boundary<0:boundary=0
    found=[]
    for entry in history[boundary:]:
        if isinstance(entry,dict) and entry.get('role')=='user':
            hit=party_size_in_text(entry.get('content'))
            if hit:found.append((hit[0],hit[1],entry.get('turn')))
    if text:
        hit=party_size_in_text(text)
        if hit:found.append((hit[0],hit[1],'current'))
    if not found:return None
    value,evidence,turn=found[-1]
    return {'value':value,'source_turn':str(turn) if turn is not None else None,'evidence':evidence,
            'source':'history','conflict':len({x[0] for x in found})>1}


def note_variant(state,key,value):
    """Last phrase variant used for a code phrase key (pick(avoid=...))."""
    if not isinstance(state,dict):return state
    if not isinstance(key,str) or not re.fullmatch(r'[a-z_]{1,40}',key) or not isinstance(value,str):
        raise StateConflict('state_variant')
    used=state.get('last_variant') if isinstance(state.get('last_variant'),dict) else {}
    used=dict(used);used.pop(key,None);used[key]=value[:1000]
    while len(used)>32:used.pop(next(iter(used)))
    state['last_variant']=used;return state


RECENT_VARIANTS=3


def note_recent_variant(state,key,value):
    """the last RECENT_VARIANTS picks of a key, oldest first."""
    if not isinstance(state,dict):return state
    if not isinstance(key,str) or not re.fullmatch(r'[a-z_]{1,40}',key) or not isinstance(value,str):
        raise StateConflict('state_variant')
    note_variant(state,key,value)
    recent=state.get('recent_variants') if isinstance(state.get('recent_variants'),dict) else {}
    recent=dict(recent);values=recent.pop(key,None)
    values=[x for x in values if isinstance(x,str)] if isinstance(values,list) else []
    recent[key]=(values+[value[:1000]])[-RECENT_VARIANTS:]
    while len(recent)>32:recent.pop(next(iter(recent)))
    state['recent_variants']=recent;return state


def recent_variants(state,key):
    recent=state.get('recent_variants') if isinstance(state,dict) else None
    values=recent.get(key) if isinstance(recent,dict) else None
    values=[x for x in values if isinstance(x,str)] if isinstance(values,list) else []
    last=last_variant(state,key)
    return values if values else ([last] if last else [])


def last_variant(state,key):
    used=state.get('last_variant') if isinstance(state,dict) else None
    value=used.get(key) if isinstance(used,dict) else None
    return value if isinstance(value,str) else None


def note_identity_used(state,phrase):
    """A «ты бот?» pool phrase already said in this conversation (no repeats)."""
    if not isinstance(state,dict):return state
    if not isinstance(phrase,str) or not phrase.strip():raise StateConflict('state_identity_used')
    used=[x for x in state.get('identity_used',[]) if isinstance(x,str)] if isinstance(state.get('identity_used'),list) else []
    phrase=phrase.strip()[:1000]
    if phrase not in used:used.append(phrase)
    state['identity_used']=used[-30:];return state


def note_shown_photos(state,codes):
    """Catalogue codes whose photos were DELIVERED (ACK) in this conversation."""
    if not isinstance(state,dict):return state
    if isinstance(codes,str) or not isinstance(codes,(list,tuple)):raise StateConflict('state_shown_photos')
    shown_codes=shown_photo_codes(state)
    for code in codes:
        if isinstance(code,str) and re.fullmatch(r'D[0-9]{2}',code) and code not in shown_codes:shown_codes.append(code)
    state['shown_photo_codes']=shown_codes[-100:];return state


def shown_photo_codes(state):
    codes=state.get('shown_photo_codes') if isinstance(state,dict) else None
    return [x for x in codes if isinstance(x,str) and re.fullmatch(r'D[0-9]{2}',x)] if isinstance(codes,list) else []


# ---------------------------------------------------------------------------
# the visit time the guest named («посидеть через час»), and drinks whose photo was delivered on its
# own (an explicit request may show a drink from an album once more, never the same single photo
# again).
# ---------------------------------------------------------------------------
_ARRIVAL = re.compile(r'(?<!'+_W+r')(?:посид\w*|посижу|зайд\w*|зайти|заскоч\w*|загляну|загляне\w*|прид[её]м|прийти|приду|'
                      r'подойд\w*|подойти|будем|буду|приед\w*|подъед\w*|к\s+вам|столик\w*)(?!'+_W+r')', re.I)
_NOT_ARRIVAL = re.compile(r'(?<!'+_W+r')не\s+(?:смо\w+\s+)?(?:посид|зайд|зайти|прид|прийти|подойд|буд|приед|подъед)', re.I)


def note_visit_time(state,text,turn,now=None):
    """The guest's own arrival words with a time -> {'value','source_turn','evidence'}."""
    if not isinstance(state,dict) or not isinstance(text,str) or not text.strip():return state
    low=text.casefold().replace('ё','е')
    if not _ARRIVAL.search(low) or _NOT_ARRIVAL.search(low):return state
    try:
        from .paradnaya_time import pickup_time,has_time_request
        if not has_time_request(text):return state
        when=pickup_time(text,now=now)
    except (ValueError,TypeError,ImportError):return state
    if not isinstance(when,str):return state
    state['visit_time']={'value':when,'source_turn':_turn_ref(turn),'evidence':_clip(text)}
    return state


def visit_time(state,now=None):
    """A future visit time noted in this conversation, else None."""
    slot=state.get('visit_time') if isinstance(state,dict) else None
    if not isinstance(slot,dict) or not isinstance(slot.get('value'),str):return None
    try:
        if _time(slot['value'])<=_time(now):return None
    except StateConflict:return None
    return slot['value']


def note_single_photo(state,codes):
    if not isinstance(state,dict) or isinstance(codes,str) or not isinstance(codes,(list,tuple)):return state
    values=single_photo_codes(state)
    for code in codes:
        if isinstance(code,str) and re.fullmatch(r'D[0-9]{2}',code) and code not in values:values.append(code)
    state['single_photo_codes']=values[-100:];return state


def single_photo_codes(state):
    codes=state.get('single_photo_codes') if isinstance(state,dict) else None
    return [x for x in codes if isinstance(x,str) and re.fullmatch(r'D[0-9]{2}',x)] if isinstance(codes,list) else []
