"""Pure factual boundary for model proposals. No language interpretation or I/O.

This module deliberately does not import the semantic validators. A quotation
proves its origin, not its meaning; semantic correctness is evaluated separately.
"""
from __future__ import annotations

import copy
import hashlib
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from .paradnaya_plan import Operation, PlanValidation, PlanError, TOP_FIELDS, _question, MAX_PHOTOS, MAX_LINE_CUPS, apply_plan_extras, acceptance_word
from .paradnaya_state import ensure_state, sync_cart, resolve_target, consume, StateConflict

FACTUAL_OPS = frozenset({'add_items', 'change_quantity', 'replace_item', 'modify_recipe',
                         'remove_item', 'set_pickup', 'catalog_question',
                         'checkout_request', 'cancel_request', 'accept_pending',
                         'cart_total', 'order_status', 'offer_add', 'offer_recipe'})
READ_ONLY_OPS = frozenset({'catalog_question','cart_total','order_status','offer_add','offer_recipe'})
CLARIFICATION_SLOTS = frozenset({'drink','quantity','milk','syrup','time','target','intent',
                                'replacement','selection','booking_guests','booking_time'})
SOCIAL_STYLES = frozenset({'greeting','thanks','acknowledge','apology','help','reassure'})


def readonly_item(raw, state, catalog):
    """A catalogue/owned-line read is not a new customer purchase."""
    shape(raw, {'code','quantity','recipe','modifiers','draft_ref','evidence'})
    if raw.get('draft_ref') is not None:
        ref=raw['draft_ref'];collection='draft' if any(x['line_id']==ref for x in state['dialogue_state']['draft']) else 'cart'
        base=target(state,ref,collection)
        code=raw.get('code',base['code'])
        if code!=base['code']:fail('plan_reference_code')
        mods=raw.get('recipe',raw.get('modifiers',base['modifiers']))
    else:code=raw.get('code');mods=raw.get('recipe',raw.get('modifiers',[]));base=None
    if 'recipe' in raw and 'modifiers' in raw:fail('plan_recipe_fields')
    return priced(catalog,code,raw.get('quantity',base['quantity'] if base else 1),mods)


def validate_answers(values,state,catalog):
    if not isinstance(values,list) or len(values)>8:fail('plan_reply')
    result=[]
    for raw in values:
        if not isinstance(raw,dict):fail('plan_reply')
        kind=raw.get('kind')
        if kind=='cart_total':shape(raw,{'kind'})
        elif kind=='order_status':
            shape(raw,{'kind','order_id'})
            if 'order_id' in raw and (type(raw['order_id']) is not int or raw['order_id']<1):fail('plan_order_id')
        elif kind=='catalog':
            shape(raw,{'kind','codes','items','details'})
            if ('codes' in raw)==('items' in raw):fail('plan_items')
            if 'codes' in raw:
                codes=raw['codes']
                if not isinstance(codes,list) or not 1<=len(codes)<=3 or any(c not in catalog.items for c in codes):fail('plan_catalog')
                items=[priced(catalog,c,1,[]) for c in codes]
            else:
                if not isinstance(raw['items'],list) or not 1<=len(raw['items'])<=3:fail('plan_items')
                items=[readonly_item(x,state,catalog) for x in raw['items']]
            details=raw.get('details',['name','price','composition'])
            if not isinstance(details,list) or not 1<=len(details)<=5 or any(x not in {'name','price','composition','nutrition','taste'} for x in details):fail('plan_reply')
            raw={'kind':kind,'items':items,'details':details}
        elif kind=='policy':
            shape(raw,{'kind','topics'},{'topics'})
            topics=raw['topics'];known=set(catalog.data.get('policy',{}))|{x['id'] for x in catalog.data.get('consultation_guidance',[])}
            if not isinstance(topics,list) or not 1<=len(topics)<=4 or any(x not in known for x in topics):fail('plan_reply')
        elif kind=='clarify':
            shape(raw,{'kind','slot','options','code'},{'slot'})
            if raw['slot'] not in CLARIFICATION_SLOTS:fail('plan_unresolved')
            if 'code' in raw and raw['code'] not in catalog.items:fail('plan_catalog')
            options=raw.get('options',[])
            if not isinstance(options,list) or len(options)>3 or any(x not in catalog.items and x not in catalog.modifiers for x in options):fail('plan_unresolved')
        elif kind=='social':
            shape(raw,{'kind','style'},{'style'})
            if raw['style'] not in SOCIAL_STYLES:fail('plan_reply')
        elif kind=='recipe_preview':
            shape(raw,{'kind','target','add','remove'},{'target'})
            line=target(state,raw['target']);adds=raw.get('add',[]);removes=raw.get('remove',[])
            if not isinstance(adds,list) or not isinstance(removes,list) or set(adds)&set(removes) or not set(removes)<=set(line['modifiers']):fail('plan_recipe_fields')
            variant=priced(catalog,line['code'],line['quantity'],sorted((set(line['modifiers'])-set(removes))|set(adds)))
            raw={'kind':kind,'target':line['line_id'],'item':variant}
        else:fail('plan_reply')
        result.append(copy.deepcopy(raw))
    return result


