import tempfile
from pathlib import Path
import unittest
from core.paradnaya import Operator

ROOT=Path(__file__).resolve().parents[1]
class NoModelExpected:
    def complete(self,messages):raise AssertionError('A simple drink photo must work without the model')

class CopyTests(unittest.TestCase):
    def test_requested_cappuccino_and_generic_coffee_photo_use_menu_asset_plain_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            op=Operator(ROOT/'data/paradnaya.json',Path(tmp)/'state.sqlite',llm=NoModelExpected())
            try:
                for query in ['Покажи фото капучино','Хочу фото капучино','Пришли фото кофе']:
                    result=op.handle('customer',query)
                    self.assertEqual(result['photo_ids'],['D04'])
                    self.assertIn('Вот фото',result['text'])
                    self.assertNotRegex(result['text'].lower(),r'демо|сгенер|касса|не подключ')
                    self.assertEqual(op.store.get_session('customer')['cart'],[])
            finally:op.close()

    def test_quote_and_registered_order_avoid_demo_and_cash_register_disclaimers(self):
        with tempfile.TemporaryDirectory() as tmp:
            op=Operator(ROOT/'data/paradnaya.json',Path(tmp)/'state.sqlite',llm=False)
            try:
                op.handle_callback('customer','p:add:D04')
                quote=op.handle_callback('customer','p:checkout')
                self.assertIn('Итого: 280 ₽',quote['text'])
                self.assertNotRegex(quote['text'].lower(),r'демо|касса|не подключ')
                key=op.store.get_session('customer')['quote_key']
                order=op.handle_callback('customer','p:confirm:'+key)
                self.assertIn('зарегистрирован',order['text'])
                self.assertIn('Ожидает подтверждения',order['text'])
                self.assertNotRegex(order['text'].lower(),r'демо|касса|не подключ')
            finally:op.close()

if __name__=='__main__':unittest.main()
