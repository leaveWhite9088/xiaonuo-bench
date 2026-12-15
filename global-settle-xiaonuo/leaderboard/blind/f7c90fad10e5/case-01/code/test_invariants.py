"""Local tests with isolated SQLite files and real concurrent writer connections."""
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from app import SettlementApplication
from db import DatabaseManager,request_scope,FaultInjectedError
from kernel import call,Reject,num
from treasury import subset

DAY = '2026-01-01T00:00:00Z'
FEB = '2026-02-01T00:00:00Z'
MAR = '2026-03-01T00:00:00Z'


class SettlementTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = DatabaseManager(folder.name+'/test.db')
        SettlementApplication(self.db)
        for key,kind,parent in [('HQ','HQ',None),('A','AGENT','HQ'),('M','MERCHANT','A'),
                                ('B','MERCHANT','A'),('S','STORE','M')]:
            self.post('orgs/upsert',node_id=key,node_type=kind,parent_id=parent,country='DE',effective_from=DAY)
        self.post('rules/publish',rule_id='R',country='DE',currency_decimals=2,settlement_currency='EUR',
                  effective_from=DAY,tax_mode='INCLUSIVE',tax_rate='0.07',commission_tiers=[])
        self.order = dict(order_id='O',country='DE',store_id='S',ordered_at=DAY,customer_paid='107',
                          lines=[dict(line_id='L',qty=1,unit_price='107')],rider_id='R',delivery_pricing={})

    def post(self,path,**p):
        p.setdefault('recorded_at',DAY)
        return call(self.db,False,'/api/v1/'+path,p)

    def read(self,path,**p):
        return call(self.db,True,'/api/v1/'+path,p)

    def race(self,fn):
        def run(i):
            try:
                fn(i)
                return 1
            except Reject as exc:
                self.assertEqual(exc.code,409)
                return 0
        with ThreadPoolExecutor(16) as pool:
            return sum(pool.map(run,range(32)))

    def test_campaign(self):
        self.post('campaigns/upsert',campaign_id='C',country='DE',currency='EUR',budget_cap='10',platform_ratio='1')
        self.post('coupons/bind',campaign_id='C',coupon_id='X',discount_amount='10')
        def place(i):
            self.post('orders/create',**dict(self.order,order_id=str(i),coupons=[dict(coupon_id='X')]))
        with self.assertRaises(FaultInjectedError),request_scope(fault_after_writes=1):
            place(99)
        self.assertEqual(self.read('campaigns/C')['budget_used'],'0.00')
        self.assertEqual(self.race(place),1)
        self.assertEqual(self.read('campaigns/C')['budget_used'],'10.00')

    def test_reverse(self):
        for i,v in enumerate(['35.67','35.67','35.66']):
            self.post('orders/O/refunds',refund_id=str(i),reason='ORDER_ABORTED',refunded_at=FEB,
                      refund_items_amount=v,total_refund_to_customer=v)
        self.post('orders/O/complete',completed_at=DAY)
        with self.assertRaises(FaultInjectedError),request_scope(fault_after_writes=3):
            self.post('orders/create',**self.order)
        self.assertFalse(self.read('audit/snapshot')['ledger_entries'])
        self.post('orders/create',**self.order)
        result = self.read('orders/O/explain')
        self.assertEqual(set(result['net_splits'].values()),{'0.00'})
        self.assertEqual(len(result['ledger_entries']),4)

    def test_legacy_shape(self):
        from kernel import save,get,encode
        self.post('orders/create',**self.order)
        self.post('orders/O/complete',completed_at=DAY)
        # Emulate the v1 JSON contract, before FX, coupon or progressive fields.
        with self.db.transaction() as tx:
            o = get(tx,'order','O')
            for field in ('gmv','pc','ac','fx','discounts','budgets','vouchers','agent_cost'):
                o.pop(field,None)
            save(tx,'order','O',o)
            e = self._legacy_entry(tx)
            tx.execute('UPDATE ledger SET data=? WHERE oid=?',(encode(e),'O'))
        SettlementApplication(self.db)
        self.post('orders/O/refunds',refund_id='rf',reason='ORDER_ABORTED',refunded_at=FEB,
                  refund_items_amount='107',total_refund_to_customer='107')
        self.assertEqual(set(self.read('orders/O/explain')['net_splits'].values()),{'0.00'})
        self.assertEqual(self.read('audit/snapshot')['ledger_entries'][0]['country'],'DE')

    def _legacy_entry(self,tx):
        from journal import entries
        e = entries(tx,'O')[0]
        del e['country'],e['store_id']
        return e

    def test_transfer(self):
        self.post('orders/create',**self.order)
        self.post('orders/O/complete',completed_at=DAY)
        SettlementApplication(self.db)
        self.post('stores/S/transfer',transfer_id='T',new_merchant_id='B',transfer_mode='ASSUME_LIABILITIES',
                  effective_from=FEB,recorded_at=FEB)
        self.post('settlements/release',country='DE',release_id='R',release_until=FEB,recorded_at=FEB)
        self.assertEqual(self.read('accounts/B/balance',currency='EUR')['available_balance'],'100.00')
        self.post('periods/close',country='DE',period='2026-01',closed_at=FEB)
        self.post('periods/close',country='DE',period='2026-02',closed_at=MAR)
        self.post('orders/O/adjust-delivery',adjustment_id='AD',extra_rider_payout='1',platform_share_ratio='1',
                  agent_share_ratio='0',occurred_at=DAY,recorded_at=FEB)
        self.assertEqual(self.read('orders/O/explain')['ledger_entries'][-1]['period'],'2026-03')
        with self.assertRaises(Reject),request_scope('M'):
            self.read('audit/snapshot')

    def test_withdrawal(self):
        self.post('orders/create',**self.order)
        self.post('orders/O/complete',completed_at=DAY)
        self.post('settlements/release',country='DE',release_id='R',release_until=FEB,recorded_at=FEB)
        def request(i):
            self.post('withdrawals/request',withdrawal_id=str(i),entity_id='M',currency='EUR',amount='20',
                      requested_at=FEB,recorded_at=FEB)
        row = dict(bank_txn_id='B',entity_id='M',currency='EUR',paid_amount='19',bank_fee='1',withdrawal_ids=['pre'])
        self.post('reconciliation/bank-statements',batch_id='B',statements=[row])
        request('pre')
        self.assertEqual(self.read('audit/snapshot')['withdrawals'][0]['status'],'RECONCILED')
        self.assertEqual(self.race(request),4)
        batch = dict(batch_id='B2',atomic=True,statements=[dict(row,bank_txn_id='X',withdrawal_ids=[],paid_amount='39')])
        with self.assertRaises(FaultInjectedError),request_scope(fault_after_writes=2):
            self.post('reconciliation/bank-statements',**batch)
        self.assertEqual(self.read('accounts/M/balance',currency='EUR')['pending_withdrawal'],'80.00')
        self.assertEqual(self.post('reconciliation/bank-statements',**batch)['results'][0]['status'],'MATCHED')
        rows = [dict(requested_at=DAY,withdrawal_id=str(v),payout_amount=str(v)) for v in [2,4,7]]
        self.assertEqual(subset(rows,num(9)),['2','7'])


if __name__=='__main__':
    main()
