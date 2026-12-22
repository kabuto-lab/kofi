"""Actual KOFE Adapter/Operator runner, no Telegram/model network.

This evaluates execution/validation given authored model proposals. It does NOT measure real
language understanding;
"""
import copy,json,os,re,sys,tempfile
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
class FixtureModel:
 def __init__(self):self.value={};self.calls=0
 def complete(self,messages):self.calls+=1;return copy.deepcopy(self.value)
class FakeHTTP:
 def __init__(self,error_class):self.calls=[];self.fail=None;self.error_class=error_class
 def request(self,method,params,files=None):
  if method not in {'getMe','getWebhookInfo','sendMessage','sendPhoto','answerCallbackQuery'}:raise AssertionError('Network/polling is forbidden in eval')
  self.calls.append({'method':method,'params':copy.deepcopy(params)})
  if method=='getMe':return {'id':1234567890,'is_bot':True,'username':'example_coffee_bot'}
  if method=='getWebhookInfo':return {'url':''}
  if self.fail=='photo_400' and method=='sendPhoto':self.fail=None;raise self.error_class(method,400)
  if self.fail=='text_timeout' and method=='sendMessage':self.fail=None;raise self.error_class(method,uncertain=True)
  return {'message_id':len(self.calls)}

def canonical_cart(lines):
 return sorted([{'code':x['code'],'quantity':x['quantity'],'recipe':sorted(x.get('modifiers',x.get('recipe',[])))} for x in lines],key=lambda x:(x['code'],x['recipe'],x['quantity']))

def materialize(value,state):
 if isinstance(value,str) and value.startswith('@cart:'):
  number=int(value.split(':',1)[1]);data=state.get('dialogue_state',{});lines=data.get('cart',[])
  if not 1<=number<=len(lines):return 'L999999'
  return lines[number-1]['line_id']
 if isinstance(value,str) and value.startswith('@draft:'):
  number=int(value.split(':',1)[1]);lines=state.get('dialogue_state',{}).get('draft',[])
  return lines[number-1]['line_id'] if 1<=number<=len(lines) else 'L999999'
 if isinstance(value,dict):return {k:materialize(v,state) for k,v in value.items()}
 if isinstance(value,list):return [materialize(x,state) for x in value]
 return value

def proposal(step,state,mode):
 if mode=='legacy':return copy.deepcopy(step['legacy'])
 raw={'plan_version':1,'reply':step['legacy'].get('reply','Хорошо.'),'operations':materialize(step.get('operations',[]),state),'unresolved':copy.deepcopy(step.get('unresolved',[]))}
 if step.get('plan_photo_codes'):raw['photo_codes']=step['plan_photo_codes']
 if step['legacy'].get('act') in {'decline','challenge','smalltalk'} and all(x.get('op')=='catalog_question' for x in raw['operations']):raw['speech_act']=step['legacy']['act']
 raw.update(step.get('scope_override',{}));return raw

def snapshot(op,customer):
 s=op.store.get_session(customer);data=s.get('dialogue_state',{});pending=data.get('pending_action') or {}
 draft=data.get('draft')
 if draft is None:draft=(s.get('selection_draft') or {}).get('items',[])
 orders=op.store.list_orders(customer)
 return {'cart':canonical_cart(s['cart']),'total_rub':op.total(s['cart']),'pickup':bool(s.get('requested_pickup_at')),'pickup_at':s.get('requested_pickup_at'),'orders':[o['status'] for o in orders],'order_totals':[o['total_rub'] for o in orders],'draft_codes':sorted(x['code'] for x in draft),'pending':s.get('last_action'),'structural_available':bool(data),'pending_record':{**{k:pending.get(k) for k in ['kind','revision','generation']},'delivered':bool(pending.get('delivered_ack'))},'generation':data.get('generation',s.get('conversation_generation',0)),'revision':data.get('revision'),'cart_revision':s.get('version'),'database_order_count':op.store.db.execute('SELECT count(*) FROM cafe_orders').fetchone()[0]}

