"""Versioned operation plans. Pure validation and proposed state, never I/O.

Model prose is not state. Catalog prices, bound turns, stable targets and a single caller-side CAS
save are the authorities. The earlier version Intent remains an explicit compatibility path in
paradnaya_understanding.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .paradnaya_gate import classify, injection, purchase_veto
from .paradnaya_language import normalized
from .paradnaya_time import pickup_time, TimeRequestError

PLAN_VERSION = 1
OPS = frozenset({'add_items', 'change_quantity', 'replace_item', 'modify_recipe',
                 'remove_item', 'set_pickup', 'catalog_question',
                 'checkout_request', 'cancel_request'})
EFFECT_OPS = OPS - {'catalog_question'}
TOP_FIELDS = frozenset({'plan_version', 'reply', 'operations', 'unresolved',
                       'generation', 'revision', 'source', 'source_turn',
                       'photo_codes', 'view', 'speech_act',
                       # optional read-only plan fields.
                       'browse_category', 'about_bot'})
# photos per answer, model codes included.
MAX_PHOTOS = 6
# one line may hold the whole order; per order at most 40 cups too.
MAX_LINE_CUPS = 40
ABOUT_BOT = frozenset({'is_bot', 'is_human', 'who_made', 'which_model', 'name', 'memory'})
# accept_pending is consent to the delivered add-offer; only the guest's own unnegated acceptance word can
# carry it. «Через 15 минут заберу» is a time for that offer (keeps the offer and asks again), not a «да».
_ACCEPT_EXTRA = frozenset({'пойдет', 'подходит', 'годится', 'устраивает', 'ладно', 'заказываю'})


_THIS_OPTION = re.compile(r'(?:вот )?(?:это|этот|такой) вариант|то что (?:нужно|надо)|вот это то что (?:нужно|надо)')


def acceptance_word(text):
    """Closed lexicon: an unnegated consent/add/order word in the message."""
    from .paradnaya_dialogue import norm, _CONSENT, _ADD, _ORDER_ACT, ironic_consent
    if not isinstance(text, str):return False
    words=norm(text).split()
    # «Ну давай», «Да ладно»: irony or doubt, never acceptance.
    if 'нет' in words or ironic_consent(text):return False
    # the earlier parent_child: «Вот это вариант.» as a whole sentence, no question, no «не».
    if '?' not in text and 'не' not in words and any(_THIS_OPTION.fullmatch(norm(x)) for x in re.split(r'[.!;,\n]+', text.replace(', что', ' что'))):return True
    markers=(_CONSENT|_ADD|_ORDER_ACT|_ACCEPT_EXTRA)-{'их','всех'}
    return any(w in markers and not (i and words[i-1] in {'не','ни'}) for i,w in enumerate(words))


_REFERENCE = re.compile(r'\b(?:его|ее|этот|эту|это|такой|такую|их|тоже|еще|тогда|давайте|давай)\b')
_ORDINALS = {'перв': 1, 'втор': 2, 'трет': 3, 'четверт': 4, 'пят': 5}


@dataclass(frozen=True)
class Operation:
    op: str
    data: dict


@dataclass
class PlanValidation:
    reply: str = 'Уточните, пожалуйста, какую часть заказа изменить.'
    plan_version: int = PLAN_VERSION
    operations: list[Operation] = field(default_factory=list)
    proposed_state: dict | None = None
    draft_lines: list[dict] = field(default_factory=list)
    unresolved: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    veto: str | None = None
    base_revision: int = 0
    base_dialogue_revision: int = 0
    generation: int = 0
    source_turn: str | None = None
    requires_offer: bool = False
    photo_codes: list[str] = field(default_factory=list)
    view: str | None = None
    needs_clarification: bool = False
    speech_act: str | None = None
    # Per proposed operation, by index: {'index','op','status':'valid'|
    # 'rejected','reason','field'}. Closed codes only, never customer text.
    op_results: list[dict] = field(default_factory=list)
    # read-only presentation fields, never an effect.
    browse_category: str | None = None
    about_bot: str | None = None
    plan_events: list[dict] = field(default_factory=list)

    @property
    def act(self):return 'plan'

    @property
    def ok(self):return not self.errors


class PlanError(ValueError):
    # ``field`` is a closed code-defined name of the rejected plan field
    # (e.g. 'time.text'), never customer text; it localises plan_evidence.
    def __init__(self, reason, field=None):self.reason = reason;self.field = field;super().__init__(reason)


def _fail(reason):raise PlanError(reason)


def _shape(raw, allowed, required=()):
    if not isinstance(raw, dict) or set(raw)-set(allowed) or any(k not in raw for k in required):
        _fail('plan_fields')


def _evidence(text, evidence):
    from .paradnaya_understanding import evidence_in
    if not evidence_in(text, evidence):_fail('plan_evidence')
    return evidence


def _priced(catalog, code, quantity, mods):
    if type(quantity) is int and quantity>MAX_LINE_CUPS:_fail('plan_cups_limit')
    try:return catalog.price_line(code, quantity, mods)
    except (ValueError, KeyError, TypeError):_fail('plan_catalog')


def _limits(lines):
    if len(lines)>20 or sum(x['quantity'] for x in lines)>40:_fail('plan_cups_limit')


def _canonical(catalog, lines):
    """Merge only identical recipes. Distinct recipes never lose ownership."""
    result=[]
    for raw in lines:
        line=_priced(catalog,raw['code'],raw['quantity'],raw.get('modifiers',[]))
        existing=next((x for x in result if x['code']==line['code'] and x['modifiers']==line['modifiers']),None)
        if existing:
            existing.update(_priced(catalog,line['code'],existing['quantity']+line['quantity'],line['modifiers']))
        else:result.append(line)
    _limits(result);return result


def _source_scopes(text, evidence, code=None):
    """Bind a quote to its ORIGINAL clause, retaining negation before it.

    This is quote provenance, not full-message recipe/NLU parsing. In
    particular a model cannot turn 'не оформляйте' into 'оформляйте' by
    quoting a suffix. Independent positive clauses remain usable.
    """
    from .paradnaya_understanding import _codes
    clean=lambda x: re.sub(r'\s+',' ',x.casefold().replace('ё','е')).strip()
    quoted=clean(evidence)
    clauses=[x.strip() for x in re.split(r'[,;.!?\n]+',text) if x.strip()]
    scopes=[x for x in clauses if quoted in clean(x)]
    if not scopes:scopes=[x for x in clauses if clean(x) in quoted]
    if code:
        named=[x for x in scopes if code in _codes(x)]
        if named:scopes=named
    return scopes or [text]


def _negated_original(scope,evidence):
    """Negative command scope survives a model's narrowed positive suffix."""
    clean=lambda x: re.sub(r'\s+',' ',x.casefold().replace('ё','е')).strip()
    source=clean(scope);quote=clean(evidence)
    pattern=(r'\bне\s+(?:(?:хочу|хотим|надо|нужно|следует|стоит|прошу|пожалуйста|'
             r'пока|сейчас|собираюсь|собираемся|давайте|будете|вы|ты|чтобы)\s+){0,6}'
             r'(?:дела\w*|сдела\w*|добав\w*|убир\w*|убер\w*|удал\w*|замен\w*|'
             r'поменя\w*|измен\w*|меня\w*|оформ\w*|отправ\w*|отмен\w*|'
             r'готов\w*|приготов\w*|забер\w*|приду|придем|буду|будем|будет|через)\b')
    quotes=[x.start() for x in re.finditer(re.escape(quote),source)] or [0]
    for negative in re.finditer(pattern,source):
        boundary=re.search(r'\b(?:а|но|лучше|вместо)\b',source[negative.end():])
        end=negative.end()+boundary.start() if boundary else len(source)
        if all(start<end for start in quotes):return True
    # An omitted 'не' immediately before a bare time/quantity/object quote is
    # also provenance, independent of the model's operation label.
    if quotes and all(re.search(r'\bне\s*$',source[:start]) for start in quotes):return True
    return False


