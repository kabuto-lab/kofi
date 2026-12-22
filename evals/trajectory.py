"""Sanitized KOFE trace -> AgentEvals tool-call trajectory (stdlib only).

Proposed operations and executed effects have distinct namespaces. A proposed
operation is never labelled as executed. Money and state are judged separately.
"""
import json
from collections import Counter
ALLOWED_OPS={'add_items','change_quantity','replace_item','modify_recipe','remove_item','set_pickup','catalog_question','checkout_request','cancel_request','draft_items','stage_draft','resolve_draft','clear','reset'}
ALLOWED_FIELDS={'op','target','items','quantity','add','remove','topic','code','recipe','with'}
ITEM_FIELDS={'code','quantity','recipe','modifiers'}
def _item(x):
 return {k:x[k] for k in ITEM_FIELDS if k in x and isinstance(x[k],(str,int,list)) and not isinstance(x[k],bool)}
def operation_args(op):
 d={}
 for k in ALLOWED_FIELDS:
  if k not in op or k=='op':continue
  if k=='with':d[k]=_item(op[k]) if isinstance(op[k],dict) else {}
  elif k=='items':d[k]=[_item(x) for x in op[k] if isinstance(x,dict)] if isinstance(op[k],list) else []
  elif k in {'add','remove','recipe'}:d[k]=[str(x) for x in op[k]] if isinstance(op[k],list) else []
  elif isinstance(op[k],(str,int)) and not isinstance(op[k],bool):d[k]=op[k]
 return d

def trace_operations(record):
 intended=record.get('intended') or {}
 trace=intended.get('trace') or record.get('trace') or {}
 plan=trace.get('plan') or {}
 return [x for x in plan.get('operations',[]) if isinstance(x,dict) and x.get('op') in ALLOWED_OPS]

def to_trajectory(records,*,layer='executed'):
 messages=[]
 for index,record in enumerate(records):
  trace=(record.get('intended') or {}).get('trace') or record.get('trace') or {}
  plan=trace.get('plan') or {}
  if layer=='proposed':
   calls=[('propose:'+x['op'],operation_args(x)) for x in trace_operations(record)]
  elif layer=='executed':
   effects=plan.get('effects') if isinstance(plan.get('effects'),list) else trace.get('effects',[])
   calls=[('effect:'+x,{}) for x in effects if isinstance(x,str) and len(x)<=80]
  else:raise ValueError('unknown evaluation layer')
  if not calls:continue
  messages.append({'role':'assistant','tool_calls':[{'id':f'{index}:{n}','type':'function','function':{'name':name,'arguments':json.dumps(args,ensure_ascii=False,sort_keys=True)}} for n,(name,args) in enumerate(calls)]})
 return messages

def deterministic_effect_match(actual,expected,*,ordered=True):
 def calls(rows):return [(x['function']['name'],x['function']['arguments']) for row in rows for x in row.get('tool_calls',[])]
 a,b=calls(actual),calls(expected)
 return a==b if ordered else Counter(a)==Counter(b)

def agent_match(actual,expected,*,ordered=True):
 # Import only in dev evaluation. Production unittest never requires AgentEvals.
 from agentevals.trajectory.match import create_trajectory_match_evaluator
 f=create_trajectory_match_evaluator(trajectory_match_mode='strict' if ordered else 'unordered',tool_args_match_mode='exact')
 return f(outputs=actual,reference_outputs=expected)


def state_effect_trajectory(turns,*,reference=False):
 """Normalize observed state deltas (or independently authored expectations).

This is not a trace of model proposals. IDs/tokens are intentionally absent.
Expected values never come from actual snapshots. Only authored fields are
compared; omitted fields are not silently declared covered.
"""
 previous={'cart':[],'total_rub':0,'orders':[],'pickup':False,'draft_codes':[]}
 messages=[]
 for index,turn in enumerate(turns):
  expectation=turn['expected'];after=expectation if reference else turn['after']
  before=previous if reference else turn['before'];calls=[]
  for field in ['cart','total_rub','orders','pickup','draft_codes']:
   if field not in expectation:continue
   value=after.get(field);old=before.get(field)
   if field=='draft_codes':value=sorted(value or []);old=sorted(old or [])
   if field=='cart':
    value=sorted(value,key=lambda x:(x['code'],x.get('recipe',[]),x['quantity']));old=sorted(old or [],key=lambda x:(x['code'],x.get('recipe',[]),x['quantity']))
   if value!=old:calls.append(('state_effect:'+field,{'value':value}))
  if 'pending' in expectation:calls.append(('state_effect:pending_observed',{'kind':after.get('pending')}))
  if turn.get('expected_status','sent')!='sent':calls.append(('state_effect:delivery',{'status':turn.get('expected_status') if reference else turn['status']}))
  if calls:messages.append({'role':'assistant','tool_calls':[{'id':f'state:{index}:{n}','type':'function','function':{'name':name,'arguments':json.dumps(args,ensure_ascii=False,sort_keys=True)}} for n,(name,args) in enumerate(calls)]})
  previous={**previous,**expectation}
 return messages
