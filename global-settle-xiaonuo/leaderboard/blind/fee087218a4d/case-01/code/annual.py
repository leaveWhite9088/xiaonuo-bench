"""Replay the commissions and rebates attributable to legal successors."""
import json
from collections import defaultdict

from core import route, stamp, once, fmt, units, rounded, positive, require, checkpoint, END
from ledger import post
from periods import resolve_period
from pricing import booked, Monthly
from ownership import liable


class Calendar:
    """Fetch versions once per replay, then apply each order's business date."""
    def __init__(self, c, country, now):
        self.rules = list(c.execute("""SELECT * FROM rules WHERE country=? AND published<=?
                                    ORDER BY effective DESC,published DESC,rowid DESC""", (country, now)))
        self.overrides = defaultdict(list)
        for key, start, body in c.execute("""SELECT id,effective,payload FROM profiles
                         WHERE kind='contract' AND recorded<=? ORDER BY effective DESC,recorded DESC""", (now,)):
            terms = json.loads(body)
            end = stamp(terms['effective_to']) if terms.get('effective_to') else END
            self.overrides[key].append((start, end, terms))

    def terms(self, o):
        at = o['placed']
        rule = next((json.loads(r['payload']) for r in self.rules if r['effective'] <= at < r['expires']), None)
        require(rule, 409, 'NO_HISTORICAL_RULE')
        for key in (o['store'], o['merchant']):
            for start, end, contract in self.overrides[key]:
                if start <= at < end and contract.get('commission_tiers'):
                    rule['commission_tiers'] = contract['commission_tiers']
                    return rule
        return rule


def rebate(rule, net, places):
    tiers = rule.get('annual_rebate_tiers') or []
    eligible = [(units(t['min_annual_gmv'], places), positive(t['rebate_rate'])) for t in tiers]
    rate = max((pair for pair in eligible if pair[0] <= net), default=(0, 0))[1]
    return rounded(net*rate)


@route('rebates/recalculate')
def recalc(c, d):
    key, cc, year = d['recalc_id'], d['country'], int(d['year'])
    now = stamp(d['recalculated_at'])
    old = once(c, 'recalc', key, cc + str(year))
    if old:
        return old
    month = resolve_period(c, cc, now[:7], now)
    calendar = Calendar(c, cc, now)
    deals = defaultdict(list)
    for deal in c.execute('SELECT * FROM deals WHERE recorded<=? ORDER BY effective,recorded', (now,)):
        deals[deal['store']].append(deal)
    monthly = defaultdict(Monthly)
    yearly = defaultdict(int)
    fees = defaultdict(lambda:[0, 0])
    rules = {}
    updates = []
    for row in c.execute("""SELECT * FROM orders WHERE country=? AND finished>=? AND finished<?
                          AND status='COMPLETED' AND recorded<=? AND finished<=?
                          ORDER BY finished,recorded,rowid""", (cc, str(year), str(year + 1), now, now)):
        o = liable(c, row, now, now, deals[row['store']])
        rule = calendar.terms(o)
        group = (o['merchant'], o['currency'])
        month_key = group + (o['finished'][:7],)
        p, a = monthly[month_key].add(rule, o['gmv'])
        yearly[group] += o['gmv']
        rules[group] = (rule, o['agent'], o['places'])
        was_p, was_a = booked(o)
        if (p, a) != (was_p, was_a):
            dp, da = p - was_p, a - was_a
            fees[group + (o['agent'],)][0] += dp
            fees[group + (o['agent'],)][1] += da
            updates.append((p, a, o['oid']))
    if updates:
        c.executemany('UPDATE orders SET commission_p=?,commission_a=? WHERE oid=?', updates)
    previous = {(m, cur, agent):value for m, cur, agent, value in c.execute(
        'SELECT merchant,currency,agent,amount FROM rebates WHERE country=? AND year=?', (cc, year))}
    targets = {}
    for group, net in yearly.items():
        rule, agent, n = rules[group]
        targets[group + (agent,)] = rebate(rule, net, n)
    for group in sorted(targets.keys() | previous.keys()):
        target = targets.get(group, 0)
        diff = target - previous.get(group, 0)
        if diff:
            m, cur, agent = group
            fees[group][0] -= diff
            c.execute('INSERT OR REPLACE INTO rebates VALUES(?,?,?,?,?,?)', (cc, year, m, agent, cur, target))
    sums = defaultdict(lambda:[0, 0])
    for (m, cur, agent), (p, a) in sorted(fees.items()):
        if p or a:
            o = dict(merchant=m, agent=agent, currency=cur, country=cc, rider=None, oid=None)
            post(c, o, 'ADJUSTMENT', [0, -p - a, p, a, 0, 0], now, now, f'{year} commission and rebate',
                 period=month, bucket='settled_balance')
            checkpoint('FAIL_MID_RECALC', 'FAIL_MID_REBATE', 'AFTER_REBATE_ADJUSTMENT')
            sums[m, cur][0] += p
            sums[m, cur][1] += a
    precision = dict(c.execute('SELECT currency,places FROM rules'))
    adjustments = []
    for (m, cur), (p, a) in sums.items():
        n = precision[cur]
        adjustments.append(dict(merchant_id=m, currency=cur, delta_merchant_net=fmt(-p - a, n),
                                delta_platform_net=fmt(p, n), delta_agent_net=fmt(a, n)))
    result = dict(recalc_id=key, resolved_period=month, adjustments=adjustments)
    once(c, 'recalc', key, cc + str(year), result)
    return result
