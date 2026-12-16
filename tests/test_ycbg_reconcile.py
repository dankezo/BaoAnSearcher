import unittest
from unittest.mock import MagicMock, patch
from scripts.reconcile_ycbg import inventory, is_medicine, main, read_inventory, reconcile
import json
import time


class ReconcileTest(unittest.TestCase):
    def test_daily_skip_requires_verified_inventory_and_healthy_registry(self):
        for status in ['healthy', 'warning']:
            conn = MagicMock()
            cursor = conn.cursor.return_value.__enter__.return_value
            cursor.fetchone.side_effect = [(int(time.time()),status), (0,)]
            with patch('scripts.reconcile_ycbg.require_config', return_value={}), \
                 patch('scripts.reconcile_ycbg.connect', return_value=conn), \
                 patch('scripts.reconcile_ycbg.read_inventory', return_value={'a':{}}) as read, \
                 patch('scripts.reconcile_ycbg.reconcile'):
                main(daily=True)
            self.assertEqual(read.call_count, int(status != 'healthy'))

    def test_stale_status_on_readback_does_not_count_as_complete(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        saved = [('a',json.dumps({'tender_no':'RQ1','version':'00','status_code':'01'}))]
        cursor.fetchall.side_effect = [saved, [], saved]
        header = {'id':'a','notifyNo':'RQ1','status':'03'}
        detail = {'bidoRequestQuote':{'id':'a','requestQuoteNo':'RQ1','requestQuoteType':'THUOC'}}
        with patch('scripts.reconcile_ycbg.load_details', return_value=[('a',detail)]), \
             patch('scripts.reconcile_ycbg.save_quote') as save:
            with self.assertRaisesRegex(RuntimeError, 'readback'):
                reconcile(conn, {'a':header})
            save.assert_called_once()

    def test_repair_existing_header_outside_deadline_range(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchall.side_effect = [[], [('a','{"tender_no":"RQ1"}')], []]
        detail = {'bidoRequestQuote':{'id':'a','requestQuoteNo':'RQ1','requestQuoteType':'HHDVK'}}
        with patch('scripts.reconcile_ycbg.load_details', return_value=[('a',detail)]) as load, \
             patch('scripts.reconcile_ycbg.save_quote') as save:
            reconcile(conn, {})
            self.assertIn('a',load.call_args.args[0])
            save.assert_called_once()

    def test_registry_timestamp_advances_only_after_complete_reconciliation(self):
        records = {'1': {'id': '1'}}
        for failure in (None, RuntimeError('incomplete source')):
            with self.subTest(failure=failure):
                conn = MagicMock()
                cursor = conn.cursor.return_value.__enter__.return_value
                cursor.fetchone.return_value = (None,)
                with patch('scripts.reconcile_ycbg.require_config', return_value={}), \
                     patch('scripts.reconcile_ycbg.connect', return_value=conn), \
                     patch('scripts.reconcile_ycbg.read_inventory', return_value=records), \
                     patch('scripts.reconcile_ycbg.reconcile', side_effect=failure):
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, 'incomplete source'):
                            main()
                    else:
                        main()
                statements = [call.args[0] for call in cursor.execute.call_args_list]
                self.assertIn('SELECT UNIX_TIMESTAMP(last_reconciled_at),status FROM data_registry_meta', statements[0])
                self.assertTrue(all('app_metadata' not in sql for sql in statements))
                self.assertEqual(any('last_reconciled_at=UTC_TIMESTAMP()' in sql for sql in statements), failure is None)
                self.assertEqual(any('last_synced_at=GREATEST' in sql for sql in statements), failure is None)
                self.assertEqual(any("THEN 'warning' ELSE 'healthy' END" in sql for sql in statements), failure is None)
                self.assertEqual(any("status='warning'" in sql for sql in statements), failure is not None)

    def test_official_search_recovers_when_worker_unavailable(self):
        row = {'id':'1','notifyNo':'RQ1','bidForm':'THUOC','bidCloseDate':'2026-12-05'}
        with patch('scripts.reconcile_ycbg.cloud_worker_post', side_effect=RuntimeError('unavailable')), \
                patch('scripts.reconcile_ycbg.requests.Session') as session, \
                patch('scripts.reconcile_ycbg.guest_search') as browser:
            response = session.return_value.__enter__.return_value.post.return_value
            response.json.return_value = {'page': {'content':[row], 'totalElements':1, 'totalPages':1}}
            self.assertEqual(read_inventory('2026-12-01'), {'1':row})
            response.raise_for_status.assert_called_once()
            browser.assert_not_called()

    def test_no_title_gate_and_full_inventory(self):
        rows = [{'id': str(i), 'notifyNo': 'RQ'+str(i), 'name': title, 'bidForm':'THUOC', 'bidCloseDate': '2026-12-07'} for i,title in enumerate(['Mua thuốc năm 2027-2028','Khảo sát giá năm 2027'])]
        def search(body):
            self.assertEqual(body['query'][0]['keyWord'], '')
            self.assertEqual(body['query'][0]['filters'][-1]['fieldName'], 'bidCloseDate')
            self.assertIn({'fieldName':'bidForm','searchType':'in','fieldValues':['THUOC']}, body['query'][0]['filters'])
            return {'content': rows, 'totalPages': 1, 'totalElements': 2}
        self.assertEqual(len(inventory(search, '2026-11-30')), 2)
        self.assertTrue(is_medicine({'bidoRequestQuote':{'requestQuoteType':'THUOC'}}, []))
        self.assertTrue(is_medicine({'bidoRequestQuote':{}}, [{'tenHoatChat':'Aescin'}]))
        self.assertFalse(is_medicine({'bidoRequestQuote':{'requestQuoteType':'HH'}}, []))

    def test_incomplete_or_repeated_ids_cannot_pass(self):
        header = {'id':'one', 'notifyNo':'RQ1', 'bidForm':'THUOC', 'bidCloseDate':'2026-12-07'}
        for rows in [[], [header,header]]:
            with self.assertRaises(ValueError):
                inventory(lambda b: {'content': rows, 'totalPages':1, 'totalElements':2}, '2026-11-30')
