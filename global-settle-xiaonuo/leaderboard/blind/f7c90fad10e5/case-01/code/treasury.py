"""Foreign exchange and bank clearing."""
from journal import *


@api('fx-rates/upsert')
def fx(tx,p):
    ensure(amount(p['rate'])>0 and amount(p.get('spread_bps',0))<10000)
    remember(tx,'fx',p['base_currency']+'/'+p['quote_currency'],dict(p,effective_from=p['effective_date']))
    return p


@api('fx-rates/quote',read=True)
def quote(tx,p):
    base,target = p['base'],p['quote']
    if base==target:
        row = dict(base_currency=base,quote_currency=target,rate='1.0000',spread_bps=0,effective_date=p['date'])
    else:
        row = lookup(tx,'fx',base+'/'+target,p['date'],p.get('as_of',END))
    ensure(row,404,'MISSING_RATE')
    rate = num(row['rate'])*(1-num(row.get('spread_bps',0))/10000)
    return dict(row,effective_rate_after_spread=format(rate,'f'))


def conversion(tx,base,target,when,seen,spread=False):
    try:
        info = quote(tx,dict(base=base,quote=target,date=when[:10],as_of=seen))
    except Reject:
        raise Reject(409,'MISSING_RATE')
    return num(info['effective_rate_after_spread' if spread else 'rate'])


def subset(rows,target):
    # The first path to each sum is sufficient for all remaining candidates.
    sums = {0:()}
    for row in sorted(rows,key=lambda x:(x['requested_at'],x['withdrawal_id'])):
        value = num(row['payout_amount'])
        for subtotal,path in list(sums.items()):
            new = subtotal+value
            if new<=target and new not in sums:
                sums[new] = path+(row['withdrawal_id'],)
                if new==target:
                    return list(sums[new])
    return []


def transition(tx,w,state,seen):
    w['status'] = state
    w.setdefault('history',[]).append([seen,state])
    save(tx,'withdrawal',w['withdrawal_id'],w)


def match(tx,s,seen):
    target = amount(s['paid_amount'])+amount(s.get('bank_fee') or 0)
    ids = s.get('withdrawal_ids')
    def eligible(w):
        return w['status']=='PENDING' and w['entity_id']==s['entity_id'] and w['payout_currency']==s['currency']
    if not ids:
        ids = subset([w for w in records(tx,'withdrawal') if eligible(w)],target)
    ensure(len(ids)==len(set(ids)))
    rows = [get(tx,'withdrawal',key) for key in ids]
    state = 'UNMATCHED'
    if rows and all(rows):
        seen = max([seen]+[w['recorded_at'] for w in rows])
        if all(map(eligible,rows)) and sum(num(w['payout_amount']) for w in rows)==target:
            state = 'MATCHED'
            for w in rows:
                key = w['withdrawal_id']
                move(tx,w['entity_id'],w['currency'],seen,'pending_withdrawal',-num(w['amount']),key)
                move(tx,w['entity_id'],w['currency'],seen,'withdrawn_total',num(w['amount']),key)
                transition(tx,w,'RECONCILED',seen)
        else:
            state = 'MISMATCH'
    s.update(status=state,matched_withdrawal_ids=ids if state=='MATCHED' else [],updated=seen)
    save(tx,'statement',s['bank_txn_id'],s)
    return s


@api('withdrawals/request','withdrawal_id')
def withdraw(tx,p):
    entity,ccy,seen = p['entity_id'],p['currency'],p['recorded_at']
    value = amount(p['amount'])
    d = digits(tx,ccy)
    ensure(value>0 and value==rnd(value,d))
    bal = funds(tx,entity,ccy)
    ensure(not bal['debt_balance'] and bal['available_balance']>=value,409,'INSUFFICIENT_FUNDS')
    target = p.get('payout_currency') or ccy
    rate = conversion(tx,ccy,target,p['requested_at'],seen,True)
    key = p['withdrawal_id']
    w = dict(p,payout_currency=target,payout_amount=cash(value*rate,digits(tx,target)),amount=cash(value,d))
    move(tx,entity,ccy,seen,'pending_withdrawal',value,key)
    transition(tx,w,'PENDING',seen)
    for s in records(tx,'statement'):
        if s['status']=='UNMATCHED' and s['entity_id']==entity and s['currency']==target:
            match(tx,s,max(seen,s['recorded_at']))
    return dict(get(tx,'withdrawal',key),duplicate=False)


@api('reconciliation/bank-statements','batch_id')
def reconcile(tx,p):
    results = []
    for item in p['statements']:
        old = get(tx,'statement',item['bank_txn_id'])
        if old:
            ensure(old['signature']==fingerprint(item),409,'BANK_CONFLICT')
            row = old
        else:
            row = match(tx,dict(item,recorded_at=p['recorded_at'],signature=fingerprint(item)),p['recorded_at'])
        results.append({k:row[k] for k in ('bank_txn_id','status','matched_withdrawal_ids')})
    return dict(results=results,batch_id=p['batch_id'])


@api('reconciliation/bank-return','return_id')
def bank_return(tx,p):
    w = get(tx,'withdrawal',p['withdrawal_id'],True)
    ensure(w['status']!='RETURNED',409)
    key,ccy,seen = w['entity_id'],w['currency'],p['recorded_at']
    fee = amount(p['return_fee'])
    pool = 'pending_withdrawal' if w['status']=='PENDING' else 'withdrawn_total'
    move(tx,key,ccy,seen,pool,-num(w['amount']),w['withdrawal_id'])
    transition(tx,w,'RETURNED',seen)
    profile = lookup(tx,'node',key) or lookup(tx,'rider',key)
    party = profile.get('node_type','RIDER').lower()
    o = dict(id='BANK:'+p['return_id'],ccy=ccy,d=digits(tx,ccy),country=profile.get('country'),
             released=True,merchant=None,agent=None,rider=None)
    o[party] = key
    values = [0,0,0,0,0,-fee]
    values[PARTIES.index(party)] = -fee
    book(tx,o,'BANK_RETURN_FEE',values,p['returned_at'],seen)
    return dict(return_id=p['return_id'],withdrawal_id=w['withdrawal_id'],status='RETURNED',return_fee=cash(fee,o['d']))
