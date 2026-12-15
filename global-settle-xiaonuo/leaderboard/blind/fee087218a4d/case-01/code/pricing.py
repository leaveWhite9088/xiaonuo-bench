"""Order pricing. Conversion and rounding occur at explicit posting boundaries."""
import json
from core import positive, rounded, units, require, allocate

FEES = ('customer_delivery_fee', 'rider_base_fee', 'distance_surcharge',
        'weather_surcharge', 'night_surcharge')


def validate(d):
    require(isinstance(d['lines'], list) and d['lines'])
    require(not d.get('coupons') or isinstance(d['coupons'], list))
    seen = set()
    for line in d['lines']:
        require(type(line['qty']) is int and line['qty'] > 0 and line['line_id'] not in seen)
        seen.add(line['line_id'])
        positive(line['unit_price'])
    for field in FEES:
        positive(d.get('delivery_pricing', {}).get(field, 0))
    for field in ('customer_paid', 'tax_charged'):
        if d.get(field) is not None:
            positive(d[field])
    if d.get('fx_rate') is not None:
        positive(d['fx_rate'], zero=False)


def commission(rule, prior, net, *, exact=False):
    """Tax-bracket style pricing on the interval [prior, prior+net)."""
    n = rule['currency_decimals']
    platform = agent = 0
    for t in rule['commission_tiers']:
        start = max(prior, units(t['min_gmv'], n))
        end = prior + net
        if t.get('max_gmv') is not None:
            end = min(end, units(t['max_gmv'], n))
        segment = max(end - start, 0)
        platform += segment*positive(t['platform_rate'])
        agent += segment*positive(t['agent_rate'])
    if exact:
        return platform, agent
    return rounded(platform), rounded(agent)


class Monthly:
    """Progressive GMV crosses contracts; fractional commission carries within a month."""
    def __init__(self):
        self.gmv = self.platform = self.agent = 0

    def add(self, rule, net):
        p, a = commission(rule, self.gmv, net, exact=True)
        dp = rounded(self.platform + p) - rounded(self.platform)
        da = rounded(self.agent + a) - rounded(self.agent)
        self.gmv += net
        self.platform += p
        self.agent += a
        return dp, da


def booked(o):
    # Round one stored enough to reconstruct both original commissions.
    if o['commission_p'] is None:
        calc = json.loads(o['calculation'])
        agent = calc['splits'][3]
        return calc['net'] - calc['splits'][1] - agent, agent
    return o['commission_p'], o['commission_a']


def price(body, rule, terminal, gold, prior):
    n = rule['currency_decimals']
    scale = positive(body.get('fx_rate') or '1') * 10**n
    inclusive = rule['tax_mode'] == 'INCLUSIVE'
    rows = []
    funding = body.get('funding', [])
    before = 0
    for i, line in enumerate(body['lines']):
        gross = rounded(positive(line['unit_price'])*line['qty']*scale)
        cat = line.get('category', 'DEFAULT')
        rate = positive(rule['category_tax_rates'].get(cat, rule['default_tax_rate']))
        before += gross - (rounded(gross*rate/(1 + rate)) if inclusive else 0)
        discount = sum(f['merchant_lines'][i] for f in funding)
        basis = gross - discount
        tax = rounded(basis*rate/(1 + rate) if inclusive else basis*rate)
        rows.append(dict(line_id=line['line_id'], category=cat, gross=gross, tax=tax,
                         basis=basis, discount=sum(f['per_line'][i] for f in funding)))
    gross = sum(row['gross'] for row in rows)
    if body.get('tax_charged') is not None:
        total = rounded(scale*positive(body['tax_charged']))
        require(not inclusive or total <= sum(row['basis'] for row in rows))
        weights = [row['tax'] for row in rows]
        if not sum(weights):
            weights = [row['gross'] for row in rows]
        for row, part in zip(rows, allocate(total, weights)):
            row['tax'] = part
    taxes = sum(row['tax'] for row in rows)
    delivery, base, *extras = [rounded(scale*positive(body.get('delivery_pricing', {}).get(k, 0)))
                               for k in FEES]
    bonus = positive((rule.get('ext_config') or {}).get('gold_rider_bonus_rate', '0.10'))
    rider = base + sum(extras) + (rounded(base*bonus) if gold else 0)
    gross -= sum(f['merchant'] for f in funding)
    agent_funded = sum(f['agent'] for f in funding)
    paid = gross - agent_funded - sum(f['platform'] for f in funding) + delivery + (0 if inclusive else taxes)
    if body.get('customer_paid') is not None:
        paid = rounded(scale*positive(body['customer_paid']))
    lost = 0
    if 'cancelled_at' in terminal:
        picked = terminal['stage'] == 'RIDER_PICKED_UP'
        customer = terminal['fault_party'] == 'CUSTOMER'
        keep = 50 if picked and customer else 30 if customer and terminal['stage'] == 'PREPARING' else 0
        lost = base if picked and terminal['fault_party'] == 'MERCHANT' else 0
        gross = (gross*keep + 50) // 100
        taxes = (taxes*keep + 50) // 100
        for row, part in zip(rows, allocate(taxes, [row['tax'] for row in rows])):
            row['tax'] = part
        agent_funded = (agent_funded*keep + 50) // 100
        before = (before*keep + 50) // 100
        paid = gross - agent_funded - (sum(f['platform'] for f in funding)*keep + 50) // 100 + (delivery if keep == 50 else 0) + (0 if inclusive else taxes)
        rider = rider if keep == 50 else lost
    net = gross - taxes if inclusive else gross
    gmv = before if (rule.get('ext_config') or {}).get('commission_base_mode') == 'GROSS_EX_TAX' else net
    p_fee, a_fee = commission(rule, prior, gmv)
    agent = a_fee - agent_funded
    merchant = net - p_fee - a_fee - lost
    platform = paid - merchant - agent - rider - taxes
    splits = [paid, merchant, platform, agent, rider, taxes]
    return dict(splits=splits, rows=rows, net=net, prior=prior, gold=gold, gmv=gmv,
                commission_p=p_fee, commission_a=a_fee, delivery=delivery)
