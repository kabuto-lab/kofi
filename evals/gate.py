"""Run actual execution/state gates plus the installed AgentEvals evaluator."""
import argparse,hashlib,importlib.metadata,json,os,sys,time
from pathlib import Path
from .runner import run_case,ROOT
from .trajectory import to_trajectory,state_effect_trajectory,agent_match
HERE=Path(__file__).resolve().parent

def cases(splits=('tune','dev','test')):
 manifest=json.loads((HERE/'data/manifest.json').read_text(encoding='utf-8'))
 rows=[]
 for split in splits:
  path=HERE/'data'/f'{split}.json'
  if hashlib.sha256(path.read_bytes()).hexdigest()!=manifest['files'][path.name]:raise ValueError('Frozen dataset drift')
  rows+=json.loads(path.read_text(encoding='utf-8'))['cases']
 return rows

def main(argv=None):
 p=argparse.ArgumentParser();p.add_argument('--source',default=str(ROOT));p.add_argument('--mode',choices=['plan','legacy'],default='plan');p.add_argument('--split',choices=['tune','dev','test','all'],default='all');p.add_argument('--out',default=str(HERE/'out/gate.json'));p.add_argument('--retain-journals');p.add_argument('--ids',nargs='*');p.add_argument('--limit',type=int);p.add_argument('--no-generative',action='store_true');a=p.parse_args(argv)
 if Path(a.out).exists():raise FileExistsError('Evaluation output exists; choose a new immutable artifact path')
 os.environ['LANGSMITH_TRACING']='false';os.environ['LANGCHAIN_TRACING_V2']='false';os.environ['PYTHONDONTWRITEBYTECODE']='1'
 version=importlib.metadata.version('agentevals') # required dev gate: no SKIP/PASS if missing
 selected=cases(['tune','dev','test'] if a.split=='all' else [a.split])
 if a.ids:selected=[x for x in selected if x['id'] in a.ids]
 if a.limit:selected=selected[:a.limit]
 if not selected:raise ValueError('No selected cases')
 source_root=Path(a.source).resolve();before_hashes={x.relative_to(source_root).as_posix():hashlib.sha256(x.read_bytes()).hexdigest() for x in (source_root/'core').glob('*.py')}
 start=time.monotonic();reports=[]
 negative_a=[{'role':'assistant','tool_calls':[{'function':{'name':'effect:quote_prepare','arguments':'{}'}}]},{'role':'assistant','tool_calls':[{'function':{'name':'effect:order_create','arguments':'{}'}}]}]
 negative_b=list(reversed(negative_a))
 controls={'wrong_order_rejected':agent_match(negative_a,negative_b,ordered=True)['score'] is False,'unordered_independent_match_executes':agent_match(negative_a,negative_b,ordered=False)['score'] is True,'unexpected_action_rejected':agent_match(negative_a,[],ordered=True)['score'] is False}
 if not all(controls.values()):raise AssertionError('AgentEvals negative control failed')
 for c in selected:
  retain=a.retain_journals if (c['id'].startswith('mandatory-') or c['id'] in {'checkout_cancel-01','photo_rejection-01','restart_before_ack-01','duplicate_update-01'}) else None
  r=run_case(c,source=a.source,mode=a.mode,retain_dir=retain)
  if all('before' in t for t in r['turns']):
   actual=state_effect_trajectory(r['turns']);expected=state_effect_trajectory(r['turns'],reference=True);score=agent_match(actual,expected,ordered=True)
   # Unordered matching is executed for independent effects within a plan too.
   unordered=agent_match(actual,expected,ordered=False)
   r['agentevals']={'strict':score,'unordered':unordered,'namespace':'state_effect: observed before/after; never model proposals','passed':score['score'] is True and unordered['score'] is True}
   r['proposed_trajectory']=to_trajectory(r['audits'],layer='proposed');r['executed_trace_trajectory']=to_trajectory(r['audits'],layer='executed')
  else:r['agentevals']={'passed':False,'reason':'runner exception'}
  r['passed']=r['passed'] and r['agentevals']['passed'];reports.append(r)
 generative=None
 if a.mode=='plan' and a.split=='all' and not a.limit and not a.ids and not a.no_generative:
  from .generative import run_generative
  generative=run_generative(source=a.source)
 after_hashes={x.relative_to(source_root).as_posix():hashlib.sha256(x.read_bytes()).hexdigest() for x in (source_root/'core').glob('*.py')}
 output={'schema':'kofe-eval-gate/v1','source':str(Path(a.source).resolve()),'mode':a.mode,'layer':'scripted provider + real Operator/Adapter + temporary SQLite','real_model_calls':0,'actual_telegram_sends':0,'agentevals_version':version,'cases':len(reports),'passed':sum(x['passed'] for x in reports),'failed':sum(not x['passed'] for x in reports),'seconds':round(time.monotonic()-start,3),'generative':generative,'agentevals_negative_controls':controls,'full_gate':a.mode=='plan' and a.split=='all' and not a.ids and not a.limit and generative is not None,'source_hashes_before':before_hashes,'source_hashes_after':after_hashes,'source_unchanged_during_run':before_hashes==after_hashes,'dataset_sha256':hashlib.sha256((HERE/'data/manifest.json').read_bytes()).hexdigest(),'limitations':['This does not measure real-model language understanding.','Proposed operations and observed state effects are separate.','Expected snapshots are authored, not generated from actual results.','An omitted assertion field is not covered; no live Telegram delivery test.'],'results':reports}
 out=Path(a.out);out.parent.mkdir(parents=True,exist_ok=True);out.write_text(json.dumps(output,ensure_ascii=False,indent=2),encoding='utf-8');print(json.dumps({k:v for k,v in output.items() if k not in ['results','limitations','source_hashes_before','source_hashes_after']},ensure_ascii=False))
 return 0 if not output['failed'] and (generative is None or generative['passed']) and before_hashes==after_hashes else 1
if __name__=='__main__':raise SystemExit(main())