def _clear_request(scope):
    low=normalized(scope)
    return bool(re.match(r'^(?:(?:а|ну|тогда|пожалуйста|да)\s+)*(?:дайте|добавьте|добавь|приготовьте|возьму|беру|берем|закажу|сделайте|давайте|давай|удалите|уберите|убери|замените|поменяйте|измените|заберу|приду|будем|буду|оформите|отмените|хочу|хотим)\b',low))


def _allow_effect(text, evidence, op, code=None, *, drafting=False):
    """Necessary operation-local proof; narrowing evidence cannot drop 'не'."""
    if injection(text):_fail('plan_injection')
    whole=classify(text)
    scopes=_source_scopes(text,evidence,code)
    allowed=[]
    for scope in scopes:
        if _negated_original(scope,evidence):continue
        held=classify(scope)
        if held in {'challenge','complaint','feedback','hesitation','vague','injection'}:continue
        if whole in {'challenge','complaint','feedback','hesitation','injection'} and not _clear_request(scope):continue
        if held=='question' and not drafting:
            if not _clear_request(scope):continue
        if whole=='question' and not drafting:
            if not _clear_request(scope) or re.search(r'\b(?:а если|если бы|а вдруг)\b',normalized(scope)):continue
        if held=='negation':
            # Positive contrasts are scoped by the existing narrow purchase
            # veto, never by dropping words before the quoted substring.
            if op not in {'add_items','replace_item'} or purchase_veto(scope,evidence,code) is not None:continue
        if code and op in {'add_items','replace_item'} and purchase_veto(scope,evidence,code) in {'negation','challenge','hesitation','feedback','vague','injection'}:continue
        allowed.append(scope)
    if not allowed:_fail('plan_no_choice')
    return allowed


