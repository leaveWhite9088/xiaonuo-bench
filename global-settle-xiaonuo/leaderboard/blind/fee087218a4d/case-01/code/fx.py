"""Mid-market order locks and spread-adjusted payouts."""
from datetime import date
from decimal import Decimal
from core import route, read_one, require, positive, subset, visible, stamp


@route('fx-rates/upsert')
def publish(c, d):
    date.fromisoformat(d['effective_date'])
    positive(d['rate'], zero=False)
    spread = d.get('spread_bps', 0)
    require(type(spread) is int and 0 <= spread < 10000)
    c.execute('INSERT OR REPLACE INTO fx VALUES(?,?,?,?,?,?)',
              (d['base_currency'], d['quote_currency'], d['effective_date'], stamp(d['recorded_at']),
               d['rate'], spread))
    return subset(d, 'base_currency', 'quote_currency', 'effective_date')


def quote(c, base, target, day, known, error=409):
    if base == target:
        return day, '1.0000', 0, Decimal(1)
    row = read_one(c, """SELECT day,rate,bps FROM fx WHERE base=? AND quote=? AND day<=?
                       AND recorded<=? ORDER BY day DESC,recorded DESC LIMIT 1""", base, target, day, known)
    require(row, error, 'NO_FX_RATE')
    return (*row, positive(row['rate'])*(10000 - row['bps'])/10000)


@route('fx-rates/quote', 'GET')
def lookup(c, q):
    day, rate, spread, net = quote(c, q['base'], q['quote'], q['date'], visible(q), 404)
    digits = max(4, -net.normalize().as_tuple().exponent)
    return dict(base_currency=q['base'], quote_currency=q['quote'], effective_date=day,
                rate=rate, spread_bps=spread, effective_rate_after_spread=format(net, f'.{digits}f'))