def presentation_answers(values,state,catalog):
    """Discard only malformed presentation blocks, never a valid operation."""
    if not isinstance(values,list):return [],['plan_reply']
    result=[];errors=[]
    if len(values)>8:errors.append('plan_reply')
    for value in values[:8]:
        try:result.extend(validate_answers([value],state,catalog))
        except (PlanError,ValueError,TypeError,KeyError,IndexError) as error:
            errors.append(getattr(error,'reason','plan_reply'))
    return result,list(dict.fromkeys(errors))


def fail(reason, field=None):
    raise PlanError(reason, field)


def inherited_pickup(state):
    """Code-confirmed pickup slot of the CURRENT conversation, or None.

    Provenance is written only when a validated set_pickup was applied; it is
    valid while it still equals the stored time, belongs to the current
    conversation generation and lies in the future. Free history, an old
    conversation or a tampered value never qualify.
    """
    slot=state.get('pickup_provenance') if isinstance(state,dict) else None
    value=state.get('requested_pickup_at') if isinstance(state,dict) else None
    if not isinstance(slot,dict) or not isinstance(value,str) or not isinstance(slot.get('value'),str):return None
    if slot.get('generation')!=state.get('conversation_generation',0):return None
    try:
        stored=datetime.fromisoformat(value.replace('Z','+00:00'));claimed=datetime.fromisoformat(slot['value'].replace('Z','+00:00'))
    except ValueError:return None
    if stored.utcoffset() is None or claimed.utcoffset() is None or stored.replace(microsecond=0)!=claimed.replace(microsecond=0):return None
    if stored<=datetime.now(timezone.utc):return None
    return {'value':stored.astimezone(timezone.utc).isoformat(),'source_turn':slot.get('source_turn')}


def shape(value, allowed, required=()):
    if not isinstance(value, dict) or set(value)-set(allowed) or any(k not in value for k in required):
        fail('plan_fields')


# Typography only: ё/е, quote and dash glyphs. No word, letter or punctuation
# is deleted, so the folded quotation stays a contiguous span of the message.
_FOLD=str.maketrans({'ё':'е',**dict.fromkeys('«»„“”‟〝〞〟＂″‶','"'),
                     **dict.fromkeys('‘’‚‛′‵＇',"'"),**dict.fromkeys('‐‑‒–—―−﹘﹣－⁃','-')})


def _folded(value):
    """NFC + casefold + _FOLD + collapsed whitespace, one flag per output char."""
    chars=[];upper=[]
    for char in unicodedata.normalize('NFC',value):
        if char.isspace():
            if chars and chars[-1]==' ':continue
            chars.append(' ');upper.append(False);continue
        for folded in char.casefold().translate(_FOLD):
            chars.append(folded);upper.append(char.isupper())
    return chars,upper


def _cased(char):
    value=char.upper()
    return value if len(value)==1 else char


def literal(text, evidence, field=None):
    """Provenance: the quotation is one contiguous span of the customer text.

    Typography may differ (case, ё/е, whitespace runs, quote/dash glyphs). A
    model may lower the case or capitalise the first letter of the quotation,
    but may not introduce capitals the customer did not type (ЛАТТЕ ≠ латте).
    """
    if not isinstance(text,str) or not isinstance(evidence, str) or not evidence.strip() or len(evidence)>6000:
        fail('plan_evidence',field)
    if evidence in text: return evidence
    chars,upper=_folded(evidence)
    while chars and chars[0]==' ':chars.pop(0);upper.pop(0)
    while chars and chars[-1]==' ':chars.pop();upper.pop()
    if not chars: fail('plan_evidence',field)
    first=next((i for i,c in enumerate(chars) if c.isalpha()),None)
    pattern=''.join(re.escape(_cased(c)) if flag and i!=first
                    else re.escape(c) if _cased(c)==c else '['+re.escape(c)+re.escape(_cased(c))+']'
                    for i,(c,flag) in enumerate(zip(chars,upper)))
    source=''.join(_cased(c) if flag else c for c,flag in zip(*_folded(text)))
    if re.search(pattern,source) is None: fail('plan_evidence',field)
    return evidence


def structured_time(value, *, now=None):
    """Compute typed duration or validate explicit timezone-aware future time."""
    now = now or datetime.now(timezone.utc)
    if not isinstance(value, dict): fail('plan_time')
    if value.get('kind') == 'relative':
        shape(value, {'kind', 'minutes'}, {'minutes'})
        if type(value['minutes']) is not int or not 1<=value['minutes']<=14*24*60: fail('plan_time')
        when = now+timedelta(minutes=value['minutes'])
    elif value.get('kind') == 'absolute':
        shape(value, {'kind', 'at'}, {'at'})
        if not isinstance(value['at'], str): fail('plan_time')
        try: when=datetime.fromisoformat(value['at'].replace('Z', '+00:00'))
        except ValueError: fail('plan_time')
        if when.utcoffset() is None: fail('plan_time')
    else: fail('plan_time')
    seconds=(when-now).total_seconds()
    if not 0<seconds<=14*24*60*60: fail('plan_time')
    return when.astimezone(timezone.utc).isoformat()


def action_reference(action):
    """Nonprivileged opaque reference; internal pending nonce is never exposed."""
    if not isinstance(action,dict) or not isinstance(action.get('id'),str): return None
    return 'A'+hashlib.sha256(action['id'].encode('utf-8')).hexdigest()[:20]


