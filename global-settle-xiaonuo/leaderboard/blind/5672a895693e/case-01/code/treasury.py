"""FX locks, statement matching and withdrawals. Principal always remains in account currency."""
import json
from core import (D, FUTURE, route, put, version, precision, require, fmt, nonnegative,
                  money, DDL, Error)
from ledger import post, balances, move
from db import check_stage_fault

DDL.append("CREATE INDEX IF NOT EXISTS version_status ON versions(kind,json_extract(data,'$.entity_id'),known)")


@route('fx-rates/upsert')
def fx(c,p):
    require(D(p['rate'])>0 and 0<=D(p.get('spread_bps',0))<10000)
    put(c,'fx',p['base_currency']+'/'+p['quote_currency'],dict(p,effective_from=p['effective_date']))
    return {k:p[k] for k in ('base_currency','quote_currency','effective_date')}


def fx_terms(c,base,target,date,known,missing=409):
    if base==target:
        return date,D(1),0,D(1)
    terms = version(c,'fx',base+'/'+target,date,known)
    require(terms,missing,'NO_FX_RATE')
    rate,bps = D(terms['rate']),int(terms.get('spread_bps',0))
    return terms['effective_date'],rate,bps,rate*(1-D(bps)/10000)


@route('fx-rates/quote',read=True)
def quote(c,p):
    date,rate,bps,net = fx_terms(c,p['base'],p['quote'],p['date'],p.get('as_of',FUTURE),404)
    return dict(base_currency=p['base'],quote_currency=p['quote'],effective_date=date,
                rate=fmt(rate,4),spread_bps=bps,effective_rate_after_spread=fmt(net,4))


def lock_order(c,o):
    base,target = o.get('order_currency') or o['currency'],o['currency']
    rate = D(1)
    if base!=target:
        rate = D(o['fx_rate']) if o.get('fx_rate') is not None else fx_terms(
            c,base,target,o['ordered_at'][:10],o['recorded_at'])[1]
        require(rate>0)
    o['fx_rate'] = str(rate)
    if rate==1:
        return
    n = o['places']
    def convert(obj,fields):
        for key in fields:
            if obj.get(key) is not None:
                obj[key] = fmt(D(obj[key])*rate,n)
    for line in o['lines']:
        # Round extended prices once per line, retaining unit precision for quantities > 1.
        line['unit_price'] = str(D(line['unit_price'])*rate)
        convert(line,['merchant_discount','discount'])
    for part in o['funding']:
        convert(part,['agent'])
        part['source_used'] = part['used']
        convert(part,['used'])
    delivery = o.get('delivery_pricing') or {}
    convert(delivery,delivery.keys())
    convert(o,['tax_charged','customer_paid'])


def convert_refund(o,p):
    rate = D(p.get('fx_rate') or o.get('fx_rate') or 1)
    require(rate>0)
    if rate==1:
        return p
    p = dict(p)
    cumulative = o.setdefault('refund_fx',{})
    def convert(key,value):
        previous = D(cumulative.get(key,0))
        exact = previous + nonnegative(value)*rate
        cumulative[key] = str(exact)
        return fmt(money(exact,o['places'])-money(previous,o['places']),o['places'])
    for k in ('refund_items_amount','refund_delivery_amount','refund_tax_amount','total_refund_to_customer'):
        if p.get(k) is not None:
            p[k] = convert(k,p[k])
    p['line_refunds'] = [dict(x,refund_amount=convert('line:'+x['line_id'],x['refund_amount']))
                         for x in p.get('line_refunds') or []]
    return p


def latest(c,kind,at=FUTURE,entity=None):
    sql = 'SELECT id,data FROM versions WHERE kind=? AND known<=?'
    args = [kind,at]
    if entity:
        sql += " AND json_extract(data,'$.entity_id')=?"
        args.append(entity)
    return {k:json.loads(data) for k,data in c.execute(sql+' ORDER BY known,rowid',args)}


def record(c,kind,item,known,status):
    item.update(status=status,recorded_at=known,effective_from=known)
    key = 'withdrawal_id' if kind=='withdrawal' else 'bank_txn_id'
    put(c,kind,item[key],item)


def subset(pending,total):
    # Retain the earliest witness of each reachable sum. No withdrawal may be reused.
    paths = {D(0):()}
    for wd in sorted(pending,key=lambda x:(x['requested_at'],x['withdrawal_id'])):
        amount = D(wd['payout_amount'])
        for value,ids in list(paths.items()):
            if value+amount==total:
                return list(ids)+[wd['withdrawal_id']]
            if value+amount<total:
                paths.setdefault(value+amount,ids+(wd['withdrawal_id'],))
    return []


