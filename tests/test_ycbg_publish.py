from contextlib import closing
from datetime import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock,patch
from scripts.crawl_ycbg import restore,publish,completed_today
from server import ycbg

class YcbgPublishTest(unittest.TestCase):
    def test_daily_skip_requires_complete_error_free_data_from_today(self):
        meta={'count':3,'details':3,'errors':0,'fullScanComplete':True,'updated':ycbg.now_iso()}
        self.assertTrue(completed_today(meta))
        self.assertFalse(completed_today({**meta,'details':2}))
        self.assertFalse(completed_today({**meta,'errors':1}))
        self.assertFalse(completed_today({**meta,'fullScanComplete':False}))
        self.assertFalse(completed_today({**meta,'updated':'2020-01-01T12:00:00+07:00'}))
    def test_cold_restore_never_overwrites_newer_local_detail_or_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(ycbg,'DB',Path(folder)/'ycbg.sqlite3'):
            norm=json.dumps({'id':'a','name':'new'})
            with closing(ycbg.connect()) as local:
                local.execute('INSERT INTO quotes VALUES (?,?,?,?,?)',('a',norm,'{"new":true}','2026-10-14T12:00:00+07:00',None))
                local.execute("INSERT INTO crawl_meta VALUES ('completed_at','2026-10-14T12:00:00+07:00')");local.commit()
            conn=MagicMock();cur=conn.cursor.return_value.__enter__.return_value
            cur.fetchone.side_effect=[('msc_ycbg',),(1,1337),(datetime(2026,10,10,1),),None]
            cur.fetchall.return_value=[('a','{"id":"a","name":"old"}','{"old":true}','2026-10-10T12:00:00+07:00',None)]
            restore(conn)
            self.assertEqual(ycbg.meta_info()['sourceTotal'],1337)
            with closing(ycbg.connect()) as local:
                self.assertEqual(local.execute('SELECT normalized,detail FROM quotes').fetchone(),(norm,'{"new":true}'))
                self.assertEqual(local.execute("SELECT value FROM crawl_meta WHERE key='completed_at'").fetchone()[0],'2026-10-14T12:00:00+07:00')

    def test_partial_publish_does_not_advance_success_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(ycbg,'DB',Path(folder)/'ycbg.sqlite3'):
            with closing(ycbg.connect()) as local:
                local.execute('INSERT INTO quotes VALUES (?,?,?,?,?)',('a','{"id":"a"}',None,None,None));local.commit()
            conn=MagicMock();cur=conn.cursor.return_value.__enter__.return_value;cur.fetchone.return_value=(1,)
            publish(conn,completed_run=False)
            sql,args=next(call.args for call in cur.execute.call_args_list if call.args[0].startswith('UPDATE data_registry_meta'))
            self.assertNotIn('status',sql)
            self.assertNotIn('last_synced_at',sql)
            self.assertEqual(args,(1,))
            self.assertEqual(cur.executemany.call_args.args[1], [])
            self.assertFalse(any(call.args[0].startswith('INSERT INTO app_metadata') for call in cur.execute.call_args_list))

    def test_publishing_missing_details_does_not_refresh_sync_time(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ycbg, 'DB', Path(folder) / 'ycbg.sqlite3'):
            with closing(ycbg.connect()) as local:
                local.execute('INSERT INTO quotes VALUES (?,?,?,?,?)', ('a', '{"id":"a"}', None, None, None))
                local.execute("INSERT INTO crawl_meta VALUES ('full_scan_complete','1'), ('completed_at','2026-12-05T07:03:11+07:00')")
                local.commit()
            conn = MagicMock()
            cursor = conn.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = (1,)
            publish(conn)
            update = next(call.args for call in cursor.execute.call_args_list if call.args[0].startswith('UPDATE data_registry_meta'))
            self.assertEqual(update[1], (1,))
            self.assertNotIn('status', update[0])
            self.assertNotIn('last_synced_at', update[0])
            self.assertFalse(any(call.args[0].startswith('INSERT INTO app_metadata') for call in cursor.execute.call_args_list))

    def test_keyword_success_uses_verified_timestamp_without_changing_official_status(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ycbg, 'DB', Path(folder) / 'ycbg.sqlite3'):
            with closing(ycbg.connect()) as local:
                local.execute('INSERT INTO quotes VALUES (?,?,?,?,?)',
                              ('a', '{"id":"a"}', '{"bidoRequestQuote":{"id":"a"}}', '2026-12-05T07:03:11+07:00', None))
                local.execute("INSERT INTO crawl_meta VALUES ('full_scan_complete','1'), ('completed_at','2026-12-05T07:03:11+07:00')")
                local.commit()
            conn = MagicMock()
            cursor = conn.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = (1,)
            publish(conn)
            statements = [call.args for call in cursor.execute.call_args_list if call.args[0].startswith('UPDATE data_registry_meta')]
            self.assertTrue(all('status' not in sql for sql, _ in statements))
            self.assertEqual(statements[1][1], (datetime(2026,12,5,0,3,11),) * 2)
            self.assertIn('VALUES(fetched_at)>fetched_at', cursor.executemany.call_args.args[0])

if __name__=='__main__':unittest.main()
