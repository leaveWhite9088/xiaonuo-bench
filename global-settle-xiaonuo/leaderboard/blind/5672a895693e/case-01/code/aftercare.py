"""After-sale events, disputes and collection. Monetary changes always pass through post()."""
import json
from collections import defaultdict
from core import (route, require, DDL, FUTURE, D, fmt, money, nonnegative, precision,
                  dump, put, version, authorize, Error)
from ledger import PARTS, move, post, balances
from treasury import convert_refund
from ownership import liable
from orders import find, save, goods, release_rows
from marketing import allocate
from db import check_stage_fault

DDL.extend([
    """CREATE TABLE IF NOT EXISTS refunds (
        id TEXT PRIMARY KEY, oid TEXT, state TEXT, known TEXT, data TEXT)""",
    "CREATE INDEX IF NOT EXISTS refund_order ON refunds(oid,state,known)"
])


def change(merchant=0,agent=0,rider=0,tax=0,cash=0):
    platform = cash-merchant-agent-rider-tax
    return dict(zip(PARTS,(cash,merchant,platform,agent,rider,tax)))


def baseline(o):
    if 'original_gmv' not in o:  # first-generation order
        o['original_gmv'] = o['gmv']
        a = D(o['splits']['agent_net'])
        o['fees'] = [str(D(o['gmv'])-D(o['splits']['merchant_net'])-a),str(a)]
        goods(o)


def refund_goods(o,p):
    """Use cumulative per-line taxable amounts to avoid drift over repeated refunds."""
    lines,n = o['lines'],o['places']
    q = lambda x:money(x,n)
    old = [D(x.get('returned',0)) for x in lines]
    weights = [q(D(x['unit_price'])*D(x['qty']))-D(x.get('discount',0)) for x in lines]
    left = [w-v for w,v in zip(weights,old)]
    amounts = defaultdict(lambda:D(0))
    for item in p.get('line_refunds') or []:
        amounts[item['line_id']] += nonnegative(item['refund_amount'])
    if amounts:
        require(set(amounts)<=set(x['line_id'] for x in lines))
        items = [amounts[x['line_id']] for x in lines]
    else:
        items = list(allocate(nonnegative(p.get('refund_items_amount') or 0),left,n))
    taxes = defaultdict(lambda:D(0))
    cumulative = D(0)
    for line,limit,value,w,prev in zip(lines,left,items,weights,old):
        require(value<=limit,409,'OVER_REFUND')
        line['returned'] = str(value+prev)
        if not w:
            continue
        t = D(line['tax'])
        tax_to_date = q(t*(value+prev)/w)
        taxes[line.get('category','DEFAULT')] += tax_to_date-q(t*prev/w)
        basis = w+D(line.get('discount',0))-D(line.get('merchant_discount',0))
        cumulative += basis*(value+prev)/w
        if o['rule']['tax_mode']=='INCLUSIVE':
            cumulative -= tax_to_date
    gross = D(o['original_gmv'])
    full = sum(items)==sum(left)
    ratio = D(1) if full else min(D(1),cumulative/gross) if gross else D(0)
    o['gmv'] = str(q(gross*(1-ratio)))
    total_tax = D(o['splits']['tax_amount'])
    prior = D(o.get('returned_tax',0))
    tax = sum(taxes.values()) if p.get('refund_tax_amount') is None else nonnegative(p['refund_tax_amount'])
    if full:
        tax = total_tax-prior
    else:
        tax = min(total_tax-prior,tax)
    o['returned_tax'] = str(prior+tax)
    if taxes:
        taxes[max(taxes,key=taxes.get)] += tax-sum(taxes.values())
    o['tax_delta_categories'] = {k:fmt(-v,n) for k,v in taxes.items()}
    return sum(items),tax,ratio


