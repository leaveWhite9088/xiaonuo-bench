"""Additive, transactionally installed schema. Amounts are integer minor units."""
DDL = """
CREATE TABLE IF NOT EXISTS profiles(
 kind TEXT, id TEXT, effective TEXT, recorded TEXT, payload TEXT,
 UNIQUE(kind,id,effective,recorded)
);
CREATE TABLE IF NOT EXISTS rules(
 id TEXT PRIMARY KEY, country TEXT, currency TEXT, places INTEGER,
 effective TEXT, expires TEXT, published TEXT, payload TEXT
);
CREATE INDEX IF NOT EXISTS active ON rules(country,effective,published);
CREATE TABLE IF NOT EXISTS events(
 kind TEXT, event TEXT, subject TEXT, response TEXT, PRIMARY KEY(kind,event)
);
CREATE TABLE IF NOT EXISTS waiting(
 oid TEXT PRIMARY KEY, action TEXT, body TEXT
);
CREATE TABLE IF NOT EXISTS orders(
 oid TEXT PRIMARY KEY, country TEXT, store TEXT, merchant TEXT, agent TEXT, rider TEXT,
 placed TEXT, created TEXT, body TEXT, currency TEXT, places INTEGER, rule TEXT,
 status TEXT DEFAULT 'CREATED', finished TEXT, recorded TEXT, due TEXT, released TEXT,
 terminal TEXT, calculation TEXT, gmv INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS maturity ON orders(country,released,due);
CREATE INDEX IF NOT EXISTS monthly ON orders(merchant,country,finished);
CREATE TABLE IF NOT EXISTS journal(
 seq INTEGER PRIMARY KEY, oid TEXT, type TEXT, period TEXT, currency TEXT,
 merchant TEXT, agent TEXT, rider TEXT,
 cash INTEGER, m INTEGER, p INTEGER, a INTEGER, r INTEGER, tax INTEGER,
 occurred TEXT, recorded TEXT, reason TEXT, CHECK(cash=m+p+a+r+tax)
);
CREATE INDEX IF NOT EXISTS timeline ON journal(oid,recorded);
CREATE INDEX IF NOT EXISTS period_idx ON journal(period,currency);
CREATE TABLE IF NOT EXISTS moves(
 entity TEXT, currency TEXT, bucket TEXT, amount INTEGER, recorded TEXT,
 oid TEXT, source TEXT
);
CREATE INDEX IF NOT EXISTS account ON moves(entity,currency,recorded);
CREATE TABLE IF NOT EXISTS campaigns(
 id TEXT PRIMARY KEY, cap INTEGER, used INTEGER DEFAULT 0, body TEXT,
 CHECK (used BETWEEN 0 AND cap)
);
CREATE TABLE IF NOT EXISTS coupons(
 id TEXT PRIMARY KEY, campaign TEXT, body TEXT, used_by TEXT
);
CREATE INDEX IF NOT EXISTS used_coupons ON coupons(used_by);
CREATE TABLE IF NOT EXISTS subsidies(
 id TEXT, oid TEXT, amount INTEGER, recorded TEXT, returned TEXT,
 PRIMARY KEY(id,oid)
);
CREATE INDEX IF NOT EXISTS by_order ON subsidies(oid);
CREATE TABLE IF NOT EXISTS disputes(
 id TEXT PRIMARY KEY, oid TEXT, merchant TEXT, currency TEXT, amount INTEGER, opened TEXT,
 resolved TEXT, verdict TEXT, penalty INTEGER, body TEXT
);
CREATE TABLE IF NOT EXISTS refunds(
 id TEXT PRIMARY KEY, event TEXT UNIQUE, oid TEXT, status TEXT, body TEXT, recorded TEXT,
 cash INTEGER, snapshot TEXT
);
CREATE INDEX IF NOT EXISTS refund_history ON refunds(oid,status,recorded);
CREATE INDEX IF NOT EXISTS invoices ON journal(merchant,period,currency);
CREATE INDEX IF NOT EXISTS statements ON journal(rider,period,currency);
CREATE TABLE IF NOT EXISTS fx(
 base TEXT, quote TEXT, day TEXT, recorded TEXT, rate TEXT, bps INTEGER,
 PRIMARY KEY(base,quote,day,recorded)
);
CREATE TABLE IF NOT EXISTS withdrawals(
 id TEXT PRIMARY KEY, entity TEXT, currency TEXT, amount INTEGER,
 payout_currency TEXT, payout INTEGER, requested TEXT, recorded TEXT,
 matched TEXT, returned TEXT
);
CREATE INDEX IF NOT EXISTS payable ON withdrawals(entity,payout_currency,matched,returned,requested);
CREATE TABLE IF NOT EXISTS bank(
 id TEXT PRIMARY KEY, entity TEXT, currency TEXT, paid INTEGER, fee INTEGER,
 recorded TEXT, requested TEXT, status TEXT, resolved TEXT, matched TEXT
);
CREATE INDEX IF NOT EXISTS unmatched ON bank(entity,currency,status);
CREATE TABLE IF NOT EXISTS closures(
 country TEXT, period TEXT, closed TEXT, PRIMARY KEY(country,period)
);
CREATE TABLE IF NOT EXISTS rebates(
 country TEXT, year INTEGER, merchant TEXT, agent TEXT, currency TEXT, amount INTEGER,
 PRIMARY KEY(country,year,merchant,agent,currency)
);
CREATE TABLE IF NOT EXISTS deals(
 id TEXT PRIMARY KEY, store TEXT, seller TEXT, buyer TEXT, agent TEXT,
 mode TEXT, effective TEXT, recorded TEXT
);
CREATE INDEX IF NOT EXISTS store_deals ON deals(store,effective);
CREATE INDEX IF NOT EXISTS rider_orders ON orders(rider,placed);
CREATE INDEX IF NOT EXISTS store_orders ON orders(store,released);
CREATE INDEX IF NOT EXISTS order_year ON orders(country,finished);
CREATE INDEX IF NOT EXISTS provenance ON moves(oid,bucket);
"""


