"""Post-settlement operations and loss allocation."""
from journal import *
from pricing import distribute


def completed(tx,key):
    o = get(tx,'order',key,True)
    ensure(o['status']=='COMPLETED',409)
    return o


def apply_refund(tx,o,p):
    d,source = o['d'],o['input']
    original = [num(o['splits'][field]) for field in FIELDS]
    fx = amount(p.get('fx_rate') or o.get('fx',1))
    delivery = rnd(amount(p.get('refund_delivery_amount') or 0)*fx,d)
    freight = amount(source.get('delivery_pricing',{}).get('customer_delivery_fee',0))
    freight = rnd(freight*num(o.get('fx',1)),d)
    lines = source['lines']
    remaining = {x['line_id']:amount(x['unit_price'])*amount(x['qty']) for x in lines}
    gross = sum(remaining.values())
    for k,v in o.get('remaining',{}).items():
        remaining[k] = num(v)
    before = sum(remaining.values())
    if p.get('line_refunds'):
        for part in p['line_refunds']:
            k = part['line_id']
            remaining[k] -= amount(part['refund_amount'])
            ensure(remaining[k]>=0,409,'OVER_REFUND')
    elif p.get('refund_items_amount') is not None:
        for k,v in zip(remaining,distribute(amount(p['refund_items_amount']),list(remaining.values()),d)):
            remaining[k] -= v
    after = sum(remaining.values())
    value = p.get('total_refund_to_customer')
    paid = rnd(amount(value)*fx if value is not None else (before-after+amount(p.get('refund_tax_amount') or 0))*fx+delivery,d)
    cumulative = num(o.get('refunded',0))+paid
    ensure(cumulative<=original[-1],409,'OVER_REFUND')
    ensure(p['reason'] in ('GOODWILL','ORDER_ABORTED','FOOD_QUALITY','MISSING_ITEM','MERCHANT_DELAY'))
    if p['reason']=='GOODWILL':
        delta = [0,-paid,0,0,0,-paid]
    else:
        o['remaining'] = remaining
        ratio = (gross-after)/gross if gross else 0
        if not p.get('line_refunds') and p.get('refund_items_amount') is None:
            ratio = min(1,num(o.get('ratio',0))+(paid-delivery)/max(1,original[-1]-freight))
        aborted = p['reason']=='ORDER_ABORTED'
        full = cumulative==original[-1] and aborted
        if full:
            ratio = 1
        prior = num(o.get('ratio',0))
        ensure(ratio>=prior,409)
        o['ratio'] = ratio
        def change(x):
            return rnd(x*prior,d)-rnd(x*ratio,d)
        merchant = change(original[0])-(0 if aborted else delivery)
        agent = change(original[2])
        tax = change(original[4]) if p.get('refund_tax_amount') is None else -rnd(amount(p['refund_tax_amount'])*fx,d)
        rider = 0
        if aborted:
            previous = num(o.get('freight_returned',0))
            o['freight_returned'] = previous+delivery
            ensure(previous+delivery<=freight,409)
            if freight:
                rider = rnd(original[3]*previous/freight,d)-rnd(original[3]*(previous+delivery)/freight,d)
        delta = [merchant,-paid-merchant-agent-rider-tax,agent,rider,tax,-paid]
        if full:
            delta = [-v for v in net([e for e in entries(tx,o['id']) if e['entry_type'] in ('SETTLEMENT','REFUND')])]
        monthly = encode([o['merchant'],o['when'][:7]])
        gmv = num(o.get('gmv',sum(original[:3])+original[3]-freight))
        current = num(get(tx,'gmv',monthly).get('value',0))
        save(tx,'gmv',monthly,dict(value=max(0,current+change(gmv))))
    book(tx,o,'REFUND',delta,p['refunded_at'],p['recorded_at'])
    o.update(refunded=cumulative)
    o.setdefault('refunds',[]).append(dict(p,status='APPLIED',total_refund_to_customer=cash(paid,d)))
    save(tx,'order',o['id'],o)


def replay(tx,o):
    queued = get(tx,'deferred',o['id']).get('items',[])
    for p in sorted(queued,key=lambda e:e['refunded_at']):
        apply_refund(tx,o,p)
        tx.execute("UPDATE receipt SET result=? WHERE op='refund' AND id=?",
                   (encode(dict(ok=True,status='APPLIED',refund_id=p['refund_id'],order_id=o['id'])),p['refund_id']))
    if queued:
        save(tx,'deferred',o['id'],dict(archive=queued,applied_at=max(o['event']['recorded_at'],o['input']['recorded_at'])))


@api('orders/{}/refunds','refund_id')
def refund(tx,p,key):
    o = get(tx,'order',key)
    ensure(o.get('status')!='CANCELLED',409)
    if o.get('status')!='COMPLETED':
        items = get(tx,'deferred',key).get('items',[])
        save(tx,'deferred',key,dict(items=items+[p]))
        state = 'PENDING_ORDER'
    else:
        apply_refund(tx,o,p)
        state = 'APPLIED'
    return dict(order_id=key,refund_id=p['refund_id'],duplicate=False,status=state)


