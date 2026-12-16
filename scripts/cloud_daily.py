"""Daily public-source crawl on an ephemeral runner; additive TiDB upserts only."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.request
import requests
import urllib.error
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'test zone' / 'procurement'))
sys.path.insert(0, str(ROOT / 'scripts' / 'tidb'))

from core import BASE, TENDER_API, connect as sqlite_connect, normalize_tender, save_records
from sync import Api, Downloader
from browser_update import payload as tender_payload, COMPONENT, same_search
from server.common import VN
from server import vss
from server.msc_scope import _open, _fetch_lots, fetch_lots_on_page
from scripts.cloud_browser import CrawlWorkerError, cloud_search_page
from connect import connect, require_config
from rows import (MSC_PRICE_COLUMNS, MSC_TENDER_COLUMNS, VSS_COLUMNS,
                  build_msc_price_row, build_msc_tender_row, build_vss_row)
from sync_to_tidb import _flush, _write_meta, refresh_msc_price_metric_rollup
from scripts.vss_export_relay import export_bytes


def crawl_prices(conn, start, end):
    # The public paged endpoint works where Export resets the connection.
    # Existing time partitions handle the source's 10,000-result window.
    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder) / 'prices.sqlite3'
        dl = Downloader(db=db, report=lambda message: print(message, flush=True))
        day = start
        while day <= end:
            tomorrow = day + timedelta(days=1)
            for category in ('0', '1'):
                dl.partition(day, min(end, tomorrow - timedelta(milliseconds=1)), category, refresh=True)
            day = tomorrow
        conn.ping(reconnect=True)
        with sqlite_connect(db) as local:
            unfinished = local.execute("SELECT count(*) FROM slices WHERE status NOT IN ('complete','split')").fetchone()[0]
            if unfinished or dl.stop.is_set():
                raise RuntimeError('MSC public pages are incomplete; no upload or success marker.')
            cursor = local.execute("SELECT source_id, normalized, search_text, collected_at FROM records WHERE kind='prices'")
            sent = 0
            while batch := cursor.fetchmany(500):
                rows = [build_msc_price_row(json.loads(raw), sid, search, stamp) for sid, raw, search, stamp in batch]
                if any(row is None for row in rows):
                    raise RuntimeError('MSC price rows could not be mapped; no success marker.')
                expected = len({row['source_id'] for row in rows})
                written = _flush(conn, 'msc_prices', MSC_PRICE_COLUMNS, rows)
                if written != expected:
                    raise RuntimeError(f'MSC price write incomplete ({written}/{expected}); no success marker.')
                keys = list({row['source_id'] for row in rows})
                with conn.cursor() as cur:
                    slots = ','.join(['%s'] * len(keys))
                    cur.execute(f'SELECT COUNT(*) FROM msc_prices WHERE source_id IN ({slots})', keys)
                    if cur.fetchone()[0] != expected:
                        raise RuntimeError('MSC price readback incomplete; no success marker.')
                sent += written
    if not sent:
        with conn.cursor() as cur:
            cur.execute('SELECT 1 FROM msc_prices WHERE published BETWEEN %s AND %s LIMIT 1',
                        (start.date(), end.date()))
            if cur.fetchone():
                raise RuntimeError('Empty MSC price response conflicts with stored rows in this window.')
    refresh_msc_price_metric_rollup(conn)
    _write_meta(conn, 'msc_prices_total', 'msc_prices')
    return sent


def crawl_vss(conn, start, end):
    sent = 0
    day = start.date()
    while day <= end.date():
        label = day.strftime('%d/%m/%Y')
        try:
            blob = export_bytes(day.isoformat(), 1)
        except (requests.RequestException, RuntimeError) as direct_error:
            direct_reason = str(direct_error) if isinstance(direct_error, RuntimeError) else type(direct_error).__name__
            if not os.environ.get('VSS_EXPORT_RELAY_URL'):
                raise RuntimeError(f'VSS direct export failed ({direct_reason}); no relay configured.') from None
            print(f'VSS direct export failed ({direct_reason}); trying configured relay.', flush=True)
            from scripts.vss_relay_client import download_export
            try:
                blob = download_export(day.isoformat())
            except (requests.RequestException, RuntimeError, ValueError) as relay_error:
                raise RuntimeError(f'VSS direct {direct_reason}; relay: {relay_error}') from None
        records = vss.rows_from_export_bytes(blob)
        for item in records:
            item.setdefault('congbo', label)
            if not item.get('congbo'): item['congbo'] = label
            if not item.get('loai'): item['loai'] = 'Tân dược'
            item['nam'] = vss.derive_nam(item)
        rows = [build_vss_row({'fingerprint': vss.row_fingerprint(item), 'raw': item}) for item in records if not vss.is_garbled_bid(item)]
        for index in range(0, len(rows), 500):
            sent += _flush(conn, 'vss_bids', VSS_COLUMNS, [row for row in rows[index:index + 500] if row])
        day += timedelta(days=1)
        time.sleep(0.4)
    _write_meta(conn, 'vss_total', 'vss_bids')
    return sent


GUEST_TENDER_URL = 'https://muasamcong.mof.gov.vn/web/guest/contractor-selection?render=search'
TENDER_SEARCH_HOSTS = {'muasamcong.mof.gov.vn', 'muasamcong.mpi.gov.vn'}
TENDER_FALLBACK_ERRORS = {'', 'incomplete_cloud_search', 'msc_search_timeout',
                          'public_source_unavailable', 'worker_connection_unavailable'}
TENDER_RECOVERY_DELAY_SECONDS = 300


class MscGuestUnavailable(RuntimeError):
    pass


def crawl_tenders(conn, start, end):
    worker = bool(os.environ.get('CLOUDFLARE_CRAWL_WORKER_URL', '').strip())
    if worker or os.environ.get('CLOUDFLARE_BROWSER_ACCOUNT_ID') or os.environ.get('CLOUDFLARE_BROWSER_TOKEN'):
        try:
            return crawl_tender_pages(conn, start, None)
        except CrawlWorkerError as error:
            exhausted = error.status == 429 and error.code in (
                'daily_msc_browser_budget_reached', 'browser_daily_limit_reached')
            if not worker or not (exhausted or (error.status in (502, 503, 504) and error.code in TENDER_FALLBACK_ERRORS)):
                raise
            print(f'MSC_BID: Worker unavailable ({error.code or error.status}); replaying the window in the official guest browser.',
                  flush=True)
        try:
            return crawl_tenders_as_guest(conn, start)
        except MscGuestUnavailable:
            if exhausted:
                raise
            print(f'MSC_BID: Guest search unavailable; retrying the Worker after {TENDER_RECOVERY_DELAY_SECONDS} seconds.',
                  flush=True)
            time.sleep(TENDER_RECOVERY_DELAY_SECONDS)
            return crawl_tender_pages(conn, start, None)
    return crawl_tenders_as_guest(conn, start)


def crawl_tenders_as_guest(conn, start):
    from playwright.sync_api import Error as BrowserError, sync_playwright

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        try:
            page = browser.new_page(locale='vi-VN')
            response = page.goto(GUEST_TENDER_URL, wait_until='domcontentloaded', timeout=40000)
            destination = urlsplit(page.url)
            if (destination.scheme != 'https' or destination.hostname not in TENDER_SEARCH_HOSTS
                    or destination.path != urlsplit(GUEST_TENDER_URL).path):
                raise RuntimeError('Official MSC guest search redirected away from the public search page.')
            if response is not None and response.status in (401, 403, 429):
                raise RuntimeError(f'Official MSC guest page returned HTTP {response.status}.')
            if response is None or not response.ok or page.title().strip().lower() == 'error':
                raise MscGuestUnavailable('Official MSC guest page is unavailable; the scan remains incomplete.')
            page.wait_for_function('Boolean(' + COMPONENT + ')', timeout=25000)
            return crawl_tender_pages(conn, start, page)
        except BrowserError as error:
            raise MscGuestUnavailable(f'Official MSC guest browser did not complete the scan ({type(error).__name__}).') from None
        finally:
            browser.close()


def crawl_tender_pages(conn, start, browser_page):
    sent = 0
    seen = set()
    candidates = []
    deadline = time.monotonic() + 420
    for page_no in range(200):
        if time.monotonic() >= deadline:
            raise RuntimeError('MSC browser time budget reached; catch-up is incomplete.')
        body = tender_payload(page_no)
        def matches(response):
            try:
                source = urlsplit(response.url)
                return (source.scheme == 'https' and source.hostname in TENDER_SEARCH_HOSTS
                        and source.path == urlsplit(TENDER_API).path and same_search(response.request.post_data_json, body))
            except Exception:
                return False
        if browser_page is None:
            data = cloud_search_page(body)
        else:
            with browser_page.expect_response(matches, timeout=45000) as pending:
                browser_page.evaluate('(p)=>{const v=' + COMPONENT + ';v.quickSearchPayload.pageSize=p.pageSize;v.currentPage=p.pageNumber;v.axiosSearch(p)}', body)
            response = pending.value
            if response.status != 200:
                raise RuntimeError(f'Official MSC guest search returned HTTP {response.status}.')
            data = response.json()
        page = data.get('page')
        if not isinstance(page, dict) or not isinstance(page.get('content'), list) or not isinstance(page.get('totalPages'), int):
            raise ValueError('MSC search response changed; no completeness claim.')
        rows = page['content']
        returned_page = page.get('currentPage', page.get('number'))
        if returned_page is not None and str(returned_page) != str(page_no):
            raise ValueError('MSC returned a different page; catch-up is incomplete.')
        total_pages = page['totalPages']
        if (total_pages < 0 or (page_no >= total_pages and (rows or page_no > 0))
                or (not rows and page_no < total_pages)):
            raise ValueError('MSC returned inconsistent pagination; catch-up is incomplete.')
        if any(item.get('isMedicine') not in (1, '1', True) for item in rows):
            raise ValueError('MSC returned rows outside the medicine filter.')
        ids = {str(item.get('id') or item.get('notifyId') or '') for item in rows}
        if rows and ('' in ids or ids & seen or len(ids) != len(rows)):
            raise ValueError('MSC returned missing IDs or a repeated page.')
        if not rows:
            raise ValueError('Empty medicine tender archive; cannot confirm coverage.')
        seen.update(ids)
        mapped = []
        for item in rows:
            normalized = normalize_tender(item)
            if normalized:
                row = build_msc_tender_row(normalized, str(item.get('id') or item.get('notifyId')), None, datetime.now(VN).isoformat())
                if row: mapped.append(row)
                if _open(normalized, datetime.now(VN).replace(tzinfo=None)):
                    candidates.append((str(item.get('id') or item.get('notifyId')), normalized))
        written = _flush(conn, 'msc_tenders', MSC_TENDER_COLUMNS, mapped)
        if written != len(rows):
            raise RuntimeError(f'MSC tender write incomplete ({written}/{len(rows)})')
        sent += written
        print(f'MSC search page {page_no + 1}: {len(rows)} medicine tenders', flush=True)
        if page_no + 1 >= total_pages:
            break
        published = [str(item.get('publicDate') or '')[:10] for item in rows]
        if published and all(value and value < start.date().isoformat() for value in published):
            break
        # Sequential slow walk: leave room between browser sessions even on cache hits.
        time.sleep(15)
    else:
        raise RuntimeError('MSC tender scan reached the page budget; catch-up remains incomplete.')
    crawl_scopes(conn, candidates, browser_page)
    _write_meta(conn, 'msc_total', 'msc_tenders')
    return sent


def crawl_scopes(conn, candidates, browser_page):
    with conn.cursor() as cur:
        cur.execute((ROOT / 'tidb' / '009_cloud_scope_lots.sql').read_text(encoding='utf-8'))
        cur.execute('SELECT notify_id FROM msc_scope_lots')
        known = {str(row[0]) for row in cur.fetchall()}
    conn.commit()
    pending = [(nid, item) for nid, item in candidates if nid not in known]
    failed = 0
    for nid, item in pending[:80]:
        try:
            for attempt in range(3):
                try:
                    lots = _fetch_lots(nid) if browser_page is None else fetch_lots_on_page(browser_page, nid, item.get('source_url') or '')
                    break
                except (urllib.error.URLError, TimeoutError) as exc:
                    if attempt == 2 or (isinstance(exc, urllib.error.HTTPError) and exc.code not in (502, 503, 504)):
                        raise
                    time.sleep(2 * (attempt + 1))
            if not lots: raise ValueError('No public medicine webform.')
            with conn.cursor() as cur:
                cur.execute('INSERT INTO msc_scope_lots (notify_id,tender_no,lots,fetched_at) VALUES (%s,%s,%s,UTC_TIMESTAMP()) ON DUPLICATE KEY UPDATE tender_no=VALUES(tender_no),lots=VALUES(lots),fetched_at=VALUES(fetched_at)',
                            (nid, item.get('tender_no'), json.dumps(lots, ensure_ascii=False)))
            conn.commit()
        except Exception as exc:
            conn.rollback()
            failed += 1
            print(f'MSC webform {item.get("tender_no")}: unavailable ({type(exc).__name__}); retained for retry', flush=True)
        time.sleep(0.5)
    print(f'MSC webforms: {min(len(pending), 80) - failed} loaded; {failed} unavailable; {max(0, len(pending) - 80)} deferred', flush=True)
    if failed or len(pending) > 80:
        raise RuntimeError('Some public webforms require login, are unavailable or remain queued.')


def pending_sources(conn, today):
    """Only dispatch sources without a verified run in the current VN day."""
    with conn.cursor() as cur:
        cur.execute("SELECT dataset_code,status,CASE WHEN dataset_code='MSC_YCBG' "
                    "THEN last_reconciled_at ELSE last_synced_at END FROM data_registry_meta")
        ready = {code for code, status, stamp in cur.fetchall()
                 if status == 'healthy' and stamp and stamp.replace(tzinfo=timezone.utc).astimezone(VN).date() == today}
    sources = {'MSC_BID':'tenders', 'MSC_PRICE':'prices', 'MSC_YCBG':'ycbg', 'DAV':'dav'}
    return [name for code, name in sources.items() if code not in ready]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--pending', action='store_true', help='Read daily coverage without writing.')
    parser.add_argument('--only', default='prices,tenders,vss')
    parser.add_argument('--days', type=int, default=3)
    parser.add_argument('--yes-remote', action='store_true')
    parser.add_argument('--daily', action='store_true', help='Skip sources already verified today in VN time.')
    args = parser.parse_args()
    if args.pending:
        with connect(require_config()) as conn:
            print(','.join(pending_sources(conn, datetime.now(VN).date())) or 'none')
        return 0
    actions = {'prices': ('MSC_PRICE', crawl_prices), 'tenders': ('MSC_BID', crawl_tenders), 'vss': ('VSS', crawl_vss)}
    selected = args.only.split(',')
    if any(name not in actions for name in selected) or not 1 <= args.days <= 30:
        parser.error('Select prices,tenders,vss and 1â€“30 days.')
    if not args.yes_remote:
        print('Dry run. Pass --yes-remote to crawl public sources and upsert TiDB.')
        return 0
    conn = connect(require_config())
    failures = []
    try:
        today = datetime.now(VN).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        end = today.replace(hour=23, minute=59, second=59, microsecond=999000)
        for name in selected:
            code, action = actions[name]
            # Replay the last successful day and catch outages up to 30 days.
            with conn.cursor() as cur:
                cur.execute('SELECT last_synced_at,status FROM data_registry_meta WHERE dataset_code=%s', (code,))
                result = cur.fetchone()
            if args.daily and result and result[0] and result[1] == 'healthy' and result[0].replace(tzinfo=timezone.utc).astimezone(VN).date() == today.date():
                print(f'{code}: already verified today; skipping.', flush=True)
                continue
            days = args.days
            if result and result[0]:
                last_day = result[0].replace(tzinfo=timezone.utc).astimezone(VN).date()
                days = max(days, min(30, (today.date() - last_day).days + 2))
            try:
                sent = action(conn, today - timedelta(days=days - 1), end)
                print(f'{code}: upserted {sent} rows', flush=True)
            except Exception as exc:
                conn.ping(reconnect=True)
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("UPDATE data_registry_meta SET status='warning' WHERE dataset_code=%s "
                                "AND last_synced_at <=> %s", (code, result[0] if result else None))
                conn.commit()
                # Do not echo connection strings, request tokens or response bodies.
                reason = str(exc)[:240] if isinstance(exc, (ValueError, RuntimeError, TypeError)) else str(getattr(exc, 'code', '') or getattr(exc, 'errno', '') or '')
                print(f'{code}: failed ({type(exc).__name__} {reason}); successful sources are retained', flush=True)
                failures.append(code)
    finally:
        conn.close()
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