def pending_snapshot(state):
    pending=state.get('dialogue_state',{}).get('pending_action')
    if not isinstance(pending,dict): return None
    values=pending.get('payload',{}).get('items',[])
    items=[]
    if isinstance(values,list):
        for value in values[:20]:
            if not isinstance(value,dict) or not isinstance(value.get('code'),str) or not re.fullmatch(r'D[0-9]{2}',value['code']):continue
            q=value.get('quantity',1);mods=value.get('modifiers',[])
            if type(q) is not int or not 1<=q<=MAX_LINE_CUPS or not isinstance(mods,list) or any(not isinstance(x,str) or not re.fullmatch(r'[a-z_]+(?::[a-z_]+)?',x) for x in mods):continue
            items.append({'code':value['code'],'quantity':q,'modifiers':mods[:16]})
    result={'action_ref':action_reference(pending),'kind':pending.get('kind'),
            'revision':pending.get('revision'),'generation':pending.get('generation'),
            'created_at':pending.get('created_at'),'ttl':pending.get('ttl'),
            'delivered':bool(pending.get('delivered_ack')),
            'items':copy.deepcopy(items)}
    if pending.get('kind')=='recipe_offer':
        value=pending.get('payload',{}).get('item',{})
        if isinstance(value,dict):
            result['recipe']={'target':pending.get('payload',{}).get('target'),
                'item':{k:copy.deepcopy(value[k]) for k in ('code','quantity','modifiers','unit_price_rub') if k in value}}
    return result


def priced(catalog, code, quantity, mods):
    # above the per-line limit (= the order limit, 40) is a closed limit reason, not an unknown drink; nothing
    # is priced or changed.
    if type(quantity) is int and quantity>MAX_LINE_CUPS: fail('plan_cups_limit','quantity')
    try: return catalog.price_line(code,quantity,mods)
    except (ValueError,TypeError,KeyError): fail('plan_catalog')


def canonical(catalog, lines):
    """Price physical allocations without merging their recipient identity."""
    result=[]
    for raw in lines:
        line=priced(catalog,raw.get('code'),raw.get('quantity'),raw.get('modifiers',[]))
        result.append(line)
    if len(result)>20 or sum(x['quantity'] for x in result)>40: fail('plan_cups_limit')
    return result


def target(state, line_id, collection='cart'):
    if collection not in {'cart','draft'}: fail('plan_collection')
    if not isinstance(line_id,str) or not re.fullmatch(r'L[1-9][0-9]*',line_id): fail('plan_target')
    try: line=resolve_target(state,line_id,collection)
    except StateConflict: fail('plan_target')
    # Legacy cart is an existing code-owned purchase. Assistant suggestions
    # and discussed slots are never an executable user reference.
    if line.get('source',{}).get('kind') not in ({'customer','legacy'} if collection=='cart' else {'customer'}):
        fail('plan_assistant_source')
    return line


def item(raw,text,state,catalog):
    shape(raw, {'code','quantity','recipe','modifiers','evidence','draft_ref','source','source_turn'})
    if raw.get('source','customer')!='customer': fail('plan_assistant_source')
    evidence=literal(text,raw.get('evidence'),'items.evidence')
    if 'source_turn' in raw and str(raw['source_turn'])!=str(state['dialogue_state'].get('current_turn')): fail('plan_stale_turn')
    base=None;collection=None
    if raw.get('draft_ref') is not None:
        ref=raw['draft_ref'];collection='draft' if any(x['line_id']==ref for x in state['dialogue_state']['draft']) else 'cart'
        base=target(state,ref,collection)
    code=raw.get('code',base['code'] if base else None)
    if base and code!=base['code']: fail('plan_reference_code')
    if 'recipe' in raw and 'modifiers' in raw: fail('plan_recipe_fields')
    mods=raw.get('recipe',raw.get('modifiers',base['modifiers'] if base else []))
    # A reference carries the selected recipe unchanged. A change must target
    # its stable line explicitly, so it cannot impersonate a saved selection.
    if base and sorted(mods)!=sorted(base['modifiers']): fail('plan_reference_recipe')
    q=raw.get('quantity',base['quantity'] if base and collection=='draft' else 1)
    return priced(catalog,code,q,mods),bool(base and collection=='draft'),evidence


