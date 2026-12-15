"""Budget reservations share the transaction and lifetime of order creation."""
import json
from collections import defaultdict

from core import (route, read_one, require, stamp, visible, fmt, units, dump, positive,
                  allocate, rounded, checkpoint)
from catalog import decimals, version, profile


def ratios(d):
    platform = positive(d.get('platform_ratio', 0))
    agent = positive(d.get('agent_ratio', 0))
    merchant = positive(d.get('merchant_ratio', str(1 - platform - agent)))
    require(merchant + platform + agent == 1)
    return platform, agent, merchant


@route('campaigns/upsert')
def campaign(c, d):
    key = d['campaign_id']
    n = decimals(c, d['currency'])
    ratios(d)
    cap = units(d['budget_cap'], n)
    require(cap >= 0)
    old = read_one(c, 'SELECT * FROM campaigns WHERE id=?', key)
    if old:
        require(old['used'] <= cap and json.loads(old['body'])['currency'] == d['currency'], 409, 'CAP_CONFLICT')
    c.execute("""INSERT INTO campaigns(id,cap,body) VALUES(?,?,?)
                 ON CONFLICT(id) DO UPDATE SET cap=excluded.cap,body=excluded.body""",
              (key, cap, dump(d)))
    version(c, 'campaign', key, d)
    return dict(campaign_id=key, budget_cap=fmt(cap, n))


@route('campaigns/{}', 'GET')
def campaign_usage(c, q, key):
    known = visible(q)
    data = profile(c, 'campaign', key, known, known)
    require(data, 404, 'NOT_FOUND')
    n = decimals(c, data['currency'])
    cap = units(data['budget_cap'], n)
    used, count = read_one(c, """SELECT coalesce(sum(amount),0),count(*) FROM subsidies
                     WHERE id=? AND recorded<=? AND (returned IS NULL OR returned>?)""", key, known, known)
    return dict(campaign_id=key, currency=data['currency'], budget_cap=fmt(cap, n), budget_used=fmt(used, n),
                budget_remaining=fmt(cap - used, n), orders_count=count)


@route('coupons/bind')
def bind(c, d):
    key, cp = d['coupon_id'], d['campaign_id']
    positive(d['discount_amount'], zero=False)
    require(read_one(c, 'SELECT 1 FROM campaigns WHERE id=?', cp), 404, 'UNKNOWN_CAMPAIGN')
    c.execute('INSERT OR IGNORE INTO coupons VALUES(?,?,?,NULL)', (key, cp, dump(d)))
    return dict(coupon_id=key, campaign_id=cp, status='ISSUED')


def reserve(c, d, rule, at, known):
    """Resolve authoritative bound coupons before any amount is charged."""
    scale = positive(d.get('fx_rate') or '1')*10**rule['currency_decimals']
    prices = [rounded(positive(line['unit_price'])*line['qty']*scale) for line in d['lines']]
    covered = [0]*len(prices)
    costs = defaultdict(int)
    result = []
    for spec in d.get('coupons') or []:
        cid = spec.get('coupon_id')
        bound = read_one(c, 'SELECT * FROM coupons WHERE id=?', cid) if cid else None
        if bound:
            require(not bound['used_by'], 409, 'COUPON_USED')
            spec = json.loads(bound['body'])
            c.execute('UPDATE coupons SET used_by=? WHERE id=?', (d['order_id'], cid))
        if spec.get('expires_at'):
            require(stamp(spec['expires_at']) > at, 409, 'COUPON_EXPIRED')
        campaign_id = spec.get('campaign_id')
        terms = spec
        if campaign_id:
            terms = profile(c, 'campaign', campaign_id, at, known)
            require(terms and terms['country'] == d['country'] and terms['currency'] == rule['settlement_currency']
                    and (not terms.get('effective_to') or at < stamp(terms['effective_to'])),
                    409, 'INVALID_CAMPAIGN')
            require(sum(prices) >= units(terms.get('min_order_amount', 0), rule['currency_decimals']),
                    409, 'MINIMUM_NOT_MET')
        allowed = terms.get('allowed_categories') or spec.get('allowed_categories')
        eligible = [gross if not allowed or line.get('category') in allowed else 0
                    for line, gross in zip(d['lines'], prices)]
        total = rounded(positive(spec['discount_amount'], zero=False)*scale)
        require(0 < total <= sum(eligible), 409, 'NO_ELIGIBLE_ITEMS')
        _, ar, mr = ratios(terms)
        merchant = rounded(total*mr)
        agent = min(total - merchant, rounded(total*ar))
        if campaign_id:
            costs[campaign_id] += total - merchant
        parts = allocate(total, eligible)
        covered = [v + x for v, x in zip(covered, parts)]
        require(all(v <= p for v, p in zip(covered, prices)), 409, 'EXCESS_DISCOUNT')
        result.append(dict(total=total, merchant=merchant, agent=agent, platform=total - merchant - agent,
                           per_line=parts, merchant_lines=allocate(merchant, parts)))
    for key, amount in costs.items():
        charged = c.execute('UPDATE campaigns SET used=used+? WHERE id=? AND used+?<=cap',
                            (amount, key, amount))
        require(charged.rowcount == 1, 409, 'BUDGET_EXHAUSTED')
        checkpoint('FAIL_MID_CAMPAIGN', 'AFTER_BUDGET_DEBIT', 'AFTER_BUDGET_RESERVE')
        c.execute('INSERT INTO subsidies VALUES(?,?,?,?,NULL)', (key, d['order_id'], amount, known))
    d['funding'] = result


def restore(c, oid, recorded):
    c.execute('UPDATE coupons SET used_by=NULL WHERE used_by=?', (oid,))
    for key, amount in c.execute('SELECT id,amount FROM subsidies WHERE oid=? AND returned IS NULL', (oid,)):
        c.execute('UPDATE campaigns SET used=used-? WHERE id=?', (amount, key))
    c.execute('UPDATE subsidies SET returned=? WHERE oid=? AND returned IS NULL', (recorded, oid))
