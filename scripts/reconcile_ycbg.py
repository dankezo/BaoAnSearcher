"""Reconcile public, active MSC RFQs against the medicine archive, independent of titles."""
import argparse
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
import os
import sys
import time
import requests
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'test zone' / 'procurement'))
from server import ycbg
from server import ycbg_cloud
from scripts.cloud_browser import cloud_worker_post
from scripts.tidb.connect import connect, require_config

def active_query(number, since):
    body = ycbg.payload(number)
    query = body['query'][0]
    query['keyWord'] = ''
    query['filters'].append({'fieldName':'bidForm', 'searchType':'in', 'fieldValues':['THUOC']})
    query['filters'].append({'fieldName': 'bidCloseDate', 'searchType': 'range', 'from': since, 'to': None})
    return body


@contextmanager
def guest_search():
    from browser_update import COMPONENT, URL, same_search
    from playwright.sync_api import sync_playwright
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        page = browser.new_page(locale='vi-VN')
        try:
            entries = [ycbg.BASE + '/web/guest/contractor-selection?render=search',
                       ycbg.BASE + '/web/guest/contractor-selection?render=index',
                       ycbg.BASE + '/vi/web/guest/contractor-selection?render=index',
                       URL.replace('muasamcong.mpi.gov.vn', 'muasamcong.mof.gov.vn'), URL]
            for url in dict.fromkeys(entries):
                try:
                    response = page.goto(url, wait_until='domcontentloaded', timeout=40000)
                    if response and response.status in (401, 403, 429):
                        raise PermissionError(f'MSC guest search HTTP {response.status}')
                    if not response or not response.ok or page.title().strip().lower() == 'error':
                        raise RuntimeError(f'MSC guest page unavailable (HTTP {response.status if response else "unknown"}, title {page.title()[:80]})')
                    page.wait_for_function('Boolean(' + COMPONENT + ')', timeout=30000)
                    break
                except PermissionError:
                    raise
                except Exception as exc:
                    print(f'Guest search unavailable at {url.split("?")[0]}: {type(exc).__name__}: {str(exc)[:160]}', flush=True)
            else:
                raise RuntimeError('MSC public search is unavailable; inventory has not been verified')
            def search(body):
                def matches(response):
                    uri = urlsplit(response.url)
                    return (uri.scheme == 'https' and uri.hostname in ('muasamcong.mof.gov.vn','muasamcong.mpi.gov.vn')
                            and uri.path == urlsplit(ycbg.SERVICES + 'smart/search').path
                            and same_search(response.request.post_data_json, body))
                with page.expect_response(matches, timeout=45000) as pending:
                    page.evaluate('(p)=>{const v=' + COMPONENT + ';v.quickSearchPayload.pageSize=p.pageSize;v.currentPage=p.pageNumber;v.axiosSearch(p)}', body)
                if not pending.value.ok:
                    raise RuntimeError(f'MSC RFQ search HTTP {pending.value.status}')
                return pending.value.json()['page']
            yield search
        finally:
            browser.close()


def inventory(search, since):
    """Only return a snapshot if the source count reconciles to unique notice IDs."""
    found = {}
    total = None
    for page in range(1000):
        result = search(active_query(page, since))
        count, pages, rows = result['totalElements'], result['totalPages'], result['content']
        if total is None:
            total = count
        if (total != count or not isinstance(rows, list) or
                int(result.get('currentPage', result.get('number', page))) != page or
                not isinstance(pages, int) or pages < 0 or (not rows and count > 0)):
            raise ValueError('RFQ source pagination changed; retry the inventory')
        for row in rows:
            if row.get('bidForm') != 'THUOC':
                raise ValueError('RFQ source did not apply the medicine classification')
            ident = row['id']
            if not ident or ident in found or not str(row.get('notifyNo','')).startswith('RQ'):
                raise ValueError('RFQ source returned a repeated or invalid notice')
            if str(row.get('bidCloseDate') or '')[:10] < since[:10]:
                raise ValueError('RFQ source did not apply the deadline filter')
            found[ident] = row
        if page + 1 >= pages:
            if len(found) != total:
                raise ValueError(f'RFQ coverage mismatch: {len(found)}/{total}')
            return found
        time.sleep(.3)
    raise RuntimeError('RFQ inventory exceeded the supported page limit')


