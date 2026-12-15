"""Regression and invariant tests against the same dispatcher as the HTTP gateway."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app import schema
from core import dispatch, Problem
from db import request_scope, DatabaseManager, FaultInjectedError

START = '2026-01-01T00:00:00Z'
DAY = '2026-01-05T10:00:00Z'
AFTER = '2026-01-10T10:00:00Z'


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = DatabaseManager(Path(tmp.name)/'test.db')
        with self.db.transaction() as c:
            schema.install(c)
        for key, typ, parent in [('HQ', 'HQ', None), ('A', 'AGENT', 'HQ'), ('M', 'MERCHANT', 'A'),
                               ('S', 'STORE', 'M'), ('N', 'MERCHANT', 'A')]:
            self.post('orgs/upsert', change_id=key, node_id=key, node_type=typ, parent_id=parent,
                      country='DE', effective_from=START, recorded_at=START)
        self.post('riders/upsert', rider_id='R', agent_id='A', tier='GOLD', effective_from=START,
                  recorded_at=START, country='DE')
        self.rule = dict(rule_id='DE1', country='DE', settlement_currency='EUR', currency_decimals=2,
                         effective_from=START, published_at=START, tax_mode='INCLUSIVE', tax_rate='0.19',
                         category_tax_rates={'MEAL': '0.07', 'BOX': '0'}, settlement_delay_days=3,
                         commission_tiers=[dict(min_gmv='0', platform_rate='0.18', agent_rate='0.04')])
        self.post('rules/publish', **self.rule)

    def post(self, path, **d):
        return dispatch(self.db, 'POST', '/api/v1/' + path, d)

    def get(self, path, **d):
        return dispatch(self.db, 'GET', '/api/v1/' + path, d)

    def new(self, key, **overrides):
        d = dict(event_id='e' + key, order_id=key, country='DE', store_id='S', rider_id='R', order_currency='EUR',
                 channel='APP', ordered_at=DAY, recorded_at=DAY, lines=[
                    dict(line_id='1', unit_price='53.50', qty=2, category='MEAL'),
                    dict(line_id='2', unit_price='11.90', qty=1, category='DRINK'),
                    dict(line_id='3', unit_price='2.00', qty=1, category='BOX')],
                 delivery_pricing=dict(customer_delivery_fee='5', rider_base_fee='5', distance_surcharge='1'),
                 customer_paid='125.90', coupons=[])
        return self.post('orders/create', **(d | overrides))

    def finish(self, key):
        return self.post(f'orders/{key}/complete', event_id='f' + key, completed_at=DAY, recorded_at=DAY)

    def release(self):
        return self.post('settlements/release', release_id='release', country='DE',
                         release_until=AFTER, recorded_at=AFTER)


class First(Fixture):
    def test_early(self):
        self.assertEqual(self.finish('1')['status'], 'PENDING_CREATE')
        self.assertEqual(self.new('1')['splits']['merchant_net'], '87.36')
        self.assertTrue(self.finish('1')['duplicate'])
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['pending_balance'], '87.36')
        self.release()
        self.assertEqual(self.get('accounts/M/balance', currency='EUR', as_of=DAY)['pending_balance'], '87.36')
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['available_balance'], '87.36')
        with request_scope(actor_id='N'), self.assertRaises(Problem):
            self.get('orders/1/explain')

    def test_failure(self):
        self.new('2')
        with request_scope(fault_after_writes=2), self.assertRaises(FaultInjectedError):
            self.finish('2')
        self.assertEqual(self.get('orders/2/explain')['status'], 'CREATED')
        with ThreadPoolExecutor(12) as ex:
            done = list(ex.map(self.finish, ['2']*32))
        self.assertEqual(sum(not x['duplicate'] for x in done), 1)
        self.assertEqual(len(self.get('orders/2/explain')['ledger_entries']), 1)

    def test_status(self):
        self.new('3')
        self.post('stores/S/status', event_id='x', status='PAUSED', effective_from=DAY, recorded_at=DAY)
        with self.assertRaises(Problem):
            self.new('4')
        result = self.post('orders/3/cancel', event_id='zz', fault_party='MERCHANT',
                           stage='RIDER_PICKED_UP', cancelled_at=DAY, recorded_at=DAY)
        self.assertEqual(result['splits']['merchant_net'], '-5.00')
        self.assertEqual(result['splits']['rider_net'], '5.00')


class Second(Fixture):
    def test_budget(self):
        self.post('campaigns/upsert', campaign_id='C', country='DE', currency='EUR', budget_cap='14',
                  platform_ratio='0.6', agent_ratio='0.1', merchant_ratio='0.3', effective_from=START,
                  recorded_at=START, allowed_categories=['MEAL'])
        def buy(i):
            try:
                self.new(str(i), coupons=[dict(campaign_id='C', discount_amount='10')], customer_paid='115.90')
                return str(i)
            except Problem as exc:
                self.assertEqual(exc.status, 409)
        with ThreadPoolExecutor(16) as ex:
            winners = [k for k in ex.map(buy, range(48)) if k]
        self.assertEqual(len(winners), 2)
        self.assertEqual(self.get('campaigns/C')['budget_used'], '14.00')
        self.post('orders/' + winners[0] + '/cancel', event_id='y', fault_party='CUSTOMER',
                  stage='BEFORE_ACCEPT', cancelled_at=DAY, recorded_at=DAY)
        self.assertEqual(self.get('campaigns/C')['budget_used'], '7.00')

    def test_refund(self):
        def refund(i, amount, fee):
            return self.post('orders/o/refunds', event_id=i, refund_id=i, reason='ORDER_ABORTED',
                             refund_items_amount=amount, refund_delivery_amount=fee,
                             refunded_at=AFTER, recorded_at=AFTER)
        self.assertEqual(refund('r1', '40.30', '1.66')['status'], 'PENDING_ORDER')
        self.new('o')
        self.finish('o')
        with request_scope(fault_after_writes=2), self.assertRaises(FaultInjectedError):
            refund('r2', '40.30', '1.67')
        self.assertEqual(self.get('orders/o/refunds')['refund_count'], 1)
        refund('r2', '40.30', '1.67')
        refund('r3', '40.30', '1.67')
        self.assertEqual(set(self.get('orders/o/explain')['net_splits'].values()), {'0.00'})
        with self.assertRaises(Problem):
            refund('r4', '0.01', '0')

    def test_brackets(self):
        self.post('contracts/override', contract_id='k', target_id='M', target_type='MERCHANT',
                  effective_from=START, recorded_at=START, commission_tiers=[
                   dict(min_gmv='0', max_gmv='112', platform_rate='0.18', agent_rate='0.04'),
                   dict(min_gmv='112', platform_rate='0.14', agent_rate='0.03')])
        for k in 'ab':
            self.new(k)
            self.finish(k)
        self.post('orders/a/refunds', event_id='r', refund_id='r', reason='ORDER_ABORTED',
                  refund_items_amount='120.90', refund_delivery_amount='5', recorded_at=AFTER, refunded_at=AFTER)
        def settle(key):
            return self.post('periods/settle-brackets', period='2026-01', country='DE', settlement_id=key,
                             settled_at=AFTER, recorded_at=AFTER)
        self.assertEqual(settle('1')['adjustments'][0]['delta_merchant_net'], '-5.60')
        self.assertEqual(settle('2')['adjustments'], [])

    def test_clawback(self):
        self.new('x')
        self.finish('x')
        self.post('value-added/charge', charge_id='z', merchant_id='M', currency='EUR', service_type='SaaS',
                  amount_ex_tax='50', tax_rate='0.19', occurred_at=DAY, recorded_at=DAY)
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['debt_balance'], '59.50')
        result = self.post('debt/clawback', clawback_id='z', merchant_id='M', currency='EUR', recorded_at=AFTER)
        self.assertEqual(result['recovered_amount'], '59.50')
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['available_balance'], '27.86')


FEB = '2026-02-01T12:00:00Z'
MAR = '2026-03-01T00:00:00Z'
YEAR = '2027-01-02T00:00:00Z'


class Third(Fixture):
    def fund(self):
        self.new('x')
        self.finish('x')
        self.release()

    def wd(self, key, amount, currency='EUR', now=FEB):
        return self.post('withdrawals/request', withdrawal_id=key, entity_id='M', currency='EUR',
                         payout_currency=currency, amount=amount, requested_at=now, recorded_at=now)

    def statement(self, key, amount, fee='0', ids=None, ccy='EUR'):
        return dict(bank_txn_id=key, entity_id='M', currency=ccy, paid_amount=amount, bank_fee=fee,
                    paid_at=FEB, withdrawal_ids=ids)

    def batch(self, key, *items):
        return self.post('reconciliation/bank-statements', batch_id=key, atomic=True, recorded_at=FEB,
                         statements=list(items))['results']

    def acquire(self, mode):
        self.post('stores/S/transfer', transfer_id='t', transfer_mode=mode, new_merchant_id='N',
                  effective_from=FEB, recorded_at=FEB)

    def test_withdrawal_limit(self):
        self.fund()
        def try_wd(i):
            try:
                return self.wd(str(i), '10')['status'] == 'PENDING'
            except Problem as error:
                self.assertEqual(error.status, 409)
                return False
        with ThreadPoolExecutor(24) as pool:
            self.assertEqual(sum(pool.map(try_wd, range(96))), 8)
        account = self.get('accounts/M/balance', currency='EUR')
        self.assertEqual(account['available_balance'], '7.36')
        self.assertEqual(account['pending_withdrawal'], '80.00')

    def test_concurrent_freeze_and_refund(self):
        self.fund()
        def compete(i):
            if i == 0:
                return self.post('disputes/open', dispute_id='d', merchant_id='M', order_id='x',
                                 freeze_amount='100', currency='EUR', recorded_at=FEB)
            try:
                return self.post('orders/x/refunds', event_id=str(i), refund_id=str(i), reason='MISSING_ITEM',
                                 refund_items_amount='60.45', refunded_at=FEB, recorded_at=FEB)
            except Problem as error:
                self.assertEqual(error.status, 409)
        with ThreadPoolExecutor(20) as pool:
            result = list(pool.map(compete, range(48)))
        self.assertEqual(sum(bool(x) for x in result), 3)
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['available_balance'], '0.00')
        self.assertEqual(self.get('orders/x/explain')['net_splits']['rider_net'], '6.50')
        self.assertEqual(self.get('orders/x/explain')['net_splits']['merchant_net'], '0.00')

    def test_atomic_reconciliation(self):
        self.fund()
        self.wd('a', '10')
        self.wd('b', '18')
        self.wd('c', '25')
        stmt = self.statement('auto', '34.10', '0.90')
        with self.assertRaises(Problem):
            self.batch('b', stmt, self.statement('bad', '-1'))
        with request_scope(fault_stage='FAIL_MID_RECONCILIATION'), self.assertRaises(FaultInjectedError):
            self.batch('b', stmt)
        with request_scope(fault_after_writes=3), self.assertRaises(FaultInjectedError):
            self.batch('b', stmt)
        audit = self.get('audit/snapshot')
        self.assertFalse(audit['bank_statements'])
        self.assertTrue(all(w['status'] == 'PENDING' for w in audit['withdrawals']))
        result = self.batch('b', stmt)[0]
        self.assertEqual(result['matched_withdrawal_ids'], ['a', 'c'])
        self.assertEqual(self.batch('m', self.statement('mm', '17', ids=['b']))[0]['status'], 'MISMATCH')
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['withdrawn_total'], '35.00')

    def test_bank_first(self):
        self.fund()
        self.post('fx-rates/upsert', base_currency='EUR', quote_currency='USD', rate='1.1000', spread_bps=50,
                  effective_date='2026-01-01', recorded_at=START)
        stmt = self.statement('bt', '53.73', '1', ['late'], 'USD')
        self.assertEqual(self.batch('b', stmt)[0]['status'], 'UNMATCHED')
        self.assertEqual(self.wd('late', '50', 'USD', MAR)['payout_amount'], '54.73')
        self.assertEqual(self.get('audit/snapshot', as_of=FEB)['bank_statements'][0]['status'], 'UNMATCHED')
        self.assertEqual(self.get('audit/snapshot')['withdrawals'][0]['status'], 'RECONCILED')
        self.post('reconciliation/bank-return', return_id='r', withdrawal_id='late', return_fee='5',
                  returned_at=YEAR, recorded_at=YEAR)
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['available_balance'], '82.36')
        self.assertEqual(self.get('audit/snapshot', as_of=MAR)['withdrawals'][0]['status'], 'RECONCILED')
        with request_scope(actor_id='M'), self.assertRaises(Problem):
            self.get('audit/snapshot')

    def test_rates(self):
        with self.assertRaises(Problem):
            self.new('x', order_currency='USD')
        self.post('fx-rates/upsert', base_currency='USD', quote_currency='EUR', rate='0.9000', spread_bps=50,
                  effective_date='2026-01-01', recorded_at=START)
        self.new('x', order_currency='USD')
        self.assertEqual(self.finish('x')['splits']['customer_paid'], '113.31')
        self.post('orders/x/refunds', event_id='rf', refund_id='rf', reason='ORDER_ABORTED',
                  refund_items_amount='120.90', refund_delivery_amount='5', refunded_at=AFTER, recorded_at=AFTER)
        self.assertEqual(set(self.get('orders/x/explain')['net_splits'].values()), {'0.00'})

    def test_assume(self):
        self.new('x')
        self.finish('x')
        self.acquire('ASSUME_LIABILITIES')
        self.assertEqual(self.get('accounts/M/balance', currency='EUR', as_of=AFTER)['pending_balance'], '87.36')
        self.assertEqual(self.get('accounts/N/balance', currency='EUR')['pending_balance'], '87.36')
        self.post('settlements/release', country='DE', release_id='r', release_until=MAR, recorded_at=MAR)
        self.assertEqual(self.get('accounts/N/balance', currency='EUR')['available_balance'], '87.36')
        self.post('orders/x/refunds', event_id='rf', refund_id='rf', reason='FOOD_QUALITY',
                  refund_items_amount='60.45', refunded_at=MAR, recorded_at=MAR)
        self.assertEqual(self.get('accounts/N/balance', currency='EUR')['available_balance'], '43.68')
        self.assertEqual(self.get('orders/x/explain')['attribution']['merchant_id_at_occurrence'], 'M')

    def test_closed_rebate(self):
        self.fund()
        self.acquire('CLEAN_CUTOFF')
        for month in ('2026-01', '2026-02', '2027-01'):
            self.post('periods/close', country='DE', period=month, closed_at=YEAR)
        self.post('orders/x/adjust-delivery', adjustment_id='del', extra_rider_payout='4',
                  platform_share_ratio='0.75', agent_share_ratio='0.25', occurred_at=DAY, recorded_at=FEB)
        self.assertEqual(self.get('orders/x/explain')['ledger_entries'][-1]['period'], '2026-03')
        self.post('rules/publish', **(self.rule | dict(rule_id='revised', published_at=MAR,
                    commission_tiers=[dict(min_gmv='0', platform_rate='0.10', agent_rate='0.03')],
                    annual_rebate_tiers=[dict(min_annual_gmv='100', rebate_rate='0.02')])))
        def recalc(key):
            return self.post('rebates/recalculate', country='DE', recalc_id=key, year=2026, recalculated_at=YEAR)
        with request_scope(fault_stage='FAIL_MID_REBATE'), self.assertRaises(FaultInjectedError):
            recalc('q')
        response = recalc('q')
        self.assertEqual(response['resolved_period'], '2027-02')
        self.assertEqual(response['adjustments'][0]['merchant_id'], 'M')
        self.assertEqual(response['adjustments'][0]['delta_merchant_net'], '12.32')
        self.assertEqual(recalc('z')['adjustments'], [])


class Edges(Fixture):
    def test_legacy_upgrade(self):
        """Construct a pre-extension database and keep its rows across two installs."""
        self.new('old')
        self.finish('old')
        old = DatabaseManager(self.db.db_path.parent/'legacy.db')
        with self.db.transaction() as source, old.transaction() as dest:
            for statement in schema.DDL.split('CREATE TABLE IF NOT EXISTS campaigns(')[0].split(';'):
                if statement.strip():
                    dest.execute(statement)
            for table in ('profiles', 'rules', 'events', 'orders', 'journal', 'moves'):
                cols = [row['name'] for row in dest.execute(f'PRAGMA table_info({table})')]
                rows = source.execute(f"SELECT {','.join(cols)} FROM {table}")
                marks = ','.join('?' for _ in cols)
                dest.executemany(f'INSERT INTO {table} VALUES({marks})', rows)
            calc = json.loads(dest.execute('SELECT calculation FROM orders').fetchone()[0])
            for field in ('commission_p', 'commission_a', 'delivery', 'gmv'):
                calc.pop(field)
            for line in calc['rows']:
                line.pop('basis')
                line.pop('discount')
            dest.execute('UPDATE orders SET calculation=?', (json.dumps(calc),))
        self.db = old
        for _ in range(2):
            with old.transaction() as conn:
                schema.install(conn)
        self.assertEqual(self.get('audit/snapshot')['ledger_entries'][0]['country'], 'DE')
        self.post('orders/old/refunds', event_id='rf', refund_id='r', reason='ORDER_ABORTED',
                  refund_items_amount='60.45', refund_delivery_amount='2.50', refunded_at=AFTER, recorded_at=AFTER)
        self.release()
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['available_balance'], '43.68')

    def test_zero_places_and_cancellation(self):
        self.post('rules/publish', **(self.rule | dict(rule_id='jp', country='JP', tax_mode='EXCLUSIVE',
                                               currency_decimals=0, settlement_currency='JPY')))
        self.new('j', country='JP', order_currency='JPY', lines=[dict(line_id='1', category='MEAL',
                 unit_price='1000', qty=1)], customer_paid='1075')
        result = self.post('orders/j/cancel', event_id='can', stage='PREPARING', fault_party='CUSTOMER',
                           cancelled_at=DAY, recorded_at=DAY)
        self.assertEqual(result['splits']['tax_amount'], '21')
        self.assertEqual(result['splits']['merchant_net'], '234')
        self.assertEqual(result['splits']['customer_paid'], '321')
        self.new('g')
        result = self.post('orders/g/cancel', event_id='can2', stage='RIDER_PICKED_UP', fault_party='CUSTOMER',
                           cancelled_at=DAY, recorded_at=DAY)
        self.assertEqual(result['splits']['rider_net'], '6.50')
        self.assertEqual(result['splits']['customer_paid'], '65.45')

    def test_single_use_coupon(self):
        self.post('campaigns/upsert', campaign_id='C', country='DE', currency='EUR', budget_cap='50',
                  platform_ratio='0.6', agent_ratio='0.1', merchant_ratio='0.3', effective_from=START,
                  recorded_at=START, allowed_categories=['MEAL'])
        self.post('coupons/bind', coupon_id='K', campaign_id='C', discount_amount='10', recorded_at=START,
                  expires_at=AFTER)
        def buy(i):
            try:
                self.new(str(i), coupons=[dict(coupon_id='K')], customer_paid='115.90')
                return str(i)
            except Problem as exc:
                self.assertEqual(exc.status, 409)
        with request_scope(fault_stage='AFTER_BUDGET_DEBIT'), self.assertRaises(FaultInjectedError):
            buy('failed')
        with ThreadPoolExecutor(16) as pool:
            winners = [x for x in pool.map(buy, range(48)) if x]
        self.assertEqual(len(winners), 1)
        self.post('orders/' + winners[0] + '/cancel', event_id='cancel', stage='BEFORE_ACCEPT',
                  fault_party='CUSTOMER', cancelled_at=DAY, recorded_at=DAY)
        self.assertEqual(buy('next'), 'next')
        self.finish('next')
        explanation = self.get('orders/next/explain')
        self.assertEqual(explanation['tax_breakdown'], dict(MEAL='6.80', DRINK='1.90', BOX='0.00'))
        self.assertEqual(self.get('campaigns/C')['budget_used'], '7.00')

    def test_dispute_split(self):
        self.new('x')
        self.finish('x')
        self.release()
        self.post('disputes/open', dispute_id='d', merchant_id='M', order_id='x', currency='EUR',
                  freeze_amount='150', recorded_at=FEB)
        self.post('disputes/d/resolve', event_id='ev', verdict='SPLIT_LIABILITY',
                  penalty_total='100', merchant_penalty_ratio='0.9', occurred_at=MAR, recorded_at=MAR)
        self.assertEqual(self.get('accounts/M/balance', currency='EUR')['debt_balance'], '2.64')
        self.assertEqual(self.get('disputes/d', as_of=FEB)['frozen_amount'], '150.00')
        self.assertEqual(self.get('disputes/d')['frozen_amount'], '0.00')
        row = self.get('audit/snapshot')['ledger_entries'][-1]
        self.assertEqual(row['agent_delta'], '-10.00')
        self.assertEqual(row['platform_delta'], '100.00')


if __name__ == '__main__':
    unittest.main()
