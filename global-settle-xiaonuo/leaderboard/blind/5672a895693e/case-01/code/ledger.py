"""Each posting is immutable. Only paired movements change custody of funds."""
import json
from collections import defaultdict
from uuid import uuid4
from core import DDL, D, fmt, dump, route, precision, authorize, FUTURE
from db import check_stage_fault

DDL.extend([
    """CREATE TABLE IF NOT EXISTS closed (
        country TEXT, period TEXT, closed_at TEXT, entry_count INTEGER, PRIMARY KEY(country,period))""",
    """CREATE TABLE IF NOT EXISTS ledger (
        oid TEXT, period TEXT, known TEXT, data TEXT)""",
    "CREATE INDEX IF NOT EXISTS ledger_by_order ON ledger(oid,known)",
    """CREATE TABLE IF NOT EXISTS journal (
        entity TEXT, currency TEXT, bucket TEXT, amount TEXT, known TEXT, reference TEXT)""",
    "CREATE INDEX IF NOT EXISTS history ON journal(entity,currency,known)",
    "CREATE INDEX IF NOT EXISTS by_source ON journal(reference,bucket)"
])

PARTS = ('customer_paid','merchant_net','platform_net','agent_net','rider_net','tax_amount')
DELTAS = ('customer_cash_delta','merchant_delta','platform_delta','agent_delta','rider_delta','tax_delta')
BUCKETS = ('pending_balance','settled_balance','frozen_balance','debt_balance','withdrawn_total','pending_withdrawal')


def move(c, entity, currency, bucket, amount, known, ref):
    if entity and D(amount):
        c.execute('INSERT INTO journal VALUES (?,?,?,?,?,?)', (entity,currency,bucket,str(amount),known,ref))


def resolve_period(c,country,at,known):
    period = at[:7]
    closed = {r[0] for r in c.execute('SELECT period FROM closed WHERE country=?',(country,))}
    if period in closed:
        period = max(period,known[:7])
        while period in closed:
            year,month = map(int,period.split('-'))
            period = f"{year+(month==12):04d}-{month%12+1:02d}"
    return period


def post(c, o, amounts, kind, at, known, explanation):
    currency, places = o['currency'], o['places']
    values = [fmt(amounts[k], places) for k in PARTS]
    if D(values[0]) != sum(map(D,values[1:])):
        raise ArithmeticError('unbalanced transaction')
    entry = dict(entry_id=uuid4().hex, order_id=o['order_id'], entry_type=kind,
                 period=resolve_period(c,o.get('country'),at,known), currency=currency, merchant_id=o['merchant'], agent_id=o['agent'],
                 rider_id=o.get('rider_id'), occurred_at=at, recorded_at=known, explanation=explanation,
                 store_id=o.get('store_id'), country=o.get('country'),
                 categories=o.get('taxes',{}) if kind in ('SETTLEMENT','CANCELLATION') else o.get('tax_delta_categories',{}),
                 **dict(zip(DELTAS,values)))
    c.execute('INSERT INTO ledger VALUES(?,?,?,?)', (o['order_id'],entry['period'],known,dump(entry)))
    check_stage_fault('FAIL_MID_SETTLEMENT')
    bucket = 'settled_balance' if o['funds_stage']=='RELEASED' else 'pending_balance'
    for entity, value in zip((o['merchant'], 'PLATFORM', o['agent'], o.get('rider_id'), 'TAX'), values[1:]):
        move(c, entity, currency, bucket, value, known, o['order_id'])
    return entry


def entries(c, oid, known=FUTURE):
    return [json.loads(r[0]) for r in c.execute(
        'SELECT data FROM ledger WHERE oid=? AND known<=? ORDER BY rowid', (oid,known))]


def net(rows, places):
    return {k:fmt(sum(D(row[field]) for row in rows), places) for k,field in zip(PARTS,DELTAS)}


def balances(c, entity, currency, known=FUTURE):
    totals = defaultdict(lambda: D(0))
    for k,amount in c.execute('SELECT bucket,amount FROM journal WHERE entity=? AND currency=? AND known<=?',
                              (entity,currency,known)):
        totals[k] += D(amount)
    equity = totals['settled_balance'] - totals['pending_withdrawal'] - totals['withdrawn_total']
    return finalize_balances(totals,equity)


def finalize_balances(totals,equity):
    totals['debt_balance'] = max(0,-equity)
    totals['available_balance'] = max(0,equity-totals['frozen_balance'])
    return totals


@route('accounts/{}/balance', read=True)
def balance(c, p, entity):
    authorize(c, entity)
    cur = p['currency']
    b = balances(c, entity, cur, p.get('as_of', FUTURE))
    n = precision(c, cur)
    return dict(entity_id=entity, currency=cur, as_of=p.get('as_of'),
                **{k:fmt(b[k],n) for k in BUCKETS+('available_balance',)})