def read_inventory(since):
    def worker_search(body):
        result = cloud_worker_post('/ycbg/search', {
            'page': body['pageNumber'], 'profile': 'medicine-v1', 'since': since, 'fresh': retry,
        })
        if result.get('profile') != 'medicine-v1' or result.get('since') != since:
            raise ValueError('Worker did not confirm the requested RFQ scope')
        return result['page']

    for retry in (False, True):
        try:
            return inventory(worker_search, since)
        except ValueError as exc:
            print(f'RFQ inventory validation: {exc}', flush=True)
        except Exception as exc:
            print(f'RFQ Worker unavailable: {type(exc).__name__}: {exc}', flush=True)
            break
    # The portal also publishes the same paged search over HTTPS. Check its
    # complete response using the same rules before starting a guest browser.
    with requests.Session() as session:
        def official_search(body):
            response = session.post(ycbg.SERVICES + 'smart/search', json=body, timeout=(6, 22))
            response.raise_for_status()
            payload = response.json()
            page = payload.get('page') if isinstance(payload, dict) else None
            if not isinstance(page, dict):
                raise ValueError('Missing official RFQ search page')
            return page
        try:
            return inventory(official_search, since)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f'Official RFQ search unavailable: {type(exc).__name__}', flush=True)
    with guest_search() as search:
        try:
            return inventory(search, since)
        except ValueError:
            return inventory(search, since)


def is_medicine(detail, lots):
    return str(detail['bidoRequestQuote'].get('requestQuoteType') or '').upper() == 'THUOC' or bool(lots)


def save_quote(conn, header, detail, lots):
    normalized = ycbg.normalize(header, detail)
    dump = lambda obj: json.dumps(obj, ensure_ascii=False, separators=(',', ':'))
    with conn.cursor() as cur:
        cur.execute('INSERT INTO msc_ycbg (id,normalized,lots,detail,fetched_at,error) VALUES (%s,%s,%s,%s,%s,NULL) '
                    'ON DUPLICATE KEY UPDATE normalized=VALUES(normalized),lots=VALUES(lots),detail=VALUES(detail),fetched_at=VALUES(fetched_at),error=NULL',
                    (header['id'], dump(normalized), dump(lots), dump(detail), ycbg.now_iso()))
    conn.commit()


def load_details(headers):
    def direct(ident):
        try:
            return ycbg.fetch_detail(ident)
        except Exception:
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        for batch in ycbg_cloud.batches(list(headers)):
            details = dict(zip(batch, pool.map(direct, batch)))
            missing = [ident for ident in batch if details[ident] is None]
            if missing:
                try:
                    remote = ycbg_cloud.fetch_details(missing, fresh=True)
                    for ident, row in remote.items():
                        details[ident] = row.get('detail')
                except Exception as exc:
                    print(f'RFQ detail service: {type(exc).__name__}', flush=True)
            yield from details.items()


def matches_header(row, header):
    fields = [('tender_no', header['notifyNo']), ('version', header.get('notifyVersion') or '00'),
              ('close_date', header.get('bidCloseDate')), ('published', header.get('publicDate')),
              ('status_code', header.get('status'))]
    return all(str(row.get(key) or '') == str(value or '') for key, value in fields)