def validate_plan_factual(raw,text,state,catalog,*,turn_id=None,now=None):
    """Validate closed schema, provenance, references, prices and transitions.

    No parser, classifier, provider, persistence or transport is invoked.
    All operations are proposed on detached state; any error cancels the batch.
    """
    result=PlanValidation()
    try:
        shape(raw,TOP_FIELDS|{'answers','workflow'},{'plan_version','reply','operations'})
        if type(raw['plan_version']) is not int or raw['plan_version']!=1: fail('plan_version')
        if not isinstance(raw['reply'],str) or not raw['reply'].strip() or len(raw['reply'])>6000: fail('plan_reply')
        raw['reply'].encode('utf-8');result.reply=raw['reply'].strip()
        if not isinstance(text,str) or not text.strip() or len(text)>6000: fail('plan_input')
        current=sync_cart(ensure_state(state));data=current['dialogue_state']
        result.base_revision=state.get('version',0)
        result.base_dialogue_revision=state.get('dialogue_state',{}).get('revision',0)
        result.generation=data['generation'];result.source_turn=str(turn_id or data.get('current_turn') or 'current')
        result.answers,result.render_errors=presentation_answers(raw['answers'],current,catalog) if 'answers' in raw else (None,[])
        result.legacy_workflow='answers' not in raw and 'workflow' not in raw
        workflow=raw.get('workflow',{'ready_to_checkout':False,'open_question':'answers' in raw})
        try:
            shape(workflow,{'ready_to_checkout','open_question'},{'ready_to_checkout','open_question'})
            if any(type(x) is not bool for x in workflow.values()):fail('plan_fields')
        except (PlanError,ValueError,TypeError):
            workflow={'ready_to_checkout':False,'open_question':True};result.render_errors.append('plan_reply')
        result.workflow={'ready_to_checkout':workflow.get('ready_to_checkout',False),
                         'open_question':workflow.get('open_question',False)}
        if any(x['kind']=='clarify' for x in result.answers or []):
            result.workflow['open_question']=True
        if result.render_errors:result.workflow['open_question']=True
        if raw.get('source','customer')!='customer': fail('plan_assistant_source')
        for key,expected,reason in [('generation',result.generation,'plan_stale_generation'),('revision',result.base_revision,'plan_stale_revision')]:
            if key in raw and (type(raw[key]) is not int or raw[key]!=expected): fail(reason)
        if 'source_turn' in raw and str(raw['source_turn'])!=result.source_turn: fail('plan_stale_turn')
        operations=raw['operations']
        if not isinstance(operations,list) or len(operations)>12: fail('plan_operations')
        if any(isinstance(x,dict) and x.get('op')=='accept_pending' for x in operations) and not acceptance_word(text):
            # no acceptance word -> nothing is accepted; the rest of the plan (a time) is validated as usual
            # and keeps the offer.
            operations=[x for x in operations if not (isinstance(x,dict) and x.get('op')=='accept_pending')]
            result.plan_events.append({'kind':'accept_without_consent','field':'operations'})
        result.op_results=[{'index':i,'op':x.get('op') if isinstance(x,dict) and x.get('op') in FACTUAL_OPS else 'unknown',
                            'status':'rejected','reason':None,'field':None} for i,x in enumerate(operations)]
        unresolved=raw.get('unresolved',[])
        if not isinstance(unresolved,list):
            unresolved=[{'slot':'selection','question':'Уточните эту часть заказа.'}]
            result.render_errors.append('plan_unresolved')
        if len(unresolved)>20:
            unresolved=unresolved[:20];result.render_errors.append('plan_unresolved')
        for u in unresolved:
            if not isinstance(u,dict):u={}
            presentation={k:copy.deepcopy(u[k]) for k in ('slot','question','options') if k in u}
            if not isinstance(presentation.get('slot'),str) or not 1<=len(presentation['slot'])<=100:
                presentation['slot']='selection';result.render_errors.append('plan_unresolved')
            if not isinstance(presentation.get('question'),str) or not 1<=len(presentation['question'])<=500:
                presentation['question']='Уточните эту часть заказа.';result.render_errors.append('plan_unresolved')
            if 'options' in presentation:
                options=presentation['options']
                if not isinstance(options,list) or not 1<=len(options)<=3 or any(not isinstance(x,str) or not x.strip() or len(x)>120 for x in options):
                    # Options are a UI hint, not a purchase field. Removing a bad
                    # hint keeps the unresolved slot and validated draft intact.
                    presentation.pop('options',None)
            result.unresolved.append(presentation)
        photos=raw.get('photo_codes',[])
        if not isinstance(photos,list) or len(photos)>MAX_PHOTOS or any(not isinstance(c,str) or c not in catalog.items for c in photos): fail('plan_photos')
        result.photo_codes=list(dict.fromkeys(photos));result.view=raw.get('view');result.speech_act=raw.get('speech_act')
        # optional read-only fields; unknown value -> None + event.
        apply_plan_extras(result,raw,catalog)
        if result.view is not None and result.view not in {'menu','cart','orders','bookings','info','identity'}: fail('plan_view')
        if result.speech_act is not None and result.speech_act not in {'request','question','decline','challenge','smalltalk','unclear'}: fail('plan_speech_act')
        protected=result.speech_act in {'question','decline','challenge','smalltalk'} or (result.speech_act=='unclear' and not unresolved)
        if protected and any(isinstance(x,dict) and x.get('op') not in READ_ONLY_OPS for x in operations): fail('plan_protected_speech')
        proposed=copy.deepcopy(current);seen=set();refs=set();checkout=False;cancel=False
        for index,operation in enumerate(operations):
            try:
                if not isinstance(operation,dict) or operation.get('op') not in FACTUAL_OPS: fail('plan_unknown_operation')
                kind=operation['op'];out={'source':'customer','source_turn':result.source_turn,'generation':result.generation}
                if kind in {'add_items','offer_add'}:
                    shape(operation,{'op','items'},{'items'})
                    values=operation['items']
                    if not isinstance(values,list) or not 1<=len(values)<=20: fail('plan_items')
                    lines=[]
                    for x in values:
                        if isinstance(x,dict) and x.get('draft_ref') is not None:
                            if x['draft_ref'] in refs: fail('plan_duplicate_reference')
                            refs.add(x['draft_ref'])
                        line,ref,_=item(x,text,proposed,catalog);lines.append(line);result.requires_offer|=ref
                    proposed['cart']=canonical(catalog,proposed['cart']+lines)
                    result.draft_lines.extend(copy.deepcopy(lines))
                    if kind=='offer_add':result.requires_offer=True
                    out['items']=[{'code':x['code'],'quantity':x['quantity'],'recipe':x['modifiers']} for x in lines]
                elif kind in {'change_quantity','replace_item','modify_recipe','remove_item'}:
                    allowed={'op','target','evidence','collection'}|({'quantity'} if kind=='change_quantity' else {'with'} if kind=='replace_item' else {'add','remove'} if kind=='modify_recipe' else set())
                    shape(operation,allowed,{'target','evidence'});literal(text,operation['evidence'],'evidence')
                    collection=operation.get('collection','cart');line=target(current,operation['target'],collection)
                    prior={k for c,t,k in seen if (c,t)==(collection,line['line_id'])}
                    if prior and not (kind in {'change_quantity','modify_recipe'} and prior<=({'change_quantity','modify_recipe'}-{kind})): fail('plan_conflicting_target')
                    seen.add((collection,line['line_id'],kind));out.update(target=line['line_id'],collection=collection)
                    pool=proposed['cart'] if collection=='cart' else proposed['dialogue_state']['draft']
                    # Physical lines and slot order stay aligned. Looking up a
                    # recipe would select the wrong recipient after convergence.
                    pos=next((i for i,x in enumerate(proposed['dialogue_state'][collection]) if x['line_id']==line['line_id']),None)
                    if pos is None: fail('plan_deleted_target')
                    if kind=='remove_item':
                        pool.pop(pos)
                        if collection=='cart':proposed['dialogue_state']['cart'].pop(pos)
                    else:
                        if kind=='change_quantity':
                            changed=priced(catalog,line['code'],operation.get('quantity'),pool[pos]['modifiers']);out['quantity']=changed['quantity']
                        elif kind=='replace_item':
                            value=operation.get('with');shape(value,{'code','quantity','recipe','modifiers'},{'code'})
                            if 'recipe' in value and 'modifiers' in value: fail('plan_recipe_fields')
                            changed=priced(catalog,value['code'],value.get('quantity',line['quantity']),value.get('recipe',value.get('modifiers',[])))
                            out['with']={'code':changed['code'],'quantity':changed['quantity'],'recipe':changed['modifiers']}
                        else:
                            adds=operation.get('add',[]);removes=operation.get('remove',[])
                            if not isinstance(adds,list) or not isinstance(removes,list) or len(adds)+len(removes)>20 or any(not isinstance(x,str) for x in adds+removes) or len(set(adds))!=len(adds) or len(set(removes))!=len(removes) or set(adds)&set(removes): fail('plan_recipe_fields')
                            if not set(removes)<=set(pool[pos]['modifiers']): fail('plan_recipe_fields')
                            changed=priced(catalog,line['code'],pool[pos]['quantity'],sorted((set(pool[pos]['modifiers'])-set(removes))|set(adds)));out.update(add=adds,remove=removes)
                        pool[pos]=dict(line,**changed) if collection=='draft' else changed
                        slot=next(x for x in proposed['dialogue_state'][collection] if x['line_id']==line['line_id']);slot.update({k:v for k,v in changed.items() if k in {'code','quantity','modifiers','unit_price_rub','volume_ml'}})
                    if collection=='draft': result.requires_offer=True
                    else: proposed['cart']=canonical(catalog,proposed['cart'])
                elif kind=='offer_recipe':
                    shape(operation,{'op','target','add','remove','evidence'},{'target','evidence'})
                    literal(text,operation['evidence'],'evidence');line=target(current,operation['target'])
                    adds=operation.get('add',[]);removes=operation.get('remove',[])
                    if not isinstance(adds,list) or not isinstance(removes,list) or any(not isinstance(x,str) for x in adds+removes) or set(adds)&set(removes) or not set(removes)<=set(line['modifiers']):fail('plan_recipe_fields')
                    variant=priced(catalog,line['code'],line['quantity'],sorted((set(line['modifiers'])-set(removes))|set(adds)))
                    if len(operations)!=1:fail('plan_conflicting_transaction')
                    out.update(target=line['line_id'],item=variant,add=adds,remove=removes)
                elif kind=='set_pickup':
                    shape(operation,{'op','time','evidence'},{'time','evidence'});literal(text,operation['evidence'],'evidence')
                    if any(x.op=='set_pickup' for x in result.operations): fail('plan_conflicting_pickup')
                    proposed['requested_pickup_at']=structured_time(operation['time'],now=now);out['requested_pickup_at']=proposed['requested_pickup_at']
                    # Typed duration (no customer text): the executor anchors a
                    # relative time to the received turn, not the model latency.
                    out['time']={k:operation['time'][k] for k in ('kind','minutes','at') if k in operation['time']}
                    proposed['pickup_provenance']={'value':proposed['requested_pickup_at'],'source_turn':result.source_turn,'generation':result.generation}
                elif kind=='catalog_question':
                    shape(operation,{'op','topic','text','items'},{'topic','text'})
                    if operation['topic'] not in {'desserts','price','composition','other'}: fail('plan_question_topic')
                    literal(text,operation['text'],'text');out['topic']=operation['topic']
                    if 'items' in operation:
                        if not isinstance(operation['items'],list) or len(operation['items'])>20: fail('plan_items')
                        # Reading an existing own line needs no repeated literal
                        # quotation. New calculations still carry quoted intent.
                        lines=[readonly_item(x,current,catalog) if isinstance(x,dict) and x.get('draft_ref') is not None else item(x,text,current,catalog)[0] for x in operation['items']];canonical(catalog,lines)
                        out['items']=[{'code':x['code'],'quantity':x['quantity'],'recipe':x['modifiers']} for x in lines]
                elif kind in {'cart_total','order_status'}:
                    shape(operation,{'op'}|({'order_id'} if kind=='order_status' else set()))
                    if kind=='order_status' and 'order_id' in operation:
                        if type(operation['order_id']) is not int or operation['order_id']<1:fail('plan_order_id')
                        out['order_id']=operation['order_id']
                elif kind in {'checkout_request','cancel_request'}:
                    shape(operation,{'op','evidence'}|({'order_id'} if kind=='cancel_request' else set()),{'evidence'});literal(text,operation['evidence'],'evidence')
                    if kind=='checkout_request':
                        if checkout: fail('plan_duplicate_checkout')
                        checkout=True
                    else:
                        if cancel: fail('plan_duplicate_cancel')
                        cancel=True;number=operation.get('order_id')
                        if number is not None and (type(number) is not int or number<1): fail('plan_order_id')
                        out['order_id']=number
                else:
                    shape(operation,{'op','action_ref','evidence'},{'action_ref','evidence'});literal(text,operation['evidence'],'evidence')
                    pending=data.get('pending_action')
                    if not isinstance(pending,dict) or pending.get('kind')!='offer_add': fail('plan_pending_kind')
                    if operation['action_ref']!=action_reference(pending): fail('plan_pending_reference')
                    receipt=pending.get('prepared_receipt')
                    if isinstance(receipt,dict) and str(receipt.get('turn_id'))==result.source_turn:fail('plan_pending_same_turn')
                    # Pure consume proves TTL, scope, revision and known ACK.
                    _,accepted=consume(current,pending['id'])
                    if accepted['kind']!='offer_add': fail('plan_pending_kind')
                    # Accepting the shown offer may carry ONE pickup time from
                    # the same message ("Да, будем через час"). Any other
                    # operation (question, change, checkout) is still a conflict.
                    others=[x for i,x in enumerate(operations) if i!=index]
                    if len(others)>1 or any(not isinstance(x,dict) or x.get('op')!='set_pickup' for x in others): fail('plan_conflicting_transaction')
                    values=pending.get('payload',{}).get('items')
                    if not isinstance(values,list) or not values: fail('plan_items')
                    lines=[priced(catalog,x.get('code'),x.get('quantity',1),x.get('modifiers',[])) for x in values]
                    proposed['cart']=canonical(catalog,proposed['cart']+lines)
                    pickup=pending['payload'].get('requested_pickup_at')
                    if pickup and not others:
                        try: when=datetime.fromisoformat(pickup)
                        except (TypeError,ValueError): fail('plan_time')
                        if when.utcoffset() is None or when<=datetime.now(timezone.utc): fail('plan_time')
                        proposed['requested_pickup_at']=pickup
                    out.update(action_ref=operation['action_ref'])
                result.operations.append(Operation(kind,out))
                result.op_results[index].update(status='valid')
            except (PlanError,StateConflict,ValueError,KeyError,TypeError,IndexError) as error:
                reason=getattr(error,'reason','plan_invalid_operation');result.errors.append(reason)
                result.op_results[index].update(reason=reason,field=getattr(error,'field',None))
                # the cup limit has its own code question (render CLARIFY).
                result.unresolved.append({'slot':'cups_limit' if reason=='plan_cups_limit' else f'operations:{index}','question':_question(reason)})
        if cancel and (checkout or any(x.op not in {'cancel_request','catalog_question'} for x in result.operations)): fail('plan_conflicting_transaction')
        if result.requires_offer and any(x.op in {'change_quantity','replace_item','modify_recipe','remove_item'} and x.data.get('collection')=='cart' for x in result.operations):
            fail('plan_conflicting_transaction')
        canonical(catalog,proposed['cart'])
        # A presentation error cannot silently close an existing incomplete
        # group. Keep its saved draft and the new checked choices nonexecuting
        # unless the plan explicitly references that draft as a whole offer.
        if (result.render_errors and current['dialogue_state'].get('draft')
                and current['dialogue_state'].get('unresolved') and not result.requires_offer
                and proposed['cart']!=current['cart']):
            result.unresolved=copy.deepcopy(current['dialogue_state']['unresolved'])
        if checkout and not proposed['cart']: fail('plan_empty_checkout')
        if checkout and proposed.get('requested_pickup_at'):
            when=datetime.fromisoformat(proposed['requested_pickup_at'])
            if when.utcoffset() is None or when<=datetime.now(timezone.utc): fail('plan_time')
        if not result.errors and not result.unresolved:
            if not proposed['cart']: proposed['notes']=''
            result.proposed_state=sync_cart(proposed,source_turn=result.source_turn)
        else: result.needs_clarification=True
    except (PlanError,StateConflict,UnicodeError,ValueError,KeyError,TypeError,IndexError) as error:
        result.errors.append(getattr(error,'reason','plan_contract'));result.proposed_state=None;result.needs_clarification=True;result.draft_lines=[]
    return result


