"""Historical read model. One snapshot transaction; no per-order queries."""
import json
from collections import defaultdict

from db import get_actor_id
from core import route, require, visible, fmt, stamp, units, display
from ledger import entries, available
from treasury import withdrawal_view


def campaign_views(c, known, n):
    sets = {}
    for key, body in c.execute("""SELECT id,payload FROM profiles WHERE kind='campaign' AND effective<=?
                              AND recorded<=? ORDER BY id,effective,recorded""", (known, known)):
        sets[key] = json.loads(body)
    used = dict(c.execute("""SELECT id,sum(amount) FROM subsidies WHERE recorded<=?
                        AND (returned IS NULL OR returned>?) GROUP BY id""", (known, known)))
    for key, data in sets.items():
        cur = data['currency']
        cap = units(data['budget_cap'], n(cur))
        spent = used.get(key, 0)
        yield dict(campaign_id=key, currency=cur, budget_cap=fmt(cap, n(cur)), budget_used=fmt(spent, n(cur)),
                   budget_remaining=fmt(cap - spent, n(cur)))


def account_views(c, known, n):
    balances = defaultdict(dict)
    for entity, cur, bucket, amount in c.execute("""SELECT entity,currency,bucket,sum(amount)
                           FROM moves WHERE recorded<=? GROUP BY entity,currency,bucket""", (known,)):
        balances[entity, cur][bucket] = amount
    for (entity, cur), totals in balances.items():
        yield dict(entity_id=entity, currency=cur, **{k:fmt(v, n(cur)) for k, v in available(totals).items()})


def order_views(c, known, waiting):
    for row in c.execute('SELECT * FROM orders ORDER BY oid'):
        if row['created'] > known:
            if row['terminal'] and stamp(json.loads(row['terminal'])['recorded_at']) <= known:
                waiting.append(dict(order_id=row['oid'], event_type=row['status'], status='PENDING_CREATE'))
            continue
        finished = row['recorded'] and row['recorded'] <= known
        released = row['released'] and row['released'] <= known
        yield dict(order_id=row['oid'], country=row['country'], store_id=row['store'],
                   status=row['status'] if finished else 'CREATED', settlement_currency=row['currency'],
                   funds_stage=('RELEASED' if released else 'PENDING') if finished else 'NONE')


@route('audit/snapshot', 'GET')
def snapshot(c, q):
    require(get_actor_id() == 'HQ', 403, 'FORBIDDEN')
    known = visible(q)
    precision = dict(c.execute('SELECT currency,places FROM rules'))
    def n(cur):
        return precision.get(cur, 0 if cur in ('JPY', 'KRW') else 2)

    waiting = []
    for row in c.execute('SELECT * FROM waiting ORDER BY rowid'):
        if stamp(json.loads(row['body'])['recorded_at']) <= known:
            waiting.append(dict(order_id=row['oid'], event_type=row['action'], status='PENDING_CREATE'))
    for row in c.execute("SELECT * FROM refunds WHERE status='PENDING_ORDER' OR recorded>?", (known,)):
        if stamp(json.loads(row['body'])['recorded_at']) <= known:
            waiting.append(dict(order_id=row['oid'], refund_id=row['id'], event_type='REFUND', status='PENDING_ORDER'))
    orders = list(order_views(c, known, waiting))
    ledger = [entries([row], n(row['currency']))[0] for row in c.execute(
                'SELECT * FROM journal WHERE recorded<=? ORDER BY seq', (known,))]
    closed = [dict(country=cc, period=m, closed_at=display(t)) for cc, m, t in c.execute(
                'SELECT * FROM closures WHERE closed<=? ORDER BY country,period', (known,))]
    withdrawals = [withdrawal_view(row, n(row['currency']), n(row['payout_currency']), known)
                   for row in c.execute('SELECT * FROM withdrawals WHERE recorded<=? ORDER BY rowid', (known,))]
    bank = []
    for row in c.execute('SELECT * FROM bank WHERE recorded<=? ORDER BY rowid', (known,)):
        places = n(row['currency'])
        status = row['status'] if row['resolved'] and row['resolved'] <= known else 'UNMATCHED'
        bank.append(dict(bank_txn_id=row['id'], entity_id=row['entity'], currency=row['currency'],
                         paid_amount=fmt(row['paid'], places), bank_fee=fmt(row['fee'], places), status=status,
                         matched_withdrawal_ids=json.loads(row['matched']) if status == 'MATCHED' else []))
        if status == 'UNMATCHED':
            waiting.append(dict(bank_txn_id=row['id'], event_type='BANK_STATEMENT', status=status))
    return dict(as_of=q.get('as_of'), orders=orders, ledger_entries=ledger,
                accounts=list(account_views(c, known, n)), campaigns=list(campaign_views(c, known, n)),
                withdrawals=withdrawals, bank_statements=bank, closed_periods=closed, pending_out_of_order=waiting)
