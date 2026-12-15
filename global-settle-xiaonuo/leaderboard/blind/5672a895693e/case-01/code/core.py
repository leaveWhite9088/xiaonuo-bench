"""Request routing, append-only reference versions and common decimal primitives."""
from decimal import Decimal, ROUND_HALF_UP
import json
import re
from urllib.parse import unquote
from db import get_actor_id

FUTURE = '9999-12-31T23:59:59Z'
ROUTES = []
DDL = [
    """CREATE TABLE IF NOT EXISTS versions (
        kind TEXT, id TEXT, effective TEXT, known TEXT, data TEXT,
        PRIMARY KEY(kind,id,effective,known))""",
    """CREATE TABLE IF NOT EXISTS receipts (
        operation TEXT, id TEXT, response TEXT, PRIMARY KEY(operation,id))"""
]


class Error(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


def require(ok, status=400, reason='INVALID_REQUEST'):
    if not ok:
        raise Error(status, reason)


def D(value):
    x = Decimal(str(value))
    require(x.is_finite())
    return x


def nonnegative(value):
    x = D(value)
    require(x >= 0)
    return x


def money(value, places):
    return D(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP) + Decimal(0)


def fmt(value, places):
    return format(money(value, places), 'f')


def dump(obj):
    return json.dumps(obj, separators=(',', ':'), default=str)


def route(path, key=None, read=False):
    def register(handler):
        ROUTES.append((read, re.compile('/api/v1/' + path.replace('{}', '([^/]+)')), handler, key))
        return handler
    return register


def dispatch(db, read, path, payload):
    require(isinstance(payload, dict))
    for is_read, regex, fn, key in ROUTES:
        match = regex.fullmatch(path)
        if read != is_read or not match:
            continue
        with db.transaction(immediate=not read) as c:
            ident = payload.get(key) if key else None
            if ident:
                row = c.execute('SELECT response FROM receipts WHERE operation=? AND id=?',
                                (fn.__name__, ident)).fetchone()
                if row:
                    return dict(json.loads(row[0]), duplicate=True)
            result = dict(ok=True, **fn(c, payload, *map(unquote, match.groups())))
            if ident:
                c.execute('INSERT INTO receipts VALUES (?,?,?)', (fn.__name__, ident, dump(result)))
            return result
    raise Error(404, 'NOT_FOUND')


def put(c, kind, ident, obj):
    c.execute('INSERT OR REPLACE INTO versions VALUES(?,?,?,?,?)',
              (kind, ident, obj['effective_from'], obj.get('published_at') or
               obj.get('recorded_at') or obj['effective_from'], dump(obj)))


def version(c, kind, ident, at=FUTURE, known=FUTURE):
    row = c.execute("""SELECT data FROM versions WHERE kind=? AND id=?
                       AND effective<=? AND known<=? ORDER BY effective DESC,known DESC LIMIT 1""",
                    (kind, ident, at, known)).fetchone()
    return json.loads(row[0]) if row else {}


def nodes(c, at=FUTURE, known=FUTURE):
    return {k: json.loads(v) for k, v in c.execute(
        "SELECT id,data FROM versions WHERE kind='org' AND effective<=? AND known<=? ORDER BY effective,known",
        (at, known))}


def authorize(c, entity, tree=None):
    actor = get_actor_id()
    if actor in ('HQ', entity):
        return
    tree = nodes(c) if tree is None else tree
    if tree.get(actor, {}).get('node_type') == 'HQ':
        return
    if entity not in tree:
        entity = version(c, 'rider', entity).get('agent_id')
    for _ in range(4):
        if actor == entity:
            return
        entity = tree.get(entity, {}).get('parent_id')
    raise Error(403, 'FORBIDDEN')


@route('orgs/upsert', 'change_id')
def org(c, p):
    levels = ['HQ', 'AGENT', 'MERCHANT', 'STORE']
    level = levels.index(p['node_type'])
    if level:
        parent = version(c, 'org', p['parent_id'])
        require(parent.get('node_type') == levels[level-1] or
                (level == 1 and p['parent_id'] == 'HQ'))
    old = version(c, 'org', p['node_id'])
    require(not old or old['node_type'] == p['node_type'])
    put(c, 'org', p['node_id'], p)
    return {k: p.get(k) for k in ('node_id','node_type','parent_id','effective_from')}


@route('orgs/{}/tree', read=True)
def subtree(c, p, ident):
    at = p.get('as_of', FUTURE)
    tree = nodes(c, at, at)
    require(ident in tree, 404, 'NOT_FOUND')
    authorize(c, ident, tree)
    children = {}
    for k in sorted(tree):
        children.setdefault(tree[k].get('parent_id'), []).append(k)
    ids = []

    def visit(key):
        ids.append(key)
        n = {k: tree[key].get(k) for k in ('node_id','node_type','country','parent_id')}
        n['children'] = [visit(k) for k in children.get(key, [])]
        return n

    root = visit(ident)
    return dict(org_id=ident, node_type=root['node_type'], descendant_ids=sorted(ids[1:]), children=root['children'])


@route('stores/{}/status', 'event_id')
def status(c, p, store):
    require(p['status'] in ['ACTIVE', 'PAUSED', 'CLOSED'])
    require(version(c, 'org', store).get('node_type') == 'STORE', 404, 'NOT_FOUND')
    put(c, 'status', store, p)
    return dict(store_id=store, status=p['status'])


@route('riders/upsert')
def rider(c, p):
    require(p['tier'] in ['GOLD', 'NEWBIE', 'STANDARD'])
    put(c, 'rider', p['rider_id'], p)
    return {k:p[k] for k in ('rider_id','tier','agent_id')}


@route('rules/publish', 'rule_id')
def publish(c, p):
    p.setdefault('default_tax_rate', p.get('tax_rate','0'))
    require(0 <= p['currency_decimals'] <= 8)
    require(p['tax_mode'] in ('INCLUSIVE','EXCLUSIVE'))
    put(c, 'rule', p['country'], p)
    return dict(rule_id=p['rule_id'])


def rule(c, country, at, known=FUTURE):
    for row in c.execute("""SELECT data FROM versions WHERE kind='rule' AND id=? AND effective<=?
                           AND known<=? ORDER BY known DESC,effective DESC""", (country,at,known)):
        r = json.loads(row[0])
        if not r.get('effective_to') or r['effective_to'] > at:
            return r
    raise Error(404, 'NO_RULE')


@route('rules/active', read=True)
def active(c, p):
    r = rule(c, p['country'], p['at'], p.get('as_of', FUTURE))
    return {k:r[k] for k in ('rule_id','country','settlement_currency','currency_decimals','tax_mode')}


def precision(c, currency):
    row = c.execute("""SELECT json_extract(data,'$.currency_decimals') FROM versions
                       WHERE kind='rule' AND json_extract(data,'$.settlement_currency')=?
                       ORDER BY known DESC LIMIT 1""", (currency,)).fetchone()
    return row[0] if row else (0 if currency == 'JPY' else 2)