def apply_refund(c,o,p):
    baseline(o)
    p = convert_refund(o,p)
    n,reason,oid = o['places'],p['reason'],o['order_id']
    q = lambda x: money(x,n)
    known = max(o['known'],p['recorded_at'])
    delivery = nonnegative(p.get('refund_delivery_amount') or 0)
    total = p.get('total_refund_to_customer')
    if reason=='GOODWILL':
        paid = nonnegative(total if total is not None else p.get('refund_items_amount') or 0)
        delta = change(cash=-paid)
    else:
        items,tax,ratio = refund_goods(o,p)
        fee = D((o.get('delivery_pricing') or {}).get('customer_delivery_fee',0))
        taken = D(o.get('returned_delivery',0))+delivery
        require(taken<=fee,409,'OVER_REFUND')
        o['returned_delivery'] = str(taken)
        if total is None:
            total = items+delivery+(tax if o['rule']['tax_mode']=='EXCLUSIVE' else 0)
        paid = nonnegative(total)
        aborted = reason=='ORDER_ABORTED'
        delivery_ratio = taken/fee if fee else ratio
        rider = q(D(o['splits']['rider_net'])*delivery_ratio) if aborted else D(o.get('returned_rider',0))
        merchant = q(D(o['splits']['merchant_net'])*ratio)
        agent = q(D(o['splits']['agent_net'])*ratio)
        delta = change(D(o.get('returned_merchant',0))-merchant-(0 if aborted else delivery),
                       D(o.get('returned_agent',0))-agent,D(o.get('returned_rider',0))-rider,-tax,-paid)
        o.update(returned_merchant=str(merchant),returned_agent=str(agent),returned_rider=str(rider))
    refunded = D(o.get('refunded',0))+paid
    require(refunded<=D(o['splits']['customer_paid']),409,'OVER_REFUND')
    o['refunded'] = str(refunded)
    post(c,liable(c,o,p['refunded_at'],known),delta,'REFUND',p['refunded_at'],known,reason)
    o.pop('tax_delta_categories',None)
    check_stage_fault('FAIL_MID_REFUND')
    data = dict(p,total_refund_to_customer=fmt(paid,n),status='APPLIED')
    c.execute('INSERT OR REPLACE INTO refunds VALUES(?,?,?,?,?)',
              (p['refund_id'],oid,'APPLIED',known,dump(data)))


def drain(c,o):
    pending = c.execute("SELECT data FROM refunds WHERE oid=? AND state='PENDING_ORDER' ORDER BY rowid",
                        (o['order_id'],)).fetchall()
    for row in pending:
        p = json.loads(row[0])
        trial = json.loads(dump(o))
        c.execute('SAVEPOINT pending_refund')
        try:
            apply_refund(c,trial,p)
            o.update(trial)
        except Error:
            c.execute('ROLLBACK TO pending_refund')
            c.execute("UPDATE refunds SET state='REJECTED' WHERE id=?",(p['refund_id'],))
        c.execute('RELEASE pending_refund')


@route('orders/{}/refunds','event_id')
def refund(c,p,oid):
    ident = p['refund_id']
    prev = c.execute('SELECT state FROM refunds WHERE id=?',(ident,)).fetchone()
    require(p['reason'] in ('ORDER_ABORTED','FOOD_QUALITY','MISSING_ITEM','MERCHANT_DELAY','GOODWILL'))
    require(p.get('refunded_at') and p.get('recorded_at'))
    for k in ('refund_items_amount','refund_delivery_amount','refund_tax_amount','total_refund_to_customer'):
        if p.get(k) is not None:
            nonnegative(p[k])
    for item in p.get('line_refunds') or []:
        require(item.get('line_id'))
        nonnegative(item['refund_amount'])
    o = find(c,oid)
    if prev:
        status = prev[0]
    elif o.get('state')=='COMPLETED':
        apply_refund(c,o,p)
        save(c,o)
        status = 'APPLIED'
    else:
        require(o.get('state')!='CANCELLED',409,'CANCELLED')
        status = 'PENDING_ORDER'
        c.execute('INSERT INTO refunds VALUES(?,?,?,?,?)',(ident,oid,status,p['recorded_at'],dump(p)))
    return dict(refund_id=ident,order_id=oid,status=status,duplicate=bool(prev))


@route('orders/{}/refunds',read=True)
def history(c,p,oid):
    o = find(c,oid)
    require('store_id' in o,404,'NOT_FOUND')
    authorize(c,o['store_id'])
    rows = [json.loads(row[0]) for row in c.execute(
        "SELECT data FROM refunds WHERE oid=? AND state='APPLIED' AND known<=? ORDER BY rowid",
        (oid,p.get('as_of',FUTURE)))]
    return dict(order_id=oid,refund_count=len(rows),refunds=rows,
                refunded_total=fmt(sum(D(x['total_refund_to_customer']) for x in rows),o['places']))


@route('orders/{}/adjust-delivery','adjustment_id')
def adjust(c,p,oid):
    o = find(c,oid)
    require(o.get('state')=='COMPLETED',409,'NOT_COMPLETED')
    value = nonnegative(p['extra_rider_payout'])
    agent = nonnegative(p['agent_share_ratio'])
    require(agent+nonnegative(p['platform_share_ratio'])==1)
    delta = change(agent=-money(value*agent,o['places']),rider=value)
    post(c,o,delta,'DELIVERY_ADJUSTMENT',p['occurred_at'],p['recorded_at'],p.get('reason','Delivery'))
    return dict(order_id=oid,adjustment_id=p['adjustment_id'])


