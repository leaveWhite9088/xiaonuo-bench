"""Versioned documents, request transactions and exact currency arithmetic."""
import json
import re
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import unquote
from db import get_actor_id, get_fault_stage, check_stage_fault

END = '9999-12-31T23:59:59Z'
routes = []
schema = [
    'CREATE TABLE IF NOT EXISTS doc(kind TEXT,id TEXT,data TEXT,PRIMARY KEY(kind,id))',
    '''CREATE TABLE IF NOT EXISTS history(kind TEXT,id TEXT,start TEXT,seen TEXT,data TEXT,
       PRIMARY KEY(kind,id,start,seen))''',
    'CREATE TABLE IF NOT EXISTS receipt(op TEXT,id TEXT,payload TEXT,result TEXT,PRIMARY KEY(op,id))'
]


class Reject(Exception):
    def __init__(self,code,msg):
        self.code,self.msg = code,msg


def ensure(condition,code=400,msg='INVALID_INPUT'):
    if not condition:
        raise Reject(code,msg)


def num(x):
    n = Decimal(str(x))
    ensure(n.is_finite())
    return n


def amount(x):
    n = num(x)
    ensure(n>=0)
    return n


def rnd(x,d):
    return num(x).quantize(Decimal(1).scaleb(-d),rounding=ROUND_HALF_UP) + Decimal(0)


def cash(x,d):
    return format(rnd(x,d),'f')


def encode(x):
    return json.dumps(x,default=str,sort_keys=True,separators=(',',':'))


def save(tx,kind,key,data):
    tx.execute('INSERT OR REPLACE INTO doc VALUES(?,?,?)',(kind,key,encode(data)))


def get(tx,kind,key,required=False):
    row = tx.execute('SELECT data FROM doc WHERE kind=? AND id=?',(kind,key)).fetchone()
    ensure(row or not required,404,'NOT_FOUND')
    return json.loads(row[0]) if row else {}


def records(tx,kind):
    return [json.loads(row[0]) for row in tx.execute('SELECT data FROM doc WHERE kind=?',(kind,))]


def api(path,key=None,read=False):
    def bind(fn):
        routes.append((read,re.compile('/api/v1/'+path.replace('{}','([^/]+)')),key,fn))
        return fn
    return bind


def fingerprint(p):
    return encode({k:v for k,v in p.items() if k not in ('channel','event_id','recorded_at')})


def call(db,read,path,p):
    ensure(isinstance(p,dict))
    with db.transaction(immediate=not read) as tx:
        if not read and path=='/admin/reset':
            for name, in tx.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
                tx.execute('DELETE FROM "' + name.replace('"','""') + '"')
            return dict(ok=True,reset=True)
        for method,regex,key,fn in routes:
            match = regex.fullmatch(path)
            if method!=read or not match:
                continue
            ident = p.get(key)
            if not read and p.get('event_id'):
                event_key = p['event_id']
                prior = get(tx,'event_signature',event_key)
                signature = path+fingerprint(p)
                ensure(not prior or prior['value']==signature,409,'EVENT_CONFLICT')
                if not prior:
                    save(tx,'event_signature',event_key,dict(value=signature))
            if ident:
                tag = path+fingerprint(p)
                row = tx.execute('SELECT payload,result FROM receipt WHERE op=? AND id=?',(fn.__name__,ident)).fetchone()
                if row:
                    ensure(row[0]==tag,409,'IDEMPOTENCY_CONFLICT')
                    return dict(json.loads(row[1]),duplicate=True)
            result = dict(ok=True,**fn(tx,p,*map(unquote,match.groups())))
            if ident:
                tx.execute('INSERT INTO receipt VALUES(?,?,?,?)',(fn.__name__,ident,tag,encode(result)))
            if not read and get_fault_stage():
                check_stage_fault(get_fault_stage())
            return result
        raise Reject(404,'NOT_FOUND')


def remember(tx,kind,key,p):
    start = p['effective_from']
    seen = p.get('published_at') or p.get('recorded_at') or start
    tx.execute('INSERT OR REPLACE INTO history VALUES(?,?,?,?,?)',(kind,key,start,seen,encode(p)))


