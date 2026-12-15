"""Reserve external funding in the order transaction. Cancellations append a reversal."""
from collections import defaultdict
from core import (route, require, DDL, D, FUTURE, money, nonnegative, fmt, put,
                  version, precision)

DDL.extend([
    """CREATE TABLE IF NOT EXISTS funding (
        campaign TEXT, oid TEXT, used TEXT, known TEXT, direction INTEGER)""",
    "CREATE INDEX IF NOT EXISTS funding_idx ON funding(campaign,known)",
    "CREATE TABLE IF NOT EXISTS redemptions(coupon TEXT PRIMARY KEY, oid TEXT)"
])


def shares(p):
    agent = nonnegative(p.get('agent_ratio',0))
    merchant = nonnegative(p.get('merchant_ratio',1-agent-D(p.get('platform_ratio',1))))
    platform = nonnegative(p.get('platform_ratio',1-agent-merchant))
    require(agent+merchant+platform==1)
    return platform,agent,merchant


def consumption(c,key,known=FUTURE):
    orders = defaultdict(int)
    used = D(0)
    for oid,x,direction in c.execute('SELECT oid,used,direction FROM funding WHERE campaign=? AND known<=?',
                                      (key,known)):
        used += D(x)*direction
        orders[oid] += direction
    return used,sum(v>0 for v in orders.values())


@route('campaigns/upsert')
def campaign(c,p):
    key = p['campaign_id']
    shares(p)
    cap = nonnegative(p['budget_cap'])
    require(cap>=consumption(c,key)[0],409,'CAP_BELOW_USAGE')
    put(c,'campaign',key,p)
    return dict(campaign_id=key,budget_cap=fmt(cap,precision(c,p['currency'])))


@route('campaigns/{}',read=True)
def budget(c,p,key):
    known = p.get('as_of',FUTURE)
    camp = version(c,'campaign',key,known,known)
    require(camp,404,'NOT_FOUND')
    used,count = consumption(c,key,known)
    n = precision(c,camp['currency'])
    cap = D(camp['budget_cap'])
    return dict(campaign_id=key,currency=camp['currency'],budget_cap=fmt(cap,n),
                budget_used=fmt(used,n),budget_remaining=fmt(cap-used,n),orders_count=count)


@route('coupons/bind','coupon_id')
def bind(c,p):
    require(version(c,'campaign',p['campaign_id']),404,'NO_CAMPAIGN')
    nonnegative(p['discount_amount'])
    put(c,'coupon',p['coupon_id'],dict(p,effective_from=p['recorded_at']))
    return dict(coupon_id=p['coupon_id'],campaign_id=p['campaign_id'],status='ISSUED')


def allocate(amount,weights,n):
    total = sum(weights)
    require(0<=amount<=total,409,'AMOUNT_EXCEEDED')
    assigned = cumulative = D(0)
    for weight in weights:
        cumulative += weight
        target = money(amount*cumulative/total,n) if total else D(0)
        yield target-assigned
        assigned = target


def reserve(c,o):
    lines = o['lines']
    weights = [nonnegative(x['unit_price'])*nonnegative(x['qty']) for x in lines]
    n,at,oid = o['places'],o['ordered_at'],o['order_id']
    o['funding'] = []
    for coupon in o.get('coupons') or []:
        key = coupon.get('coupon_id')
        bound = version(c,'coupon',key) if key else {}
        if bound:
            require(not bound.get('expires_at') or at<bound['expires_at'],409,'EXPIRED')
            require(c.execute('INSERT OR IGNORE INTO redemptions VALUES (?,?)',(key,oid)).rowcount,
                    409,'COUPON_USED')
        details = bound or coupon
        cid = details.get('campaign_id')
        camp = version(c,'campaign',cid,at) if cid else {}
        if cid:
            require(camp and (not camp.get('effective_to') or at<camp['effective_to'])
                    and camp['country']==o['country'] and sum(weights)>=D(camp.get('min_order_amount',0)),
                    409,'CAMPAIGN_INELIGIBLE')
        ratios = shares(camp or details)
        allowed = camp.get('allowed_categories') or details.get('allowed_categories')
        eligible = [w if not allowed or x.get('category') in allowed else D(0) for x,w in zip(lines,weights)]
        amount = nonnegative(details['discount_amount'])
        require(amount<=sum(eligible),409,'NOT_ELIGIBLE')
        a = money(amount*ratios[1],n)
        m = money(amount*ratios[2],n)
        used = amount-m
        if cid:
            require(consumption(c,cid)[0]+used<=D(camp['budget_cap']),409,'BUDGET_EXHAUSTED')
            c.execute('INSERT INTO funding VALUES(?,?,?,?,1)',(cid,oid,str(used),o['recorded_at']))
        o['funding'].append(dict(campaign=cid,used=str(used),agent=str(a)))
        for line,share,discount in zip(lines,allocate(m,eligible,n),allocate(amount,eligible,n)):
            line['merchant_discount'] = str(D(line.get('merchant_discount',0))+share)
            line['discount'] = str(D(line.get('discount',0))+discount)
    require(all(D(x.get('discount',0))<=w for x,w in zip(lines,weights)),409,'EXCESS_DISCOUNT')


def reverse(c,o):
    c.execute('DELETE FROM redemptions WHERE oid=?',(o['order_id'],))
    for part in o.get('funding',[]):
        if part['campaign']:
            c.execute('INSERT INTO funding VALUES(?,?,?,?,-1)',
                      (part['campaign'],o['order_id'],part.get('source_used',part['used']),o['known']))


@route('contracts/override','contract_id')
def contract(c,p):
    put(c,'contract',p['target_id'],p)
    return dict(contract_id=p['contract_id'],target_id=p['target_id'])


def apply_contract(c,r,merchant,store,at,known):
    for key in (merchant,store):
        clause = version(c,'contract',key,at,known)
        if not clause.get('effective_to') or at<clause['effective_to']:
            for name in ('commission_tiers','settlement_delay_days'):
                if clause.get(name) is not None:
                    r[name] = clause[name]


def commission(r,previous,gmv):
    platform = agent = D(0)
    for tier in r.get('commission_tiers',[]):
        end = previous+gmv
        if tier.get('max_gmv') is not None:
            end = min(end,D(tier['max_gmv']))
        width = max(D(0),end-max(previous,D(tier['min_gmv'])))
        platform += width*D(tier['platform_rate'])
        agent += width*D(tier['agent_rate'])
    return tuple(money(x,r['currency_decimals']) for x in (platform,agent))
