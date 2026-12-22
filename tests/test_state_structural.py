"""Durable slot/pending safety with temporary SQLite; no model/network."""
import copy,json,tempfile,unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
from core.orders import OrderStore,OrderConflict
from core.paradnaya_state import (StateConflict,ensure_state,begin_turn,sync_cart,shown,
 resolve_target,stage_draft,record_discussed,add_unresolved,repair_prompt,propose,
 ack_delivered,consume,invalidate_on,public_snapshot)
NOW='2026-12-08T15:00:00+00:00'
def later(seconds):return (datetime.fromisoformat(NOW)+timedelta(seconds=seconds)).isoformat()
def line(code='D05',quantity=1,mods=None,price=310):return {'code':code,'quantity':quantity,'modifiers':mods or [],'unit_price_rub':price,'volume_ml':350}
def session():return {'cart':[],'history':[],'version':0,'notes':'','requested_pickup_at':None}
class PureStateTests(unittest.TestCase):
 def test_old_session_lazy_adapter_preserves_shape_and_userdraft(self):
  old=session();old['cart']=[line()];old['selection_draft']={'generation':0,'items':[line('D01',price=170)]};before=copy.deepcopy(old)
  s=ensure_state(old,now=NOW);self.assertEqual(old,before);self.assertEqual(s['cart'],old['cart']);self.assertEqual(s['dialogue_state']['cart'][0]['line_id'],'L1');self.assertEqual(s['dialogue_state']['draft'][0]['source']['kind'],'customer')
 def test_legacy_generation_mismatch_does_not_import_draft(self):
  s=session();s['selection_draft']={'generation':9,'items':[line()]};self.assertEqual(ensure_state(s)['dialogue_state']['draft'],[])
 def test_turn_counter_persists_beyond_bounded_text_history(self):
  s=session()
  for n in range(25):s,t=begin_turn(s);s['history']=[]
  self.assertEqual(t,'T0:25');s,t=begin_turn(s,7654);self.assertEqual(t,'7654')
 def test_cart_quantity_edit_preserves_stable_id_and_other_recipe(self):
  s=session();s['cart']=[line(mods=['syrup:coconut'],price=340),line(mods=['syrup:caramel'],price=340)];s=sync_cart(s,'first');ids=[x['line_id'] for x in s['dialogue_state']['cart']]
  s['cart'][0]['quantity']=2;s=sync_cart(s,'second');self.assertEqual([x['line_id'] for x in s['dialogue_state']['cart']],ids);self.assertEqual(s['dialogue_state']['cart'][0]['source']['turn_id'],'second')
 def test_ordinal_requires_recorded_shown_order_not_array_guess(self):
  s=session();s['cart']=[line(),line('D10',price=290)];s=sync_cart(s)
  with self.assertRaises(StateConflict):resolve_target(s,2)
  ids=[x['line_id'] for x in s['dialogue_state']['cart']];s=shown(s,list(reversed(ids)));self.assertEqual(resolve_target(s,1)['code'],'D10');self.assertEqual(resolve_target(s,ids[0])['code'],'D05')
 def test_singular_reference_is_ambiguous_with_multiple_shown_lines(self):
  s=session();s['cart']=[line(),line('D10',price=290)];s=shown(sync_cart(s))
  with self.assertRaises(StateConflict):resolve_target(s,'вместо этого')
  s=shown(s,[s['dialogue_state']['cart'][0]['line_id']]);self.assertEqual(resolve_target(s,'this')['code'],'D05')
 def test_invalid_deleted_or_non_scalar_target_rejected(self):
  for value in ['L999',[],{'id':'L1'},True,0]:
   with self.subTest(value=value):
    with self.assertRaises(StateConflict):resolve_target(session(),value)
 def test_userdraft_survives_multiple_clarifications_and_has_no_cart(self):
  s=stage_draft(session(),[line()],source_turn='1',now=NOW);first=s['dialogue_state']['draft'][0]['line_id'];s=stage_draft(s,[line('D10',price=290)],source_turn='2',now=NOW)
  self.assertEqual(s['cart'],[]);self.assertEqual(len(s['dialogue_state']['draft']),2);self.assertEqual(s['dialogue_state']['draft'][0]['line_id'],first);self.assertIsNone(s['dialogue_state']['pending_action'])
 def test_old_quantity_can_only_be_replaced_not_implicit_summed(self):
  s=stage_draft(session(),[line(quantity=2)],now=NOW);s=stage_draft(s,[line(quantity=3)],now=NOW);self.assertEqual(s['dialogue_state']['draft'][0]['quantity'],3)
 def test_expired_draft_reference_is_not_consumable_choice(self):
  s=stage_draft(session(),[line()],now=NOW);lid=s['dialogue_state']['draft'][0]['line_id']
  with self.assertRaisesRegex(StateConflict,'expired'):resolve_target(s,lid,collection='draft',now=later(86401))
 def test_assistant_recommendations_have_separate_collection(self):
  s=record_discussed(session(),[line()],source_turn='assistant7',now=NOW);self.assertEqual(s['dialogue_state']['draft'],[]);self.assertEqual(s['cart'],[]);self.assertEqual(s['dialogue_state']['discussed'][0]['source']['kind'],'assistant')
 def test_invalid_second_draft_line_does_not_modify_original(self):
  s=session()
  with self.assertRaises(StateConflict):stage_draft(s,[line(),line(quantity=0)],now=NOW)
  self.assertNotIn('dialogue_state',s);self.assertEqual(s['cart'],[])
 def test_second_same_clarification_has_composition_and_options(self):
  s=stage_draft(session(),[line()],now=NOW);s=add_unresolved(s,'line:L1.code','Какой напиток?');self.assertEqual(repair_prompt(s),'Какой напиток?')
  s=add_unresolved(s,'line:L1.code','Какой напиток?');reply=repair_prompt(s);self.assertIn('D05 × 1',reply);self.assertIn('Убрать эту позицию',reply);self.assertEqual(s['dialogue_state']['unresolved'][0]['attempts'],2)
 def test_generation_boundary_invalidates_all_nonexecuting_context_keeps_cart_orders(self):
  s=session();s['cart']=[line()];s['last_order_id']=88;s=sync_cart(s);s=stage_draft(s,[line('D10',price=290)],now=NOW);s=record_discussed(s,[line()],now=NOW);s=propose(s,'offer_add',{'items':[line()]},now=NOW)
  for reason in ['start','reset','refusal','whole_order_refusal','mode_change']:
   t=invalidate_on(s,reason);self.assertEqual(t['conversation_generation'],1);self.assertEqual(t['last_order_id'],88);self.assertEqual(t['cart'],s['cart']);self.assertEqual(t['dialogue_state']['draft'],[]);self.assertIsNone(t['dialogue_state']['pending_action'])
 def test_challenge_only_revokes_pending_not_draft(self):
  s=stage_draft(session(),[line()],now=NOW);s=propose(s,'offer_add',{'items':[line()]},now=NOW);s=invalidate_on(s,'challenge');self.assertEqual(len(s['dialogue_state']['draft']),1);self.assertIsNone(s['dialogue_state']['pending_action'])
 def test_prepared_ack_consumed_lifecycle_and_duplicate_denied(self):
  s=propose(session(),'offer_add',{'items':[line()]},now=NOW,action_id='action-one');before=copy.deepcopy(s)
  with self.assertRaisesRegex(StateConflict,'not_delivered'):consume(s,'action-one',now=NOW)
  self.assertEqual(s,before);s=ack_delivered(s,'action-one',{'message_id':7},now=NOW);s,a=consume(s,'action-one',now=NOW);self.assertEqual(a['kind'],'offer_add');self.assertIsNone(s['dialogue_state']['pending_action'])
  with self.assertRaises(StateConflict):consume(s,'action-one',now=NOW)
  with self.assertRaises(StateConflict):propose(s,'offer_add',{},action_id='action-one',now=NOW)
 def test_wrong_ack_stale_revision_generation_expiry(self):
  s=propose(session(),'checkout_quote',{'quote_key':'hidden'},now=NOW,ttl=20);key=s['dialogue_state']['pending_action']['id']
  for receipt in [{},{'message_id':0},{'message_id':True}]:
   with self.assertRaises(StateConflict):ack_delivered(s,key,receipt,now=NOW)
  with self.assertRaises(StateConflict):ack_delivered(s,'wrong',{'message_id':1},now=NOW)
  s=ack_delivered(s,key,{'message_id':1},now=NOW)
  with self.assertRaisesRegex(StateConflict,'expired'):consume(s,key,now=later(20))
  t=copy.deepcopy(s);t['version']=1
  with self.assertRaisesRegex(StateConflict,'revision'):consume(t,key,now=NOW)
  t=copy.deepcopy(s);t['conversation_generation']=1
  with self.assertRaises(StateConflict):consume(t,key,now=NOW)
 def test_truthy_non_receipt_is_not_delivery_ack(self):
  for fake in [True,{'text':'pretend'},{'message_id':True},{'message_id':0}]:
   s=propose(session(),'offer_add',{'items':[line()]},now=NOW);a=s['dialogue_state']['pending_action'];a['delivered_ack']=fake
   with self.subTest(fake=fake):
    with self.assertRaisesRegex(StateConflict,'not_delivered'):consume(s,a['id'],now=NOW)
 def test_public_snapshot_never_contains_pending_tokens_or_notes(self):
  s=stage_draft(session(),[line()],now=NOW);s=propose(s,'checkout_quote',{'quote_key':'SECRET-CALLBACK','notes':'PRIVATE'},action_id='HIDDEN-ACTION',now=NOW)
  value=json.dumps(public_snapshot(s));self.assertNotIn('SECRET',value);self.assertNotIn('PRIVATE',value);self.assertNotIn('HIDDEN',value);self.assertIn('checkout_quote',value)
