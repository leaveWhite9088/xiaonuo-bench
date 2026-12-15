from journal import *
from pricing import commission
from collections import defaultdict


def basis(o):
    if 'gmv' in o:
        return num(o['gmv'])
    s = o['splits']
    return num(s['customer_paid'])-num(s['tax_amount'])-num(o['input']['delivery_pricing']['customer_delivery_fee'])


@api('periods/settle-brackets','settlement_id')
def brackets(tx,p):
    groups = defaultdict(list)
    for o in records(tx,'order'):
        if o['status']=='COMPLETED' and o['country']==p['country'] and o['when'][:7]==p['period']:
            groups[o['merchant']].append(o)
    adjustments = []
    for merchant,orders in groups.items():
        total = platform = agent = 0
        for o in sorted(orders,key=lambda x:(x['when'],x['id'])):
            d = o['d']
            ratio = num(o.get('ratio',0))
            value = basis(o)
            effective = value-rnd(value*ratio,d)
            pc,ac = commission(o['rule'],total,effective,d)
            total += effective
            s = o['splits']
            old_a = num(o.get('ac',s['agent_net']))
            old_p = num(o.get('pc',value-num(s['merchant_net'])-old_a))
            platform += pc-old_p+rnd(old_p*ratio,d)
            agent += ac-old_a+rnd(old_a*ratio,d)
        k = encode([merchant,p['period']])
        previous = get(tx,'bracket',k)
        save(tx,'bracket',k,dict(pc=platform,ac=agent))
        platform -= num(previous.get('pc',0))
        agent -= num(previous.get('ac',0))
        if platform or agent:
            book(tx,o,'ADJUSTMENT',[-platform-agent,platform,agent,0,0,0],p['settled_at'],p['recorded_at'])
            adjustments.append(dict(merchant_id=merchant,currency=o['ccy'],delta_merchant_net=cash(-platform-agent,d),
                                    delta_platform_net=cash(platform,d),delta_agent_net=cash(agent,d)))
    return dict(period=p['period'],settlement_id=p['settlement_id'],adjustments=adjustments,
                adjusted_merchants_count=len(adjustments))


def scan(tx,p):
    for data, in tx.execute('SELECT data FROM ledger WHERE seen<=? ORDER BY rowid',(p.get('as_of',END),)):
        e = json.loads(data)
        if e['period']==p.get('period',e['period']) and e['currency']==p.get('currency',e['currency']):
            yield e


@api('orgs/{}/ledger',read=True)
def ledger(tx,p,key):
    seen = p.get('as_of',END)
    g = graph(tx,seen,seen)
    guard(tx,key,g)
    mode = p.get('attribution_mode','OCCURRENCE')
    rows = []
    groups = defaultdict(list)
    for e in scan(tx,p):
        store = e.get('store_id')
        if not store and 'store_id' not in e:
            store = get(tx,'order',e['order_id']).get('input',{}).get('store_id')
        m,a = e['merchant_id'],e['agent_id']
        if mode=='CURRENT' and store:
            m = g.get(store,{}).get('parent_id')
            a = g.get(m,{}).get('parent_id')
        if key in ('HQ',store,m,a) or g.get(key,{}).get('node_type')=='HQ':
            rows.append(e)
            groups[e['currency']].append(e)
    totals = {}
    for ccy,group in groups.items():
        d = digits(tx,ccy)
        totals[ccy] = {k+'_delta':cash(v,d) for k,v in zip(PARTIES,net(group))}
    return dict(org_id=key,attribution_mode=mode,entries=rows,entry_count=len(rows),totals_by_currency=totals)


@api('riders/{}/statement',read=True)
def statement(tx,p,key):
    guard(tx,key)
    ccy = p.get('currency') or policy(tx,lookup(tx,'rider',key)['country'],END)['settlement_currency']
    rows = [e for e in scan(tx,dict(p,currency=ccy)) if e['rider_id']==key]
    bal = balance(tx,dict(p,currency=ccy),key)
    return dict(bal,rider_id=key,total_earned=cash(net(rows)[3],digits(tx,ccy)),
                completed_orders_count=sum(e['entry_type']=='SETTLEMENT' for e in rows),
                cancelled_comp_count=sum(e['entry_type']=='CANCELLATION' and num(e['rider_delta'])>0 for e in rows))


@api('merchants/{}/invoices/preview',read=True)
def invoice(tx,p,key):
    guard(tx,key)
    d = digits(tx,p['currency'])
    rows = [e for e in scan(tx,p) if e['merchant_id']==key]
    charges = [e for e in rows if e['entry_type']=='VALUE_ADDED']
    categories = defaultdict(int)
    by_order = defaultdict(int)
    for e in rows:
        if e['entry_type']!='VALUE_ADDED':
            by_order[e['order_id']] += num(e['tax_delta'])
    for oid,tax in by_order.items():
        taxes = get(tx,'order',oid).get('taxes',{})
        total = sum(map(num,taxes.values()))
        if total:
            for cat,v in taxes.items():
                categories[cat] += rnd(tax*num(v)/total,d)
    values = net(rows)
    fees = net(charges)
    return dict(merchant_id=key,currency=p['currency'],period=p['period'],gross_customer_paid=cash(values[-1],d),
                total_tax=cash(values[4]-fees[4],d),tax_by_category={k:cash(v,d) for k,v in categories.items()},
                value_added_fees_ex_tax=cash(fees[1],d),value_added_tax=cash(fees[4],d),net_merchant_revenue=cash(values[0],d))