@api('orders/{}/refunds',read=True)
def refunds(tx,p,key):
    o = get(tx,'order',key,True)
    guard(tx,o['input']['store_id'])
    rows = [x for x in o.get('refunds',[]) if x['recorded_at']<=p.get('as_of',END)]
    return dict(order_id=key,refund_count=len(rows),refunds=rows,
                refunded_total=cash(sum(num(x['total_refund_to_customer']) for x in rows),o['d']))


@api('orders/{}/adjust-delivery','adjustment_id')
def adjust(tx,p,key):
    o = completed(tx,key)
    extra = amount(p['extra_rider_payout'])
    ensure(amount(p['agent_share_ratio'])+amount(p['platform_share_ratio'])==1)
    agent = rnd(extra*num(p['agent_share_ratio']),o['d'])
    book(tx,o,'DELIVERY_ADJUSTMENT',[0,agent-extra,-agent,extra,0,0],p['occurred_at'],p['recorded_at'])
    return dict(order_id=key,adjustment_id=p['adjustment_id'])


@api('disputes/open','dispute_id')
def dispute(tx,p):
    o = completed(tx,p['order_id'])
    o = liable(o,p['opened_at'])
    ensure(p['merchant_id']==o['merchant'] and p['currency']==o['ccy'])
    key = p['dispute_id']
    value = amount(p['freeze_amount'])
    move(tx,o['merchant'],o['ccy'],p['recorded_at'],'frozen_balance',value,key)
    save(tx,'dispute',key,p)
    return dict(dispute_id=key,status='OPEN',frozen_amount=cash(value,o['d']))


@api('disputes/{}/resolve','event_id')
def resolve(tx,p,key):
    case = get(tx,'dispute',key,True)
    ensure(not case.get('resolution'),409)
    o = completed(tx,case['order_id'])
    move(tx,case['merchant_id'],o['ccy'],p['recorded_at'],'frozen_balance',-amount(case['freeze_amount']),key)
    verdict = p['verdict']
    ensure(verdict in ('DISMISS','SPLIT_LIABILITY','MERCHANT_PENALTY'))
    total = amount(p['penalty_total']) if verdict!='DISMISS' else 0
    ratio = amount(p['merchant_penalty_ratio']) if verdict=='SPLIT_LIABILITY' else 1
    ensure(ratio<=1)
    m = rnd(total*ratio,o['d'])
    book(tx,dict(o,released=True),'DISPUTE_PENALTY',[-m,total,m-total,0,0,0],p['occurred_at'],p['recorded_at'])
    save(tx,'dispute',key,dict(case,resolution=dict(p,penalty_total=total)))
    return dict(dispute_id=key,status='RESOLVED',verdict=verdict)


@api('disputes/{}',read=True)
def detail(tx,p,key):
    case = get(tx,'dispute',key,True)
    guard(tx,case['merchant_id'])
    at = p.get('as_of',END)
    ensure(case['recorded_at']<=at,404)
    r = case.pop('resolution',{})
    if r.get('recorded_at',END)>at:
        r = {}
    d = digits(tx,case['currency'])
    return dict(case,status='RESOLVED' if r else 'OPEN',verdict=r.get('verdict'),
                frozen_amount=cash(0 if r else case['freeze_amount'],d),penalty_total=cash(r.get('penalty_total',0),d))


@api('value-added/charge','charge_id')
def charge(tx,p):
    m,ccy = p['merchant_id'],p['currency']
    d = digits(tx,ccy)
    fee = amount(p['amount_ex_tax'])
    tax = rnd(fee*amount(p['tax_rate']),d)
    before = funds(tx,m,ccy)['debt_balance']
    o = dict(id='VAS:'+p['charge_id'],merchant=m,agent=lookup(tx,'node',m).get('parent_id'),
             rider=None,d=d,ccy=ccy,released=True)
    book(tx,o,'VALUE_ADDED',[-fee-tax,fee,0,0,tax,0],p['occurred_at'],p['recorded_at'])
    return dict(charge_id=p['charge_id'],total_charged=cash(fee+tax,d),
                debt_incurred=cash(funds(tx,m,ccy)['debt_balance']-before,d))


@api('debt/clawback','clawback_id')
def clawback(tx,p):
    m,ccy = p['merchant_id'],p['currency']
    d = digits(tx,ccy)
    before = funds(tx,m,ccy)['debt_balance']
    if before:
        release(tx,dict(p,release_until=p['recorded_at'],release_id=p['clawback_id']))
    after = funds(tx,m,ccy)['debt_balance']
    return dict(clawback_id=p['clawback_id'],merchant_id=m,recovered_amount=cash(before-after,d),remaining_debt=cash(after,d))