def validate_intent_factual(raw,text,state,catalog,*,now=None):
    """Closed typed Intent compatibility adapter, without semantic guesses."""
    from .paradnaya_understanding import Intent, TOP_FIELDS as INTENT_FIELDS, ACTS
    error=Intent();error.proposed_act=raw.get('act') if isinstance(raw,dict) and isinstance(raw.get('act'),str) and len(raw['act'])<=40 else None
    try:
        allowed=(INTENT_FIELDS|{'booking_id'} if isinstance(raw,dict) and raw.get('act')=='cancel_booking' else INTENT_FIELDS)|{'answers','workflow','browse_category','about_bot'}
        shape(raw,allowed,{'act','reply'})
        if raw['act'] not in ACTS or not isinstance(raw['reply'],str) or not raw['reply'].strip() or len(raw['reply'])>6000: fail('plan_fields')
        raw['reply'].encode('utf-8')
        if type(raw.get('needs_clarification',False)) is not bool: fail('plan_fields')
        current=sync_cart(ensure_state(state));act=raw['act']
        answers,render_errors=presentation_answers(raw['answers'],current,catalog) if 'answers' in raw else (None,[])
        workflow=raw.get('workflow',{'ready_to_checkout':False,'open_question':'answers' in raw})
        try:
            shape(workflow,{'ready_to_checkout','open_question'},{'ready_to_checkout','open_question'})
            if any(type(x) is not bool for x in workflow.values()):fail('plan_fields')
        except (PlanError,ValueError,TypeError):
            workflow={'ready_to_checkout':False,'open_question':True};render_errors.append('plan_reply')
        booking_id=raw.get('booking_id')
        if 'booking_id' in raw and (type(booking_id) is not int or booking_id<1):fail('plan_booking_id')
        def lines(key):
            values=raw.get(key,[])
            if not isinstance(values,list) or len(values)>20: fail('plan_items')
            output=[]
            for value in values:
                shape(value,{'code','quantity','modifiers','line_index','evidence'},{'code','evidence'})
                literal(text,value['evidence'],key+'.evidence');priced(catalog,value['code'],value.get('quantity',1),value.get('modifiers',[]))
                if value.get('line_index') is not None and (type(value['line_index']) is not int or not 1<=value['line_index']<=len(current['cart'])): fail('plan_target')
                output.append(copy.deepcopy(value))
            canonical(catalog,[priced(catalog,x['code'],x.get('quantity',1),x.get('modifiers',[])) for x in output]);return output
        values=lines('items');estimates=lines('estimate');offers=lines('offer');drafts=lines('draft_items')
        time_value=raw.get('time')
        if time_value is not None:
            time_value=_table_time(time_value,text,current,now)
            if 'slot' not in time_value:structured_time(time_value['value'],now=now)
        notes=raw.get('notes')
        if notes is not None:
            shape(notes,{'text','target','evidence'},{'text','target'});literal(text,notes['text'],'notes.text')
            if len(notes['text'])>2000 or not isinstance(notes['target'],str) or not re.fullmatch(r'cart|order:[1-9][0-9]*',notes['target']): fail('plan_notes')
            if 'evidence' in notes: literal(text,notes['evidence'],'notes.evidence')
        guests=raw.get('guests')
        if guests is not None:
            if act!='book_table' or type(guests) is not int or not 1<=guests<=20: fail('plan_guests')
            literal(text,raw.get('guests_evidence'),'guests_evidence')
        elif raw.get('guests_evidence') is not None: fail('plan_guests')
        photos=raw.get('photo_codes',[])
        if not isinstance(photos,list) or len(photos)>MAX_PHOTOS or any(not isinstance(x,str) or x not in catalog.items for x in photos): fail('plan_photos')
        view=raw.get('view')
        if view is not None and view not in {'menu','cart','orders','bookings','info','identity'}: fail('plan_view')
        # Notes and table forms have separate factual executors. No schema field
        # can turn them into order creation, cancellation or status mutation.
        if act in {'book_table','notes','cancel_booking'}:
            if values or offers or estimates or drafts or raw.get('replace_index') is not None: fail('plan_conflicting_transaction')
            if act=='notes' and notes is None: fail('plan_notes')
            if time_value and (act!='book_table' or time_value['kind']!='table'): fail('plan_time')
            if notes is not None and act not in {'notes','book_table'}: fail('plan_notes')
            if act=='book_table' and notes is not None and notes['target']!='cart':fail('plan_notes')
            result=Intent(act=act,reply=raw['reply'].strip(),time=copy.deepcopy(time_value),notes=copy.deepcopy(notes),
                          photo_codes=photos,view=view,guests=guests,guests_evidence=raw.get('guests_evidence'),
                          needs_clarification=raw.get('needs_clarification',False))
            if act=='cancel_booking':result.booking_id=booking_id
            result.answers=answers;result.workflow=copy.deepcopy(workflow);result.render_errors=render_errors
            return apply_plan_extras(result,raw,catalog)
        if guests is not None or notes is not None: fail('plan_conflicting_transaction')
        plan={'plan_version':1,'reply':raw['reply'],'operations':[],'photo_codes':photos,'view':view}
        if 'answers' in raw:plan['answers']=copy.deepcopy(raw['answers'])
        if 'workflow' in raw:plan['workflow']=copy.deepcopy(workflow)
        operations=plan['operations']
        readonly={'smalltalk','question','confirm','decline','challenge','complaint','unclear'}
        if act in readonly and (values or time_value or offers or raw.get('replace_index') is not None): fail('plan_protected_speech')
        if drafts:
            if act!='unclear' or not raw.get('needs_clarification'): fail('plan_items')
            plan['unresolved']=[{'slot':'selection','question':raw['reply']}]
            operations.append({'op':'add_items','items':[{k:v for k,v in x.items() if k!='line_index'} for x in drafts]})
        if act=='choose':
            if not values and not offers: fail('plan_items')
            replacement=raw.get('replace_index')
            if replacement is not None:
                if type(replacement) is not int or not 1<=replacement<=len(current['cart']) or len(values)!=1 or offers: fail('plan_target')
                x=values[0];operations.append({'op':'replace_item','target':current['dialogue_state']['cart'][replacement-1]['line_id'],
                    'with':{'code':x['code'],'quantity':x.get('quantity',1),'modifiers':x.get('modifiers',[])},'evidence':x['evidence']})
            elif values: operations.append({'op':'add_items','items':[{k:v for k,v in x.items() if k!='line_index'} for x in values]})
        elif act in {'modify','remove','set_quantity'}:
            if not values: fail('plan_items')
            for x in values:
                index=x.get('line_index')
                if type(index) is not int or not 1<=index<=len(current['cart']): fail('plan_target')
                base=current['dialogue_state']['cart'][index-1]
                if base['code']!=x['code']: fail('plan_target')
                operation={'op':{'modify':'modify_recipe','remove':'remove_item','set_quantity':'change_quantity'}[act],'target':base['line_id'],'evidence':x['evidence']}
                if act=='modify': operation.update(add=sorted(set(x.get('modifiers',[]))-set(base['modifiers'])),remove=sorted(set(base['modifiers'])-set(x.get('modifiers',[]))))
                if act=='set_quantity': operation['quantity']=x.get('quantity',1)
                operations.append(operation)
        elif act=='checkout': operations.append({'op':'checkout_request','evidence':text})
        elif act=='cancel_order': operations.append({'op':'cancel_request','evidence':text})
        elif act=='set_time' and not time_value: fail('plan_time')
        if time_value:
            if time_value['kind']!='pickup': fail('plan_time')
            operations.append({'op':'set_pickup','time':time_value['value'],'evidence':time_value['text']})
        if estimates: operations.append({'op':'catalog_question','topic':'price','text':text,'items':[{k:v for k,v in x.items() if k!='line_index'} for x in estimates]})
        if act in {'decline','challenge','smalltalk','question'} and not drafts: plan['speech_act']='challenge' if act=='complaint' else act
        if raw.get('needs_clarification') and not drafts: plan['unresolved']=[{'slot':'selection','question':raw['reply']}]
        result=validate_plan_factual(plan,text,state,catalog,now=now)
        if offers:
            if act!='choose' or values or time_value: fail('plan_conflicting_transaction')
            offer_plan=dict(plan,operations=[{'op':'add_items','items':[{k:v for k,v in x.items() if k!='line_index'} for x in offers]}])
            result=validate_plan_factual(offer_plan,text,state,catalog,now=now);result.requires_offer=True
        return apply_plan_extras(result,raw,catalog)
    except (PlanError,StateConflict,UnicodeError,ValueError,TypeError,KeyError,IndexError) as exc:
        error.errors=[getattr(exc,'reason','plan_contract')];error.needs_clarification=True
        error.rejected_field=getattr(exc,'field',None);return error


