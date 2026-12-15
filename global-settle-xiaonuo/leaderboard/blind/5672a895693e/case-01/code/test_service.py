"""Independent domain tests through the transaction gateway."""
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
import unittest
from app import SettlementApplication, DatabaseManager, request_scope, FaultInjectedError
from core import dispatch, Error

T = '2026-01-01T00:00:00Z'
U = '2026-01-02T00:00:00Z'


class ServiceTest(unittest.TestCase):
    def call(self,path,p,read=False):
        return dispatch(self.app.db,read,'/api/v1/'+path,p)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = SettlementApplication(DatabaseManager(tmp.name+'/test.db'))
        for key,kind,parent in [('HQ','HQ',None),('A','AGENT','HQ'),('M','MERCHANT','A'),('S','STORE','M')]:
            self.call('orgs/upsert',dict(node_id=key,parent_id=parent,node_type=kind,country='DE',
                                          effective_from=T,recorded_at=T))
        self.call('rules/publish',dict(rule_id='r',effective_from=T,published_at=T,country='DE',
                                        currency_decimals=2,settlement_currency='EUR',tax_mode='INCLUSIVE',
                                        tax_rate='0.07',category_tax_rates={'D':'0.19'},settlement_delay_days=1,
                                        commission_tiers=[dict(min_gmv='0',platform_rate='0.18',agent_rate='0.04')]))
        self.order = dict(order_id='o',store_id='S',country='DE',ordered_at=T,recorded_at=T,rider_id='R',
                          customer_paid='118.90',order_currency='EUR',
                          lines=[dict(line_id='1',category='F',qty=1,unit_price='107'),
                                 dict(line_id='2',category='D',qty=1,unit_price='11.9')])
        self.event = dict(event_id='e',completed_at=T,recorded_at=T,rider_id='R')

    def test_race(self):
        self.call('orders/o/complete',self.event)
        self.call('orders/create',self.order)
        with ThreadPoolExecutor(16) as pool:
            results = list(pool.map(lambda i:self.call('orders/o/complete',dict(self.event,event_id=str(i))),range(50)))
        self.assertTrue(all(r['duplicate'] for r in results))
        x = self.call('orders/o/explain',{},True)
        self.assertEqual(len(x['ledger_entries']),1)
        self.assertEqual(x['net_splits']['merchant_net'],'85.80')
        self.assertEqual(x['net_splits']['tax_amount'],'8.90')
        with request_scope(actor_id='other'), self.assertRaises(Error) as exc:
            self.call('orders/o/explain',{},True)
        self.assertEqual(exc.exception.status,403)

    def test_fault(self):
        self.call('orders/create',self.order)
        with request_scope(fault_after_writes=2), self.assertRaises(FaultInjectedError):
            self.call('orders/o/complete',self.event)
        self.assertEqual(self.call('orders/o/explain',{},True)['ledger_entries'],[])
        self.call('orders/o/complete',self.event)
        self.app.init_schema()
        self.call('settlements/release',dict(release_id='release',release_until=U,country='DE',recorded_at=U))
        self.assertEqual(self.call('accounts/M/balance',dict(currency='EUR'),True)['available_balance'],'85.80')

    def test_campaign(self):
        import copy
        self.call('campaigns/upsert',dict(campaign_id='c',country='DE',currency='EUR',budget_cap='21',
                                          platform_ratio='0.6',agent_ratio='0.1',merchant_ratio='0.3',
                                          effective_from=T,recorded_at=T))
        def attempt(i):
            try:
                p = dict(copy.deepcopy(self.order),order_id=str(i),coupons=[dict(campaign_id='c',discount_amount='10')])
                return self.call('orders/create',p)['order_id']
            except Error as e:
                self.assertEqual(e.status,409)
        with ThreadPoolExecutor(12) as pool:
            accepted = list(filter(bool,pool.map(attempt,range(25))))
        self.assertEqual(len(accepted),3)
        self.assertEqual(self.call('campaigns/c',{},True)['budget_used'],'21.00')
        self.call('orders/'+accepted[0]+'/cancel',dict(stage='BEFORE_ACCEPT',fault_party='CUSTOMER',
                                                        cancelled_at=U,recorded_at=U))
        self.assertEqual(self.call('campaigns/c',{},True)['budget_used'],'14.00')

    def test_refund(self):
        for i,amount in enumerate(('31.44','73.12','14.34')):
            result = self.call('orders/o/refunds',dict(refund_id=str(i),reason='ORDER_ABORTED',
                                                       refund_items_amount=amount,refunded_at=U,recorded_at=U))
            self.assertEqual(result['status'],'PENDING_ORDER')
        self.call('orders/create',self.order)
        self.call('orders/o/complete',self.event)
        self.assertEqual(set(self.call('orders/o/explain',{},True)['net_splits'].values()),{'0.00'})
        self.assertEqual(self.call('orders/o/refunds',{},True)['refund_count'],3)

    def settle(self,release=True):
        self.call('orders/create',self.order)
        self.call('orders/o/complete',self.event)
        if release:
            self.call('settlements/release',dict(release_id='r',country='DE',release_until=U,recorded_at=U))

    def withdraw(self,key,amount='10',payout=None):
        return self.call('withdrawals/request',dict(withdrawal_id=key,entity_id='M',amount=amount,
                                                   currency='EUR',payout_currency=payout,requested_at=U,recorded_at=U))

    def snapshot(self,at=U):
        return self.call('audit/snapshot',dict(as_of=at),True)

    def test_withdrawal_race(self):
        self.settle()
        def try_one(key):
            try:
                return self.withdraw(key)
            except Error as e:
                self.assertEqual(e.status,409)
        with ThreadPoolExecutor(24) as pool:
            accepted = list(filter(bool,pool.map(try_one,map(str,range(60)))))
        self.assertEqual(len(accepted),8)
        self.assertEqual(self.call('accounts/M/balance',dict(currency='EUR'),True)['available_balance'],'5.80')

    def test_reconciliation(self):
        self.settle()
        self.call('fx-rates/upsert',dict(base_currency='EUR',quote_currency='USD',rate='1.1000',
                                         spread_bps=50,effective_date=T[:10],recorded_at=T))
        s = dict(entity_id='M',currency='USD',bank_txn_id='wire',paid_amount='53.73',bank_fee='1',
                 paid_at=T,withdrawal_ids=['d'])
        path = 'reconciliation/bank-statements'
        first = self.call(path,dict(batch_id='batch',statements=[s],recorded_at=T))
        self.assertEqual(first['results'][0]['status'],'UNMATCHED')
        self.assertEqual(self.withdraw('d','50','USD')['status'],'RECONCILED')
        self.assertEqual(self.snapshot(T)['bank_statements'][0]['status'],'UNMATCHED')
        self.call('reconciliation/bank-return',dict(withdrawal_id='d',return_id='ret',return_fee='2',
                                                    returned_at=U,recorded_at=U))
        for key,amount in [('a','21'),('b','15'),('c','17')]:
            self.withdraw(key,amount)
        auto = dict(s,currency='EUR',bank_txn_id='two',paid_amount='37',withdrawal_ids=[])
        batch = dict(batch_id='bb',statements=[auto],atomic=True,recorded_at=U)
        before = self.snapshot()
        with request_scope(fault_stage='FAIL_MID_RECONCILIATION'), self.assertRaises(FaultInjectedError):
            self.call(path,batch)
        self.assertEqual(before,self.snapshot())
        with self.assertRaises(Error):
            self.call(path,dict(batch,statements=[auto,dict(auto,bank_txn_id='bad',paid_amount='-1')]))
        self.assertEqual(before,self.snapshot())
        self.assertEqual(self.call(path,batch)['results'][0]['matched_withdrawal_ids'],['a','c'])
        b = self.call('accounts/M/balance',dict(currency='EUR'),True)
        self.assertEqual((b['pending_withdrawal'],b['withdrawn_total'],b['available_balance']),('15.00','38.00','30.80'))

    def test_ownership_and_close(self):
        self.settle(False)
        feb = '2026-02-01T00:00:00Z'
        self.call('orgs/upsert',dict(node_id='N',node_type='MERCHANT',parent_id='A',country='DE',
                                     effective_from=T,recorded_at=T))
        self.call('stores/S/transfer',dict(transfer_id='tr',new_merchant_id='N',transfer_mode='ASSUME_LIABILITIES',
                                            effective_from=U,recorded_at=U))
        self.call('periods/close',dict(country='DE',period='2026-01',closed_at=feb))
        self.call('orders/o/refunds',dict(refund_id='ref',reason='FOOD_QUALITY',line_refunds=[dict(line_id='1',refund_amount='107')],
                                           refunded_at=U,recorded_at=feb,total_refund_to_customer='107'))
        self.call('settlements/release',dict(release_id='r',country='DE',release_until=feb,recorded_at=feb))
        self.assertEqual(self.call('accounts/N/balance',dict(currency='EUR'),True)['available_balance'],'7.80')
        self.assertEqual(self.call('accounts/M/balance',dict(currency='EUR'),True)['available_balance'],'0.00')
        self.assertEqual(self.snapshot(feb)['ledger_entries'][-1]['period'],'2026-02')
        self.assertEqual(self.snapshot(feb)['ledger_entries'][-1]['merchant_id'],'N')
        self.assertEqual(len(self.snapshot()['ledger_entries']),1)
        self.call('rules/publish',dict(rule_id='new',effective_from=T,published_at=feb,country='DE',
                                        currency_decimals=2,settlement_currency='EUR',tax_mode='INCLUSIVE',
                                        annual_rebate_tiers=[dict(min_annual_gmv='10',rebate_rate='0.05')],
                                        commission_tiers=[dict(min_gmv='0',platform_rate='0.10',agent_rate='0.04')]))
        args = dict(recalc_id='r1',year=2026,recalculated_at=feb,country='DE')
        a = self.call('rebates/recalculate',args)['adjustments'][0]
        self.assertEqual((a['merchant_id'],a['delta_merchant_net']),('N','1.30'))
        self.assertEqual(self.call('rebates/recalculate',dict(args,recalc_id='r2'))['adjustments'],[])

    def test_legacy_fields(self):
        # Build a database with only the generation-one tables and payload fields.
        import json
        from orders import save,find
        self.settle(False)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = DatabaseManager(tmp.name+'/legacy.db')
        with self.app.db.transaction() as src, old.transaction() as dest:
            o = find(src,'o')
            for k in ('fees','original_gmv','funding'):
                o.pop(k,None)
            for line in o['lines']:
                line.pop('tax',None)
            save(src,o)
            for name in ('orders','versions','receipts','journal','ledger'):
                sql = src.execute('SELECT sql FROM sqlite_master WHERE name=?',(name,)).fetchone()[0]
                dest.execute(sql)
                for row in src.execute('SELECT * FROM '+name):
                    dest.execute('INSERT INTO '+name+' VALUES ('+','.join('?'*len(row))+')',tuple(row))
            entry = json.loads(dest.execute('SELECT data FROM ledger').fetchone()[0])
            for k in ('store_id','country','categories'):
                entry.pop(k,None)
            dest.execute('UPDATE ledger SET data=?',(json.dumps(entry),))
        self.app = SettlementApplication(old)
        self.assertEqual(self.snapshot()['ledger_entries'][0]['country'],'DE')
        self.call('orders/o/refunds',dict(refund_id='legacy',reason='ORDER_ABORTED',refunded_at=U,
                                         recorded_at=U,refund_items_amount='118.90'))
        self.app = SettlementApplication(old)
        self.assertEqual(set(self.call('orders/o/explain',{},True)['net_splits'].values()),{'0.00'})

    def test_brackets(self):
        self.call('contracts/override',dict(contract_id='C',target_id='M',target_type='MERCHANT',
                                          effective_from=T,recorded_at=T,commission_tiers=[
                                              dict(min_gmv='0',max_gmv='100',platform_rate='.18',agent_rate='.04'),
                                              dict(min_gmv='100',platform_rate='.14',agent_rate='.03')]))
        self.settle(False)
        first = self.call('orders/o/explain',{},True)['net_splits']
        self.assertEqual(first['merchant_net'],'86.30')
        self.call('orders/create',dict(self.order,order_id='p'))
        self.call('orders/p/complete',dict(self.event,event_id='next'))
        self.call('orders/o/refunds',dict(refund_id='r',reason='ORDER_ABORTED',refunded_at=U,
                                         recorded_at=U,refund_items_amount='118.90'))
        args = dict(country='DE',period='2026-01',settled_at=U,recorded_at=U,settlement_id='j')
        a = self.call('periods/settle-brackets',args)['adjustments'][0]
        self.assertEqual((a['delta_merchant_net'],a['delta_agent_net']),('-5.00','1.00'))
        self.assertEqual(self.call('periods/settle-brackets',dict(args,settlement_id='k'))['adjustments'],[])

    def test_currency_and_debt(self):
        self.call('fx-rates/upsert',dict(base_currency='USD',quote_currency='EUR',rate='0.915',
                                         spread_bps=50,effective_date=T[:10],recorded_at=T))
        self.order.update(order_currency='USD',customer_paid='100',lines=[
            dict(line_id='1',category='F',unit_price='100',qty=1)])
        self.settle(False)
        self.assertEqual(self.call('orders/o/explain',{},True)['net_splits']['customer_paid'],'91.50')
        self.call('value-added/charge',dict(charge_id='a',currency='EUR',country='DE',merchant_id='M',
                                           tax_rate='0',service_type='AD',amount_ex_tax='12',occurred_at=T,recorded_at=T))
        restored = self.call('debt/clawback',dict(clawback_id='d',merchant_id='M',currency='EUR',recorded_at=U))
        self.assertEqual(restored['recovered_amount'],'12.00')
        for amount in ['33','33','34']:
            self.call('orders/o/refunds',dict(refund_id='x'+str(self.call('orders/o/refunds',{},True)['refund_count']),
                                              reason='ORDER_ABORTED',recorded_at=U,refunded_at=U,
                                              refund_items_amount=amount,total_refund_to_customer=amount))
        self.assertEqual(set(self.call('orders/o/explain',{},True)['net_splits'].values()),{'0.00'})
        self.assertEqual(self.call('accounts/M/balance',dict(currency='EUR'),True)['debt_balance'],'12.00')
