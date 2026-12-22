"""Bounded diagnostics for retired semantic vetoes, with no business writes."""
import copy

ERROR_MECHANISM = {
    'plan_no_choice':'plan_scoped_veto','plan_injection':'plan_scoped_veto',
    'plan_code_evidence':'code_reference_proof','plan_quantity_evidence':'quantity_proof',
    'plan_recipe_evidence':'recipe_proof','plan_remove_evidence':'remove_replace_proof',
    'plan_ambiguous_target':'plan_target','plan_recipient_recipe':'plan_item_recipient',
    'plan_recipient_order':'plan_item_recipient','plan_recipient_ambiguous':'plan_item_recipient',
    'plan_recipient_count':'plan_item_recipient','plan_quantity_dropped':'plan_validate_semantics',
    'plan_question_quantity':'plan_validate_semantics','plan_time_evidence':'time_parser',
    'plan_time':'time_parser','plan_checkout_evidence':'plan_validate_semantics',
    'plan_cancel_evidence':'plan_validate_semantics','plan_order_evidence':'plan_validate_semantics',
    'plan_photos_target':'photo_lexer',
}
INTENT_REASONS = frozenset({'photo_target_mismatch','draft_not_choice','draft_veto','draft_quantity',
    'pickup_action_evidence','replace_evidence','guests_number','action_evidence',
    'item_not_referred','quantity_evidence','modifier_evidence','ordinal_recipe_count',
    'quantity_dropped_from_evidence','recipe_group_mismatch','recipe_scope_ambiguous',
    'remove_scope_evidence','replacement_quantity_changed_without_evidence'})


def projection():
    return {'schema_version':1,'mode':'observe','would_block':[],'fact_errors':[],
            'reply_edits':[],'would_block_count':0,'truncated':False}


def event(trace, mechanism, reason, operation_index=None, effect_kind=None, blocked_by_fact=False):
    guard=trace.setdefault('semantic_guard',projection())
    value={'mechanism_id':mechanism,'reason':reason,'operation_index':operation_index,
           'effect_kind':effect_kind,'blocked_by_fact':bool(blocked_by_fact)}
    if value in guard['would_block']: return
    guard['would_block_count']+=1
    if len(guard['would_block'])<50: guard['would_block'].append(value)
    else: guard['truncated']=True


def legacy_diagnostics(raw,text,state,catalog,result,trace):
    """Run the old pure validator on a copy; diagnostics can never veto."""
    from .paradnaya_understanding import parse_and_validate
    guard=trace.setdefault('semantic_guard',projection())
    # Errors originate only from closed factual codes, never exception text.
    guard['fact_errors']=list(dict.fromkeys(result.errors))[:20]
    candidate=copy.deepcopy(raw)
    if isinstance(candidate,dict) and 'plan_version' not in candidate:
        if candidate.get('act')=='cancel_booking' and 'booking_id' in candidate:
            candidate.pop('booking_id');guard['legacy_schema_skipped']=guard.get('legacy_schema_skipped',0)+1
        if isinstance(candidate.get('time'),dict) and 'value' in candidate['time']:
            candidate['time'].pop('value');guard['legacy_schema_skipped']=guard.get('legacy_schema_skipped',0)+1
    if isinstance(candidate,dict) and 'plan_version' in candidate:
        # New typed time has no exact the earlier representation. Its schema rejection is not evidence that an
        # old semantic guard would block the meaning.
        ops=candidate.get('operations')
        if not isinstance(ops,list): return
        legacy_ops=[]
        for operation in ops:
            if not isinstance(operation,dict): legacy_ops.append(operation);continue
            if operation.get('op')=='accept_pending' or (operation.get('op')=='set_pickup' and 'time' in operation):
                guard['legacy_schema_skipped']=guard.get('legacy_schema_skipped',0)+1
                continue
            legacy_ops.append(operation)
        candidate['operations']=legacy_ops
    try: old=parse_and_validate(candidate,text,copy.deepcopy(state),catalog)
    except Exception:
        # An observer failure is diagnostic, never a new service failure.
        guard['observer_error']='legacy_validation_failed';return
    for reason in old.errors:
        if reason in ERROR_MECHANISM:
            event(trace,ERROR_MECHANISM[reason],reason,blocked_by_fact=bool(result.errors))
        elif reason.startswith('proposal:') and reason[9:] in INTENT_REASONS:
            event(trace,'intent_semantics',reason[9:],blocked_by_fact=bool(result.errors))
    if old.veto in {'question','negation','challenge','complaint','hesitation','feedback','vague','injection'}:
        event(trace,'speech_classifier',old.veto,blocked_by_fact=bool(result.errors))
    # These are pure draft transformations, not an execution of the old
    # router. Known canonical appends are deliberately excluded.
    from .paradnaya_executor import _clean_reply,_facts_guard
    from types import SimpleNamespace
    draft=raw.get('reply','') if isinstance(raw,dict) else ''
    if not isinstance(draft,str):draft=''
    cleaned=_clean_reply(draft)
    if cleaned!=draft.strip():event(trace,'reply_clean','legacy_reply_changed',blocked_by_fact=bool(result.errors))
    if _facts_guard(SimpleNamespace(catalog=catalog),text,cleaned)!=cleaned:
        event(trace,'reply_facts','legacy_reply_changed',blocked_by_fact=bool(result.errors))