def _table_time(value,text,current,now=None):
    """Time of a book_table intent: literal quote OR the confirmed pickup slot.

    {"kind":"table","slot":"pickup"} reuses the code-confirmed pickup time of
    this conversation (see inherited_pickup). A literal quote that is not in
    the current message is accepted only when its typed value is that same
    confirmed slot (±2 min); the stored value is then used, never the model's.
    Pickup times and any other new value still need a literal quote.
    """
    if isinstance(value,dict) and 'slot' in value:
        shape(value,{'kind','slot'},{'kind','slot'})
        if value['kind']!='table' or value['slot']!='pickup':fail('plan_time','time.slot')
        slot=inherited_pickup(current)
        if slot is None:fail('plan_evidence','time.slot')
        return {'kind':'table','value':{'kind':'absolute','at':slot['value']},'slot':'pickup','source_turn':slot['source_turn']}
    shape(value,{'kind','value','text','evidence'},{'kind','value','text'})
    if value['kind'] not in {'pickup','table'}: fail('plan_time')
    try:
        literal(text,value['text'],'time.text')
        if 'evidence' in value: literal(text,value['evidence'],'time.evidence')
    except PlanError as error:
        slot=inherited_pickup(current) if value['kind']=='table' else None
        if slot is None:raise
        try:proposed=datetime.fromisoformat(structured_time(value['value'],now=now))
        except PlanError:raise error from None
        if abs((proposed-datetime.fromisoformat(slot['value'])).total_seconds())>120:raise
        return {'kind':'table','value':{'kind':'absolute','at':slot['value']},'slot':'pickup','source_turn':slot['source_turn']}
    return copy.deepcopy(value)