def lookup(tx,kind,key,at=END,seen=END):
    row = tx.execute('''SELECT data FROM history WHERE kind=? AND id=? AND start<=? AND seen<=?
                        ORDER BY start DESC,seen DESC LIMIT 1''',(kind,key,at,seen)).fetchone()
    return json.loads(row[0]) if row else {}


def graph(tx,at=END,seen=END):
    return {k:json.loads(v) for k,v in tx.execute(
        "SELECT id,data FROM history WHERE kind='node' AND start<=? AND seen<=? ORDER BY start,seen",(at,seen))}


def guard(tx,key,g=None):
    actor = get_actor_id()
    if actor in ('HQ',key):
        return
    g = graph(tx) if g is None else g
    if g.get(actor,{}).get('node_type')=='HQ':
        return
    if key not in g:
        key = lookup(tx,'rider',key).get('agent_id')
    for _ in range(4):
        if key==actor:
            return
        key = g.get(key,{}).get('parent_id')
    raise Reject(403,'FORBIDDEN')


@api('orgs/upsert','change_id')
def upsert(tx,p):
    levels = ['HQ','AGENT','MERCHANT','STORE']
    level = levels.index(p['node_type'])
    if level:
        parent = p['parent_id']
        ensure((parent=='HQ' and level==1) or lookup(tx,'node',parent).get('node_type')==levels[level-1])
    else:
        ensure(not p.get('parent_id'))
    remember(tx,'node',p['node_id'],p)
    return {k:p.get(k) for k in ('node_id','node_type','parent_id','effective_from')}


@api('orgs/{}/tree',read=True)
def tree(tx,p,key):
    at = p.get('as_of',END)
    g = graph(tx,at,at)
    ensure(key in g,404,'NOT_FOUND')
    guard(tx,key,g)
    children = {}
    for k in sorted(g):
        children.setdefault(g[k].get('parent_id'),[]).append(k)
    ids = []
    def visit(k):
        ids.append(k)
        return dict(g[k],children=[visit(child) for child in children.get(k,[])])
    root = visit(key)
    return dict(org_id=key,node_type=root['node_type'],children=root['children'],descendant_ids=sorted(ids[1:]))


@api('stores/{}/status','event_id')
def status(tx,p,key):
    ensure(p['status'] in ('ACTIVE','PAUSED','CLOSED'))
    ensure(lookup(tx,'node',key).get('node_type')=='STORE',404,'NOT_FOUND')
    remember(tx,'status',key,p)
    return dict(store_id=key,status=p['status'])


@api('riders/upsert')
def rider(tx,p):
    ensure(p['tier'] in ('STANDARD','NEWBIE','GOLD'))
    remember(tx,'rider',p['rider_id'],p)
    return p


@api('rules/publish','rule_id')
def publish(tx,p):
    p.setdefault('default_tax_rate',p.get('tax_rate','0'))
    ensure(0<=p['currency_decimals']<=8 and p['tax_mode'] in ('EXCLUSIVE','INCLUSIVE'))
    remember(tx,'rule',p['country'],p)
    return dict(rule_id=p['rule_id'])


def policy(tx,country,at,seen=END):
    for data, in tx.execute("""SELECT data FROM history WHERE kind='rule' AND id=? AND start<=?
                                AND seen<=? ORDER BY seen DESC,start DESC""",(country,at,seen)):
        rule = json.loads(data)
        if not rule.get('effective_to') or at<rule['effective_to']:
            return rule
    raise Reject(404,'NO_RULE')


@api('rules/active',read=True)
def active(tx,p):
    return policy(tx,p['country'],p['at'],p.get('as_of',END))


def digits(tx,ccy):
    for data, in tx.execute("SELECT data FROM history WHERE kind='rule' ORDER BY seen DESC"):
        rule = json.loads(data)
        if rule['settlement_currency']==ccy:
            return rule['currency_decimals']
    return 0 if ccy=='JPY' else 2
