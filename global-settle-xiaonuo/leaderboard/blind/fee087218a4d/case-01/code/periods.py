"""Country-specific period selection. No business route can bypass the journal guard."""
import re
from core import route, read_one, require, visible, stamp, display


def following(period):
    year, month = map(int, period.split('-'))
    return f'{year + (month == 12):04d}-{month%12 + 1:02d}'


def resolve_period(c, country, period, recorded, closed=None):
    if closed is None:
        closed = {r[0] for r in c.execute('SELECT period FROM closures WHERE country=?', (country,))}
    if period in closed:
        period = max(period, recorded[:7])
        while period in closed:
            period = following(period)
    return period


@route('periods/close')
def close(c, d):
    country, month = d['country'], d['period']
    require(re.fullmatch(r'\d{4}-(0[1-9]|1[012])', month))
    n, invalid = read_one(c, """SELECT count(*),sum(cash!=m+p+a+r+tax) FROM journal
                             WHERE country=? AND period=?""", country, month)
    require(not invalid, 409, 'UNBALANCED')
    c.execute('INSERT OR IGNORE INTO closures VALUES(?,?,?)', (country, month, stamp(d['closed_at'])))
    return dict(country=country, period=month, closed=True, entry_count=n)


@route('periods/status', 'GET')
def status(c, q):
    country, known = q['country'], visible(q)
    counts = dict(c.execute("""SELECT period,count(*) FROM journal WHERE country=? AND recorded<=?
                               GROUP BY period""", (country, known)))
    closed = dict(c.execute('SELECT period,closed FROM closures WHERE country=? AND closed<=?', (country, known)))
    return dict(country=country, periods=[dict(period=k, entry_count=counts.get(k, 0),
                    closed=k in closed, closed_at=display(closed.get(k)))
                    for k in sorted(counts.keys() | closed.keys())])
