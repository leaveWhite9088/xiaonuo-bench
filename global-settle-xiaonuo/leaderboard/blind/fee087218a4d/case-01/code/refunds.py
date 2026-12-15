"""Refund inbox, cumulative line rounding and booking."""
import json
from collections import defaultdict
from decimal import Decimal

from catalog import authorize
from core import (route, read_one, require, stamp, positive, fmt, rounded, allocate,
                  visible, dump, checkpoint, Problem)
from ledger import post
from ownership import liable
from pricing import booked


def portion(amount, used, base):
    return rounded(Decimal(amount)*used/base) if base else 0


def over(ok):
    require(ok, 409, 'OVER_REFUND')


@route('orders/{}/refunds')
def refund(c, d, oid):
    rid = d['refund_id']
    event = d['event_id']
    old = read_one(c, 'SELECT * FROM refunds WHERE id=? OR event=?', rid, event)
    if old:
        require(old['oid'] == oid, 409, 'EVENT_CONFLICT')
        return dict(order_id=oid, refund_id=old['id'], duplicate=True, status=old['status'])
    require(d['reason'] in ('FOOD_QUALITY', 'MERCHANT_DELAY', 'MISSING_ITEM', 'GOODWILL', 'ORDER_ABORTED'))
    for key in ('refund_items_amount', 'refund_delivery_amount', 'refund_tax_amount', 'total_refund_to_customer'):
        if d.get(key) is not None:
            positive(d[key])
    for line in d.get('line_refunds') or []:
        positive(line['refund_amount'])
    if d.get('fx_rate') is not None:
        positive(d['fx_rate'], zero=False)
    stamp(d['refunded_at'])
    o = read_one(c, 'SELECT * FROM orders WHERE oid=?', oid)
    require(not o or o['status'] != 'CANCELLED', 409, 'CANCELLED')
    c.execute('INSERT INTO refunds(id,event,oid,status,body,recorded) VALUES(?,?,?,?,?,?)',
              (rid, event, oid, 'PENDING_ORDER', dump(d), stamp(d['recorded_at'])))
    status = 'PENDING_ORDER'
    if o and o['status'] == 'COMPLETED':
        apply_refund(c, dict(o), d)
        status = 'APPLIED'
    return dict(order_id=oid, refund_id=rid, duplicate=False, status=status)


def drain(c, o):
    queued = c.execute("""SELECT id,body FROM refunds WHERE oid=? AND status='PENDING_ORDER'
                         ORDER BY rowid""", (o['oid'],)).fetchall()
    for row in queued:
        # A pre-create message cannot be checked against its lines until now.
        # Invalid pending requests must not poison a valid order.
        c.execute('SAVEPOINT pending_refund')
        try:
            apply_refund(c, o, json.loads(row['body']))
        except Problem as exc:
            if exc.status >= 500:
                raise
            c.execute('ROLLBACK TO pending_refund')
            c.execute("UPDATE refunds SET status='REJECTED' WHERE id=?", (row['id'],))
        finally:
            c.execute('RELEASE pending_refund')