def reconcile(conn, records):
    with conn.cursor() as cur:
        cur.execute('SELECT id,normalized FROM msc_ycbg WHERE detail IS NOT NULL AND lots IS NOT NULL AND error IS NULL')
        known = {ident: json.loads(raw) for ident, raw in cur.fetchall()}
        # Older keyword runs could publish a header before its detail arrived.
        # Complete these existing entries even if their deadline has passed.
        cur.execute("SELECT id,normalized FROM msc_ycbg WHERE detail IS NULL OR lots IS NULL OR NULLIF(error,'') IS NOT NULL")
        gaps = {ident: json.loads(raw) for ident, raw in cur.fetchall()}
    checked = saved = failures = 0
    unclassified = []
    pending = {ident: {'id':ident, 'notifyNo':row['tender_no'], 'publicDate':row.get('published'),
                       'bidCloseDate':row.get('close_date'), 'notifyVersion':row.get('version')}
               for ident,row in gaps.items()}
    for ident, header in records.items():
        prior = known.get(ident)
        if prior and matches_header(prior, header):
            continue
        pending[ident] = header
    for ident, detail in load_details(pending):
        header = pending[ident]
        try:
            if not detail:
                raise ValueError('Missing RFQ detail')
            quote = detail['bidoRequestQuote']
            if quote.get('id') != ident or quote.get('requestQuoteNo') != header['notifyNo']:
                raise ValueError('Mismatched RFQ detail')
            lots = ycbg.extract_lots(detail)
            if (header.get('notifyVersion') and quote.get('requestQuoteVersion') and
                    str(header['notifyVersion']) != str(quote['requestQuoteVersion'])):
                raise ValueError('RFQ version changed during reconciliation')
            if is_medicine(detail, lots) or (ident in gaps and ident not in records):
                save_quote(conn, header, detail, lots)
                saved += 1
            else:
                unclassified.append(header['notifyNo'])
            checked += 1
        except Exception as exc:
            failures += 1
            print(f"{header['notifyNo']}: {type(exc).__name__}", flush=True)
    print(f'RFQ source: {len(records)} unique; details checked: {checked}; upserts: {saved}; errors: {failures}', flush=True)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as out:
            out.write(f'### Đối soát yêu cầu báo giá\n\nNguồn có {len(records)} mã duy nhất. Đã đọc {checked} hồ sơ mới hoặc thay đổi, cập nhật {saved} YCBG thuốc, gặp {failures} lỗi tải.\n')
            if unclassified:
                out.write('\nChưa rõ loại, cần xem hồ sơ đính kèm: ' + ', '.join(unclassified) + '\n')
    if failures or unclassified or checked != len(pending):
        raise RuntimeError('Incomplete medicine RFQ reconciliation')
    with conn.cursor() as cur:
        cur.execute("SELECT id,normalized FROM msc_ycbg WHERE detail IS NOT NULL AND lots IS NOT NULL AND error IS NULL")
        verified = {ident: json.loads(raw) for ident, raw in cur.fetchall() if ident in records}
    if any(ident not in verified or not matches_header(verified[ident], header)
           for ident, header in records.items()):
        raise RuntimeError('RFQ readback differs from official inventory.')
    print(f'RFQ verified: {len(verified)}/{len(records)}', flush=True)


def main(daily=False):
    with closing(connect(require_config())) as conn:
        start = datetime.now(ycbg.VN)
        with conn.cursor() as cur:
            cur.execute("SELECT UNIX_TIMESTAMP(last_reconciled_at),status FROM data_registry_meta WHERE dataset_code='MSC_YCBG'")
            last = cur.fetchone()
        # Revisit yesterday and replay any gap since the last complete inventory.
        floor = start - timedelta(days=1)
        if last and last[0] is not None:
            previous = datetime.fromtimestamp(int(last[0]), ycbg.VN)
            if daily and previous.date() == start.date() and last[1] == 'healthy':
                print('MSC_YCBG already reconciled today.', flush=True)
                return
            floor = min(floor, previous)
        since = floor.strftime('%Y-%m-%dT00:00:00.000Z')
        try:
            records = read_inventory(since)
            conn.ping(reconnect=True)
            conn.rollback()
            print(f'MSC RFQ inventory: {len(records)} unique notices', flush=True)
            if not records:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM msc_ycbg WHERE JSON_UNQUOTE(JSON_EXTRACT(normalized,'$.close_date')) >= %s LIMIT 1", (since[:10],))
                    if cur.fetchone():
                        raise RuntimeError('Empty source inventory conflicts with saved deadlines')
            reconcile(conn, records)
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM msc_ycbg WHERE detail IS NULL OR lots IS NULL OR NULLIF(error,'') IS NOT NULL")
                if cur.fetchone()[0]:
                    raise RuntimeError('RFQ details remain incomplete after reconciliation')
                cur.execute(
                    "UPDATE data_registry_meta SET total_records=(SELECT COUNT(*) FROM msc_ycbg), "
                    "status=CASE WHEN EXISTS (SELECT 1 FROM msc_ycbg "
                    "WHERE detail IS NULL OR lots IS NULL OR NULLIF(error, '') IS NOT NULL) "
                    "THEN 'warning' ELSE 'healthy' END, last_reconciled_at=UTC_TIMESTAMP(), "
                    "last_synced_at=GREATEST(COALESCE(last_synced_at, UTC_TIMESTAMP()), UTC_TIMESTAMP()) "
                    "WHERE dataset_code='MSC_YCBG'"
                )
            conn.commit()
        except Exception:
            conn.ping(reconnect=True)
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE data_registry_meta SET total_records=(SELECT COUNT(*) FROM msc_ycbg), "
                    "status='warning' WHERE dataset_code='MSC_YCBG' AND UNIX_TIMESTAMP(last_reconciled_at) <=> %s",
                    (last[0] if last else None,)
                )
            conn.commit()
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--daily', action='store_true')
    main(daily=parser.parse_args().daily)
