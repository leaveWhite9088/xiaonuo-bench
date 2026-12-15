"""Period pricing and read-only views of the journal at a knowledge cutoff."""
import json
from collections import defaultdict

from core import route, once, stamp, visible, fmt, require, checkpoint
from catalog import authorize, decimals, tree
from ledger import post, entries, amounts, pools, COLUMNS, DELTA_KEYS
from pricing import booked, Monthly
from ownership import liable


@route('periods/settle-brackets')
def brackets(c, d):
    key, country, month = d['settlement_id'], d['country'], d['period']
    old = once(c, 'brackets', key, country + month)
    if old:
        return old
    totals = defaultdict(lambda:[0, 0])
    prior = defaultdict(Monthly)
    deals = defaultdict(list)
    for deal in c.execute('SELECT * FROM deals ORDER BY effective,recorded'):
        deals[deal['store']].append(deal)
    rows = c.execute("""SELECT * FROM orders WHERE country=? AND finished>=? AND finished<?
                        AND status='COMPLETED' ORDER BY finished,recorded,rowid""",
                     (country, month, month + 'Z')).fetchall()
    at, now = stamp(d['settled_at']), stamp(d['recorded_at'])
    for row in rows:
        o = liable(c, row, at, now, deals[row['store']])
        group = (o['merchant'], o['currency'], o['places'])
        p, a = prior[group].add(json.loads(o['rule']), o['gmv'])
        was_p, was_a = booked(o)
        dp, da = p - was_p, a - was_a
        if not (dp or da):
            continue
        post(c, o, 'ADJUSTMENT', [0, -dp - da, dp, da, 0, 0], at, now,
             'Progressive commission reconciliation', period=month)
        checkpoint('FAIL_MID_BRACKETS')
        c.execute('UPDATE orders SET commission_p=?,commission_a=? WHERE oid=?', (p, a, o['oid']))
        totals[group][0] += dp
        totals[group][1] += da
    adjustments = [dict(merchant_id=m, currency=ccy, delta_merchant_net=fmt(-p - a, n),
                        delta_platform_net=fmt(p, n), delta_agent_net=fmt(a, n))
                   for (m, ccy, n), (p, a) in sorted(totals.items()) if p or a]
    result = dict(settlement_id=key, period=month, adjusted_merchants_count=len(adjustments),
                  adjustments=adjustments)
    once(c, 'brackets', key, country + month, result)
    return result


def journal(c, q, role=None, key=None):
    sql = """SELECT j.*,o.store,o.calculation FROM journal j LEFT JOIN orders o ON j.oid=o.oid
             WHERE j.recorded<=?"""
    args = [visible(q)]
    if role:
        sql += ' AND j.' + role + '=?'
        args.append(key)
    for col in ('period', 'currency'):
        if q.get(col):
            sql += ' AND j.' + col + '=?'
            args.append(q[col])
    return c.execute(sql + ' ORDER BY j.seq', args)


@route('orgs/{}/ledger', 'GET')
def org_ledger(c, q, key):
    known = visible(q)
    nodes = tree(c, known, known)
    authorize(c, key, known, nodes)
    require(key in nodes or key == 'HQ', 404, 'NOT_FOUND')
    mode = q.get('attribution_mode', 'OCCURRENCE')
    require(mode in ('OCCURRENCE', 'CURRENT'))
    sums = defaultdict(lambda:[0]*6)
    result = []
    precision = {}
    for row in journal(c, q):
        store, m, a = row['store'], row['merchant'], row['agent']
        if mode == 'CURRENT':
            m = nodes.get(store, {}).get('parent_id', m)
            a = nodes.get(m, {}).get('parent_id', a)
        if key not in ('HQ', store, m, a):
            continue
        ccy = row['currency']
        if ccy not in precision:
            precision[ccy] = decimals(c, ccy)
        for i, col in enumerate(COLUMNS):
            sums[ccy][i] += row[col]
        result.extend(entries([row], precision[ccy]))
    totals = {ccy:amounts(vals, precision[ccy], DELTA_KEYS) for ccy, vals in sums.items()}
    return dict(org_id=key, attribution_mode=mode, entry_count=len(result), entries=result, totals_by_currency=totals)


@route('riders/{}/statement', 'GET')
def rider_statement(c, q, key):
    known = visible(q)
    authorize(c, key, known)
    rows = list(journal(c, q, 'rider', key))
    ccy = q.get('currency') or (rows[0]['currency'] if rows else 'EUR')
    rows = [row for row in rows if row['currency'] == ccy]
    n = decimals(c, ccy)
    balances = pools(c, key, ccy, known)
    return dict(rider_id=key, currency=ccy, pending_balance=fmt(balances['pending_balance'], n),
                settled_balance=fmt(balances['settled_balance'], n), total_earned=fmt(sum(r['r'] for r in rows), n),
                completed_orders_count=sum(r['type'] == 'SETTLEMENT' for r in rows),
                cancelled_comp_count=sum(r['type'] == 'CANCELLATION' and r['r'] > 0 for r in rows))


@route('merchants/{}/invoices/preview', 'GET')
def invoice(c, q, key):
    authorize(c, key, visible(q))
    n = decimals(c, q['currency'])
    tax_by_category = defaultdict(int)
    cash = fees = service_tax = revenue = tax = 0
    for row in journal(c, q, 'merchant', key):
        cash += row['cash']
        revenue += row['m']
        if row['type'] == 'VALUE_ADDED':
            fees += row['p']
            service_tax += row['tax']
            continue
        tax += row['tax']
        if row['type'] in ('SETTLEMENT', 'CANCELLATION'):
            for line in json.loads(row['calculation'])['rows']:
                tax_by_category[line['category']] += line['tax']
        for cat, value in json.loads(row['categories'] or '{}').items():
            tax_by_category[cat] += value
    return dict(merchant_id=key, period=q['period'], currency=q['currency'], gross_customer_paid=fmt(cash, n),
                total_tax=fmt(tax, n), tax_by_category={k:fmt(v, n) for k, v in tax_by_category.items()},
                value_added_fees_ex_tax=fmt(fees, n), value_added_tax=fmt(service_tax, n),
                net_merchant_revenue=fmt(revenue, n))
