"""Post-fulfilment adjustments, freezes, deductions and recovery."""
from core import (route, require, read_one, once, stamp, dump, visible, fmt, positive,
                  units, rounded, checkpoint, END)
from ledger import pools, mature, transfer, post
from catalog import decimals, authorize, profile
from orders import order
from ownership import liable


@route('orders/{}/adjust-delivery')
def supplement(c, d, oid):
    key = d['adjustment_id']
    old = once(c, 'supplement', key, oid)
    if old:
        return old
    o = order(c, oid)
    require(o and o['status'] == 'COMPLETED', 409, 'NOT_COMPLETED')
    total = units(d['extra_rider_payout'], o['places'])
    platform = positive(d['platform_share_ratio'])
    require(total > 0 and platform + positive(d['agent_share_ratio']) == 1)
    p = rounded(total*platform)
    post(c, o, 'DELIVERY_ADJUSTMENT', [0, 0, -p, p - total, total, 0],
         stamp(d['occurred_at']), stamp(d['recorded_at']), d.get('reason', 'Rider supplement'))
    result = dict(adjustment_id=key, order_id=oid)
    once(c, 'supplement', key, oid, result)
    return result


@route('disputes/open')
def open_dispute(c, d):
    key, oid = d['dispute_id'], d['order_id']
    old = once(c, 'dispute', key, oid)
    if old:
        return old
    o = order(c, oid)
    require(o and o['currency'] == d['currency'], 409, 'ORDER_MISMATCH')
    owner = liable(c, o, stamp(d.get('opened_at', d['recorded_at'])), stamp(d['recorded_at']))
    require(d['merchant_id'] in (o['merchant'], owner['merchant']), 409, 'ORDER_MISMATCH')
    o = owner
    amount = units(d['freeze_amount'], o['places'])
    require(amount >= 0)
    now = stamp(d['recorded_at'])
    c.execute("""INSERT INTO disputes(id,oid,merchant,currency,amount,opened,body)
                 VALUES(?,?,?,?,?,?,?)""", (key, oid, o['merchant'], o['currency'], amount, now, dump(d)))
    transfer(c, [(o['merchant'], o['currency'], 'frozen_balance', amount, now, oid, key)])
    result = dict(dispute_id=key, status='OPEN', frozen_amount=fmt(amount, o['places']))
    once(c, 'dispute', key, oid, result)
    return result


@route('disputes/{}/resolve')
def resolve(c, d, key):
    old = once(c, 'resolution', d['event_id'], key)
    if old:
        return old
    row = read_one(c, 'SELECT * FROM disputes WHERE id=?', key)
    require(row, 404, 'NOT_FOUND')
    require(not row['resolved'], 409, 'ALREADY_RESOLVED')
    verdict = d['verdict']
    require(verdict in ('DISMISS', 'MERCHANT_PENALTY', 'SPLIT_LIABILITY'))
    o = order(c, row['oid'])
    total = 0 if verdict == 'DISMISS' else units(d['penalty_total'], o['places'])
    ratio = positive(d['merchant_penalty_ratio']) if verdict == 'SPLIT_LIABILITY' else 1
    require(total >= 0 and ratio <= 1)
    merchant = rounded(total*ratio)
    now = stamp(d['recorded_at'])
    c.execute('UPDATE disputes SET verdict=?,penalty=?,resolved=? WHERE id=?', (verdict, total, now, key))
    transfer(c, [(row['merchant'], row['currency'], 'frozen_balance', -row['amount'], now, row['oid'], key)])
    checkpoint('FAIL_MID_DISPUTE', 'AFTER_UNFREEZE', 'FAIL_MID_RESOLVE')
    post(c, liable(c, o, stamp(d['occurred_at']), now), 'DISPUTE_PENALTY' if total else 'DISPUTE_DISMISS',
         [0, -merchant, total, merchant - total, 0, 0], stamp(d['occurred_at']), now, verdict, bucket='settled_balance')
    result = dict(dispute_id=key, status='RESOLVED', verdict=verdict)
    once(c, 'resolution', d['event_id'], key, result)
    return result


@route('disputes/{}', 'GET')
def dispute(c, q, key):
    known = visible(q)
    row = read_one(c, 'SELECT * FROM disputes WHERE id=? AND opened<=?', key, known)
    require(row, 404, 'NOT_FOUND')
    authorize(c, row['merchant'], known)
    closed = row['resolved'] and row['resolved'] <= known
    n = decimals(c, row['currency'])
    return dict(dispute_id=key, merchant_id=row['merchant'], currency=row['currency'], order_id=row['oid'],
                status='RESOLVED' if closed else 'OPEN', verdict=row['verdict'] if closed else None,
                frozen_amount=fmt(0 if closed else row['amount'], n), penalty_total=fmt(row['penalty'] if closed else 0, n))


def account_record(c, m, ccy, at):
    node = profile(c, 'org', m, at)
    require(node.get('node_type') == 'MERCHANT', 404, 'INVALID_MERCHANT')
    return dict(oid=None, merchant=m, currency=ccy, rider=None, agent=node['parent_id'], country=node['country'])


def debt(c, m, ccy):
    return pools(c, m, ccy, END)['debt_balance']


@route('value-added/charge')
def charge(c, d):
    m, ccy, key = d['merchant_id'], d['currency'], d['charge_id']
    old = once(c, 'charge', key, m)
    if old:
        return old
    n = decimals(c, ccy)
    fee = units(d['amount_ex_tax'], n)
    require(fee > 0)
    tax = rounded(fee*positive(d['tax_rate']))
    at = stamp(d['occurred_at'])
    before = debt(c, m, ccy)
    payee = account_record(c, m, ccy, at)
    require(d.get('country', payee['country']) == payee['country'])
    post(c, payee, 'VALUE_ADDED', [0, -fee - tax, fee, 0, 0, tax],
         at, stamp(d['recorded_at']), d['service_type'], bucket='settled_balance')
    result = dict(charge_id=key, total_charged=fmt(fee + tax, n), debt_incurred=fmt(debt(c, m, ccy) - before, n))
    once(c, 'charge', key, m, result)
    return result


@route('debt/clawback')
def clawback(c, d):
    m, ccy, key = d['merchant_id'], d['currency'], d['clawback_id']
    old = once(c, 'clawback', key, m)
    if old:
        return old
    n = decimals(c, ccy)
    before = debt(c, m, ccy)
    now = stamp(d['recorded_at'])
    if before:
        mature(c, now, now, key, merchant=m, currency=ccy)
    after = debt(c, m, ccy)
    result = dict(clawback_id=key, merchant_id=m, recovered_amount=fmt(max(before - after, 0), n),
                  remaining_debt=fmt(after, n))
    once(c, 'clawback', key, m, result)
    return result
