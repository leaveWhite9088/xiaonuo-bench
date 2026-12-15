"""Closing, retrospective adjustments and read-only historical projections."""
from reports import *
from pricing import terms,budget


def historical(tx,p):
    # Older entries predate the country and store fields.
    nodes = graph(tx)
    for e in scan(tx,p):
        if 'country' not in e:
            e['country'] = nodes.get(e['merchant_id'],{}).get('country')
            if not e['country']:
                e['country'] = get(tx,'order',e['order_id']).get('country')
        if e['country']==p.get('country',e['country']):
            yield e


@api('periods/close')
def close(tx,p):
    key = p['country']+p['period']
    old = get(tx,'closed',key)
    if old:
        return old
    rows = list(historical(tx,p))
    for e in rows:
        values = net([e])
        ensure(sum(values[:5])==values[5],409,'UNBALANCED')
    result = dict(p,closed=True,entry_count=len(rows))
    save(tx,'closed',key,result)
    return result


def closures(tx,seen):
    return [c for c in records(tx,'closed') if c['closed_at']<=seen]


@api('periods/status',read=True)
def periods(tx,p):
    counts = defaultdict(int)
    for e in historical(tx,p):
        counts[e['period']] += 1
    states = {m:dict(period=m,closed=False,closed_at=None,entry_count=n) for m,n in counts.items()}
    for c in closures(tx,p.get('as_of',END)):
        if c['country']==p['country']:
            states[c['period']] = c
    return dict(country=p['country'],periods=[states[k] for k in sorted(states)])


@api('rebates/recalculate','recalc_id')
def recalc(tx,p):
    country,year,at = p['country'],str(p['year']),p['recalculated_at']
    groups = defaultdict(list)
    for row in records(tx,'order'):
        if row['country']==country and row['status']=='COMPLETED' and row['when'].startswith(year) and row['when']<=at:
            o = liable(row,at)
            groups[o['merchant']].append(o)
    results = []
    for merchant,orders in groups.items():
        monthly = defaultdict(int)
        dp = da = 0
        for o in sorted(orders,key=lambda x:(x['when'],x['id'])):
            d = o['d']
            month = o['when'][:7]
            r = policy(tx,country,o['when'],at)
            terms(tx,r,merchant,o['input']['store_id'],o['when'],at)
            gross = basis(o)
            ratio = num(o.get('ratio',0))
            value = gross-rnd(gross*ratio,d)
            pc,ac = commission(r,monthly[month],value,d)
            monthly[month] += value
            old_a = num(o.get('ac',o['splits']['agent_net']))
            old_p = num(o.get('pc',gross-old_a-num(o['splits']['merchant_net'])))
            dp += pc-old_p+rnd(old_p*ratio,d)
            da += ac-old_a+rnd(old_a*ratio,d)
            for e in entries(tx,o['id'],at):
                if e['entry_type']=='ADJUSTMENT':
                    dp -= num(e['platform_delta'])
                    da -= num(e['agent_delta'])
        annual = sum(monthly.values())
        tiers = [(num(t['min_annual_gmv']),num(t['rebate_rate'])) for t in r.get('annual_rebate_tiers',[])]
        rate = max((t for t in tiers if t[0]<=annual),default=(0,0))[1]
        dp -= rnd(annual*rate,d)
        if dp or da:
            book(tx,o,'ADJUSTMENT',[-dp-da,dp,da,0,0,0],at,at)
            results.append(dict(merchant_id=merchant,currency=o['ccy'],delta_merchant_net=cash(-dp-da,d),
                                delta_platform_net=cash(dp,d),delta_agent_net=cash(da,d)))
    return dict(recalc_id=p['recalc_id'],resolved_period=open_month(tx,country,at,at),adjustments=results)


@api('audit/snapshot',read=True)
def snapshot(tx,p):
    ensure(get_actor_id()=='HQ',403,'FORBIDDEN')
    seen = p.get('as_of',END)
    orders = []
    pending = []
    for o in records(tx,'order'):
        if o['input']['recorded_at']>seen:
            continue
        state = o['status'] if o.get('event',{}).get('recorded_at',END)<=seen else 'CREATED'
        stage = 'RELEASED' if o.get('released') and o['released']<=seen else 'PENDING'
        orders.append(dict(order_id=o['id'],country=o['country'],store_id=o['input']['store_id'],
                           status=state,funds_stage=stage,settlement_currency=o['ccy']))
    for kind,key,data in tx.execute("SELECT kind,id,data FROM doc WHERE kind IN ('early','deferred')"):
        row = json.loads(data)
        if kind=='early':
            source = get(tx,'order',key).get('input',{})
            events = [row['event']] if source.get('recorded_at',END)>seen else []
        else:
            events = row.get('archive',[]) if row.get('applied_at','')>seen else row.get('items',[])
        pending.extend(dict(e,order_id=key) for e in events if e['recorded_at']<=seen)
    accounts = []
    for entity,ccy in tx.execute('SELECT DISTINCT entity,ccy FROM movement WHERE seen<=?',(seen,)):
        accounts.append(balance(tx,dict(p,currency=ccy),entity))
    withdrawals = []
    for w in records(tx,'withdrawal'):
        if w['recorded_at']<=seen:
            w['status'] = [state for when,state in w.pop('history') if when<=seen][-1]
            withdrawals.append(w)
    bank = []
    for s in records(tx,'statement'):
        if s['recorded_at']<=seen:
            if s['updated']>seen:
                s.update(status='UNMATCHED',matched_withdrawal_ids=[])
            s.pop('signature')
            bank.append(s)
            if s['status']=='UNMATCHED':
                pending.append(s)
    campaigns = [budget(tx,p,c['campaign_id']) for c in records(tx,'campaign') if c['recorded_at']<=seen]
    return dict(as_of=p.get('as_of'),orders=orders,ledger_entries=list(historical(tx,p)),accounts=accounts,
                campaigns=campaigns,closed_periods=closures(tx,seen),withdrawals=withdrawals,
                bank_statements=bank,pending_out_of_order=pending)
