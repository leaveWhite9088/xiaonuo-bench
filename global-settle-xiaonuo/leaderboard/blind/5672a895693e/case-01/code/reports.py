"""Period closeout and read-only journal projections. All scans share a request snapshot."""
from collections import defaultdict
import json
from core import D, DDL, FUTURE, authorize, fmt, money, nodes, precision, route
from ledger import DELTAS, balances, post
from marketing import commission
from aftercare import baseline, change
from orders import save
from ownership import liable

DDL.append("CREATE INDEX IF NOT EXISTS by_period ON ledger(period,known)")


def fee_delta(o,contract,previous):
    """Compare contractual fee against unrefunded original fee plus all prior true-ups."""
    baseline(o)
    gmv,n = D(o['gmv']),o['places']
    ratio = gmv/D(o['original_gmv']) if D(o['original_gmv']) else D(0)
    basis = money(D(o.get('commission_basis',o['original_gmv']))*ratio,n)
    target = commission(contract,previous,basis)
    previous_adjustments = list(map(D,o.get('fee_corrections',[0,0])))
    expected = [new-money(D(old)*ratio,n) for new,old in zip(target,o['fees'])]
    o['fee_corrections'] = list(map(str,expected))
    return tuple(x-y for x,y in zip(expected,previous_adjustments))


@route('periods/settle-brackets','settlement_id')
def brackets(c,p):
    cursor = c.execute("""SELECT data FROM orders WHERE month=? AND country=? AND state='COMPLETED'
                          ORDER BY merchant,json_extract(data,'$.at'),oid""",(p['period'],p['country']))
    cumulative = defaultdict(lambda:D(0))
    adjustments = {}
    for row in cursor.fetchall():
        o = json.loads(row[0])
        key = o['merchant'],o['currency']
        n = o['places']
        dp,da = fee_delta(o,o['rule'],cumulative[key])
        cumulative[key] += D(o['gmv'])
        if not (dp or da):
            continue
        owner = liable(c,o,p['settled_at'],p['recorded_at'])
        post(c,owner,change(-dp-da,da),'ADJUSTMENT',p['settled_at'],p['recorded_at'],'Progressive commission true-up')
        key = owner['merchant'],o['currency']
        save(c,o)
        totals = adjustments.setdefault(key,dict(merchant_id=key[0],currency=key[1]))
        for name,x in zip(('merchant','agent','platform'),(-dp-da,da,dp)):
            field = 'delta_'+name+'_net'
            totals[field] = fmt(D(totals.get(field,0))+x,n)
    return dict(settlement_id=p['settlement_id'],period=p['period'],
                adjusted_merchants_count=len(adjustments),adjustments=list(adjustments.values()))


def scan(c,p):
    sql = """SELECT l.data,json_extract(o.data,'$.store_id'),o.country FROM ledger l
             LEFT JOIN orders o ON o.oid=l.oid WHERE l.known<=?"""
    args = [p.get('as_of',FUTURE)]
    if p.get('period'):
        sql += ' AND l.period=?'
        args.append(p['period'])
    for raw,store,country in c.execute(sql+' ORDER BY l.rowid',args):
        row = json.loads(raw)
        row.setdefault('store_id',store)
        row.setdefault('country',country)
        if not p.get('currency') or row['currency']==p['currency']:
            yield row


@route('orgs/{}/ledger',read=True)
def org_ledger(c,p,ident):
    at = p.get('as_of',FUTURE)
    tree = nodes(c,at,at)
    authorize(c,ident,tree)
    mode = p.get('attribution_mode','OCCURRENCE')
    rows = []
    totals = defaultdict(lambda:defaultdict(lambda:D(0)))
    for row in scan(c,p):
        store,m,a = row['store_id'],row['merchant_id'],row['agent_id']
        if mode=='CURRENT':
            m = tree.get(store,{}).get('parent_id',m)
            a = tree.get(m,{}).get('parent_id',a)
        if ident not in ('HQ',store,m,a) and tree.get(ident,{}).get('node_type')!='HQ':
            continue
        rows.append(row)
        for col in DELTAS:
            totals[row['currency']][col] += D(row[col])
    for cur,t in totals.items():
        n = precision(c,cur)
        totals[cur] = {k:fmt(v,n) for k,v in t.items()}
    return dict(org_id=ident,attribution_mode=mode,entry_count=len(rows),totals_by_currency=totals,entries=rows)


@route('riders/{}/statement',read=True)
def statement(c,p,rider):
    authorize(c,rider)
    rows = [r for r in scan(c,p) if r['rider_id']==rider]
    cur = p.get('currency') or (rows[0]['currency'] if rows else 'EUR')
    rows = [r for r in rows if r['currency']==cur]
    n = precision(c,cur)
    b = balances(c,rider,cur,p.get('as_of',FUTURE))
    return dict(rider_id=rider,currency=cur,pending_balance=fmt(b['pending_balance'],n),
                settled_balance=fmt(b['settled_balance'],n),
                total_earned=fmt(sum(D(r['rider_delta']) for r in rows),n),
                completed_orders_count=sum(r['entry_type']=='SETTLEMENT' for r in rows),
                cancelled_comp_count=sum(r['entry_type']=='CANCELLATION' and D(r['rider_delta'])>0 for r in rows))


@route('merchants/{}/invoices/preview',read=True)
def invoice(c,p,m):
    authorize(c,m)
    cur = p['currency']
    n = precision(c,cur)
    fees = tax = vat = cash = revenue = D(0)
    categories = defaultdict(lambda:D(0))
    historical = {oid:json.loads(raw) for oid,raw in c.execute(
        'SELECT oid,data FROM orders WHERE merchant=? AND month=?',(m,p['period']))}
    for row in scan(c,p):
        if row['merchant_id']!=m:
            continue
        revenue += D(row['merchant_delta'])
        if row['entry_type']=='VALUE_ADDED':
            vat += D(row['tax_delta'])
            fees += D(row['platform_delta'])
        else:
            cash += D(row['customer_cash_delta'])
            tax += D(row['tax_delta'])
            parts = row.get('categories',historical.get(row['order_id'],{}).get('taxes',{}))
            for k,v in parts.items():
                categories[k] += D(v)
    return dict(merchant_id=m,currency=cur,period=p['period'],gross_customer_paid=fmt(cash,n),
                total_tax=fmt(tax,n),tax_by_category={k:fmt(v,n) for k,v in categories.items()},
                value_added_fees_ex_tax=fmt(fees,n),value_added_tax=fmt(vat,n),net_merchant_revenue=fmt(revenue,n))
