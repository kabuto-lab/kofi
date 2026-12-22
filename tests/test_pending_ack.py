"""Adapter ACK bridge; fake HTTP and isolated real store, no provider."""
import tempfile,unittest
from pathlib import Path
from core.orders import OrderStore
from core.telegram import Adapter,TelegramError
ROOT=Path(__file__).resolve().parents[1]
class Operator:
 understanding='llm'
 def __init__(self,path):self.store=OrderStore(path,staff_ids=[]);self.long=False
 def handle(self,customer,text):
  state=self.store.propose_pending_action(customer,'offer_add',{'items':[{'code':'D05','quantity':1,'modifiers':[]}]},prepared_receipt={'turn_id':self.current_turn_id})
  self.action=state['dialogue_state']['pending_action']['id']
  return {'text':('x'*6000 if self.long else 'Добавить латте?'),'mode':'paradnaya','photo_ids':[],'_pending_action_id':self.action,'trace':{}}
class HTTP:
 def __init__(self):self.calls=[];self.fail_at=None
 def request(self,method,params,files=None):
  self.calls.append(method)
  if method=='getMe':return {'id':1234567890,'is_bot':True,'username':'example_coffee_bot'}
  if method=='getWebhookInfo':return {'url':''}
  if method=='sendMessage' and self.fail_at==self.calls.count('sendMessage'):raise TelegramError(method,uncertain=True)
  return {'message_id':len(self.calls)}
class PendingAck(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.op=Operator(Path(self.tmp.name)/'state.sqlite');self.http=HTTP();self.adapter=Adapter(self.op,self.http,Path(self.tmp.name)/'journal.sqlite',ROOT);self.adapter.startup();self.customer='telegram:1234567890:111'
 def tearDown(self):self.adapter.journal.close();self.op.store.close();self.tmp.cleanup()
 def send(self):return self.adapter.process({'update_id':1,'message':{'message_id':1,'chat':{'id':111,'type':'private'},'from':{'id':111,'is_bot':False},'text':'Латте'}})
 def pending(self):return self.op.store.get_session(self.customer)['dialogue_state']['pending_action']
 def test_ack_after_known_delivery_and_nonce_not_logged(self):
  self.assertEqual(self.send(),'sent');self.assertTrue(self.pending()['delivered_ack']);self.assertTrue(self.adapter.journal.audit.read(111)[0]['state_after']['structural']['pending']['delivered']);self.assertEqual(self.op.current_turn_id,1);self.assertNotIn(self.op.action,str(self.adapter.journal.audit.read(111)));calls=len(self.http.calls);self.assertEqual(self.send(),'duplicate');self.assertEqual(len(self.http.calls),calls)
 def test_unknown_text_never_acks(self):
  self.http.fail_at=1;self.assertEqual(self.send(),'uncertain');self.assertIsNone(self.pending()['delivered_ack'])
 def test_partial_text_never_acks_complete_proposal(self):
  self.op.long=True;self.http.fail_at=2;self.assertEqual(self.send(),'uncertain');self.assertIsNone(self.pending()['delivered_ack'])
if __name__=='__main__':unittest.main()
