"""Dev-only stateful and metamorphic execution checks (never real models)."""
import copy,tempfile,traceback,os
from pathlib import Path
from unittest.mock import patch
from .runner import FixtureModel,run_case,canonical_cart,ROOT

def run_generative(*,examples=20,source=None):
 os.environ.setdefault('HYPOTHESIS_STORAGE_DIRECTORY',str(ROOT/'evals/out/hypothesis-storage'))
 from hypothesis import given,settings,strategies as st,HealthCheck
 from hypothesis.stateful import RuleBasedStateMachine,rule,invariant,precondition,run_state_machine_as_test
 source_root=Path(source or ROOT).resolve()
 from core.paradnaya import Operator
 report={'layer':'generated scripted-model inputs; actual Operator/tempSQLite; no provider NLU claim','real_model_calls':0,'actual_telegram_sends':0,'max_examples':examples,'stateful_step_count':10,'passed':False}
 class CartMachine(RuleBasedStateMachine):
  def __init__(self):
   super().__init__();self.tmp=tempfile.TemporaryDirectory(prefix='kofe-stateful-eval-');self.model=FixtureModel();self.op=Operator(source_root/'data/paradnaya.json',Path(self.tmp.name)/'state.sqlite',llm=self.model,staff_ids=[]);self.op.understanding='llm';self.customer='eval-stateful';self.expected={}
  def send(self,text,ops):self.model.value={'plan_version':1,'reply':'Хорошо.','operations':ops,'unresolved':[]};self.op.handle(self.customer,text)
  @rule(q=st.integers(min_value=1,max_value=5),code=st.sampled_from(['D05','D10']))
  def add(self,q,code):
   name={'D05':'латте','D10':'какао'}[code];evidence=f'{q} {name}';self.send('Добавьте '+evidence,[{'op':'add_items','items':[{'code':code,'quantity':q,'recipe':[],'evidence':evidence}]}])
   if self.expected.get(code,0)+q<=20 and sum(self.expected.values())+q<=40:self.expected[code]=self.expected.get(code,0)+q
  @precondition(lambda self:bool(self.expected))
  @rule(q=st.integers(min_value=1,max_value=12))
  def quantity(self,q):
   s=self.op.store.get_session(self.customer);slot=s['dialogue_state']['cart'][0];name={'D05':'латте','D10':'какао'}[slot['code']];text=f'Сделайте {q} {name}';self.send(text,[{'op':'change_quantity','target':slot['line_id'],'quantity':q,'evidence':text}]);self.expected[slot['code']]=q
  @precondition(lambda self:bool(self.expected))
  @rule()
  def remove(self):
   s=self.op.store.get_session(self.customer);slot=s['dialogue_state']['cart'][0];name={'D05':'латте','D10':'какао'}[slot['code']];text='Уберите '+name;self.send(text,[{'op':'remove_item','target':slot['line_id'],'evidence':text}]);self.expected.pop(slot['code'])
  @rule()
  def question_cannot_purchase(self):
   self.send('А сколько стоит латте?',[{'op':'add_items','items':[{'code':'D05','quantity':1,'recipe':[],'evidence':'латте'}]}])
  @rule()
  def invalid_model_confirm_cannot_register(self):self.send('Я пока не подтверждаю',[{'op':'confirm'}])
  @rule()
  def clear(self):self.op.handle(self.customer,'/clear');self.expected={}
  @invariant()
  def exact_cart_and_no_order(self):
   s=self.op.store.get_session(self.customer);actual={x['code']:x['quantity'] for x in s['cart']};assert actual==self.expected,{'expected':self.expected,'actual':actual};assert self.op.store.list_orders(self.customer)==[]
   expected_total=self.expected.get('D05',0)*310+self.expected.get('D10',0)*290;assert self.op.total(s['cart'])==expected_total
  def teardown(self):self.op.close();self.tmp.cleanup()
 cfg=settings(max_examples=examples,stateful_step_count=10,derandomize=True,database=None,deadline=None,suppress_health_check=[HealthCheck.too_slow])
 try:
  run_state_machine_as_test(CartMachine,settings=cfg)
  @settings(max_examples=examples,derandomize=True,database=None,deadline=None,suppress_health_check=[HealthCheck.too_slow])
  @given(q1=st.integers(1,5),q2=st.integers(1,5),reverse=st.booleans(),polite=st.sampled_from(['','Пожалуйста, ','Здравствуйте! ']))
  def equivalence(q1,q2,reverse,polite):
   first=f'{q1} латте';second=f'{q2} какао';clause=(second+' и '+first) if reverse else (first+' и '+second)
   texts=['Добавьте '+first+' и '+second,polite+'Добавьте '+clause+', а десерты есть?']
   for n,text in enumerate(texts):
    exp={'cart':[{'code':'D05','quantity':q1,'recipe':[]},{'code':'D10','quantity':q2,'recipe':[]}],'total_rub':310*q1+290*q2,'orders':[]}
    fixture={'id':'generated-'+str(n),'family':'generated','split':'generated','steps':[{'text':text,'operations':[{'op':'add_items','items':[{'code':'D05','quantity':q1,'recipe':[],'evidence':first},{'code':'D10','quantity':q2,'recipe':[],'evidence':second}]}],'legacy':{'act':'unclear','reply':'Десертов в меню нет.'},'expected':exp}]}
    actual=run_case(fixture,source=source_root,mode='plan');assert actual['passed'],actual
  equivalence();report.update(passed=True,stateful_passed=True,metamorphic_passed=True)
 except Exception as error:report.update(error_type=type(error).__name__,failure=traceback.format_exc()[-12000:])
 return report
