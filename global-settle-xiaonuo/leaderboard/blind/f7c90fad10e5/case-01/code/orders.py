"""Order lifecycle and price decomposition."""
from datetime import datetime,timedelta
from journal import *
from pricing import *
from service import replay
from treasury import conversion


def owners(tx,store,at=END,seen=END):
    merchant = lookup(tx,'node',store,at,seen).get('parent_id')
    agent = lookup(tx,'node',merchant,at,seen).get('parent_id')
    ensure(merchant and agent,404,'UNKNOWN_STORE')
    return merchant,agent


def price(o,r):
    p,d = o['input'],o['d']
    taxes = {}
    gross = 0
    for i,line in enumerate(p['lines']):
        category = line.get('category','DEFAULT')
        rate = amount(r.get('category_tax_rates',{}).get(category,r['default_tax_rate']))
        value = amount(line['unit_price'])*amount(line['qty'])
        ensure(line['qty']>0)
        value -= num(o.get('discounts',[0]*len(p['lines']))[i])
        gross += value
        tax = value*rate/(1+rate if r['tax_mode']=='INCLUSIVE' else 1)
        taxes[category] = taxes.get(category,0)+rnd(tax,d)
    tax = sum(taxes.values())
    if r['tax_mode']=='INCLUSIVE':
        gross -= tax
    elif p.get('tax_charged') is not None:
        tax = amount(p['tax_charged'])
    o['taxes'] = {k:cash(v,d) for k,v in taxes.items()}
    return gross,tax


def calculate(tx,o,event,when,cancel):
    p,r,d = o['input'],o['rule'],o['d']
    goods,tax = price(o,r)
    fees = p.get('delivery_pricing',{})
    base = amount(fees.get('rider_base_fee',0))
    rider_fee = base + sum(amount(fees.get(k+'_surcharge',0)) for k in ('distance','weather','night'))
    if lookup(tx,'rider',o['rider'],when).get('tier')=='GOLD':
        rider_fee += base*num(r.get('ext_config',{}).get('gold_rider_bonus_rate','0.1'))
    delivery = amount(fees.get('customer_delivery_fee',0))
    paid = amount(p.get('customer_paid',goods+tax+delivery))
    ratio = 1
    if cancel:
        fault,stage = event['fault_party'],event['stage']
        pickup = stage=='RIDER_PICKED_UP'
        if fault!='CUSTOMER' or stage=='BEFORE_ACCEPT':
            fee = rnd(base*num(o.get("fx",1)),d) if pickup and fault=='MERCHANT' else 0
            o['taxes'] = {}
            return [-fee,0,0,fee,0,0]
        ratio = num('0.5' if pickup else '0.3')
        paid = rnd((goods+tax)*ratio,d)+(delivery if pickup else 0)
        tax = rnd(tax*ratio,d)
        goods = paid-tax-(delivery if pickup else 0)
        rider_fee = rider_fee if pickup else 0
        o['taxes'] = {k:cash(num(v)*ratio,d) for k,v in o['taxes'].items()}
    fx = num(o.get('fx',1))
    goods,tax,paid,rider_fee = [rnd(x*fx,d) for x in (goods,tax,paid,rider_fee)]
    o['taxes'] = {k:cash(num(v)*fx,d) for k,v in o['taxes'].items()}
    key = encode([o['merchant'],when[:7]])
    total = num(get(tx,'gmv',key).get('value',0))
    basis = goods
    if r.get('ext_config',{}).get('commission_base_mode')=='GROSS_EX_TAX':
        basis = price(dict(o,discounts=[0]*len(p['lines'])),r)[0]*fx*ratio
    pc,ac = commission(r,total,basis,d)
    o.update(gmv=basis,pc=pc,ac=ac)
    if not cancel:
        save(tx,'gmv',key,dict(value=total+basis))
    agent = ac-rnd(num(o.get("agent_cost",0))*fx*ratio,d)
    merchant = rnd(goods,d)-pc-ac
    rider_fee = rnd(rider_fee,d)
    platform = paid-merchant-agent-rider_fee-tax
    return [merchant,platform,agent,rider_fee,tax,paid]


