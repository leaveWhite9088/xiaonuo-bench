"""Withdrawals, deterministic bank matching and return accounting."""
import json

from catalog import profile, decimals
from core import (route, stamp, read_one, require, once, units, fmt, rounded, positive,
                  dump, checkpoint, END, Problem)
from fx import quote
from ledger import pools, transfer, post


def withdrawal_view(row, n, pn, known=END):
    status = 'PENDING'
    if row['matched'] and row['matched'] <= known:
        status = 'RECONCILED'
    if row['returned'] and row['returned'] <= known:
        status = 'RETURNED'
    return dict(withdrawal_id=row['id'], entity_id=row['entity'], currency=row['currency'], status=status,
                amount=fmt(row['amount'], n), payout_currency=row['payout_currency'], payout_amount=fmt(row['payout'], pn))


@route('withdrawals/request')
def request(c, d):
    key, entity, ccy = d['withdrawal_id'], d['entity_id'], d['currency']
    payout = d.get('payout_currency') or ccy
    n = decimals(c, ccy)
    pn = n if ccy == payout else decimals(c, payout)
    row = read_one(c, 'SELECT * FROM withdrawals WHERE id=?', key)
    if row:
        require((entity, ccy, payout) == (row['entity'], row['currency'], row['payout_currency']), 409, 'ID_CONFLICT')
        return withdrawal_view(row, n, pn) | {'duplicate': True}
    amount = units(d['amount'], n)
    require(amount > 0 and positive(d['amount'])*10**n == amount)
    balance = pools(c, entity, ccy, END)
    require(not balance['debt_balance'] and amount <= balance['available_balance'], 409, 'INSUFFICIENT_FUNDS')
    now, at = stamp(d['recorded_at']), stamp(d['requested_at'])
    net = quote(c, ccy, payout, d['requested_at'][:10], now)[3]
    paid = rounded(amount*net*10**pn/10**n)
    require(paid > 0)
    c.execute('INSERT INTO withdrawals VALUES(?,?,?,?,?,?,?,?,NULL,NULL)',
              (key, entity, ccy, amount, payout, paid, at, now))
    checkpoint('FAIL_MID_WITHDRAWAL', 'AFTER_WITHDRAWAL_INSERT')
    transfer(c, [(entity, ccy, 'pending_withdrawal', amount, now, None, key)])
    waiting = c.execute("""SELECT * FROM bank WHERE entity=? AND currency=? AND status='UNMATCHED'
                           ORDER BY rowid""", (entity, payout)).fetchall()
    for statement in waiting:
        match(c, statement, max(now, statement['recorded']))
    row = read_one(c, 'SELECT * FROM withdrawals WHERE id=?', key)
    return withdrawal_view(row, n, pn) | {'duplicate': False}


def subset_sum(candidates, target):
    """Sparse dynamic programming. Each amount is reached with an immutable prefix."""
    reached = {0:None}
    for row in candidates:
        amount = row['payout']
        if amount > target:
            continue
        for total in list(reached):
            new = total + amount
            if new > target or new in reached:
                continue
            reached[new] = total, row
            if new == target:
                result = []
                while new:
                    new, item = reached[new]
                    result.append(item)
                return result[::-1]
    return []


def match(c, statement, now):
    key = statement['id']
    entity, ccy = statement['entity'], statement['currency']
    ids = json.loads(statement['requested'])
    target = statement['paid'] + statement['fee']
    if ids:
        found = {r['id']:r for r in c.execute("""SELECT * FROM withdrawals
                        WHERE id IN (SELECT value FROM json_each(?))""", (statement['requested'],))}
        if len(found) != len(ids):
            return 'UNMATCHED', []
        batch = [found[key] for key in ids]
    else:
        candidates = c.execute("""SELECT * FROM withdrawals WHERE entity=? AND payout_currency=?
                         AND matched IS NULL AND returned IS NULL ORDER BY requested,id""", (entity, ccy))
        batch = subset_sum(candidates, target)
        if not batch:
            return 'UNMATCHED', []
    status, matched = 'MISMATCH', []
    now = max(now, max(row['recorded'] for row in batch))
    if (all(r['entity'] == entity and r['payout_currency'] == ccy and not r['matched'] and not r['returned']
            for r in batch) and sum(r['payout'] for r in batch) == target):
        matched = [r['id'] for r in batch]
        status = 'MATCHED'
        c.executemany('UPDATE withdrawals SET matched=? WHERE id=?', [(now, k) for k in matched])
        checkpoint('FAIL_MID_RECONCILIATION', 'FAIL_MID_BANK_BATCH', 'AFTER_WITHDRAWAL_MATCH')
        moves = []
        for r in batch:
            moves.extend([(entity, r['currency'], 'pending_withdrawal', -r['amount'], now, None, r['id']),
                          (entity, r['currency'], 'withdrawn_total', r['amount'], now, None, r['id'])])
        transfer(c, moves)
    c.execute('UPDATE bank SET status=?,resolved=?,matched=? WHERE id=?', (status, now, dump(matched), key))
    return status, matched


