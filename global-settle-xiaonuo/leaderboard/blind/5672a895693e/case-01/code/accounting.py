"""Closing calendar, annual true-up and point-in-time HQ export."""
import json
from collections import defaultdict,Counter
from db import get_actor_id, check_stage_fault
from core import (D, DDL, route, require, money, fmt, FUTURE, precision, rule)
from ledger import DELTAS, BUCKETS, resolve_period, post, finalize_balances
from aftercare import change
from reports import scan, fee_delta
from marketing import apply_contract
from treasury import latest
from ownership import liable
from orders import save

DDL.extend([
    """CREATE TABLE IF NOT EXISTS rebates (
        country TEXT, year TEXT, merchant TEXT, currency TEXT, amount TEXT,
        PRIMARY KEY(country,year,merchant,currency))""",
    "CREATE INDEX IF NOT EXISTS store_orders ON orders(json_extract(data,'$.store_id'),stage)",
    "CREATE INDEX IF NOT EXISTS annual_sales ON orders(country,state,month)"
])


@route('periods/close')
def close(c,p):
    country,period = p['country'],p['period']
    count = 0
    for entry in scan(c,dict(period=period)):
        if entry['country']==country:
            require(D(entry[DELTAS[0]])==sum(D(entry[k]) for k in DELTAS[1:]),409,'UNBALANCED')
            count += 1
    c.execute('INSERT OR IGNORE INTO closed VALUES(?,?,?,?)',(country,period,p['closed_at'],count))
    return dict(country=country,period=period,closed=True,entry_count=count)


def closures(c,known):
    return [dict(row) for row in c.execute('SELECT * FROM closed WHERE closed_at<=? ORDER BY country,period',(known,))]


@route('periods/status',read=True)
def status(c,p):
    country = p['country']
    counts = Counter(r['period'] for r in scan(c,p) if r['country']==country)
    closed = {r['period']:r['closed_at'] for r in closures(c,p.get('as_of',FUTURE)) if r['country']==country}
    return dict(country=country,periods=[
        dict(period=k,closed=k in closed,closed_at=closed.get(k),entry_count=counts[k])
        for k in sorted(set(counts)|set(closed))])


def annual_rebate(r,gmv,n):
    tiers = [(D(t['min_annual_gmv']),D(t['rebate_rate'])) for t in r.get('annual_rebate_tiers',[])
             if D(t['min_annual_gmv'])<=gmv]
    return money(gmv*max(tiers,default=(0,0))[1],n)


@route('rebates/recalculate','recalc_id')
def recalc(c,p):
    at,country,year = p['recalculated_at'],p['country'],str(p['year'])
    month = resolve_period(c,country,at,at)
    groups = defaultdict(list)
    orders = c.execute("""SELECT data FROM orders WHERE country=? AND state='COMPLETED'
                          AND month BETWEEN ? AND ? AND json_extract(data,'$.known')<=?
                          ORDER BY month,json_extract(data,'$.at'),oid""",(country,year+'-01',year+'-12',at))
    for row in orders:
        o = json.loads(row[0])
        owner = liable(c,o,at,at)
        groups[owner['merchant'],o['currency']].append((o,owner))
    adjustments = []
    for (m,cur),items in groups.items():
        monthly = defaultdict(lambda:D(0))
        dp = da = D(0)
        for o,owner in items:
            n = o['places']
            contract = rule(c,country,o['ordered_at'],at)
            apply_contract(c,contract,m,o['store_id'],o['ordered_at'],at)
            platform,agent = fee_delta(o,contract,monthly[o['month']])
            monthly[o['month']] += D(o['gmv'])
            dp += platform
            da += agent
            if platform or agent:
                save(c,o)
        rebate = annual_rebate(contract,sum(monthly.values()),n)
        key = (country,year,m,cur)
        row = c.execute('SELECT amount FROM rebates WHERE country=? AND year=? AND merchant=? AND currency=?',key).fetchone()
        increment = rebate-(D(row[0]) if row else 0)
        dm = increment-dp-da
        if increment:
            c.execute('INSERT OR REPLACE INTO rebates VALUES(?,?,?,?,?)',key+(str(rebate),))
        if not (dm or da):
            continue
        context = dict(owner,order_id=p['recalc_id']+'/'+m,rider_id=None,store_id=None,funds_stage='RELEASED')
        post(c,context,change(dm,da),'ADJUSTMENT',at,at,'Annual commission and rebate '+year)
        check_stage_fault('FAIL_MID_RECALC')
        adjustments.append(dict(merchant_id=m,currency=cur,delta_merchant_net=fmt(dm,n),
                                delta_platform_net=fmt(-dm-da,n),delta_agent_net=fmt(da,n)))
    return dict(recalc_id=p['recalc_id'],resolved_period=month,adjustments=adjustments)


