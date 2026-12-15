"""Transport-independent request and decimal primitives."""
import json
import re
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP, DefaultContext, getcontext
from urllib.parse import unquote

from db import check_stage_fault

DefaultContext.prec = getcontext().prec = 48
END = '9999-12-31T23:59:59.999999Z'
routes = {}


class Problem(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def require(cond, status=400, code='INVALID_REQUEST'):
    if not cond:
        raise Problem(status, code)


def route(path, method='POST'):
    def bind(func):
        matcher = re.compile('/api/v1/' + path.replace('{}', '([^/]+)'))
        routes.setdefault(method, []).append((matcher, func))
        return func
    return bind


def dispatch(db, method, path, data):
    require(isinstance(data, dict))
    for pattern, func in routes[method]:
        match = pattern.fullmatch(path)
        if match:
            with db.transaction(immediate=method == 'POST') as conn:
                result = func(conn, data, *map(unquote, match.groups()))
                return {'ok': True, **result}
    raise Problem(404, 'NOT_FOUND')


def checkpoint(*names):
    for name in names:
        check_stage_fault(name)


def dump(obj):
    return json.dumps(obj, separators=(',', ':'), ensure_ascii=False)


def subset(data, *keys):
    return {k: data[k] for k in keys}


def read_one(conn, sql, *args):
    return conn.execute(sql, args).fetchone()


def once(conn, kind, event, subject, result=None):
    if result is not None:
        conn.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?)', (kind, event, subject, dump(result)))
        return
    row = read_one(conn, 'SELECT * FROM events WHERE kind=? AND event=?', kind, event)
    if row:
        require(row['subject'] == subject, 409, 'EVENT_CONFLICT')
        return json.loads(row['response']) | {'duplicate': True}
    return None


def stamp(iso):
    dt = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat(timespec='microseconds') + 'Z'


def display(iso):
    return iso.replace('.000000Z', 'Z') if iso else None


def visible(q):
    return stamp(q['as_of']) if q.get('as_of') else END


def later(at, days):
    return stamp((datetime.fromisoformat(at.replace('Z', '+00:00')) +
                  timedelta(days=days)).isoformat())


def number(value):
    require(isinstance(value, (str, int)) and not isinstance(value, bool)
            and re.fullmatch(r'[+-]?[0-9]{1,16}(?:\.[0-9]{1,18})?', str(value)),
            400, 'INVALID_AMOUNT')
    return Decimal(value)


def positive(value, *, zero=True):
    x = number(value)
    require(x >= 0 if zero else x > 0, 400, 'INVALID_AMOUNT')
    return x


def rounded(x):
    return int(Decimal(x).to_integral_value(rounding=ROUND_HALF_UP))


def units(amount, places):
    return rounded(number(amount) * 10**places)


def fmt(cents, places):
    return format(Decimal(cents).scaleb(-places), f'.{places}f')


def allocate(amount, weights):
    """Largest remainder with input order as deterministic tiebreaker."""
    total = sum(weights)
    if not total:
        return [amount] + [0]*(len(weights) - 1) if weights else []
    parts = [abs(amount)*w // total for w in weights]
    order = sorted(range(len(weights)), key=lambda i: -(abs(amount)*weights[i] % total))
    for i in order[:abs(amount) - sum(parts)]:
        parts[i] += 1
    return parts if amount >= 0 else [-p for p in parts]