def match(c,stmt,known,book):
    total = nonnegative(stmt['paid_amount'])+nonnegative(stmt.get('bank_fee',0))
    entity = stmt['entity_id']
    pending = {k:w for k,w in book.items() if w['status']=='PENDING' and w['entity_id']==entity
               and w['payout_currency']==stmt['currency']}
    ids = stmt.get('withdrawal_ids') or subset(pending.values(),total)
    require(len(set(ids))==len(ids))
    status = 'UNMATCHED'
    if ids and all(k in book for k in ids):
        if all(k in pending for k in ids) and total==sum(D(book[k]['payout_amount']) for k in ids):
            status = 'MATCHED'
            known = max([known]+[book[key]['recorded_at'] for key in ids])
            for key in ids:
                w = book[key]
                move(c,entity,w['currency'],'pending_withdrawal',-D(w['amount']),known,key)
                check_stage_fault('FAIL_MID_RECONCILIATION')
                move(c,entity,w['currency'],'withdrawn_total',w['amount'],known,key)
                record(c,'withdrawal',w,known,'RECONCILED')
        else:
            status = 'MISMATCH'
    stmt['matched_withdrawal_ids'] = ids if status=='MATCHED' else []
    record(c,'statement',stmt,known,status)


@route('withdrawals/request','withdrawal_id')
def withdraw(c,p):
    key,entity,cur = p['withdrawal_id'],p['entity_id'],p['currency']
    dest = p.get('payout_currency') or cur
    n = precision(c,cur)
    amount = D(p['amount'])
    require(amount>0 and amount==money(amount,n))
    b = balances(c,entity,cur)
    require(not b['debt_balance'] and b['available_balance']>=amount,409,'INSUFFICIENT_BALANCE')
    known = p['recorded_at']
    rate = fx_terms(c,cur,dest,p['requested_at'][:10],known)[3]
    item = dict(p,amount=fmt(amount,n),payout_currency=dest,payout_amount=fmt(amount*rate,precision(c,dest)))
    move(c,entity,cur,'pending_withdrawal',amount,known,key)
    check_stage_fault('FAIL_MID_WITHDRAWAL')
    record(c,'withdrawal',item,known,'PENDING')
    queue = [s for s in latest(c,'statement',entity=entity).values()
             if s['currency']==dest and s['status']=='UNMATCHED']
    if queue:
        book = latest(c,'withdrawal',entity=entity)
        for s in sorted(queue,key=lambda x:(x['paid_at'],x['bank_txn_id'])):
            match(c,s,max(known,s['recorded_at']),book)
        item = book[key]
    return dict(item,duplicate=False)


@route('reconciliation/bank-statements','batch_id')
def bank(c,p):
    book = latest(c,'withdrawal')
    results = []
    for item in p['statements']:
        stmt = version(c,'statement',item['bank_txn_id'])
        if not stmt:
            stmt = dict(item,bank_fee=item.get('bank_fee') or '0.00')
            try:
                match(c,stmt,p['recorded_at'],book)
            except Error:
                if p.get('atomic',True):
                    raise
                stmt.update(status='MISMATCH',matched_withdrawal_ids=[])
        results.append({k:stmt[k] for k in ('bank_txn_id','status','matched_withdrawal_ids')})
    return dict(batch_id=p['batch_id'],results=results)


@route('reconciliation/bank-return','return_id')
def bank_return(c,p):
    key = p['withdrawal_id']
    w = version(c,'withdrawal',key)
    require(w,404,'NOT_FOUND')
    require(w['status']!='RETURNED',409,'RETURNED')
    bucket = 'pending_withdrawal' if w['status']=='PENDING' else 'withdrawn_total'
    entity,cur,known = w['entity_id'],w['currency'],p['recorded_at']
    node = version(c,'org',entity) or version(c,'rider',entity)
    kind = node.get('node_type','RIDER')
    n = precision(c,cur)
    fee = money(nonnegative(p['return_fee']),n)
    move(c,entity,cur,bucket,-D(w['amount']),known,key)
    record(c,'withdrawal',w,known,'RETURNED')
    context = dict(merchant=entity if kind=='MERCHANT' else None,
                   agent=entity if kind=='AGENT' else node.get('agent_id') or node.get('parent_id'),
                   rider_id=entity if kind=='RIDER' else None,country=node.get('country'),currency=cur,
                   places=n,order_id=p['return_id'],funds_stage='RELEASED')
    from aftercare import change
    delta = change(cash=-fee,**{kind.lower():-fee})
    post(c,context,delta,'BANK_RETURN_FEE',p['returned_at'],known,p.get('reason','Return fee'))
    return dict(withdrawal_id=key,status='RETURNED',return_id=p['return_id'],return_fee=fmt(fee,n))