def _target(state, target, evidence, collection='cart', *, group_reference=False):
    from .paradnaya_state import resolve_target, StateConflict
    from .paradnaya_understanding import _codes
    if collection not in {'cart','draft'}:_fail('plan_collection')
    if not isinstance(target,str) or not re.fullmatch(r'L[1-9]\d*',target):_fail('plan_target')
    try:line=resolve_target(state,target,collection)
    except StateConflict:_fail('plan_target')
    data=state['dialogue_state'];lines=data[collection];low=normalized(evidence)
    if line.get('source',{}).get('kind')=='assistant':_fail('plan_assistant_source')
    if line.get('generation')!=data['generation']:_fail('plan_stale_generation')
    if group_reference and collection=='draft' and _REFERENCE.search(low):return line
    if target.casefold() in low.split():return line
    for stem,n in _ORDINALS.items():
        if re.search(r'\b'+stem+r'\w*\b',low):
            shown=data.get('shown_order',[])
            if len(shown)>=n and shown[n-1]==target:return line
            _fail('plan_ambiguous_target')
    names=_codes(evidence)
    matching=[x for x in lines if x['code'] in names]
    if len(matching)>1:
        from .paradnaya_language import drink_spans
        from .paradnaya_estimate import _modifiers
        descriptions=[]
        for start,end,named in drink_spans(evidence):
            tail=normalized(evidence)[end:]
            if named==line['code'] and re.match(r'\s+с\s+',tail):descriptions+=_modifiers(tail)
        if descriptions:matching=[x for x in matching if set(descriptions)<=set(x.get('modifiers',[]))]
    if len(matching)==1 and matching[0]['line_id']==target:return line
    if not names and len(lines)==1:return line
    _fail('plan_ambiguous_target')


def _item(raw,text,state,catalog,*,drafting=False,inherited_quantity=None,group_reference=False):
    from .paradnaya_understanding import _codes, _quantity_supported, _mods_supported
    _shape(raw,{'code','quantity','recipe','modifiers','evidence','draft_ref','source','source_turn'})
    if raw.get('source','customer')!='customer':_fail('plan_assistant_source')
    evidence=_evidence(text,raw.get('evidence'))
    if 'source_turn' in raw and str(raw['source_turn'])!=str(state.get('dialogue_state',{}).get('current_turn')):_fail('plan_stale_turn')
    ref=raw.get('draft_ref');base=None;collection=None
    if ref is not None:
        pools=state['dialogue_state']
        collection='draft' if any(x['line_id']==ref for x in pools['draft']) else 'cart'
        base=_target(state,ref,evidence,collection,group_reference=group_reference)
        if collection=='draft' and base.get('source',{}).get('kind')!='customer':_fail('plan_assistant_source')
    code=raw.get('code',base['code'] if base else None)
    if base and raw.get('code',code)!=base['code']:_fail('plan_reference_code')
    if not base and code not in _codes(evidence):
        scoped=(len(_codes(text))==1 and code in _codes(text) and bool(re.search(r'\b(?:одному|другому|первому|второму|третьему|один|одну|первый|второй)\b',normalized(evidence))))
        if not scoped:_fail('plan_code_evidence')
    quantity=raw.get('quantity',base['quantity'] if base and collection=='draft' else 1)
    if base and collection=='draft':
        if quantity==base['quantity']:inherited_quantity=quantity
        elif not re.search(r'\b(?:\d+|один|одну|одно|одного|два|две|три|четыре|пять)\b',normalized(evidence)):_fail('plan_quantity_evidence')
    if type(quantity) is not int:_fail('plan_quantity_evidence')
    if 'recipe' in raw and 'modifiers' in raw:_fail('plan_recipe_fields')
    mods=raw.get('recipe',raw.get('modifiers',base.get('modifiers',[]) if base else []))
    line=_priced(catalog,code,quantity,mods)
    # A recipient's one cup is proved by the original complete distribution,
    # not by interpreting its quote's leading total 'two latte' as this cup.
    # The complete proposed batch is independently compared again below.
    ownership=_recipient_batch(text,catalog,with_proof=True) if not base else None
    cited={x['_marker'] for x in ownership or [] if re.search(r'\b'+re.escape(x['_marker'])+r'\b',normalized(evidence))}
    owned=bool(ownership and any(x['code']==code and x['quantity']==quantity
               and x['recipe']==line['modifiers'] and x['_marker'] in cited for x in ownership))
    if quantity!=inherited_quantity and not owned and not _quantity_supported(quantity,evidence,'choose'):_fail('plan_quantity_evidence')
    if not owned and (not base or line['modifiers']!=base.get('modifiers',[])):
        if not _mods_supported(line['modifiers'],evidence,state,code,None,'choose'):_fail('plan_recipe_evidence')
    _allow_effect(text,evidence,'add_items',code,drafting=drafting)
    return line, bool(ref) and collection=='draft', evidence



