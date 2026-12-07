import tempfile
from pathlib import Path
import unittest
from core.paradnaya import Operator

ROOT=Path(__file__).resolve().parents[1]
class NoModelExpected:
    def complete(self,messages):
        raise AssertionError('Order status must come from the owned journal, not a model')

class StatusQuestions(unittest.TestCase):
    def test_examples_status_question_reads_actual_owned_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            op=Operator(ROOT/'data/paradnaya.json',Path(tmp)/'state.sqlite',llm=NoModelExpected(),staff_ids=[900])
            try:
                customer='telegram:9061642584:111'
                op.handle_callback(customer,'p:add:D04')
                op.handle_callback(customer,'p:checkout')
                key=op.store.get_session(customer)['quote_key']
                op.handle_callback(customer,'p:confirm:'+key)
                oid=op.store.list_orders(customer)[0]['id']
                self.assertIn('Ожидает подтверждения',op.handle(customer,'Я уже рядом. Как там заказ?')['text'])
                op.handle_callback('telegram:9061642584:900',f'p:staff:{oid}:accepted')
                op.handle_callback('telegram:9061642584:900',f'p:staff:{oid}:ready')
                self.assertIn('Готов к выдаче',op.handle(customer,'Он уже готов?')['text'])
                self.assertNotIn(f'№{oid}',op.handle('telegram:9061642584:222','Где мой заказ?')['text'])
            finally:op.close()

if __name__=='__main__':unittest.main()
