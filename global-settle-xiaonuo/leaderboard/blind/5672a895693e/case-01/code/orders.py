"""Order lifecycle. A row is reserved by the first message, including early terminal events."""
import json
from datetime import datetime, timedelta
from collections import defaultdict
from core import (DDL, D, nonnegative, fmt, money, dump, require, FUTURE,
                  version, rule, authorize, route)
from ledger import post, entries, net, PARTS
from db import check_stage_fault
from treasury import lock_order
from ownership import liable
from marketing import reserve, reverse, apply_contract, commission

DDL.extend([
    """CREATE TABLE IF NOT EXISTS orders(
        oid TEXT PRIMARY KEY, country TEXT, merchant TEXT, month TEXT, due TEXT,
        state TEXT, stage TEXT, gmv TEXT, data TEXT)""",
    "CREATE INDEX IF NOT EXISTS sales ON orders(merchant,month,state)",
    "CREATE INDEX IF NOT EXISTS maturity ON orders(country,stage,due)"
])


def save(c, o):
    c.execute('INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?,?,?,?,?)',
              (o['order_id'],o.get('country'),o.get('merchant'),o.get('month'),o.get('due'),
               o['state'],o.get('funds_stage'),str(o.get('gmv',0)),dump(o)))


def find(c, oid):
    row = c.execute('SELECT data FROM orders WHERE oid=?', (oid,)).fetchone()
    return json.loads(row[0]) if row else {}


def attribution(c, store, at=FUTURE, known=FUTURE):
    merchant = version(c, 'org', store, at, known).get('parent_id')
    agent = version(c, 'org', merchant, at, known).get('parent_id')
    require(merchant and agent, 404, 'NO_ORG')
    return merchant,agent


def goods(o):
    r, n = o['rule'], o['places']
    rates = r.get('category_tax_rates', {})
    inclusive = r['tax_mode']=='INCLUSIVE'
    taxes = defaultdict(lambda: D(0))
    gross = D(0)
    require(o['lines'])
    ids = [x['line_id'] for x in o['lines']]
    require(len(set(ids))==len(ids))
    for line in o['lines']:
        cat = line.get('category','DEFAULT')
        x = money(nonnegative(line['unit_price']) * nonnegative(line['qty']),n) - D(line.get('merchant_discount',0))
        require(D(line['qty'])>0)
        rate = nonnegative(rates.get(cat,r['default_tax_rate']))
        line['tax'] = fmt(x*rate / (1+rate if inclusive else 1), n)
        taxes[cat] += D(line['tax'])
        gross += x
    tax = sum(taxes.values())
    if o.get('tax_charged') is not None:
        explicit = nonnegative(o['tax_charged'])
        # Keep line amounts in sync with the authoritative tax for partial reversals.
        weights = [D(x['tax']) if tax else D(x['unit_price'])*D(x['qty']) for x in o['lines']]
        total = sum(weights)
        require(total or not explicit)
        taxes.clear()
        cumulative = assigned = D(0)
        for line,w in zip(o['lines'],weights):
            cumulative += w
            target = money(explicit*cumulative/total,n) if total else D(0)
            line['tax'] = fmt(target-assigned,n)
            taxes[line.get('category','DEFAULT')] += target-assigned
            assigned = target
        tax = assigned
    return gross, tax, taxes