def check_expected(actual,expected,*,step,reply='',photos=None):
 errors=[]
 count=actual.get('database_order_count_total',actual.get('database_order_count'))
 if count is not None and 'orders' in expected and count!=len(expected['orders']):errors.append({'field':'database_order_count_total','expected':len(expected['orders']),'actual':count})
 for key,value in expected.items():
  if key=='cart':value=canonical_cart(value)
  if key=='draft_codes':value=sorted(value)
  if actual.get(key)!=value:errors.append({'field':key,'expected':value,'actual':actual.get(key)})
 if 'pending' in expected and actual.get('structural_available'):
  wanted={'quote':'checkout_quote','offer_add':'offer_add','cancel_quote':'cancel_quote'}.get(expected['pending'],expected['pending']);record=actual.get('pending_record',{})
  if record.get('kind')!=wanted:errors.append({'field':'pending_record.kind','expected':wanted,'actual':record.get('kind')})
  if record.get('revision')!=actual.get('cart_revision'):errors.append({'field':'pending_record.revision','expected':actual.get('cart_revision'),'actual':record.get('revision')})
  if record.get('generation')!=actual.get('generation'):errors.append({'field':'pending_record.generation'})
  if step.get('status','sent')=='sent' and not record.get('delivered'):errors.append({'field':'pending_record.delivered','expected':True})
 if step.get('expected_reply_contains') and step['expected_reply_contains'].replace(' ','') not in re.sub(r'\s+','',reply):errors.append({'field':'reply_contains','expected':step['expected_reply_contains']})
 if step.get('expected_photo') and step['expected_photo'] not in (photos or []):errors.append({'field':'photo','expected':step['expected_photo']})
 if actual.get('pickup_at'):
  when=datetime.fromisoformat(actual['pickup_at']);minutes=(when-datetime.now(timezone.utc)).total_seconds()/60
  if not 14<=minutes<=14*24*60:errors.append({'field':'pickup_window','minutes':minutes})
 return errors

