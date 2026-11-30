"""Reconcile public, active MSC RFQs against the medicine archive, independent of titles."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'test zone' / 'procurement'))
from server import ycbg
from scripts.tidb.connect import connect, require_config

CACHE = ROOT / 'data' / 'ycbg-screening' / 'excluded.json'


def active_query(number, since):
    body = ycbg.payload(number)
    query = body['query'][0]
    query['keyWord'] = ''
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
            for url in [ycbg.BASE + '/web/guest/contractor-selection?render=search', URL]:
                try:
                    response = page.goto(url, wait_until='domcontentloaded', timeout=40000)
                    if response and response.status in (401, 403, 429):
                        raise PermissionError(f'MSC guest search HTTP {response.status}')
                    if not response or not response.ok or page.title().strip().lower() == 'error':
                        raise RuntimeError('MSC guest page unavailable')
                    page.wait_for_function('Boolean(' + COMPONENT + ')', timeout=30000)
                    break
                except PermissionError:
                    raise
                except Exception:
                    if url == URL:
                        raise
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
        if total != count or not isinstance(rows, list) or result.get('number', page) != page:
            raise ValueError('RFQ source pagination changed; retry the inventory')
        for row in rows:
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


def reconcile(conn, records, fetch=ycbg.fetch_detail, cache_file=CACHE):
    # Cache only confidently classified non-medicine forms. Changed headers are rechecked.
    old = json.loads(cache_file.read_text(encoding='utf-8')) if cache_file.exists() else {}
    excluded = {}
    with conn.cursor() as cur:
        cur.execute('SELECT id,normalized FROM msc_ycbg WHERE detail IS NOT NULL AND lots IS NOT NULL AND error IS NULL')
        known = {ident: json.loads(raw) for ident, raw in cur.fetchall()}
    checked = saved = failures = 0
    for ident, header in records.items():
        signature = [str(header.get(k) or '') for k in ('notifyVersion', 'publicDate', 'bidCloseDate', 'status', 'name', 'bidName')]
        if old.get(ident) == signature:
            excluded[ident] = signature
            continue
        prior = known.get(ident)
        if prior and all(str(prior.get(k) or '') == str(v or '') for k,v in
                         [('version',header.get('notifyVersion') or '00'),('close_date',header.get('bidCloseDate')),('published',header.get('publicDate')),('status_code',header.get('status'))]):
            continue
        try:
            detail = fetch(ident)
            quote = detail['bidoRequestQuote']
            if quote.get('id') != ident or quote.get('requestQuoteNo') != header['notifyNo']:
                raise ValueError('Mismatched RFQ detail')
            lots = ycbg.extract_lots(detail)
            if is_medicine(detail, lots):
                save_quote(conn, header, detail, lots)
                saved += 1
            elif quote.get('requestQuoteType'):
                excluded[ident] = signature
            checked += 1
        except Exception as exc:
            failures += 1
            print(f"{header['notifyNo']}: {type(exc).__name__}", flush=True)
            if failures >= 3:
                break
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    temp = cache_file.with_suffix('.tmp')
    temp.write_text(json.dumps(excluded), encoding='utf-8')
    temp.replace(cache_file)
    with conn.cursor() as cur:
        cur.execute("UPDATE data_registry_meta SET total_records=(SELECT COUNT(*) FROM msc_ycbg) WHERE dataset_code='MSC_YCBG'")
    conn.commit()
    print(f'RFQ source: {len(records)} unique; details checked: {checked}; medicine upserts: {saved}; errors: {failures}', flush=True)
    if failures:
        raise RuntimeError('Incomplete medicine RFQ reconciliation')


def main():
    # The official portal sends Vietnam wall time suffixed with Z for this search filter.
    since = (datetime.now(ycbg.VN) - timedelta(days=1)).strftime('%Y-%m-%dT00:00:00.000Z')
    with guest_search() as search:
        for attempt in range(2):
            try:
                records = inventory(search, since)
                break
            except ValueError:
                if attempt:
                    raise
    print(f'MSC RFQ inventory: {len(records)} unique notices', flush=True)
    with closing(connect(require_config())) as conn:
        reconcile(conn, records)


if __name__ == '__main__':
    main()