def install(conn):
    for stmt in DDL.split(';'):
        if stmt.strip():
            conn.execute(stmt)

    # Old journal entries use their order calculation as the category source.
    add_columns(conn, 'journal', {'categories': 'TEXT'})
    add_columns(conn, 'orders', {'commission_p': 'INTEGER', 'commission_a': 'INTEGER'})
    if 'country' not in {r['name'] for r in conn.execute('PRAGMA table_info(journal)')}:
        add_columns(conn, 'journal', {'country': 'TEXT'})
        # R1 and R2 order entries inherit country from their immutable order.
        # Earlier non-order service charges used the merchant's country.
        conn.execute("""UPDATE journal SET country=coalesce(
                      (SELECT country FROM orders o WHERE o.oid=journal.oid),
                      (SELECT json_extract(payload,'$.country') FROM profiles
                       WHERE kind='org' AND id=journal.merchant
                       ORDER BY effective DESC,recorded DESC LIMIT 1)) WHERE country IS NULL""")
    conn.execute('CREATE INDEX IF NOT EXISTS audit_period ON journal(country,period,recorded)')
    conn.execute("""CREATE TRIGGER IF NOT EXISTS closed_guard BEFORE INSERT ON journal
                    WHEN EXISTS(SELECT 1 FROM closures WHERE country=NEW.country AND period=NEW.period)
                    BEGIN SELECT RAISE(ABORT,'Period closed'); END""")
    for op in ('UPDATE', 'DELETE'):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS journal_no_{op} BEFORE {op} ON journal
                         BEGIN SELECT RAISE(ABORT,'Append only'); END""")


def add_columns(conn, table, columns):
    current = {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}
    for name, definition in columns.items():
        if name not in current:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