class StoreStateTests(unittest.TestCase):
 def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'state.sqlite';self.store=OrderStore(self.path)
 def tearDown(self):self.store.close();self.tmp.cleanup()
 def quote(self,c='a'):
  s=self.store.get_session(c);s['cart']=[line()];s=self.store.save_session(c,s,expected_version=0);key=self.store.prepare_confirmation(c,s['version'],s['cart'],310);return s,key
 def structural_quote(self,c='a',ack=True):
  s,key=self.quote(c);s=self.store.propose_pending_action(c,'checkout_quote',{'quote_key':key},now=NOW)
  action=s['dialogue_state']['pending_action']['id']
  if ack:self.store.ack_pending_delivery(c,action,{'update_id':5,'message_ids':[6,7]},now=NOW)
  return s,key,action
 def test_structural_cas_rejects_stale_metadata_writer(self):
  s=self.store.get_session('a');s=ensure_state(s);s=self.store.save_session('a',s,expected_version=0,expected_dialogue_revision=0);stale=copy.deepcopy(s)
  newer=add_unresolved(s,'choice','Какой кофе?');self.store.save_session('a',newer,expected_version=0,expected_dialogue_revision=0)
  with self.assertRaises(OrderConflict):self.store.save_session('a',stale,expected_version=0,expected_dialogue_revision=0)
 def test_quote_without_ack_cannot_register_after_reopen(self):
  s,key,action=self.structural_quote(ack=False);self.store.close();self.store=OrderStore(self.path)
  with patch.object(OrderStore,'_now',return_value=NOW):
   with self.assertRaisesRegex(StateConflict,'not_delivered'):self.store.create_order('a',key,s['version'],s['cart'],310)
  self.assertEqual(self.store.list_orders('a'),[]);self.assertIsNotNone(self.store.get_session('a')['quote_key'])
 def test_known_ack_order_and_pending_consumption_are_one_transaction(self):
  s,key,action=self.structural_quote()
  with patch.object(OrderStore,'_now',return_value=NOW):o=self.store.create_order('a',key,s['version'],s['cart'],310)
  self.assertEqual(o['status'],'pending');after=self.store.get_session('a');self.assertIsNone(after['dialogue_state']['pending_action']);self.assertEqual(after['dialogue_state']['cart'],[])
  self.store.close();self.store=OrderStore(self.path)
  again=self.store.create_order('a',key,s['version'],s['cart'],310);self.assertEqual(again['id'],o['id']);self.assertEqual(len(self.store.list_orders('a')),1)
 def test_foreign_action_cannot_ack_or_consume(self):
  s,key,action=self.structural_quote()
  with self.assertRaises(StateConflict):self.store.ack_pending_delivery('b',action,{'message_ids':[8]},now=NOW)
  with self.assertRaises(StateConflict):self.store.consume_pending_action('b',action,now=NOW)
 def test_offer_cart_commit_and_time_are_atomic(self):
  payload={'items':[{'code':'D05','quantity':2,'modifiers':[]}],'requested_pickup_at':later(3600)}
  s=self.store.propose_pending_action('a','offer_add',payload,now=NOW);key=s['dialogue_state']['pending_action']['id'];self.store.ack_pending_delivery('a',key,{'message_ids':[12]},now=NOW)
  before=self.store.get_session('a')
  with self.assertRaises(OrderConflict):self.store.consume_pending_offer('a',key,[line(quantity=1)],now=NOW)
  self.assertEqual(self.store.get_session('a'),before)
  saved=self.store.consume_pending_offer('a',key,[line(quantity=2)],pickup=later(3600),expected_version=0,now=NOW)
  self.assertEqual(saved['dialogue_state']['draft'],[]);self.assertEqual(saved['dialogue_state']['unresolved'],[]);self.assertEqual(saved['cart'][0]['quantity'],2);self.assertEqual(saved['version'],1);self.assertEqual(saved['requested_pickup_at'],later(3600));self.assertIsNone(saved['dialogue_state']['pending_action'])
  with self.assertRaises(StateConflict):self.store.consume_pending_offer('a',key,[line(quantity=2)],now=NOW)
 def test_quote_invalidator_revokes_structural_record_as_well(self):
  s,key,action=self.structural_quote();self.store.invalidate_confirmation('a');after=self.store.get_session('a');self.assertIsNone(after['quote_key']);self.assertIsNone(after['dialogue_state']['pending_action'])
 def test_json_roundtrip_keeps_stable_slots_and_pending(self):
  s=stage_draft(self.store.get_session('a'),[line()],source_turn='7',now=NOW);self.store.save_session('a',s,expected_version=0);s=self.store.propose_pending_action('a','offer_add',{'items':[line()]},now=NOW)
  self.store.close();self.store=OrderStore(self.path);after=self.store.get_session('a');self.assertEqual(after['dialogue_state'],s['dialogue_state']);self.assertEqual(after['selection_draft'],s['selection_draft'])
 def test_booking_and_cancel_structural_ack_required(self):
  with patch.object(OrderStore,'_now',return_value=NOW):key=self.store.prepare_booking('a',2,later(7200))
  s=self.store.propose_pending_action('a','booking_quote',{'booking_key':key},now=NOW);action=s['dialogue_state']['pending_action']['id']
  with patch.object(OrderStore,'_now',return_value=NOW):
   with self.assertRaises(StateConflict):self.store.create_booking('a',key)
  self.store.ack_pending_delivery('a',action,{'message_ids':[9]},now=NOW)
  with patch.object(OrderStore,'_now',return_value=NOW):booking=self.store.create_booking('a',key);cancel=self.store.prepare_booking_cancel('a',booking['id'])
  s=self.store.propose_pending_action('a','cancel_booking_quote',{'cancel_booking_key':cancel},now=NOW);action=s['dialogue_state']['pending_action']['id']
  with patch.object(OrderStore,'_now',return_value=NOW):
   with self.assertRaises(StateConflict):self.store.confirm_booking_cancel('a',cancel)
  self.store.ack_pending_delivery('a',action,{'message_ids':[10]},now=NOW)
  with patch.object(OrderStore,'_now',return_value=NOW):self.assertEqual(self.store.confirm_booking_cancel('a',cancel)['status'],'cancelled')
 def test_plan_and_quote_commit_with_final_revision_and_pending(self):
  s=ensure_state(self.store.get_session('a'));s['cart']=[line(quantity=2)];s['requested_pickup_at']=later(3600)
  with patch.object(OrderStore,'_now',return_value=NOW):saved,key=self.store.save_plan_with_quote('a',s,0,0)
  self.assertEqual(saved['version'],1);self.assertEqual(saved['quote_key'],key);pending=saved['dialogue_state']['pending_action'];self.assertEqual(pending['revision'],1);self.assertEqual(pending['payload']['quote_key'],key);self.assertIsNone(pending['delivered_ack'])
  self.store.ack_pending_delivery('a',pending['id'],{'message_ids':[10]},now=NOW)
  with patch.object(OrderStore,'_now',return_value=NOW):order=self.store.create_order('a',key,1,saved['cart'],620)
  self.assertEqual(order['total_rub'],620)
 def test_quote_write_failure_rolls_back_whole_plan(self):
  before=self.store.get_session('a');s=ensure_state(before);s['cart']=[line()]
  self.store.db.execute("CREATE TRIGGER reject_quote BEFORE UPDATE OF quote_key ON order_sessions WHEN NEW.quote_key IS NOT NULL BEGIN SELECT RAISE(ABORT,'test quote failure'); END")
  import sqlite3
  with patch.object(OrderStore,'_now',return_value=NOW):
   with self.assertRaises(sqlite3.IntegrityError):self.store.save_plan_with_quote('a',s,0,0)
  self.assertEqual(self.store.get_session('a'),before);self.assertEqual(self.store.list_orders('a'),[])
 def test_stale_plan_quote_never_overwrites_current_cart(self):
  stale=ensure_state(self.store.get_session('a'));current=copy.deepcopy(stale);current['cart']=[line('D10',price=290)];self.store.save_session('a',current,expected_version=0);stale['cart']=[line()]
  with patch.object(OrderStore,'_now',return_value=NOW):
   with self.assertRaises(OrderConflict):self.store.save_plan_with_quote('a',stale,0,0)
  self.assertEqual(self.store.get_session('a')['cart'][0]['code'],'D10');self.assertIsNone(self.store.get_session('a')['quote_key'])
 def test_no_schema_replacement_old_sql_readers_keep_columns(self):
  s,key,action=self.structural_quote();columns=[x[1] for x in self.store.db.execute('PRAGMA table_info(order_sessions)')];self.assertEqual(columns,['customer_id','state','version','quote_key','quote']);self.assertEqual(self.store.db.execute('PRAGMA quick_check').fetchone()[0],'ok')
if __name__=='__main__':unittest.main()