@route('disputes/open','dispute_id')
def open_case(c,p):
    o = find(c,p['order_id'])
    require(o and 'merchant' in o,404,'NOT_FOUND')
    owner = liable(c,o,p['opened_at'],p['recorded_at'])
    require(p['merchant_id'] in (o['merchant'],owner['merchant']) and o['currency']==p['currency'],409,'WRONG_OWNER')
    o = owner
    p = dict(p,merchant_id=o['merchant'])
    key = p['dispute_id']
    amount = fmt(nonnegative(p['freeze_amount']),o['places'])
    move(c,o['merchant'],o['currency'],'frozen_balance',amount,p['recorded_at'],key)
    put(c,'case',key,dict(p,effective_from=p['opened_at'],status='OPEN',verdict=None,
                          frozen_amount=amount,penalty_total=fmt(0,o['places'])))
    return dict(dispute_id=key,status='OPEN',frozen_amount=amount)


@route('disputes/{}/resolve','event_id')
def resolve(c,p,key):
    case = version(c,'case',key)
    require(case,404,'NOT_FOUND')
    require(case['status']=='OPEN',409,'RESOLVED')
    o = find(c,case['order_id'])
    at,known,v = p['occurred_at'],p['recorded_at'],p['verdict']
    require(v in ('DISMISS','MERCHANT_PENALTY','SPLIT_LIABILITY'))
    move(c,case['merchant_id'],case['currency'],'frozen_balance',-D(case['frozen_amount']),known,key)
    check_stage_fault('FAIL_MID_DISPUTE')
    penalty = nonnegative(p['penalty_total']) if v!='DISMISS' else D(0)
    share = nonnegative(p['merchant_penalty_ratio']) if v=='SPLIT_LIABILITY' else D(1)
    require(share<=1)
    m = money(penalty*share,o['places'])
    post(c,dict(liable(c,o,at,known),funds_stage='RELEASED'),change(-m,m-penalty),
         'DISPUTE_PENALTY' if penalty else 'DISPUTE_DISMISS',at,known,v)
    case.update(status='RESOLVED',verdict=v,recorded_at=known,effective_from=at,
                frozen_amount=fmt(0,o['places']),penalty_total=fmt(penalty,o['places']))
    put(c,'case',key,case)
    return dict(dispute_id=key,status='RESOLVED',verdict=v)


@route('disputes/{}',read=True)
def dispute(c,p,key):
    known = p.get('as_of',FUTURE)
    case = version(c,'case',key,known,known)
    require(case,404,'NOT_FOUND')
    authorize(c,case['merchant_id'])
    return case


def account_context(c,oid,m,cur,country):
    return dict(order_id=oid,merchant=m,currency=cur,country=country,places=precision(c,cur),
                agent=version(c,'org',m).get('parent_id'),funds_stage='RELEASED')


@route('value-added/charge','charge_id')
def charge(c,p):
    key,m,cur = p['charge_id'],p['merchant_id'],p['currency']
    o = account_context(c,key,m,cur,p['country'])
    n = o['places']
    fee = nonnegative(p['amount_ex_tax'])
    tax = money(fee*nonnegative(p['tax_rate']),n)
    before = balances(c,m,cur)['debt_balance']
    post(c,o,change(-fee-tax,tax=tax),'VALUE_ADDED',p['occurred_at'],p['recorded_at'],p['service_type'])
    return dict(charge_id=key,total_charged=fmt(fee+tax,n),
                debt_incurred=fmt(balances(c,m,cur)['debt_balance']-before,n))


@route('debt/clawback','clawback_id')
def clawback(c,p):
    m,cur,at = p['merchant_id'],p['currency'],p['recorded_at']
    before = balances(c,m,cur)['debt_balance']
    if before:
        rows = [r for r in c.execute("SELECT data FROM orders WHERE due<=? AND stage='PENDING'",(at,))
                if liable(c,json.loads(r[0]),at,at)['merchant']==m]
        release_rows(c,rows,at,cur)
    n = precision(c,cur)
    after = balances(c,m,cur)['debt_balance']
    return dict(clawback_id=p['clawback_id'],merchant_id=m,recovered_amount=fmt(max(0,before-after),n),
                remaining_debt=fmt(after,n))