def account_view(c,known,digits):
    accounts = defaultdict(lambda:defaultdict(lambda:D(0)))
    for entity,cur,bucket,value in c.execute('SELECT entity,currency,bucket,amount FROM journal WHERE known<=?',(known,)):
        accounts[entity,cur][bucket] += D(value)
    rows = []
    for (entity,cur),b in sorted(accounts.items()):
        finalize_balances(b,b['settled_balance']-b['pending_withdrawal']-b['withdrawn_total'])
        rows.append(dict(entity_id=entity,currency=cur,**{k:fmt(b[k],digits(cur)) for k in BUCKETS+('available_balance',)}))
    return rows


def campaign_view(c,known,digits):
    campaigns = {k:json.loads(raw) for k,raw in c.execute(
        "SELECT id,data FROM versions WHERE kind='campaign' AND known<=? ORDER BY effective,known",(known,))}
    used = defaultdict(lambda:D(0))
    orders = defaultdict(Counter)
    for key,oid,x,d in c.execute('SELECT campaign,oid,used,direction FROM funding WHERE known<=?',(known,)):
        used[key] += D(x)*d
        orders[key][oid] += d
    result = []
    for key,v in campaigns.items():
        n = digits(v['currency'])
        result.append(dict(campaign_id=key,currency=v['currency'],budget_cap=fmt(v['budget_cap'],n),
                           budget_used=fmt(used[key],n),budget_remaining=fmt(D(v['budget_cap'])-used[key],n),
                           orders_count=sum(x>0 for x in orders[key].values())))
    return result


@route('audit/snapshot',read=True)
def snapshot(c,p):
    require(get_actor_id()=='HQ',403,'FORBIDDEN')
    known = p.get('as_of',FUTURE)
    orders,queue = [],[]
    for row in c.execute('SELECT data FROM orders ORDER BY oid'):
        o = json.loads(row[0])
        event = o.get('event',{})
        if o.get('recorded_at','~')>known:
            if event.get('recorded_at','~')<=known:
                queue.append(dict(order_id=o['order_id'],status='PENDING_CREATE',event=event))
            continue
        complete = o.get('known','~')<=known
        released = o.get('released','~')<=known
        orders.append(dict(order_id=o['order_id'],country=o['country'],store_id=o['store_id'],
                           status=o['state'] if complete else 'CREATED',
                           funds_stage=('RELEASED' if released else 'PENDING') if complete else 'NONE',
                           settlement_currency=o['currency']))
    for oid,state,applied,raw in c.execute('SELECT oid,state,known,data FROM refunds'):
        refund = json.loads(raw)
        if refund['recorded_at']<=known and (state=='PENDING_ORDER' or applied>known):
            queue.append(dict(order_id=oid,refund_id=refund['refund_id'],status='PENDING_ORDER'))
    statements = list(latest(c,'statement',known).values())
    queue.extend(s for s in statements if s['status']=='UNMATCHED')
    cache = {}
    def digits(cur):
        if cur not in cache:
            cache[cur] = precision(c,cur)
        return cache[cur]
    return dict(as_of=p.get('as_of'),orders=orders,ledger_entries=list(scan(c,dict(as_of=known))),
                accounts=account_view(c,known,digits),campaigns=campaign_view(c,known,digits),
                closed_periods=closures(c,known),withdrawals=list(latest(c,'withdrawal',known).values()),
                bank_statements=statements,pending_out_of_order=queue)