def price(o, previous, gold):
    r, n, event = o['rule'], o['places'], o['event']
    q = lambda v: money(v,n)
    gross, tax, taxes = goods(o)
    delivery = o.get('delivery_pricing') or {}
    fee = D(delivery.get('customer_delivery_fee',0))
    base = D(delivery.get('rider_base_fee',0))
    bonus = D((r.get('ext_config') or {}).get('gold_rider_bonus_rate','0.1'))
    rider = base + (q(base*bonus) if gold else 0) + sum(
        D(delivery.get(k,0)) for k in ('distance_surcharge','weather_surcharge','night_surcharge'))
    ratio = D(1)
    picked = event.get('stage') == 'RIDER_PICKED_UP'
    penalty = D(0)
    if o['state']=='CANCELLED':
        customer = event['fault_party']=='CUSTOMER'
        ratio = D({'PREPARING':'0.30','RIDER_PICKED_UP':'0.50'}.get(event['stage'],0)) if customer else D(0)
        if picked and event['fault_party']=='MERCHANT':
            penalty = base
        if not (customer and picked):
            rider,fee = penalty,D(0)
    retained, tax = q(gross*ratio), q(tax*ratio)
    breakdown = {cat:q(value*ratio) for cat,value in taxes.items()}
    breakdown[max(breakdown,key=breakdown.get)] += tax-sum(breakdown.values())
    o['taxes'] = {k:fmt(v,n) for k,v in breakdown.items()}
    gmv = retained-tax if r['tax_mode']=='INCLUSIVE' else retained
    used = sum(D(f['used']) for f in o.get('funding',[]))
    agent_cost = sum(D(f['agent']) for f in o.get('funding',[]))
    cash = q(gmv+tax+fee-used*ratio)
    if ratio==1 and o.get('customer_paid') is not None:
        cash = q(o['customer_paid'])
    basis = gmv
    if (r.get('ext_config') or {}).get('commission_base_mode')=='GROSS_EX_TAX':
        undiscounted = dict(o,lines=[dict(x,merchant_discount='0') for x in o['lines']])
        subtotal,full_tax,_ = goods(undiscounted)
        basis = q((subtotal-full_tax if r['tax_mode']=='INCLUSIVE' else subtotal)*ratio)
    o['commission_basis'] = str(basis)
    platform_fee, agent_fee = commission(r, previous, basis)
    merchant = q(gmv-platform_fee-agent_fee-penalty)
    agent = agent_fee-q(agent_cost*ratio)
    o.update(fees=[str(platform_fee),str(agent_fee)], original_gmv=str(gmv))
    rider = q(rider)
    platform = cash-merchant-agent-rider-tax
    o.update(gmv=str(gmv), previous=str(previous), gold=gold)
    return {k:fmt(v,n) for k,v in zip(PARTS,(cash,merchant,platform,agent,rider,tax))}


def settle(c, o, state, event):
    at = event.get('completed_at') or event.get('cancelled_at')
    known = max(o['recorded_at'],event.get('recorded_at',at))
    due = datetime.fromisoformat(at.replace('Z','+00:00')) + timedelta(days=o['rule'].get('settlement_delay_days',0))
    o.update(state=state, event=event, at=at, known=known, month=at[:7],
             due=due.isoformat().replace('+00:00','Z'), funds_stage='PENDING',
             rider_id=event.get('rider_id') or o.get('rider_id'))
    previous = sum(D(row[0]) for row in c.execute(
        "SELECT gmv FROM orders WHERE merchant=? AND month=? AND state='COMPLETED'", (o['merchant'],o['month'])))
    gold = version(c,'rider',o.get('rider_id'),at,known).get('tier')=='GOLD'
    o['splits'] = price(o, previous, gold)
    kind = 'SETTLEMENT' if state=='COMPLETED' else 'CANCELLATION'
    post(c,liable(c,o,at,known),o['splits'],kind,at,known,'Order '+state.lower()+' under '+o['rule']['rule_id'])
    if event.get('stage')=='BEFORE_ACCEPT':
        reverse(c,o)
    if state=='COMPLETED':
        from aftercare import drain
        drain(c,o)
    save(c,o)
    return result(o)


def result(o, duplicate=False):
    response = dict(order_id=o['order_id'],status=o['state'],duplicate=duplicate)
    if 'splits' in o:
        response.update(settlement_currency=o['currency'],splits=o['splits'])
    return response


@route('orders/create','event_id')
def create(c, p):
    old = find(c,p['order_id'])
    if old and old['state']!='PENDING_CREATE':
        return result(old,True)
    at, known, store = p['ordered_at'], p['recorded_at'], p['store_id']
    require(version(c,'status',store,at,known).get('status','ACTIVE')=='ACTIVE',409,'STORE_INACTIVE')
    merchant, agent = attribution(c,store,at,known)
    r = rule(c,p['country'],at,known)
    apply_contract(c,r,merchant,store,at,known)
    o = dict(p, merchant=merchant, agent=agent, rule=r, state='CREATED',
             currency=r['settlement_currency'],places=r['currency_decimals'],funds_stage='NONE')
    reserve(c,o)
    lock_order(c,o)
    goods(o)
    if p.get('customer_paid') is not None:
        nonnegative(p['customer_paid'])
    for x in (p.get('delivery_pricing') or {}).values():
        nonnegative(x)
    if old:
        return settle(c,o,old['target'],old['event'])
    save(c,o)
    return result(o)