def import_one(c, d, now):
    key, entity, ccy = d['bank_txn_id'], d['entity_id'], d['currency']
    old = read_one(c, 'SELECT * FROM bank WHERE id=?', key)
    if old:
        require(entity == old['entity'], 409, 'ID_CONFLICT')
        return old['status'], json.loads(old['matched'] or '[]')
    n = decimals(c, ccy)
    paid = positive(d['paid_amount'])*10**n
    fee = positive(d.get('bank_fee') or 0)*10**n
    ids = d.get('withdrawal_ids') or []
    require(int(paid) == paid and int(fee) == fee and paid + fee > 0)
    require(isinstance(ids, list) and len(set(ids)) == len(ids))
    c.execute("""INSERT INTO bank VALUES(?,?,?,?,?,?,?,'UNMATCHED',NULL,NULL)""",
              (key, entity, ccy, int(paid), int(fee), now, dump(ids)))
    return match(c, read_one(c, 'SELECT * FROM bank WHERE id=?', key), now)


@route('reconciliation/bank-statements')
def statements(c, d):
    key = d['batch_id']
    old = once(c, 'bank', key, key)
    if old:
        return old
    results = []
    now = stamp(d['recorded_at'])
    for item in d['statements']:
        try:
            status, ids = import_one(c, item, now)
        except Problem:
            if d.get('atomic', True):
                raise
            status, ids = 'MISMATCH', []
        results.append(dict(bank_txn_id=item['bank_txn_id'], status=status, matched_withdrawal_ids=ids))
        checkpoint('FAIL_MID_BANK_STATEMENTS', 'AFTER_BANK_STATEMENT')
    result = dict(batch_id=key, results=results)
    once(c, 'bank', key, key, result)
    return result


def payee(c, entity, ccy, at):
    node = profile(c, 'org', entity, at)
    merchant = agent = rider = None
    if node.get('node_type') == 'MERCHANT':
        merchant, agent, index = entity, node['parent_id'], 1
    elif node.get('node_type') == 'AGENT':
        agent, index = entity, 3
    else:
        rider, index = entity, 4
        node = profile(c, 'rider', entity, at)
        agent = node.get('agent_id')
        if not node:
            node = read_one(c, 'SELECT country,agent FROM orders WHERE rider=? AND currency=? LIMIT 1', entity, ccy)
            require(node, 404, 'UNKNOWN_ENTITY')
            agent = node['agent']
    return dict(oid=None, merchant=merchant, agent=agent, rider=rider, country=node['country'], currency=ccy), index


@route('reconciliation/bank-return')
def bank_return(c, d):
    key, wid = d['return_id'], d['withdrawal_id']
    old = once(c, 'return', key, wid)
    if old:
        return old
    row = read_one(c, 'SELECT * FROM withdrawals WHERE id=?', wid)
    require(row, 404, 'NOT_FOUND')
    require(not row['returned'], 409, 'ALREADY_RETURNED')
    ccy = row['currency']
    n = decimals(c, ccy)
    fee = units(d.get('return_fee', 0), n)
    require(fee >= 0)
    now, at = stamp(d['recorded_at']), stamp(d['returned_at'])
    c.execute('UPDATE withdrawals SET returned=? WHERE id=?', (now, wid))
    bucket = 'withdrawn_total' if row['matched'] else 'pending_withdrawal'
    transfer(c, [(row['entity'], ccy, bucket, -row['amount'], now, None, key)])
    checkpoint('FAIL_MID_BANK_RETURN', 'AFTER_RETURN_PRINCIPAL')
    o, index = payee(c, row['entity'], ccy, at)
    splits = [-fee, 0, 0, 0, 0, 0]
    splits[index] = -fee
    post(c, o, 'BANK_RETURN_FEE', splits, at, now, d.get('reason', 'Bank return'), bucket='settled_balance')
    result = dict(return_id=key, withdrawal_id=wid, status='RETURNED', return_fee=fmt(fee, n))
    once(c, 'return', key, wid, result)
    return result