def run_case(case,*,source=None,mode='plan',retain_dir=None):
 source=Path(source or ROOT).resolve();sys.path.insert(0,str(source))
 from core.paradnaya import Operator
 from core.telegram import Adapter,TelegramError
 import core.paradnaya as loaded_operator
 if not Path(loaded_operator.__file__).resolve().is_relative_to(source):raise RuntimeError('Core source already imported from another root; run source comparisons in separate processes')
 model=FixtureModel();http=FakeHTTP(TelegramError);reports=[];audits=[];customer='telegram:1234567890:900000031';chat=900000031
 manager=tempfile.TemporaryDirectory(prefix='kofe-eval-') if retain_dir is None else None
 base=Path(manager.name) if manager else Path(retain_dir)/case['id']
 if not manager and base.exists() and any(base.iterdir()):raise FileExistsError('Retained evaluation directory is not empty; choose a fresh run directory')
 base.mkdir(parents=True,exist_ok=True)
 op=None;testop=None;adapter=None
 env={'KOFE_UNDERSTANDING':'llm','KOFE_EXPECTED_BOT_ID':'1234567890','KOFE_EXPECTED_BOT_USERNAME':'example_coffee_bot','KOFE_STAFF_IDS':''}
 try:
  with patch.dict(os.environ,env):
   op=Operator(source/'data/paradnaya.json',base/'state.sqlite',llm=model,staff_ids=[]);testop=Operator(source/'data/paradnaya.json',base/'sandbox.sqlite',llm=model,staff_ids=[]);adapter=Adapter(op,http,base/'telegram.sqlite3',source,test_operator=testop);adapter.startup();previous_update=None
   def snap():
    active=adapter.modes.operator(chat);x=snapshot(active,customer);x['mode']=adapter.modes.mode(chat);x['live_cart']=canonical_cart(op.store.get_session(customer)['cart']);x['database_order_count_total']=op.store.db.execute('SELECT count(*) FROM cafe_orders').fetchone()[0]+testop.store.db.execute('SELECT count(*) FROM cafe_orders').fetchone()[0];return x
   for index,step in enumerate(case['steps'],1):
    if step.get('restart_before'):
     adapter.journal.close();op.close();testop.close();op=Operator(source/'data/paradnaya.json',base/'state.sqlite',llm=model,staff_ids=[]);testop=Operator(source/'data/paradnaya.json',base/'sandbox.sqlite',llm=model,staff_ids=[]);adapter=Adapter(op,http,base/'telegram.sqlite3',source,test_operator=testop);adapter.startup()
    before=snap();state=adapter.modes.operator(chat).store.get_session(customer);model.value=proposal(step,state,mode);http.fail=step.get('transport');call_start=len(http.calls)
    update={'update_id':index,'message':{'message_id':index,'chat':{'id':chat,'type':'private'},'from':{'id':chat,'is_bot':False},'text':step['text']}}
    if step.get('replay_previous'):update=copy.deepcopy(previous_update)
    if step.get('callback_data'):
     update={'update_id':index,'callback_query':{'id':'eval-callback-'+str(index),'data':step['callback_data'],'from':{'id':chat,'is_bot':False},'message':{'message_id':index-1,'chat':{'id':chat,'type':'private'},'from':{'id':1234567890,'is_bot':True}}}}
    if step.get('foreign_callback'):
     key=op.store.get_session(customer).get('quote_key') or 'invalid'
     update={'update_id':index,'callback_query':{'id':'foreign-eval','data':'m:o:p:confirm:'+key,'from':{'id':chat+1,'is_bot':False},'message':{'message_id':index-1,'chat':{'id':chat+1,'type':'private'},'from':{'id':1234567890,'is_bot':True}}}}
    status=adapter.process(update);after=snap();expected_status=step.get('status','sent')
    errors=[] if status==expected_status else [{'field':'delivery_status','expected':expected_status,'actual':status}]
    text='\n'.join(x['params'].get('text','') for x in http.calls[call_start:] if x['method']=='sendMessage');photos=[]
    try:
     records=adapter.journal.audit.read(chat,1) if status!='duplicate' else []
     receipt=records[-1] if records and records[-1].get('update_id')==update['update_id'] else {}
     photos=(receipt.get('intended') or {}).get('photo_ids',[])
     if receipt:audits.append(receipt)
    except (ValueError,KeyError):receipt={}
    errors+=check_expected(after,step['expected'],step=step,reply=text,photos=photos)
    if not expected_status=='duplicate' and step.get('expected_photo') and 'sendPhoto' not in [x['method'] for x in http.calls[call_start:]]:errors.append({'field':'photo_send_attempt'})
    reports.append({'turn':index,'input':step['text'],'before':before,'after':after,'status':status,'expected':step['expected'],'expected_status':expected_status,'errors':errors,'trace':(receipt.get('intended') or {}).get('trace',{}),'reply':text})
    previous_update=update
   checks=[x[0] for x in op.store.db.execute('PRAGMA quick_check')];assert checks==['ok']
 except Exception as error:
  reports.append({'exception':type(error).__name__,'error':str(error)[:200],'errors':[{'field':'runner_exception','type':type(error).__name__}]})
 finally:
  if adapter:adapter.journal.close()
  if op:op.close()
  if testop:testop.close()
  if manager:manager.cleanup()
 return {'id':case['id'],'family':case['family'],'split':case['split'],'mode':mode,'layer':'scripted_provider_real_Operator_Adapter_temporary_SQLite','passed':all(not x['errors'] for x in reports) and len(reports)==len(case['steps']),'turns':reports,'audits':audits,'model_calls':model.calls,'real_model_calls':0,'actual_telegram_sends':0,'journal':str(base/'telegram.sqlite3') if retain_dir else None}