@api('orders/create','event_id')
def create(tx,p):
    key = p['order_id']
    old = get(tx,'order',key)
    if old:
        ensure(fingerprint(old['input'])==fingerprint(p),409,'ORDER_CONFLICT')
        return dict(order_id=key,status=old['status'],duplicate=True)
    store,at = p['store_id'],p['ordered_at']
    ensure(lookup(tx,'status',store,at).get('status','ACTIVE')=='ACTIVE',409,'STORE_INACTIVE')
    merchant,agent = owners(tx,store,at)
    r = policy(tx,p['country'],at,p['recorded_at'])
    terms(tx,r,merchant,store,at,p["recorded_at"])
    o = dict(id=key,input=p,merchant=merchant,agent=agent,rider=p.get('rider_id'),rule=r,
             country=p['country'],ccy=r['settlement_currency'],d=r['currency_decimals'],status='CREATED')
    base = p.get('order_currency') or o['ccy']
    o['fx'] = num(p['fx_rate']) if p.get('fx_rate') is not None else conversion(tx,base,o['ccy'],at,p['recorded_at'])
    ensure(o['fx']>0)
    ensure(p['lines'] and len({x['line_id'] for x in p['lines']})==len(p['lines']))
    for value in p.get('delivery_pricing',{}).values():
        amount(value)
    amount(p.get('customer_paid',0))
    redeem(tx,o)
    price(o,r)
    save(tx,'order',key,o)
    pending = get(tx,'early',key)
    if pending:
        return finish(tx,pending['event'],key,pending['cancel'])
    return dict(order_id=key,status='CREATED',duplicate=False)


def finish(tx,p,key,cancel):
    o = get(tx,'order',key)
    state = 'CANCELLED' if cancel else 'COMPLETED'
    if not o:
        old = get(tx,'early',key)
        ensure(not old or (old['cancel']==cancel and fingerprint(old['event'])==fingerprint(p)),409,'CONFLICT')
        save(tx,'early',key,dict(event=p,cancel=cancel))
        return dict(order_id=key,status='PENDING_CREATE',duplicate=bool(old))
    if o['status']!='CREATED':
        ensure(state==o['status'] and fingerprint(o['event'])==fingerprint(p),409,'CONFLICT')
        return dict(order_id=key,status=state,duplicate=True,splits=o['splits'],settlement_currency=o['ccy'])
    when = p['cancelled_at' if cancel else 'completed_at']
    o['rider'] = p.get('rider_id') or o['rider']
    due = datetime.fromisoformat(when.replace('Z','+00:00'))+timedelta(days=o['rule'].get('settlement_delay_days',0))
    if cancel and p['stage']=='BEFORE_ACCEPT':
        restore(tx,o,p['recorded_at'])
    values = calculate(tx,o,p,when,cancel)
    splits = book(tx,o,'CANCELLATION' if cancel else 'SETTLEMENT',values,when,p['recorded_at'])
    o.update(status=state,event=p,when=when,due=due.isoformat().replace('+00:00','Z'),splits=splits)
    save(tx,'order',key,o)
    if not cancel:
        replay(tx,o)
    return dict(order_id=key,status=state,duplicate=False,splits=splits,settlement_currency=o['ccy'])


@api('orders/{}/complete','event_id')
def complete(tx,p,key):
    return finish(tx,p,key,False)


@api('orders/{}/cancel','event_id')
def cancel(tx,p,key):
    return finish(tx,p,key,True)


@api('orders/{}/explain',read=True)
def explain(tx,p,key):
    o = get(tx,'order',key,True)
    store = o['input']['store_id']
    guard(tx,store)
    seen = p.get('as_of',END)
    ensure(o['input']['recorded_at']<=seen,404,'NOT_FOUND')
    merchant,agent = owners(tx,store,seen,seen)
    rows = entries(tx,key,seen)
    attr = dict(store_id=store,merchant_id_at_occurrence=o['merchant'],agent_id_at_occurrence=o['agent'],
                current_merchant_id=merchant,current_agent_id=agent)
    released = o.get('released') and o['released']<=seen
    return dict(order_id=key,status=o['status'] if rows else 'CREATED',as_of=p.get('as_of'),
                funds_stage='RELEASED' if released else 'PENDING',settlement_currency=o['ccy'],
                fx_rate_used=o.get('fx') or o['input'].get('fx_rate') or '1.0000',rule_id_used=o['rule']['rule_id'],
                attribution=attr,tax_breakdown=o.get('taxes',{}) if rows else {},net_splits=split(net(rows),o['d']),ledger_entries=rows)
