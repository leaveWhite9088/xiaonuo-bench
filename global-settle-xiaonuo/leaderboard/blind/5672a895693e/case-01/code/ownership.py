"""Occurrence is immutable. Liability follows the latest known assumption, not a clean cutoff."""
from collections import defaultdict
import json
from core import put, version, require, route, D, FUTURE
from ledger import move
from db import check_stage_fault


def liable(c,o,at,known=FUTURE):
    row = c.execute("""SELECT data FROM versions WHERE kind='assumption' AND id=?
                       AND effective>? AND effective<=? AND known<=?
                       ORDER BY effective DESC,known DESC LIMIT 1""",
                    (o['store_id'],o['ordered_at'],at,known)).fetchone()
    if not row:
        return o
    target = json.loads(row[0])
    return dict(o,merchant=target['new_merchant_id'],agent=target['agent'])


@route('stores/{}/transfer','transfer_id')
def transfer(c,p,store):
    mode = p['transfer_mode']
    require(mode in ('CLEAN_CUTOFF','ASSUME_LIABILITIES'))
    at,known,new = p['effective_from'],p['recorded_at'],p['new_merchant_id']
    s = version(c,'org',store,at,known)
    m = version(c,'org',new,at,known)
    require(s.get('node_type')=='STORE' and m.get('node_type')=='MERCHANT',404,'NO_ORG')
    require(m.get('country')==s.get('country'),409,'COUNTRY_MISMATCH')
    put(c,'org',store,dict(s,parent_id=new,effective_from=at,recorded_at=known))
    if mode=='ASSUME_LIABILITIES':
        rows = c.execute("""SELECT data FROM orders WHERE stage='PENDING'
                          AND json_extract(data,'$.store_id')=?
                          AND json_extract(data,'$.ordered_at')<?""",(store,at)).fetchall()
        for row in rows:
            o = json.loads(row[0])
            source = liable(c,o,at,known)
            mapping = {source['merchant']:new,source['agent']:m['parent_id']}
            amounts = defaultdict(lambda:D(0))
            for entity,value in c.execute("""SELECT entity,amount FROM journal
                                            WHERE reference=? AND bucket='pending_balance'""",(o['order_id'],)):
                amounts[entity] += D(value)
            for old,target in mapping.items():
                if old!=target:
                    move(c,old,o['currency'],'pending_balance',-amounts[old],known,o['order_id'])
                    move(c,target,o['currency'],'pending_balance',amounts[old],known,o['order_id'])
        check_stage_fault('FAIL_MID_TRANSFER')
        put(c,'assumption',store,dict(p,agent=m['parent_id']))
    return dict(store_id=store,transfer_id=p['transfer_id'],new_merchant_id=new,transfer_mode=mode)
