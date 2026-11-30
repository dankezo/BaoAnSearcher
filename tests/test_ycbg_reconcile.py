import unittest
from scripts.reconcile_ycbg import inventory, is_medicine


class ReconcileTest(unittest.TestCase):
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
