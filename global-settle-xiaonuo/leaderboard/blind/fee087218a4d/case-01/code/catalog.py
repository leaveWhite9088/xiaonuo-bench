"""Bitemporal organization and tariff catalog."""
import json
from core import (route, require, read_one, stamp, visible, END, subset, dump, once, positive)
from db import get_actor_id


def version(c, kind, key, data):
    c.execute("""INSERT INTO profiles VALUES (?,?,?,?,?)
                 ON CONFLICT(kind,id,effective,recorded) DO UPDATE SET payload=excluded.payload""",
              (kind, key, stamp(data['effective_from']), stamp(data['recorded_at']), dump(data)))


def profile(c, kind, key, at=END, known=END):
    row = read_one(c, """SELECT payload FROM profiles WHERE kind=? AND id=?
                        AND effective<=? AND recorded<=? ORDER BY effective DESC, recorded DESC LIMIT 1""",
                   kind, key, at, known)
    return json.loads(row[0]) if row else {}


def tree(c, at=END, known=END):
    rows = c.execute("""SELECT id,payload FROM profiles WHERE kind='org' AND effective<=?
                        AND recorded<=? ORDER BY id,effective,recorded""", (at, known))
    return {r[0]:json.loads(r[1]) for r in rows}


def authorize(c, target, known=END, nodes=None):
    actor = get_actor_id()
    if actor in ('HQ', target):
        return
    if nodes is None:
        nodes = tree(c, known, known)
    if target not in nodes:
        rider = profile(c, 'rider', target, known, known)
        if rider:
            target = rider['agent_id']
        else:
            # Unregistered riders use the most recent visible order assignment.
            last = read_one(c, """SELECT agent FROM orders WHERE rider=? AND created<=?
                               ORDER BY placed DESC LIMIT 1""", target, known)
            target = last[0] if last else None
    while target:
        if actor == target:
            return
        target = nodes.get(target, {}).get('parent_id')
    require(False, 403, 'FORBIDDEN')


@route('orgs/upsert')
def organization(c, d):
    key = d['node_id']
    result = once(c, 'org', d['change_id'], key)
    if result:
        return result
    typ = d['node_type']
    parent = d.setdefault('parent_id', None)
    expected = {'HQ': None, 'AGENT': 'HQ', 'MERCHANT': 'AGENT', 'STORE': 'MERCHANT'}
    require(typ in expected and key and parent != key)
    old = profile(c, 'org', key)
    require(not old or old['node_type'] == typ, 409, 'TYPE_CONFLICT')
    if typ == 'HQ':
        require(not parent)
    else:
        org = profile(c, 'org', parent)
        require(org.get('node_type') == expected[typ] or
                (typ == 'AGENT' and parent == 'HQ' and not org))
    version(c, 'org', key, d)
    result = subset(d, 'node_id', 'node_type', 'parent_id', 'effective_from')
    once(c, 'org', d['change_id'], key, result)
    return result


@route('orgs/{}/tree', 'GET')
def subtree(c, q, key):
    known = visible(q)
    nodes = tree(c, known, known)
    require(key in nodes, 404, 'NOT_FOUND')
    authorize(c, key, known, nodes)
    by_parent = {}
    for item in nodes.values():
        by_parent.setdefault(item.get('parent_id'), []).append(item)
    descendants = []

    def expand(node):
        children = []
        for item in by_parent.get(node, []):
            child = item['node_id']
            descendants.append(child)
            children.append(subset(item, 'node_id', 'node_type', 'parent_id', 'country')
                            | {'children': expand(child)})
        return children
    children = expand(key)
    return dict(org_id=key, node_type=nodes[key]['node_type'],
                children=children, descendant_ids=sorted(descendants))


@route('stores/{}/status')
def status(c, d, key):
    old = once(c, 'store', d['event_id'], key)
    if old:
        return old
    require(profile(c, 'org', key).get('node_type') == 'STORE', 404, 'NOT_FOUND')
    require(d['status'] in ('ACTIVE', 'PAUSED', 'CLOSED'))
    version(c, 'status', key, d)
    result = dict(store_id=key, status=d['status'])
    once(c, 'store', d['event_id'], key, result)
    return result


@route('riders/upsert')
def rider(c, d):
    require(d.setdefault('tier', 'STANDARD') in ('GOLD', 'NEWBIE', 'STANDARD'))
    require(profile(c, 'org', d['agent_id']).get('node_type') == 'AGENT', 404, 'NOT_FOUND')
    version(c, 'rider', d['rider_id'], d)
    return subset(d, 'rider_id', 'agent_id', 'tier')


@route('rules/publish')
def publish(c, d):
    d.setdefault('default_tax_rate', d.get('tax_rate', '0'))
    d.setdefault('category_tax_rates', {})
    d.setdefault('settlement_delay_days', 0)
    d.setdefault('ext_config', {})
    require(d['tax_mode'] in ('INCLUSIVE', 'EXCLUSIVE') and 0 <= d['currency_decimals'] <= 8)
    for rate in [d['default_tax_rate'], *d['category_tax_rates'].values()]:
        positive(rate)
    for tier in d['commission_tiers']:
        for key in ('min_gmv', 'platform_rate', 'agent_rate'):
            positive(tier[key])
    c.execute('INSERT OR IGNORE INTO rules VALUES(?,?,?,?,?,?,?,?)',
              (d['rule_id'], d['country'], d['settlement_currency'], d['currency_decimals'],
               stamp(d['effective_from']), stamp(d['effective_to']) if d.get('effective_to') else END,
               stamp(d['published_at']), dump(d)))
    return subset(d, 'rule_id')


def tariff(c, country, at, known=END):
    row = read_one(c, """SELECT payload FROM rules WHERE country=? AND effective<=?
                       AND expires>? AND published<=? ORDER BY effective DESC,published DESC,rowid DESC LIMIT 1""",
                   country, at, at, known)
    require(row, 404, 'NO_RULE')
    return json.loads(row[0])


def decimals(c, currency):
    row = read_one(c, 'SELECT places FROM rules WHERE currency=? LIMIT 1', currency)
    return row[0] if row else (0 if currency in ('JPY', 'KRW') else 2)


@route('rules/active', 'GET')
def active(c, q):
    rule = tariff(c, q['country'], stamp(q['at']), visible(q))
    return subset(rule, 'rule_id', 'country', 'settlement_currency', 'currency_decimals', 'tax_mode')


@route('contracts/override')
def contract(c, d):
    target = d['target_id']
    require(d['target_type'] in ('MERCHANT', 'STORE') and
            profile(c, 'org', target).get('node_type') == d['target_type'])
    version(c, 'contract', target, d)
    return subset(d, 'contract_id', 'target_id')


def contracted(c, country, store, merchant, at, known):
    rule = tariff(c, country, at, known)
    for key in (store, merchant):
        versions = c.execute("""SELECT payload FROM profiles WHERE kind='contract' AND id=?
                             AND effective<=? AND recorded<=? ORDER BY effective DESC,recorded DESC""",
                             (key, at, known))
        for row in versions:
            override = json.loads(row[0])
            if override.get('effective_to') and stamp(override['effective_to']) <= at:
                continue
            for field in ('commission_tiers', 'settlement_delay_days', 'contract_id'):
                if override.get(field) is not None:
                    rule[field] = override[field]
            return rule
    return rule
