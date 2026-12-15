"""Immutable order entries and account movements share one transaction."""
from kernel import *
from uuid import uuid4

PARTIES = ('merchant','platform','agent','rider','tax','customer_cash')
FIELDS = ('merchant_net','platform_net','agent_net','rider_net','tax_amount','customer_paid')
POOLS = ('pending_balance','settled_balance','frozen_balance','debt_balance','withdrawn_total','pending_withdrawal')
schema.extend([
    'CREATE TABLE IF NOT EXISTS movement(entity TEXT,ccy TEXT,seen TEXT,pool TEXT,value TEXT,ref TEXT)',
    'CREATE INDEX IF NOT EXISTS account ON movement(entity,ccy,seen)',
    'CREATE TABLE IF NOT EXISTS ledger(oid TEXT,seen TEXT,data TEXT)',
    'CREATE INDEX IF NOT EXISTS by_order ON ledger(oid,seen)'
])


def move(tx,entity,ccy,seen,pool,value,ref):
    if entity and value:
        tx.execute('INSERT INTO movement VALUES(?,?,?,?,?,?)',(entity,ccy,seen,pool,str(value),ref))


def funds(tx,key,ccy,seen=END):
    totals = dict.fromkeys(POOLS,Decimal(0))
    for pool,value in tx.execute('SELECT pool,value FROM movement WHERE entity=? AND ccy=? AND seen<=?',(key,ccy,seen)):
        totals[pool] += num(value)
    liquid = totals['settled_balance']-totals['pending_withdrawal']-totals['withdrawn_total']
    totals['debt_balance'] = max(0,-liquid)
    totals['settled_balance'] = max(0,totals['settled_balance'])
    totals['available_balance'] = max(0,liquid-totals['frozen_balance'])
    return totals


@api('accounts/{}/balance',read=True)
def balance(tx,p,key):
    guard(tx,key)
    ccy = p['currency']
    d = digits(tx,ccy)
    values = funds(tx,key,ccy,p.get('as_of',END))
    return dict(entity_id=key,currency=ccy,as_of=p.get('as_of'),**{k:cash(v,d) for k,v in values.items()})


def entries(tx,key,seen=END):
    return [json.loads(data) for data, in tx.execute('SELECT data FROM ledger WHERE oid=? AND seen<=? ORDER BY rowid',(key,seen))]


def net(rows):
    return [sum((num(e[k+'_delta']) for e in rows),Decimal(0)) for k in PARTIES]


def split(values,d):
    return dict(zip(FIELDS,[cash(v,d) for v in values]))


def book(tx,o,kind,values,when,seen):
    d = o['d']
    amounts = [rnd(x,d) for x in values]
    ensure(sum(amounts[:5])==amounts[5],500,'UNBALANCED')
    o = liable(o,when)
    country = o.get('country') or lookup(tx,'node',o['merchant']).get('country','')
    period = open_month(tx,country,when,seen)
    e = dict(country=country,entry_id=uuid4().hex,order_id=o['id'],entry_type=kind,period=period,currency=o['ccy'],
             occurred_at=when,recorded_at=seen,explanation=kind,merchant_id=o['merchant'],agent_id=o['agent'],rider_id=o['rider'])
    e['store_id'] = o.get('input',{}).get('store_id')
    e.update({k+'_delta':cash(v,d) for k,v in zip(PARTIES,amounts)})
    tx.execute('INSERT INTO ledger VALUES(?,?,?)',(o['id'],seen,encode(e)))
    pool = 'settled_balance' if o.get('released') else 'pending_balance'
    for key in ('merchant','agent','rider'):
        move(tx,o[key],o['ccy'],seen,pool,num(e[key+'_delta']),o['id'])
    return split(amounts,d)


@api('settlements/release','release_id')
def release(tx,p):
    count = 0
    for o in records(tx,'order'):
        if p.get('merchant_id') and (liable(o,p['release_until'])['merchant']!=p['merchant_id'] or o['ccy']!=p['currency']):
            continue
        if o['country']!=p.get('country',o['country']) or o.get('released') or o.get('due',END)>p['release_until']:
            continue
        seen = p['recorded_at']
        for e in entries(tx,o['id']):
            if e['entry_type']=='DISPUTE_PENALTY':
                continue
            for k in ('merchant','agent','rider'):
                value = num(e[k+'_delta'])
                owner = liable(o,p['release_until'])[k]
                move(tx,owner,o['ccy'],seen,'pending_balance',-value,o['id'])
                move(tx,owner,o['ccy'],seen,'settled_balance',value,o['id'])
        o['released'] = seen
        save(tx,'order',o['id'],o)
        count += 1
    return dict(release_id=p['release_id'],released_orders_count=count)


def open_month(tx,country,when,seen):
    month = when[:7]
    if get(tx,'closed',country+month):
        month = max(month,seen[:7])
        while get(tx,'closed',country+month):
            y,m = map(int,month.split('-'))
            month = f'{y+int(m==12):04d}-{1+m%12:02d}'
    return month


def liable(o,when):
    result = o
    for assignment in o.get('assignments',[]):
        if assignment['at']<=when:
            result = dict(o,merchant=assignment['merchant'],agent=assignment['agent'])
    return result


@api('stores/{}/transfer','transfer_id')
def transfer(tx,p,store):
    at,seen = p['effective_from'],p['recorded_at']
    node = lookup(tx,'node',store,at)
    merchant = p['new_merchant_id']
    buyer = lookup(tx,'node',merchant,at)
    ensure(node.get('node_type')=='STORE' and buyer.get('node_type')=='MERCHANT',404)
    mode = p['transfer_mode']
    ensure(mode in ('ASSUME_LIABILITIES','CLEAN_CUTOFF'))
    remember(tx,'node',store,dict(node,parent_id=merchant,effective_from=at,recorded_at=seen))
    if mode=='ASSUME_LIABILITIES':
        for o in records(tx,'order'):
            if o['input']['store_id']!=store or o['input']['ordered_at']>=at:
                continue
            prior = liable(o,at)
            new = dict(at=at,merchant=merchant,agent=buyer['parent_id'])
            if not o.get('released'):
                for e in entries(tx,o['id']):
                    if e['entry_type']=='DISPUTE_PENALTY':
                        continue
                    for k in ('merchant','agent'):
                        v = num(e[k+'_delta'])
                        if prior[k]!=new[k]:
                            move(tx,prior[k],o['ccy'],max(at,seen),'pending_balance',-v,o['id'])
                            move(tx,new[k],o['ccy'],max(at,seen),'pending_balance',v,o['id'])
            o.setdefault('assignments',[]).append(new)
            save(tx,'order',o['id'],o)
    return dict(p,store_id=store)
