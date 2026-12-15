"""Creation and terminal events join under the same transaction as financial posting."""
import json
from core import (route, require, stamp, read_one, dump, fmt, later, visible,
                  once, checkpoint, END, positive)
from catalog import profile, contracted, authorize
from promotions import reserve, restore
from fx import quote
from ownership import liable
from refunds import drain
from pricing import price, validate
from ledger import post, amounts, entries, COLUMNS


def order(c, oid):
    row = read_one(c, 'SELECT * FROM orders WHERE oid=?', oid)
    return dict(row) if row else None


def ownership(c, store, at=END, known=END):
    merchant = profile(c, 'org', store, at, known).get('parent_id')
    return merchant, profile(c, 'org', merchant, at, known).get('parent_id')


@route('orders/create')
def create(c, d):
    oid = d['order_id']
    old = once(c, 'create', d['event_id'], oid)
    if old:
        return old
    existing = order(c, oid)
    if existing:
        return dict(order_id=oid, status=existing['status'], duplicate=True)
    validate(d)
    placed, known = stamp(d['ordered_at']), stamp(d['recorded_at'])
    store = d['store_id']
    merchant, agent = ownership(c, store, placed, known)
    require(merchant and agent, 404, 'UNKNOWN_STORE')
    require(profile(c, 'status', store, placed, known).get('status', 'ACTIVE') == 'ACTIVE',
            409, 'STORE_NOT_ACTIVE')
    rule = contracted(c, d['country'], store, merchant, placed, known)
    if d.get('fx_rate') is None:
        d['fx_rate'] = quote(c, d.get('order_currency') or rule['settlement_currency'],
                             rule['settlement_currency'], d['ordered_at'][:10], known)[1]
    reserve(c, d, rule, placed, known)
    if rule['tax_mode'] == 'INCLUSIVE' and d.get('tax_charged') is not None:
        gross = sum(positive(x['unit_price'])*x['qty'] for x in d['lines'])
        require(positive(d['tax_charged']) <= gross, 400, 'INVALID_TAX')
    c.execute("""INSERT INTO orders(oid,country,store,merchant,agent,rider,placed,created,
                body,currency,places,rule) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (oid, d['country'], store, merchant, agent, d.get('rider_id'), placed, known, dump(d),
               rule['settlement_currency'], rule['currency_decimals'], dump(rule)))
    checkpoint('AFTER_ORDER_CREATE')
    result = dict(order_id=oid, duplicate=False, status='CREATED')
    pending = read_one(c, 'SELECT * FROM waiting WHERE oid=?', oid)
    if pending:
        result = settle(c, order(c, oid), pending['action'], json.loads(pending['body']))
        c.execute('DELETE FROM waiting WHERE oid=?', (oid,))
    once(c, 'create', d['event_id'], oid, result)
    return result


@route('orders/{}/complete')
def complete(c, d, oid):
    stamp(d['completed_at'])
    return terminal(c, d, oid, 'COMPLETED')


@route('orders/{}/cancel')
def cancel(c, d, oid):
    stamp(d['cancelled_at'])
    require(d['stage'] in ('BEFORE_ACCEPT', 'PREPARING', 'RIDER_PICKED_UP')
            and d['fault_party'] in ('CUSTOMER', 'MERCHANT', 'PLATFORM'))
    return terminal(c, d, oid, 'CANCELLED')


def terminal(c, d, oid, status):
    stamp(d['recorded_at'])
    once(c, 'terminal', d['event_id'], oid)
    o = order(c, oid)
    if not o:
        pending = read_one(c, 'SELECT * FROM waiting WHERE oid=?', oid)
        require(not pending or pending['action'] == status, 409, 'ALREADY_FINAL')
        if not pending:
            c.execute('INSERT INTO waiting VALUES(?,?,?)', (oid, status, dump(d)))
        result = dict(order_id=oid, status='PENDING_CREATE', duplicate=bool(pending))
    elif o['status'] != 'CREATED':
        require(o['status'] == status, 409, 'ALREADY_FINAL')
        result = dict(order_id=oid, status=status, duplicate=True, settlement_currency=o['currency'],
                      splits=amounts(json.loads(o['calculation'])['splits'], o['places']))
    else:
        result = settle(c, o, status, d)
    once(c, 'terminal', d['event_id'], oid, result)
    return result


def settle(c, o, status, d):
    at = stamp(d.get('completed_at') or d.get('cancelled_at'))
    recorded = max(stamp(d['recorded_at']), o['created'])
    rule = json.loads(o['rule'])
    o['rider'] = d.get('rider_id') or o['rider']
    gold = profile(c, 'rider', o['rider'], at, recorded).get('tier') == 'GOLD'
    prior = read_one(c, """SELECT coalesce(sum(gmv),0) FROM orders WHERE merchant=? AND country=?
                       AND finished>=? AND finished<?""", o['merchant'], o['country'],
                     at[:7], at[:7] + 'Z')[0]
    calc = price(json.loads(o['body']), rule, d, gold, prior)
    due = later(at, rule['settlement_delay_days'])
    completed = status == 'COMPLETED'
    c.execute("""UPDATE orders SET status=?,rider=?,finished=?,recorded=?,due=?,terminal=?,
               calculation=?,gmv=?,commission_p=?,commission_a=? WHERE oid=?""",
              (status, o['rider'], at, recorded, due, dump(d), dump(calc),
               calc['gmv'] if completed else 0, calc['commission_p'], calc['commission_a'], o['oid']))
    post(c, liable(c, o, at, recorded), 'SETTLEMENT' if completed else 'CANCELLATION', calc['splits'], at, recorded,
         'Order completion settlement' if completed else f"Cancellation: {d['stage']} / {d['fault_party']}")
    if completed:
        drain(c, order(c, o['oid']))
    else:
        c.execute("""UPDATE refunds SET status='REJECTED',recorded=max(recorded,?)
                     WHERE oid=? AND status='PENDING_ORDER'""", (recorded, o['oid']))
        if d['stage'] == 'BEFORE_ACCEPT':
            restore(c, o['oid'], recorded)
    return dict(order_id=o['oid'], duplicate=False, status=status, settlement_currency=o['currency'],
                splits=amounts(calc['splits'], o['places']))


@route('orders/{}/explain', 'GET')
def explain(c, q, oid):
    o = order(c, oid)
    known = visible(q)
    require(o and o['created'] <= known, 404, 'NOT_FOUND')
    authorize(c, o['store'], known)
    m, a = ownership(c, o['store'], known, known)
    rows = c.execute('SELECT * FROM journal WHERE oid=? AND recorded<=? ORDER BY seq',
                     (oid, known)).fetchall()
    splits = [sum(r[k] for r in rows) for k in COLUMNS]
    n = o['places']
    stage = 'RELEASED' if o['released'] and o['released'] <= known else 'PENDING'
    taxes = {}
    finished = o['recorded'] and o['recorded'] <= known
    if finished:
        for line in json.loads(o['calculation'])['rows']:
            cat = line['category']
            taxes[cat] = taxes.get(cat, 0) + line['tax']
    for row in rows:
        for cat, value in json.loads(row['categories'] or '{}').items():
            taxes[cat] = taxes.get(cat, 0) + value
    return dict(order_id=oid, status=o['status'] if finished else 'CREATED',
                funds_stage=stage if finished else 'NONE', as_of=q.get('as_of'),
                settlement_currency=o['currency'], rule_id_used=json.loads(o['rule'])['rule_id'],
                fx_rate_used=json.loads(o['body']).get('fx_rate') or '1.0000',
                attribution=dict(store_id=o['store'], merchant_id_at_occurrence=o['merchant'],
                                 agent_id_at_occurrence=o['agent'], current_merchant_id=m, current_agent_id=a),
                tax_breakdown={k:fmt(v, n) for k, v in taxes.items()},
                net_splits=amounts(splits, n), ledger_entries=entries(rows, n))
