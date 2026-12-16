import json
import io
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch, MagicMock

from scripts import cloud_daily
from scripts.cloud_browser import open_browser, cloud_search_page, cloud_worker_post
from scripts.tidb import pull_to_local
from scripts.tidb.rows import build_msc_price_row
from server import cloud_jobs, vss
from core import connect, PRICE_BASE, PRICE_API
from sync import Api


class CloudCrawlTest(unittest.TestCase):
    def test_tender_partial_write_rejected_before_metadata(self):
        result = {'page': {'content':[{'id':'a','isMedicine':1}], 'totalPages':1}}
        with patch.object(cloud_daily,'cloud_search_page',return_value=result), \
             patch.object(cloud_daily,'_flush',return_value=0), \
             patch.object(cloud_daily,'_write_meta') as marker:
            with self.assertRaisesRegex(RuntimeError, 'write incomplete'):
                cloud_daily.crawl_tender_pages(None, datetime(2026,12,15), None)
            marker.assert_not_called()

    def test_price_daily_partitions_and_readback(self):
        with patch.object(cloud_daily, 'Downloader') as downloader, \
             patch.object(cloud_daily, 'sqlite_connect') as source, \
             patch.object(cloud_daily, 'build_msc_price_row', return_value={'source_id': 'one'}), \
             patch.object(cloud_daily, '_flush', return_value=1), \
             patch.object(cloud_daily, '_write_meta') as marker:
            downloader.return_value.stop.is_set.return_value = False
            db = MagicMock()
            db.cursor.return_value.__enter__.return_value.fetchone.return_value = (0,)
            coverage, records = MagicMock(), MagicMock()
            source.return_value.__enter__.return_value.execute.side_effect = [coverage, records]
            coverage.fetchone.return_value = (0,)
            records.fetchmany.side_effect = [[('one', '{}', '', '')], []]
            with self.assertRaisesRegex(RuntimeError, 'readback incomplete'):
                cloud_daily.crawl_prices(db, datetime(2026,12,14), datetime(2026,12,16,23,59,59,999000))
            slices = downloader.return_value.partition.call_args_list
            self.assertEqual(len(slices),6)
            for i, entry in enumerate(slices):
                start,end,category = entry.args
                self.assertEqual((start.day,end.day,category),(14+i//2,14+i//2,str(i%2)))
                self.assertEqual((start.hour,end.hour,end.microsecond),(0,23,999000))
            marker.assert_not_called()

    def test_prices_post_directly_to_mof_without_losing_body_on_legacy_redirect(self):
        api = Api()
        page = {'content': [], 'totalElements': 0}
        for export, response in ((False, {'page': page}), (True, {'resultList': []})):
            with self.subTest(export=export), patch.object(api.session, 'open', return_value=io.BytesIO(json.dumps(response).encode())) as opened:
                if export:
                    api.fetch_export('2026-10-18', '2026-10-19', '0')
                else:
                    self.assertEqual(api.fetch('2026-10-18', '2026-10-19', '0', 0), page)
                request = opened.call_args.args[0]
                self.assertEqual(request.full_url, PRICE_API + ('/export' if export else ''))
                self.assertEqual(request.get_method(), 'POST')
                self.assertEqual(request.get_header('Origin'), PRICE_BASE)
                self.assertTrue(request.get_header('Referer').startswith(PRICE_BASE + '/'))
                self.assertEqual(json.loads(request.data)[0]['query'][0]['index'], 'es-smart-pricing')

    def test_ycbg_worker_uses_dedicated_key_while_msc_keeps_existing_key(self):
        with patch.dict('os.environ', {'CLOUDFLARE_CRAWL_WORKER_URL': 'https://crawl.baoanpharma.com', 'CLOUDFLARE_CRAWL_WORKER_KEY': 'msc-secret', 'CLOUDFLARE_YCBG_KEY': 'ycbg-secret'}, clear=True), patch('scripts.cloud_browser.requests.post') as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {'page': {}}
            cloud_worker_post('/ycbg/search', {'page': 0})
            self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Bearer ycbg-secret')
            cloud_worker_post('/msc/search', {'page': 0})
            self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Bearer msc-secret')

    def test_cloud_search_rejects_error_html_without_returning_a_page(self):
        with patch.dict('os.environ', {'CLOUDFLARE_BROWSER_ACCOUNT_ID': 'a' * 32, 'CLOUDFLARE_BROWSER_TOKEN': 'test-secret'}, clear=True), patch('scripts.cloud_browser.requests.post') as post:
            post.return_value.json.return_value = {'success': True, 'result': '<title>Error</title>'}
            with self.assertRaises(RuntimeError):
                cloud_search_page({'pageNumber': 0, 'pageSize': '50', 'query': []})
            args, kwargs = post.call_args
            self.assertNotIn('test-secret', args[0])
            self.assertEqual(kwargs['headers']['Authorization'], 'Bearer test-secret')

    def test_tender_wrong_filter_is_rejected_before_upload(self):
        with patch.object(cloud_daily, 'cloud_search_page', return_value={'page': {'content': [{'id': 'one', 'isMedicine': 0}], 'totalPages': 2}}), patch.object(cloud_daily, '_flush') as upload, patch.object(cloud_daily, '_write_meta') as metadata:
            with self.assertRaisesRegex(ValueError, 'medicine filter'):
                cloud_daily.crawl_tender_pages(None, datetime(2026, 10, 1), None)
            upload.assert_not_called()
            metadata.assert_not_called()

    def test_repeated_tender_page_is_not_marked_complete(self):
        result = {'page': {'content': [{'id': 'one', 'isMedicine': 1, 'publicDate': '2026-10-06'}], 'totalPages': 3}}
        with patch.object(cloud_daily, 'cloud_search_page', return_value=result), patch.object(cloud_daily, '_flush', return_value=1), patch.object(cloud_daily, '_write_meta') as metadata, patch.object(cloud_daily.time, 'sleep'):
            with self.assertRaisesRegex(ValueError, 'repeated page'):
                cloud_daily.crawl_tender_pages(None, datetime(2026, 10, 1), None)
            metadata.assert_not_called()

    def test_remote_browser_keeps_token_out_of_endpoint(self):
        runtime = MagicMock()
        account = 'a' * 32
        with patch.dict('os.environ', {'CLOUDFLARE_BROWSER_ACCOUNT_ID': account, 'CLOUDFLARE_BROWSER_TOKEN': 'test-secret'}, clear=True):
            open_browser(runtime)
        args, kwargs = runtime.chromium.connect_over_cdp.call_args
        self.assertNotIn('test-secret', args[0])
        self.assertIn(account, args[0])
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer test-secret')
        runtime.chromium.launch.assert_not_called()

    def test_partial_remote_browser_config_does_not_fall_back_silently(self):
        runtime = MagicMock()
        with patch.dict('os.environ', {'CLOUDFLARE_BROWSER_ACCOUNT_ID': 'a' * 32}, clear=True):
            with self.assertRaises(ValueError):
                open_browser(runtime)
        runtime.chromium.launch.assert_not_called()
        runtime.chromium.connect_over_cdp.assert_not_called()

    def test_daily_price_window_uses_naive_vietnam_calendar_boundaries(self):
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value.fetchone.return_value = None
        def prices(_conn, start, end):
            self.assertIsNone(start.tzinfo)
            self.assertIsNone(end.tzinfo)
            self.assertEqual(start.hour, 0)
            self.assertEqual(end.hour, 23)
            self.assertEqual((end.date() - start.date()).days, 2)
            return 3
        with patch.object(cloud_daily, 'connect', return_value=conn), patch.object(cloud_daily, 'require_config', return_value={}), patch.object(cloud_daily, 'crawl_prices', side_effect=prices), patch('sys.argv', ['cloud_daily.py', '--yes-remote', '--only', 'prices']), patch('builtins.print'):
            self.assertEqual(cloud_daily.main(), 0)

    def test_failed_price_partition_does_not_upload_or_mark_healthy(self):
        with patch.object(cloud_daily, 'Downloader') as downloader, patch.object(cloud_daily, '_flush') as upload, patch.object(cloud_daily, '_write_meta') as metadata:
            downloader.return_value.partition.side_effect = ValueError('partial public pages')
            with self.assertRaises(ValueError):
                cloud_daily.crawl_prices(MagicMock(), datetime(2026, 10, 5), datetime(2026, 10, 6))
            upload.assert_not_called()
            metadata.assert_not_called()

    def test_price_write_skips_do_not_advance_success_marker(self):
        with patch.object(cloud_daily, 'Downloader') as downloader, \
             patch.object(cloud_daily, 'sqlite_connect') as source, \
             patch.object(cloud_daily, 'build_msc_price_row', return_value={'source_id': 'one'}), \
             patch.object(cloud_daily, '_flush', return_value=0), \
             patch.object(cloud_daily, '_write_meta') as metadata:
            downloader.return_value.stop.is_set.return_value = False
            local = source.return_value.__enter__.return_value
            coverage, records = MagicMock(), MagicMock()
            local.execute.side_effect = [coverage, records]
            coverage.fetchone.return_value = (0,)
            records.fetchmany.return_value = [('one', '{}', '', '')]
            with self.assertRaisesRegex(RuntimeError, 'write incomplete'):
                cloud_daily.crawl_prices(MagicMock(), datetime(2026, 10, 5), datetime(2026, 10, 6))
            metadata.assert_not_called()

    def test_cloud_control_only_allows_fixed_actions(self):
        with patch.object(cloud_jobs, 'github') as github:
            with self.assertRaises(ValueError): cloud_jobs.control('delete')
            github.assert_not_called()
            cloud_jobs.control('disable')
            self.assertEqual(github.call_args.args[-1], 'repos/dankezo/BaoAnSearcher/actions/workflows/daily-crawl.yml/disable')

    def test_repeated_vss_pull_preserves_fingerprint_and_raw_numbers(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(vss, 'VSS_DB', Path(folder) / 'vss.sqlite3'):
            row = {'fingerprint': 'remote-id', 'ten': 'Medicine', 'gia': Decimal('1250.00'), 'gia_raw': '1.250', 'soluong': Decimal('80'), 'search': 'medicine'}
            pull_to_local.import_vss([row])
            pull_to_local.import_vss([row])
            with closing(vss.connect()) as local:
                self.assertEqual(local.execute('SELECT count(*) FROM bids').fetchone()[0], 1)
                raw = json.loads(local.execute('SELECT raw FROM bids').fetchone()[0])
                self.assertEqual(raw['gia'], '1.250')

    def test_price_pull_updates_existing_source_without_second_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            local = connect(Path(folder) / 'msc.sqlite3')
            try:
                item = {'name': 'Medicine', 'registration': 'SDK', 'tender_no': 'IB1', 'unit': 'Viên', 'quantity': 80, 'unit_price': 1250, 'source_label': 'API Mua sắm công'}
                row = build_msc_price_row(item, 'source-local', '', '2026-10-05')
                local.execute('CREATE TEMP TABLE cloud_price_alias (cloud_id TEXT PRIMARY KEY, source_id TEXT)')
                local.execute('INSERT INTO cloud_price_alias VALUES (?,?)', (row['source_id'], 'source-local'))
                local.execute('INSERT INTO records VALUES (?,?,?,?,?,?,?)', ('prices', 'source-local', 'IB1', '{}', json.dumps(item), '', '2026-10-04'))
                local.commit()
                pull_to_local.import_msc('prices', [row], local)
                pull_to_local.import_msc('prices', [row], local)
                self.assertEqual(local.execute('SELECT count(*) FROM records').fetchone()[0], 1)
                self.assertEqual(local.execute('SELECT source_id FROM records').fetchone()[0], 'source-local')
            finally:
                local.close()


if __name__ == '__main__':
    unittest.main()