def terminal(c,p,oid,state):
    o = find(c,oid)
    if not o:
        o = dict(order_id=oid,state='PENDING_CREATE',target=state,event=p)
        save(c,o)
        return result(o)
    if o['state']!='CREATED':
        require(o.get('target',o['state'])==state,409,'ALREADY_FINAL')
        return result(o,True)
    return settle(c,o,state,p)


@route('orders/{}/complete','event_id')
def complete(c,p,oid):
    return terminal(c,p,oid,'COMPLETED')


@route('orders/{}/cancel','event_id')
def cancel(c,p,oid):
    require(p['stage'] in ('BEFORE_ACCEPT','PREPARING','RIDER_PICKED_UP'))
    require(p['fault_party'] in ('MERCHANT','PLATFORM','CUSTOMER'))
    return terminal(c,p,oid,'CANCELLED')


@route('settlements/release','release_id')
def release(c,p):
    known = p.get('recorded_at',p['release_until'])
    rows = c.execute("""SELECT data FROM orders WHERE country=? AND stage='PENDING' AND due<=?""",
                     (p['country'],p['release_until'])).fetchall()
    return dict(release_id=p['release_id'],released_orders_count=release_rows(c,rows,known))


def release_rows(c,rows,known,currency=None):
    # Pair every still-pending movement, including reversals from refunds and transfers.
    ready = []
    for row in rows:
        o = json.loads(row[0])
        if currency and currency!=o['currency']:
            continue
        o.update(funds_stage='RELEASED',released=known)
        ready.append((dump(o),o['order_id']))
    for start in range(0,len(ready),400):
        batch = ready[start:start+400]
        ids = [key for raw,key in batch]
        marks = ','.join('?' for _ in ids)
        pending = c.execute(f"""SELECT entity,currency,amount,reference FROM journal
                                  WHERE bucket='pending_balance' AND reference IN ({marks})""",ids).fetchall()
        c.executemany('INSERT INTO journal VALUES(?,?,?,?,?,?)',
                      [(e,cur,'pending_balance',str(-D(v)),known,oid) for e,cur,v,oid in pending])
        check_stage_fault('FAIL_MID_RELEASE')
        c.executemany('INSERT INTO journal VALUES(?,?,?,?,?,?)',
                      [(e,cur,'settled_balance',v,known,oid) for e,cur,v,oid in pending])
        c.executemany("UPDATE orders SET stage='RELEASED',data=? WHERE oid=?",batch)
    return len(ready)


@route('orders/{}/explain',read=True)
def explain(c,p,oid):
    known = p.get('as_of', FUTURE)
    o = find(c,oid)
    require(o and 'store_id' in o and o['recorded_at']<=known,404,'NOT_FOUND')
    authorize(c,o['store_id'])
    merchant,agent = attribution(c,o['store_id'],known,known)
    rows = entries(c,oid,known)
    stage = ('RELEASED' if o.get('released') and o['released']<=known else 'PENDING') if rows else 'NONE'
    return dict(order_id=oid,status=o['state'] if rows else 'CREATED',funds_stage=stage,
                as_of=p.get('as_of'),settlement_currency=o['currency'],fx_rate_used=fmt(o.get('fx_rate') or 1,4),
                rule_id_used=o['rule']['rule_id'],tax_breakdown=o.get('taxes',{}) if rows else {},
                attribution=dict(store_id=o['store_id'],merchant_id_at_occurrence=o['merchant'],
                                 agent_id_at_occurrence=o['agent'],current_merchant_id=merchant,current_agent_id=agent),
                net_splits=net(rows,o['places']),ledger_entries=rows)
