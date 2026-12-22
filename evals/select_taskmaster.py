"""Reproduce public coffee-pattern selection; no production data."""
import argparse,json,re
from pathlib import Path
RULES={'request_then_clarify':r'.','recipe_customization':r'\b(?:milk|syrup|sugar|cream)\b','choice_correction':r'\b(?:instead|actually|change)\b','quantity_request':r'\b(?:two|three|four)\b','order_recap':r'anything else|is that|confirm','time_or_pickup':r'\b(?:minutes|hour|pick up)\b'}
def select(data):
 coffee=sorted([c for c in data if c['instruction_id'].startswith('coffee-ordering')],key=lambda c:c['conversation_id']);result={}
 for name,pattern in RULES.items():
  matches=[]
  for c in coffee:
   utterances=c['utterances'];texts=[u['text'] for u in utterances if (name!='quantity_request' or u['speaker']=='USER') and (name!='order_recap' or u['speaker']=='ASSISTANT')]
   if name=='request_then_clarify':ok=len(utterances)>=12
   else:ok=bool(re.search(pattern,' '.join(texts),re.I))
   if ok:matches.append(c['conversation_id'])
  result[name]=matches[:3]
 return result
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('source_json');a=p.parse_args();print(json.dumps(select(json.loads(Path(a.source_json).read_text(encoding='utf-8'))),indent=2))
