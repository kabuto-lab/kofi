"""Two bounded synthetic model calls; never connects to Telegram or production state."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core.paradnaya import Operator
from core.provider import Provider

class BudgetProvider:
    def __init__(self, provider, budget):
        self.provider=provider;self.budget=budget;self.spent_bound=0.0;self.calls=[]
    def complete(self,messages):
        # Every BPE token uses at least one UTF-8 byte; additional protocol reserve.
        maximum=(sum(len(x['content'].encode('utf-8')) for x in messages)+2048)*10/1_000_000+950*30/1_000_000
        if self.spent_bound+maximum>self.budget:raise RuntimeError('Smoke budget would be exceeded')
        self.spent_bound+=maximum
        try:
            reply=self.provider.complete(messages)
        except Exception:
            self.calls.append({'outcome':'unknown','reserved_upper_usd':maximum})
            raise
        usage=self.provider.usage_records[-1] if self.provider.usage_records else {}
        cost=usage.get('cost_usd')
        if isinstance(cost,(int,float)) and 0<=cost<=maximum:
            self.spent_bound-=maximum-cost
            bound=cost
        else:bound=maximum
        self.calls.append({'outcome':'success','reported_usage':usage,'upper_usd':bound})
        return reply


def main():
    p=argparse.ArgumentParser();p.add_argument('--paid',action='store_true');p.add_argument('--budget',type=float,default=.50);p.add_argument('--out',required=True);a=p.parse_args()
    if not a.paid or not 0<a.budget<=.50:raise SystemExit('Explicit paid flag and budget up to USD0.50 required')
    provider=Provider.from_env()
    if provider is None or 'openrouter.ai' not in provider.url:raise SystemExit('Configured bounded OpenRouter provider required')
    bounded=BudgetProvider(provider,a.budget);checks={};report={'budget_usd':a.budget,'technical_telegram_sends':0,'production_state_used':False}
    try:
        with tempfile.TemporaryDirectory(prefix='paradnaya-smoke-') as tmp:
            op=Operator(Path(__file__).resolve().parents[1]/'data/paradnaya.json',Path(tmp)/'smoke.sqlite',llm=bounded)
            try:
                customer='synthetic:model-smoke'
                answer=op.handle(customer,'Чем отличаются латте и капучино, какие у них объёмы и цены? Покажи фото латте.')
                checks['consultation_real_model']=answer['mode']=='paradnaya_llm'
                checks['photo_D05']=answer['photo_ids']==['D05']
                checks['no_cart_from_consultation']=op.store.get_session(customer)['cart']==[]
                checks['prices_volumes_grounded']=all(x in answer['text'] for x in ['310','280','350','300'])
                basket=op.handle(customer,'Добавь два капучино на овсяном напитке и один латте с дополнительным сиропом солёная карамель.')
                state=op.store.get_session(customer)
                checks['two_lines']=len(state['cart'])==2
                checks['total_1020']=op.total(state['cart'])==1020
                checks['exact_modifiers']={(x['code'],x['quantity'],tuple(x['modifiers'])) for x in state['cart']}=={('D04',2,('oat_milk',)),('D05',1,('syrup:salted_caramel',))}
                quote=op.handle_callback(customer,'p:checkout')
                key=op.store.get_session(customer)['quote_key']
                op.handle_callback(customer,'p:confirm:'+str(key));op.handle_callback(customer,'p:confirm:'+str(key))
                orders=op.store.list_orders(customer)
                checks['one_pending_order']=len(orders)==1 and orders[0]['status']=='pending' and orders[0]['pickup_at'] is None
                report['synthetic_consultation']=answer['text'];report['synthetic_cart']=basket['text']
            finally:op.close()
    except Exception as error:
        report['error_type']=type(error).__name__
    report.update(checks=checks,calls=bounded.calls,generation_calls=len(bounded.calls),cost_upper_usd=bounded.spent_bound,
                  passed=len(checks)==8 and all(checks.values()) and len(bounded.calls)==2)
    Path(a.out).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if not k.startswith('synthetic_')},ensure_ascii=False))
    raise SystemExit(0 if report['passed'] else 1)

if __name__=='__main__':main()
