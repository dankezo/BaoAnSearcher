import unittest
from unittest.mock import patch
from scripts.reconcile_ycbg import inventory, is_medicine, read_inventory


class ReconcileTest(unittest.TestCase):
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
