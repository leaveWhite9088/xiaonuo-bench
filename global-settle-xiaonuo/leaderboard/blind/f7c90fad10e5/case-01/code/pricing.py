"""Campaign reservation and progressive commission."""
from kernel import *


def ratios(p):
    a = amount(p.get('agent_ratio',0))
    m = amount(p.get('merchant_ratio',0))
    ensure(a+m+amount(p.get('platform_ratio',1-a-m))==1)
    return a,m


@api('campaigns/upsert')
def campaign(tx,p):
    ratios(p)
    key = p['campaign_id']
    old = get(tx,'campaign',key)
    used = old.get('used',0)
    ensure(amount(p['budget_cap'])>=num(used),409)
    save(tx,'campaign',key,dict(p,used=used,events=old.get('events',[])))
    return dict(campaign_id=key,budget_cap=p['budget_cap'])


@api('campaigns/{}',read=True)
def budget(tx,p,key):
    c = get(tx,'campaign',key,True)
    d = digits(tx,c['currency'])
    rows = [e for e in c['events'] if e[0]<=p.get('as_of',END)]
    used = sum(num(e[1]) for e in rows)
    return dict(campaign_id=key,currency=c['currency'],budget_cap=cash(c['budget_cap'],d),
                budget_used=cash(used,d),budget_remaining=cash(num(c['budget_cap'])-used,d),
                orders_count=sum(e[2] for e in rows))


@api('coupons/bind','coupon_id')
def bind(tx,p):
    get(tx,'campaign',p['campaign_id'],True)
    amount(p['discount_amount'])
    save(tx,'coupon',p['coupon_id'],p)
    return dict(coupon_id=p['coupon_id'],campaign_id=p['campaign_id'],status='ISSUED')


def reserve(tx,key,value,seen,sign):
    c = get(tx,'campaign',key,True)
    c['used'] = num(c['used'])+sign*value
    ensure(c['used']<=num(c['budget_cap']),409,'BUDGET_EXCEEDED')
    c['events'].append([seen,sign*value,sign])
    save(tx,'campaign',key,c)


def distribute(value,weights,d):
    total = sum(weights)
    ensure(total>=value,409,'EXCESS_AMOUNT')
    acc = allocated = 0
    for weight in weights:
        acc += weight
        target = rnd(value*acc/total,d) if total else 0
        yield target-allocated
        allocated = target


def redeem(tx,o):
    p,d = o['input'],o['d']
    at = p['ordered_at']
    lines = p['lines']
    remaining = [amount(x['unit_price'])*amount(x['qty']) for x in lines]
    costs = [0]*len(lines)
    budgets = {}
    vouchers = []
    agent = 0
    for coupon in p.get('coupons') or []:
        key = coupon.get('coupon_id')
        bound = get(tx,'coupon',key) if key else {}
        if bound:
            ensure(not bound.get('order') and (bound.get('expires_at') or END)>=at,409,'INVALID_COUPON')
            save(tx,'coupon',key,dict(bound,order=o['id']))
            vouchers.append(key)
        item = bound or coupon
        cid = item.get('campaign_id')
        c = get(tx,'campaign',cid,True) if cid else item
        ensure(c.get('effective_from','')<=at<=(c.get('effective_to') or END),409)
        ensure(c.get('country',o['country'])==o['country'] and sum(remaining)>=amount(c.get('min_order_amount',0)),409)
        cats = c.get('allowed_categories')
        weights = [v if not cats or x.get('category') in cats else 0 for x,v in zip(lines,remaining)]
        value = amount(item['discount_amount'])
        a,m = ratios(c)
        share = rnd(value*m,d)
        agent += rnd(value*a,d)
        for i,(part,own) in enumerate(zip(distribute(value,weights,d),distribute(share,weights,d))):
            remaining[i] -= part
            costs[i] += own
        if cid:
            budgets[cid] = budgets.get(cid,0)+value-share
    for cid,value in budgets.items():
        reserve(tx,cid,value,p['recorded_at'],1)
    o.update(vouchers=vouchers,budgets=budgets,discounts=costs,agent_cost=agent)


def restore(tx,o,seen):
    for key in o.get('vouchers',[]):
        save(tx,'coupon',key,dict(get(tx,'coupon',key),order=None))
    for cid,value in o.get('budgets',{}).items():
        reserve(tx,cid,num(value),seen,-1)


@api('contracts/override','contract_id')
def override(tx,p):
    remember(tx,'contract',p['target_id'],p)
    return dict(contract_id=p['contract_id'],target_id=p['target_id'])


def terms(tx,r,merchant,store,at,seen=END):
    for key in (merchant,store):
        contract = lookup(tx,'contract',key,at,seen)
        if at<(contract.get('effective_to') or END):
            for field in ('commission_tiers','settlement_delay_days'):
                if contract.get(field) is not None:
                    r[field] = contract[field]
    return r


def commission(r,start,goods,d):
    platform = agent = 0
    for tier in r.get('commission_tiers',[]):
        top = tier.get('max_gmv')
        end = min(start+goods,num(top)) if top is not None else start+goods
        portion = max(0,end-max(start,num(tier['min_gmv'])))
        platform += portion*num(tier['platform_rate'])
        agent += portion*num(tier['agent_rate'])
    return rnd(platform,d),rnd(agent,d)