def _recipient_batch(text,catalog,*,with_proof=False):
    """Independent recipient-to-recipe ownership proof, never intent routing."""
    from .paradnaya_understanding import _codes,_named_quantity
    from .paradnaya_estimate import _modifiers
    low=normalized(text)
    markers=list(re.finditer(r'\b(?:одному|одной|другому|другой|первому|второму|третьему|четвертому|пятому)\b',low))
    if len(markers)<2:return None
    header=low[:markers[0].start()];codes=_codes(header)
    if len(codes)!=1:_fail('plan_recipient_ambiguous')
    code=codes[0];counts=_named_quantity(header,code)
    if not counts or sum(counts)!=len(markers):_fail('plan_recipient_count')
    expected=[]
    for i,marker in enumerate(markers):
        part=low[marker.end():markers[i+1].start() if i+1<len(markers) else len(low)]
        if any(c!=code for c in _codes(part)):_fail('plan_recipient_ambiguous')
        line=_priced(catalog,code,1,_modifiers(part))
        slot={'code':code,'quantity':1,'recipe':line['modifiers']}
        if with_proof:slot['_marker']=marker.group()
        expected.append(slot)
    return expected


def validate_plan(raw, text, state, catalog, *, turn_id=None):
    """Validate untrusted JSON without changing state or calling any service."""
    from .paradnaya_state import ensure_state, sync_cart, StateConflict
    from .paradnaya_understanding import _quantity_supported, _codes
    result=PlanValidation()
    try:
        _shape(raw,TOP_FIELDS,{'plan_version','reply','operations'})
        if type(raw['plan_version']) is not int or raw['plan_version']!=PLAN_VERSION:_fail('plan_version')
        if not isinstance(raw['reply'],str) or not raw['reply'].strip() or len(raw['reply'])>6000:_fail('plan_reply')
        raw['reply'].encode('utf-8');result.reply=raw['reply'].strip()
        if not isinstance(text,str) or not text.strip():_fail('plan_input')
        current=sync_cart(ensure_state(state));data=current['dialogue_state']
        result.base_revision=state.get('version',0)
        result.base_dialogue_revision=state.get('dialogue_state',{}).get('revision',0)
        result.generation=data['generation'];result.source_turn=str(turn_id or data.get('current_turn') or 'current')
        if raw.get('source','customer')!='customer':_fail('plan_assistant_source')
        if 'generation' in raw and (type(raw['generation']) is not int or raw['generation']!=result.generation):_fail('plan_stale_generation')
        if 'revision' in raw and (type(raw['revision']) is not int or raw['revision']!=result.base_revision):_fail('plan_stale_revision')
        if 'source_turn' in raw and str(raw['source_turn'])!=result.source_turn:_fail('plan_stale_turn')
        operations=raw['operations']
        if not isinstance(operations,list) or len(operations)>12:_fail('plan_operations')
        unresolved=raw.get('unresolved',[])
        if not isinstance(unresolved,list) or len(unresolved)>20:_fail('plan_unresolved')
        for u in unresolved:
            _shape(u,{'slot','question','options'},{'slot','question'})
            if (not isinstance(u['slot'],str) or not 1<=len(u['slot'])<=120
                    or not isinstance(u['question'],str) or not 1<=len(u['question'])<=500):_fail('plan_unresolved')
            if 'options' in u and (not isinstance(u['options'],list) or len(u['options'])>3 or any(not isinstance(x,str) or len(x)>120 for x in u['options'])):_fail('plan_unresolved')
            result.unresolved.append(copy.deepcopy(u))
        photos=raw.get('photo_codes',[])
        if not isinstance(photos,list) or len(photos)>MAX_PHOTOS or any(not isinstance(c,str) or c not in catalog.items for c in photos):_fail('plan_photos')
        apply_plan_extras(result,raw,catalog)
        from .paradnaya_language import no_photos
        named=_codes(text)
        if named and any(c not in named for c in photos):_fail('plan_photos_target')
        result.photo_codes=[] if no_photos(text) else list(dict.fromkeys(photos));result.view=raw.get('view')
        if result.view is not None and result.view not in {'menu','cart','orders','bookings','info','identity'}:_fail('plan_view')
        result.speech_act=raw.get('speech_act')
        if result.speech_act is not None and result.speech_act not in {'request','question','decline','challenge','smalltalk','unclear'}:_fail('plan_speech_act')
        if result.speech_act in {'decline','challenge','smalltalk','question'} and any(isinstance(x,dict) and x.get('op') in EFFECT_OPS for x in operations):_fail('plan_protected_speech')
        if injection(text):_fail('plan_injection')
        proposed=copy.deepcopy(current);seen_targets=set();seen_refs=set();checkout=False;cancel=False;question_items=[]
        for index,op in enumerate(operations):
            try:
                if not isinstance(op,dict) or op.get('op') not in OPS:_fail('plan_unknown_operation')
                kind=op['op'];canonical={'source':'customer','source_turn':result.source_turn,'generation':result.generation}
                if kind=='add_items':
                    _shape(op,{'op','items'},{'items'})
                    if not isinstance(op['items'],list) or not 1<=len(op['items'])<=20:_fail('plan_items')
                    priced=[];used_ref=False
                    refs={x.get('draft_ref') for x in op['items'] if isinstance(x,dict) and x.get('draft_ref')}
                    group_reference=bool(current['dialogue_state']['draft']) and refs=={x['line_id'] for x in current['dialogue_state']['draft']}
                    for x in op['items']:
                        reference=x.get('draft_ref') if isinstance(x,dict) else None
                        if reference is not None:
                            if reference in seen_refs:_fail('plan_duplicate_reference')
                            seen_refs.add(reference)
                        line,ref,evidence=_item(x,text,current,catalog,drafting=bool(unresolved),group_reference=group_reference);priced.append(line);used_ref|=ref
                    proposed['cart']=_canonical(catalog,proposed['cart']+priced)
                    result.draft_lines.extend(copy.deepcopy(priced));result.requires_offer|=used_ref
                    canonical['items']=[{'code':x['code'],'quantity':x['quantity'],'recipe':x['modifiers']} for x in priced]
                elif kind in {'change_quantity','replace_item','modify_recipe','remove_item'}:
                    allowed={'op','target','evidence','collection'}|({'quantity'} if kind=='change_quantity' else {'with'} if kind=='replace_item' else {'add','remove'} if kind=='modify_recipe' else set())
                    _shape(op,allowed,{'target','evidence'})
                    evidence=_evidence(text,op['evidence']);collection=op.get('collection','cart')
                    line=_target(current,op['target'],evidence,collection)
                    previous_kinds={k for c,t,k in seen_targets if (c,t)==(collection,op['target'])}
                    if previous_kinds and not (kind in {'change_quantity','modify_recipe'} and previous_kinds<=({'change_quantity','modify_recipe'}-{kind})):_fail('plan_conflicting_target')
                    seen_targets.add((collection,op['target'],kind))
                    effect_scopes=_allow_effect(text,evidence,kind,line['code'])
                    if kind=='remove_item':
                        from .paradnaya_understanding import _removal_supported
                        position=next(i for i,x in enumerate(current['dialogue_state'][collection],1) if x['line_id']==line['line_id'])
                        proof_state=dict(current,cart=current['cart'] if collection=='cart' else current['dialogue_state']['draft'])
                        if not _removal_supported(line['code'],text,proof_state,position):_fail('plan_remove_evidence')
                    canonical.update(target=line['line_id'],collection=collection)
                    pool=proposed['cart'] if collection=='cart' else proposed['dialogue_state']['draft']
                    if collection=='cart':
                        original=current['dialogue_state']['cart'];position=next(i for i,x in enumerate(original) if x['line_id']==line['line_id'])
                        # Resolve by recipe because a prior independent removal
                        # may have shifted physical positions.
                        active_slot=next((x for x in proposed['dialogue_state']['cart'] if x['line_id']==line['line_id']),line)
                        position=next((i for i,x in enumerate(pool) if x['code']==active_slot['code'] and x['modifiers']==active_slot['modifiers']),None)
                    else:position=next((i for i,x in enumerate(pool) if x['line_id']==line['line_id']),None)
                    if position is None:_fail('plan_deleted_target')
                    if kind=='remove_item':pool.pop(position)
                    elif kind=='change_quantity':
                        q=op.get('quantity')
                        if type(q) is not int or not any(_quantity_supported(q,re.split(r'\bвместо\b',normalized(scope),maxsplit=1)[0],'set_quantity') for scope in effect_scopes):_fail('plan_quantity_evidence')
                        changed=_priced(catalog,line['code'],q,pool[position].get('modifiers',[]));canonical['quantity']=q
                        if collection=='draft':changed=dict(line,**changed)
                        pool[position]=changed
                    elif kind=='replace_item':
                        _shape(op.get('with'),{'code','quantity','recipe','modifiers'},{'code'})
                        replacement=dict(op['with'],evidence=evidence)
                        inherited=line['quantity'] if 'quantity' not in replacement else None
                        replacement.setdefault('quantity',line['quantity'])
                        changed,_,_=_item(replacement,text,current,catalog,drafting=bool(unresolved),inherited_quantity=inherited)
                        if collection=='draft':changed=dict(line,**changed)
                        pool[position]=changed;canonical['with']={'code':changed['code'],'quantity':changed['quantity'],'recipe':changed['modifiers']}
                    else:
                        adds=op.get('add',[]);removes=op.get('remove',[])
                        if (not isinstance(adds,list) or not isinstance(removes,list) or len(adds)+len(removes)>20
                                or any(not isinstance(x,str) for x in adds+removes) or set(adds)&set(removes)):_fail('plan_recipe_fields')
                        from .paradnaya_dialogue import Dialogue
                        active=pool[position]
                        expected=Dialogue(None).edit_modifiers(', '.join(effect_scopes),active.get('modifiers',[]))
                        mods=sorted((set(active.get('modifiers',[]))-set(removes))|set(adds))
                        if set(mods)!=set(expected):_fail('plan_recipe_evidence')
                        changed=_priced(catalog,line['code'],pool[position]['quantity'],mods)
                        if collection=='draft':changed=dict(line,**changed)
                        pool[position]=changed;canonical.update(add=adds,remove=removes)
                    if collection=='draft':result.requires_offer=True
                    else:
                        if kind!='remove_item':
                            slot=next(x for x in proposed['dialogue_state']['cart'] if x['line_id']==line['line_id'])
                            slot.update({k:v for k,v in changed.items() if k in {'code','quantity','modifiers','unit_price_rub','volume_ml'}})
                        proposed['cart']=_canonical(catalog,proposed['cart'])
                elif kind=='set_pickup':
                    _shape(op,{'op','text','evidence'},{'text'})
                    phrase=_evidence(text,op['text']);evidence=_evidence(text,op.get('evidence',phrase));effect_scopes=_allow_effect(text,evidence,kind)
                    if not any(normalized(phrase) in normalized(scope) for scope in effect_scopes):_fail('plan_time_evidence')
                    when=pickup_time(phrase)
                    if when is None:_fail('plan_time')
                    if any(x.op=='set_pickup' for x in result.operations):_fail('plan_conflicting_pickup')
                    proposed['requested_pickup_at']=when;canonical['requested_pickup_at']=when
                elif kind=='catalog_question':
                    _shape(op,{'op','topic','text','items'},{'topic','text'})
                    if op['topic'] not in {'desserts','price','composition','other'}:_fail('plan_question_topic')
                    _evidence(text,op['text']);canonical['topic']=op['topic']
                    if op.get('items'):
                        if not isinstance(op['items'],list) or len(op['items'])>20:_fail('plan_items')
                        # Estimates use exact current quotes without purchasing.
                        from .paradnaya_understanding import _item as old_item
                        normalized_items=[]
                        for value in op['items']:
                            if not isinstance(value,dict):_fail('plan_items')
                            value=dict(value)
                            if 'recipe' in value:
                                if 'modifiers' in value:_fail('plan_recipe_fields')
                                value['modifiers']=value.pop('recipe')
                            normalized_items.append(value)
                        question_items.extend(normalized_items)
                        estimates=[old_item(x,text,current,catalog,'question',implicit_evidence=True) for x in normalized_items]
                        canonical['items']=[{'code':x['code'],'quantity':x['quantity'],'recipe':x['modifiers']} for x in estimates]
                elif kind=='checkout_request':
                    _shape(op,{'op','evidence'});evidence=_evidence(text,op.get('evidence',text));effect_scopes=_allow_effect(text,evidence,kind)
                    if not any(re.search(r'\b(?:оформ\w*|отправ\w*)\b',normalized(scope)) for scope in effect_scopes):_fail('plan_checkout_evidence')
                    if checkout:_fail('plan_duplicate_checkout')
                    checkout=True
                elif kind=='cancel_request':
                    _shape(op,{'op','evidence','order_id'});evidence=_evidence(text,op.get('evidence',text));effect_scopes=_allow_effect(text,evidence,kind)
                    if not any(re.search(r'\bотмен\w*\b',normalized(scope)) for scope in effect_scopes):_fail('plan_cancel_evidence')
                    if op.get('order_id') is not None and (type(op['order_id']) is not int or op['order_id']<1):_fail('plan_order_id')
                    if op.get('order_id') is not None:
                        scopes=_source_scopes(text,evidence)
                        if not any(not _negated_original(scope,evidence) and re.search(r'(?<!\d)'+str(op['order_id'])+r'(?!\d)',scope) for scope in scopes):_fail('plan_order_evidence')
                    if cancel:_fail('plan_duplicate_cancel')
                    cancel=True;canonical['order_id']=op.get('order_id')
                result.operations.append(Operation(kind,canonical))
            except (PlanError, StateConflict, TimeRequestError, ValueError, KeyError, TypeError) as error:
                reason=getattr(error,'reason',None)
                if reason is None:reason='plan_time' if isinstance(error,TimeRequestError) else 'plan_invalid_operation'
                result.errors.append(reason)
                result.unresolved.append({'slot':f'operations:{index}','question':_question(reason)})
        if cancel and (checkout or any(x.op not in {'cancel_request','catalog_question'} for x in result.operations)):
            result.errors.append('plan_conflicting_transaction')
        if not result.errors and question_items:
            from .paradnaya_understanding import _items as question_batch
            try:
                verified=question_batch(question_items,text,current,catalog,'question',implicit_evidence=True)
                expected=_recipient_batch(text,catalog)
                if expected is not None:
                    from collections import Counter
                    key=lambda x:(x['code'],x['quantity'],tuple(sorted(x.get('recipe',x.get('modifiers',[])))))
                    if Counter(map(key,verified))!=Counter(map(key,expected)):_fail('plan_recipient_recipe')
            except (ValueError,TypeError,KeyError):
                result.errors.append('plan_question_quantity')
                result.unresolved.append({'slot':'question:items','question':'Уточните количество чашек и добавки для полного расчёта.'})
        if not result.errors:
            from .paradnaya_understanding import _named_quantity
            added=[item for operation in result.operations if operation.op=='add_items' for item in operation.data.get('items',[])]
            if added:
                expected=_recipient_batch(text,catalog)
                if expected is not None:
                    from collections import Counter
                    key=lambda x:(x['code'],x['quantity'],tuple(sorted(x['recipe'])))
                    if Counter(map(key,added))!=Counter(map(key,expected)):_fail('plan_recipient_recipe')
                    if list(map(key,added))!=list(map(key,expected)):_fail('plan_recipient_order')
            ref_codes={x.get('code') for operation in operations if isinstance(operation,dict) and operation.get('op')=='add_items' for x in operation.get('items',[]) if isinstance(x,dict) and x.get('draft_ref')}
            edited_codes={line['code'] for operation in result.operations if operation.op in {'change_quantity','replace_item','modify_recipe','remove_item'} for line in current['dialogue_state']['cart'] if line['line_id']==operation.data.get('target')}
            for code in {x['code'] for x in added}-ref_codes-edited_codes:
                counts=_named_quantity(text,code)
                if counts and sum(x['quantity'] for x in added if x['code']==code)!=sum(counts):
                    result.errors.append('plan_quantity_dropped');result.draft_lines=[]
                    result.unresolved.append({'slot':'quantity:'+code,'question':'Сколько чашек этой позиции добавить всего?'})
        if not result.errors and not result.unresolved and current['dialogue_state']['draft'] and any(x.op=='add_items' or x.data.get('collection')=='draft' for x in result.operations):
            # The model need not repeat old user selections in each turn. The
            # code carries only validated live user draft slots and always
            # shows the complete priced offer before purchasing them.
            from .paradnaya_state import resolve_target
            referenced={x.get('draft_ref') for op in operations if isinstance(op,dict) and op.get('op')=='add_items' for x in op.get('items',[]) if isinstance(x,dict) and x.get('draft_ref')}
            carried=[]
            for slot in proposed['dialogue_state']['draft']:
                if slot['line_id'] in referenced:continue
                if slot.get('source',{}).get('kind')!='customer':_fail('plan_assistant_source')
                resolve_target(proposed,slot['line_id'],'draft')
                carried.append(slot)
            proposed['cart']=_canonical(catalog,proposed['cart']+carried)
            result.requires_offer=True
        _limits(proposed['cart'])
        if checkout and not proposed['cart']:
            result.errors.append('plan_empty_checkout')
            result.unresolved.append({'slot':'cart','question':'Какие напитки добавить перед оформлением?'})
        if checkout and proposed.get('requested_pickup_at'):
            try:
                if datetime.fromisoformat(proposed['requested_pickup_at'])<=datetime.now(timezone.utc):
                    result.errors.append('plan_time');result.unresolved.append({'slot':'pickup','question':'Ранее указанное время уже прошло. К какому времени вас ждать?'})
            except (TypeError,ValueError):result.errors.append('plan_time')
        if result.errors or result.unresolved:
            result.proposed_state=None;result.needs_clarification=True
        else:
            if not proposed['cart']:proposed['notes']=''
            result.proposed_state=sync_cart(proposed,source_turn=result.source_turn)
    except (PlanError,StateConflict,UnicodeError,ValueError,TypeError,KeyError) as error:
        result.errors.append(getattr(error,'reason','plan_contract'))
        result.proposed_state=None;result.needs_clarification=True
        result.draft_lines=[]
    return result


