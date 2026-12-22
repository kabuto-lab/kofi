"""Configure only the approved bot public profile, never message customers."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core.telegram import TelegramHTTP

class ProfileHTTP(TelegramHTTP):
    METHODS={'getMe','getMyName','getMyDescription','getMyShortDescription','getMyCommands',
             'setMyName','setMyDescription','setMyShortDescription','setMyCommands'}

def main():
    import os
    parser=argparse.ArgumentParser();parser.add_argument('--out',required=True);parser.add_argument('--restore-report');args=parser.parse_args()
    transport=ProfileHTTP(os.environ.get('KOFE_TELEGRAM_TOKEN'))
    me=transport.request('getMe',{})
    assert me.get('id')==1234567890 and me.get('username')=='example_coffee_bot' and me.get('is_bot') is True
    specs=[('Name','name','Парадная · кофе навынос'),
           ('Description','description','Меню, фото напитков и заказ навынос в кофейне «Парадная». Санкт-Петербург, наб. канала Грибоедова, 106. После оформления заказ ожидает подтверждения кофейней.'),
           ('ShortDescription','short_description','Парадная: меню, выбор напитков и заказы навынос. Грибоедова, 106, Санкт-Петербург.'),
           ('Commands','commands',[{'command':'start','description':'Начать разговор'},{'command':'menu','description':'Меню и фотографии'},
                                    {'command':'cart','description':'Ваша корзина'},{'command':'checkout','description':'Оформить заказ'},
                                    {'command':'orders','description':'Ваши заказы и статус'},
                                    {'command':'book_table','description':'Заявка на столик'},{'command':'bookings','description':'Ваши заявки на столик'},
                                    {'command':'cancel','description':'Отмена заказа в первые 5 минут'},{'command':'cancel_booking','description':'Отмена заявки на столик'},
                                    {'command':'hide_ai','description':'Стиль общения: Скрыть ИИ'},
                                    {'command':'id','description':'Ваш Telegram ID'}])]
    if args.restore_report:
        previous=json.loads(Path(args.restore_report).read_text(encoding='utf-8'))
        assert previous.get('bot_id')==1234567890
        specs=[(suffix,field,previous['before'][field]) for suffix,field,_ in specs]
    report={'bot_id':1234567890,'username':'example_coffee_bot','technical_telegram_sends':0,'before':{},'after':{},'changed':[],'status':'checking'}
    try:
        for suffix,field,target in specs:
            raw=transport.request('getMy'+suffix,{})
            value=raw if suffix=='Commands' else raw[field]
            report['before'][field]=value
            if value!=target:
                report['status']='updating_'+field
                Path(args.out).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
                assert transport.request('setMy'+suffix,{field:target}) is True
                report['changed'].append(field)
            raw=transport.request('getMy'+suffix,{})
            actual=raw if suffix=='Commands' else raw[field]
            assert actual==target
            report['after'][field]=actual
        report['status']='verified'
    except Exception as error:
        report['status']='needs_readback';report['error_type']=type(error).__name__
    Path(args.out).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k not in {'before','after'}},ensure_ascii=False))
    return 0 if report['status']=='verified' else 1

if __name__=='__main__':raise SystemExit(main())