def apply_refund(c, o, d):
    calc = json.loads(o['calculation'])
    body = json.loads(o['body'])
    inclusive = json.loads(o['rule'])['tax_mode'] == 'INCLUSIVE'
    scale = positive(body.get('fx_rate') or '1')*10**o['places']
    def money(x):
        return rounded(positive(x or 0)*scale)

    previous = read_one(c, """SELECT snapshot FROM refunds WHERE oid=? AND status='APPLIED'
                           ORDER BY rowid DESC LIMIT 1""", o['oid'])
    rows = calc['rows']
    state = json.loads(previous[0]) if previous else dict(items=[0]*len(rows), delivery=0,
                  cash=0, net=0, tax=0, rider=0, aborted_delivery=0, merchant_delivery=0)
    by_id = {row['line_id']:i for i, row in enumerate(rows)}
    remaining = [row['gross'] - used for row, used in zip(rows, state['items'])]
    if d.get('line_refunds'):
        parts = [0]*len(rows)
        for item in d['line_refunds']:
            require(item.get('line_id') in by_id)
            parts[by_id[item['line_id']]] += money(item['refund_amount'])
    else:
        parts = allocate(money(d.get('refund_items_amount')), remaining)
    over(all(part <= room for part, room in zip(parts, remaining)))
    cash, m, _, a, r, tax = calc['splits']
    delivery = calc.get('delivery', money(body.get('delivery_pricing', {}).get('customer_delivery_fee')))
    fee = money(d.get('refund_delivery_amount'))
    over(state['delivery'] + fee <= delivery)
    taxes = defaultdict(int)
    reversed_net = 0
    for i, (line, part) in enumerate(zip(rows, parts)):
        before = state['items'][i]
        after = before + part
        gross = line['gross']
        tax_part = portion(line['tax'], after, gross) - portion(line['tax'], before, gross)
        taxes[line['category']] -= tax_part
        reversed_net += portion(line.get('basis', gross), after, gross) - (portion(line.get('basis', gross), before, gross))
        if inclusive:
            reversed_net -= tax_part
    tax_delta = -sum(taxes.values())
    if not inclusive and d.get('refund_tax_amount') is not None:
        tax_delta = money(d['refund_tax_amount'])
    amount = sum(parts) + fee + (0 if inclusive else tax_delta)
    if d.get('total_refund_to_customer') is not None:
        amount = money(d['total_refund_to_customer'])
    over(amount > 0 and amount + state['cash'] <= cash)
    state['cash'] += amount
    p_fee, a_fee = booked(o)
    gmv = o['gmv']
    if d['reason'] == 'GOODWILL':
        splits = [-amount, 0, -amount, 0, 0, 0]
        taxes.clear()
    else:
        abort = d['reason'] == 'ORDER_ABORTED'
        state['items'] = [old + part for old, part in zip(state['items'], parts)]
        state['delivery'] += fee
        state['aborted_delivery' if abort else 'merchant_delivery'] += fee
        full = abort and state['cash'] == cash and not state['merchant_delivery']
        if full:
            # Close even a free delivery or a fully discounted item.
            reversed_net = calc['net'] - state['net']
            state['items'] = [row['gross'] for row in rows]
            tax_delta = tax - state['tax']
        if sum(taxes.values()) != -tax_delta:
            taxes = dict(zip(taxes, allocate(-tax_delta, [-x for x in taxes.values()])))
        over(state['tax'] + tax_delta <= tax)
        state['tax'] += tax_delta
        net = calc['net']
        used = state['net'] + reversed_net
        over(used <= net)
        new_gmv = 0 if full else calc.get('gmv', net) - portion(calc.get('gmv', net), used, net)
        # Keep booked corrections separate from the original commission schedule.
        orig_a = calc.get('commission_a', a)
        orig_p = calc.get('commission_p', net - m - orig_a)
        dp = p_fee if not new_gmv else portion(orig_p, used, net) - portion(orig_p, state['net'], net)
        da = a_fee if not new_gmv else portion(orig_a, used, net) - portion(orig_a, state['net'], net)
        agent_rebate = portion(orig_a - a, used, net) - portion(orig_a - a, state['net'], net)
        state['net'] = used
        rider_taken = r if full else portion(r, state['aborted_delivery'], delivery)
        dr = rider_taken - state['rider']
        state['rider'] = rider_taken
        dm = reversed_net - dp - da + (0 if abort else fee)
        agent = da - agent_rebate
        splits = [-amount, -dm, -amount + dm + agent + dr + tax_delta, -agent, -dr, -tax_delta]
        p_fee, a_fee, gmv = p_fee - dp, a_fee - da, new_gmv
    now = max(o['recorded'], stamp(d['recorded_at']))
    if d.get('fx_rate') is not None:
        override = positive(d['fx_rate'], zero=False)
        adjusted = rounded(override*amount*10**o['places']/scale)
        splits[2] += amount - adjusted
        splits[0], amount = -adjusted, adjusted
    at = stamp(d['refunded_at'])
    post(c, liable(c, o, at, now), 'REFUND', splits, at, now, d['reason'], categories=taxes)
    checkpoint('FAIL_MID_REFUND', 'AFTER_REFUND_LEDGER')
    c.execute("""UPDATE refunds SET status='APPLIED',cash=?,snapshot=?,recorded=? WHERE id=?""",
              (amount, dump(state), now, d['refund_id']))
    c.execute('UPDATE orders SET gmv=?,commission_p=?,commission_a=? WHERE oid=?',
              (gmv, p_fee, a_fee, o['oid']))
    o.update(gmv=gmv, commission_p=p_fee, commission_a=a_fee)


@route('orders/{}/refunds', 'GET')
def history(c, q, oid):
    known = visible(q)
    o = read_one(c, 'SELECT * FROM orders WHERE oid=? AND created<=?', oid, known)
    require(o, 404, 'NOT_FOUND')
    authorize(c, o['store'], known)
    n = o['places']
    items = []
    total = 0
    for row in c.execute('SELECT * FROM refunds WHERE oid=? AND recorded<=? ORDER BY rowid', (oid, known)):
        d = json.loads(row['body'])
        total += row['cash'] or 0
        items.append(dict(refund_id=row['id'], reason=d['reason'], status=row['status'],
                          total_refund_to_customer=fmt(row['cash'] or 0, n), refunded_at=d['refunded_at']))
    return dict(order_id=oid, refund_count=len(items), refunded_total=fmt(total, n), refunds=items)
