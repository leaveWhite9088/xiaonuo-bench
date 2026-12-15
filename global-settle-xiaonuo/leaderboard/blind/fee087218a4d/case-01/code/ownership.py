"""Legal liability is independent of the order's original and current tree ancestry."""
from catalog import profile, version
from core import route, require, stamp, once, subset, checkpoint, END
from ledger import transfer


def liable(c, o, at, known=END, deals=None):
    if deals is None:
        deals = c.execute("""SELECT * FROM deals WHERE store=? AND effective>? AND effective<=?
                             AND recorded<=? ORDER BY effective,recorded""", (o['store'], o['placed'], at, known))
    m, a = o['merchant'], o['agent']
    for deal in deals:
        if o['placed'] < deal['effective'] <= at and deal['recorded'] <= known and deal['seller'] == m:
            if deal['mode'] == 'CLEAN_CUTOFF':
                break
            m, a = deal['buyer'], deal['agent']
    return dict(o) | {'merchant': m, 'agent': a}


@route('stores/{}/transfer')
def acquire(c, d, store):
    key, buyer, mode = d['transfer_id'], d['new_merchant_id'], d['transfer_mode']
    old = once(c, 'transfer', key, store)
    if old:
        return old
    require(mode in ('ASSUME_LIABILITIES', 'CLEAN_CUTOFF'))
    at, known = stamp(d['effective_from']), stamp(d['recorded_at'])
    node = profile(c, 'org', store, at, known)
    new = profile(c, 'org', buyer, at, known)
    require(node.get('node_type') == 'STORE' and new.get('node_type') == 'MERCHANT', 404, 'INVALID_OWNER')
    seller = node['parent_id']
    require(seller != buyer and node['country'] == new['country'], 409, 'INVALID_TRANSFER')
    agent = new['parent_id']
    c.execute('INSERT INTO deals VALUES(?,?,?,?,?,?,?,?)', (key, store, seller, buyer, agent, mode, at, known))
    version(c, 'org', store, node | dict(parent_id=buyer, effective_from=at, recorded_at=known))
    checkpoint('FAIL_MID_TRANSFER', 'AFTER_OWNERSHIP_CHANGE')
    if mode == 'ASSUME_LIABILITIES':
        # Transfer only the outstanding merchant/agent pools. Rider earnings stay put.
        rows = c.execute("""SELECT o.oid,o.currency,o.rider,m.entity,sum(m.amount)
                            FROM orders o JOIN moves m ON m.oid=o.oid
                            WHERE o.store=? AND o.placed<? AND o.released IS NULL
                              AND m.bucket='pending_balance'
                            GROUP BY o.oid,m.entity""", (store, at)).fetchall()
        groups = {}
        for oid, ccy, rider, entity, amount in rows:
            if entity != rider:
                groups.setdefault((oid, ccy), {})[entity] = amount
        moves = []
        for (oid, ccy), amounts in groups.items():
            if seller not in amounts:
                continue
            for source, amount in amounts.items():
                target = buyer if source == seller else agent
                if source != target:
                    for entity, delta in ((source, -amount), (target, amount)):
                        moves.append((entity, ccy, 'pending_balance', delta, max(at, known), oid, key))
        transfer(c, moves)
    result = dict(store_id=store, **subset(d, 'transfer_id', 'new_merchant_id', 'transfer_mode'))
    once(c, 'transfer', key, store, result)
    return result