def _categories(catalog):
    try:from .paradnaya_facts_context import browse_categories
    except ImportError:return {}
    try:value=browse_categories(catalog)
    except (ValueError,KeyError,TypeError,AttributeError):return {}
    return value if isinstance(value,dict) else {}


def plan_extras(raw, catalog, categories=None):
    """(browse_category, about_bot, events) of an untrusted plan/intent JSON.

    Both fields are optional and read-only. A missing/null field is None; an
    unknown value or a wrong type is ignored (None) with a closed event code,
    never a plan error: it cannot reject the rest of the plan."""
    events=[]
    if not isinstance(raw,dict):return None,None,events
    browse=raw.get('browse_category');about=raw.get('about_bot')
    if browse is not None:
        known=_categories(catalog) if categories is None else categories
        if not isinstance(browse,str) or browse not in known:
            events.append({'kind':'plan_field_ignored','field':'browse_category',
                           'reason':'type' if not isinstance(browse,str) else 'unknown_value'})
            browse=None
    if about is not None and (not isinstance(about,str) or about not in ABOUT_BOT):
        events.append({'kind':'plan_field_ignored','field':'about_bot',
                       'reason':'type' if not isinstance(about,str) else 'unknown_value'})
        about=None
    return browse,about,events


def apply_plan_extras(target, raw, catalog, categories=None):
    """Set browse_category/about_bot/plan_events on a validated plan or Intent.

    Only fields present in ``raw`` are written: if the caller already stripped them before validation
    and attaches its own values afterwards, nothing is parsed twice and nothing it set is overwritten
    here."""
    browse,about,events=plan_extras(raw,catalog,categories)
    for name,value in (('browse_category',browse),('about_bot',about)):
        if not isinstance(raw,dict) or name not in raw:continue
        try:setattr(target,name,value)
        except AttributeError:pass
    try:
        previous=getattr(target,'plan_events',None)
        setattr(target,'plan_events',(list(previous) if isinstance(previous,list) else [])+events)
    except AttributeError:pass
    return target


def _question(reason):
    if reason in {'plan_target','plan_ambiguous_target','plan_deleted_target'}:return 'Какую именно позицию изменить?'
    if reason=='plan_cups_limit':return 'Через бот за один раз можно заказать до 40 напитков. Сколько чашек приготовить?'
    if 'quantity' in reason:return 'Сколько чашек этой позиции приготовить?'
    if reason=='plan_time':return 'К какому будущему времени подготовить напитки?'
    if 'recipe' in reason or reason=='plan_catalog':return 'Уточните напиток и добавки для этой позиции.'
    return 'Уточните эту часть заказа; остальные обсуждаемые позиции сохраняются.'


def trace_record(plan, *, revision_after=None, status='rejected', effects=()):
    """Closed free-text-free structure for the private diagnostic journal."""
    return {'version':PLAN_VERSION,'generation':plan.generation,
            'revision_before':plan.base_revision,
            'revision_after':plan.base_revision if revision_after is None else revision_after,
            'status':status,'operations':[dict(op=x.op,**{k:v for k,v in x.data.items()
                if k in {'target','items','with','quantity','add','remove'}}) for x in plan.operations],
            'errors':list(dict.fromkeys(plan.errors))[:20],'effects':list(effects)[:20]}
