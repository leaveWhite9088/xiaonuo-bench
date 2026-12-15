"""Immutable five-party journal plus an independent history of account movements."""
from core import (route, fmt, read_one, once, require, stamp, visible, checkpoint, dump, display)
from catalog import decimals, authorize
from periods import resolve_period

SPLIT_KEYS = ('customer_paid', 'merchant_net', 'platform_net', 'agent_net', 'rider_net', 'tax_amount')
DELTA_KEYS = ('customer_cash_delta', 'merchant_delta', 'platform_delta', 'agent_delta', 'rider_delta', 'tax_delta')
COLUMNS = ('cash', 'm', 'p', 'a', 'r', 'tax')
POOLS = ('pending_balance', 'settled_balance', 'frozen_balance', 'debt_balance',
         'withdrawn_total', 'pending_withdrawal')


def amounts(values, n, keys=SPLIT_KEYS):
    return {k:fmt(v, n) for k, v in zip(keys, values)}


def transfer(c, moves):
    c.executemany('INSERT INTO moves VALUES(?,?,?,?,?,?,?)', [m for m in moves if m[3]])


def post(c, o, kind, splits, at, recorded, reason, period=None, bucket=None, categories=None):
    require(sum(splits[1:]) == splits[0], 500, 'UNBALANCED')
    period = resolve_period(c, o['country'], period or at[:7], recorded)
    seq = c.execute("""INSERT INTO journal(oid,type,period,currency,merchant,agent,rider,
                        cash,m,p,a,r,tax,occurred,recorded,reason,categories,country)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (o['oid'], kind, period, o['currency'], o['merchant'], o['agent'],
                     o['rider'], *splits, at, recorded, reason, dump(categories) if categories else None, o['country'])).lastrowid
    checkpoint('FAIL_MID_SETTLEMENT', 'AFTER_LEDGER', 'AFTER_LEDGER_WRITE')
    pool = bucket or ('settled_balance' if o.get('released') else 'pending_balance')
    transfers = []
    for key, amount in zip(('merchant', 'agent', 'rider'), (splits[1], splits[3], splits[4])):
        if amount and o[key]:
            # Backdated adjustments belong to pending until the actual release.
            if bucket is None and o.get('released') and recorded < o['released']:
                transfers.extend([
                    (o[key], o['currency'], 'pending_balance', amount, recorded, o['oid'], str(seq)),
                    (o[key], o['currency'], 'pending_balance', -amount, o['released'], o['oid'], str(seq)),
                    (o[key], o['currency'], pool, amount, o['released'], o['oid'], str(seq))])
            else:
                transfers.append((o[key], o['currency'], pool, amount, recorded, o['oid'], str(seq)))
    transfer(c, transfers)
    return seq


def entries(rows, n):
    return [dict(entry_id=f"LE_{r['seq']}", order_id=r['oid'], entry_type=r['type'],
                 period=r['period'], country=r['country'], currency=r['currency'], merchant_id=r['merchant'],
                 agent_id=r['agent'], rider_id=r['rider'], occurred_at=display(r['occurred']),
                 recorded_at=display(r['recorded']), explanation=r['reason'],
                 **amounts([r[key] for key in COLUMNS], n, DELTA_KEYS)) for r in rows]


def pools(c, entity, ccy, known):
    return available(dict(c.execute("""SELECT bucket,sum(amount) FROM moves WHERE entity=?
                             AND currency=? AND recorded<=? GROUP BY bucket""", (entity, ccy, known))))


def available(totals):
    balances = dict.fromkeys(POOLS, 0) | totals
    free = balances['settled_balance'] - balances['pending_withdrawal'] - balances['withdrawn_total']
    balances['debt_balance'] = max(-free, 0)
    balances['available_balance'] = max(free - balances['frozen_balance'], 0)
    balances['settled_balance'] = max(balances['settled_balance'], 0)
    return balances


@route('accounts/{}/balance', 'GET')
def balance(c, q, key):
    known = visible(q)
    authorize(c, key, known)
    ccy = q['currency']
    n = decimals(c, ccy)
    return dict(entity_id=key, currency=ccy, as_of=q.get('as_of'),
                **{k:fmt(v, n) for k, v in pools(c, key, ccy, known).items()})


@route('settlements/release')
def release(c, d):
    rid, cc = d['release_id'], d['country']
    old = once(c, 'release', rid, cc)
    if old:
        return old
    now, cutoff = stamp(d['recorded_at']), stamp(d['release_until'])
    count = mature(c, now, cutoff, rid, cc)
    result = dict(release_id=rid, released_orders_count=count)
    once(c, 'release', rid, cc, result)
    return result


def mature(c, now, cutoff, rid, cc=None, merchant=None, currency=None):
    where = 'o.country=?' if cc else """o.oid IN
             (SELECT oid FROM moves WHERE entity=? AND currency=? AND bucket='pending_balance'
              GROUP BY oid HAVING sum(amount)>0)"""
    args = (cc, cutoff) if cc else (merchant, currency, cutoff)
    pending = c.execute(f"""SELECT m.entity,m.currency,m.oid,sum(m.amount)
                           FROM orders o JOIN moves m ON o.oid=m.oid
                           WHERE {where} AND o.released IS NULL AND o.due<=?
                             AND m.bucket='pending_balance'
                           GROUP BY m.oid,m.entity,m.currency""", args).fetchall()
    moves = []
    for entity, ccy, oid, amount in pending:
        moves.extend([(entity, ccy, 'pending_balance', -amount, now, oid, rid),
                      (entity, ccy, 'settled_balance', amount, now, oid, rid)])
    count = c.execute(f"""UPDATE orders AS o SET released=? WHERE {where}
                         AND released IS NULL AND due<=?""", (now, *args)).rowcount
    checkpoint('FAIL_MID_RELEASE', 'AFTER_RELEASE_BALANCES')
    transfer(c, moves)
    return count
