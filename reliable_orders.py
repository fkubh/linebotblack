"""Durable Sheets inbox and atomic order commit, for ONE sync worker/instance.

The inbox and both order stores must share one spreadsheet. Never retry an
append-containing batch blindly: its completion marker resolves unknown outcomes.
"""
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from itertools import zip_longest
from sheets_runtime import SheetsBusy

HEADERS = ['event_id', 'received_at', 'status', 'event_json', 'detail',
           'updated_at', 'attempts', 'result_json']
FINAL = {'DONE', 'REVIEW', 'COMMAND', 'RESOLVED'}


class RetryLater(Exception):
    pass


def cell(value):
    return {'userEnteredValue': {'stringValue': str(value)}}


class ReliableOrders:
    def __init__(self, bot, tab):
        self.bot = bot
        self.tab = tab
        self.index = {}
        self.dirty = False
        self._event_reload_complete = False
        self.refresh_needed = True
        self._refresh_progress = None
        self.uncertain_receipts = set()
        self.last_run = None
        self.last_error = ''
        self.retry_not_before = 0.0
        header = bot._ensure_sheet_tab(bot.BOT_RECORD_SHEET_ID, tab, HEADERS)
        if not header or header[0][:len(HEADERS)] != HEADERS:
            raise RuntimeError('Inbox header mismatch; use a new, dedicated inbox tab')
        self.refresh()

    def refresh(self):
        """Rebuild the ID/status index, resuming completed pages after quota errors.
        The dedicated inbox is append-only and this worker is its only writer.
        No receipts are appended while an incomplete refresh is outstanding.
        """
        b = self.bot
        self.refresh_needed = True
        progress = self._refresh_progress
        if progress is None:
            properties = [s['properties'] for s in b._sheet_metadata(b.BOT_RECORD_SHEET_ID)['sheets']]
            props = next(p for p in properties if p['title'] == self.tab)
            progress = self._refresh_progress = {
                'sheet_ids': {p['title']: p['sheetId'] for p in properties},
                'row_count': props['gridProperties']['rowCount'],
                'next_row': 2, 'index': {},
            }
        escaped = self.tab.replace("'", "''")
        index = progress['index']
        for start in range(progress['next_row'], progress['row_count'] + 1, 5000):
            end = min(start + 4999, progress['row_count'])
            response = b._google_request(
                'GET', f'https://sheets.googleapis.com/v4/spreadsheets/{b.BOT_RECORD_SHEET_ID}/values:batchGet',
                headers=b._google_headers(), timeout=15,
                params={'ranges': [f"'{escaped}'!A{start}:A{end}", f"'{escaped}'!C{start}:C{end}"],
                        'fields': 'valueRanges(values)'}, operation='INBOX INDEX',
            )
            columns = response.json().get('valueRanges', [])
            if len(columns) != 2:
                raise RuntimeError('Invalid inbox index response')
            rows = zip_longest(*(c.get('values', []) for c in columns), fillvalue=[])
            for offset, (ids, states) in enumerate(rows):
                if not ids or not ids[0]:
                    continue
                eid, state = str(ids[0]), str(states[0]) if states and states[0] else 'PENDING'
                old = index.get(eid)
                if old is None or (old['status'] not in FINAL and state in FINAL):
                    index[eid] = {'row': start + offset, 'status': state}
            progress['next_row'] = end + 1
        self.index = index
        self.sheet_ids = progress['sheet_ids']
        self.uncertain_receipts.difference_update(index)
        self._refresh_progress = None
        self.refresh_needed = False

    def _range_columns_rows(self, value):
        """Accept quoted/unquoted tab names, absolute references and bare A1."""
        raw = str(value or '').strip()
        if '!' in raw:
            title, raw = raw.rsplit('!', 1)
            if title.startswith("'") and title.endswith("'"):
                title = title[1:-1].replace("''", "'")
            if title != self.tab:
                return None
        m = re.fullmatch(r'\$?([A-Za-z]+)\$?(\d+)(?::\$?([A-Za-z]+)\$?(\d+))?', raw)
        if not m:
            return None
        first_col, first_row, last_col, last_row = m.groups()
        return (first_col.upper(), int(first_row),
                (last_col or first_col).upper(), int(last_row or first_row))

    def _confirm_receipt_row(self, eid, row_number, encoded):
        """Verify actual A:H row, not merely HTTP 200 or a guessed row."""
        if row_number < 2:
            return False
        b = self.bot
        escaped = self.tab.replace("'", "''")
        rows = b._sheet_values(b.BOT_RECORD_SHEET_ID,
                               f"'{escaped}'!A{row_number}:H{row_number}")
        if not rows:
            return False
        values = (list(rows[0]) + [''] * 8)[:8]
        if str(values[0]) != eid or not values[2] or not values[3]:
            return False
        # Event IDs are the canonical identity. A duplicate redelivery may
        # change deliveryContext; the same ID must not append a second order.
        try:
            stored, expected = json.loads(values[3]), json.loads(encoded)
            if not isinstance(stored, dict):
                return False
            stable_keys = ("source", "message", "timestamp")
            if any(stored.get(k) != expected.get(k) for k in stable_keys):
                return False
        except (TypeError, ValueError):
            return False
        self.index[eid] = {'row': row_number, 'status': str(values[2])}
        self.uncertain_receipts.discard(eid)
        return True

    def _recover_append_response(self, eid, data, encoded):
        """Some append responses omit/mangle updatedRange. Reconcile by ID
        using returned ranges first, then the narrow index. Never guess or
        immediately append again after an ambiguous HTTP response.
        """
        b = self.bot
        updates = data.get('updates') if isinstance(data, dict) else {}
        updates = updates if isinstance(updates, dict) else {}
        updated_data = updates.get('updatedData')
        updated_data = updated_data if isinstance(updated_data, dict) else {}
        updated = updates.get('updatedRange') or updated_data.get('range')
        info = self._range_columns_rows(updated)
        # A complete A:H single-row write is the normal Sheets API receipt.
        if info and info[0] == 'A' and info[2] == 'H' and info[1] == info[3] and info[1] >= 2:
            return info[1], False
        b.app.logger.warning('[INBOX APPEND RANGE] event=%s updated_range=%r; verifying receipt',
                             eid, str(updated or '')[:180])
        candidates = []
        if info and info[1] == info[3]:
            candidates.append(info[1])
        old_table = self._range_columns_rows(data.get('tableRange')) if isinstance(data, dict) else None
        if old_table:
            candidates.append(old_table[3] + 1)
        # Common case when the response contains no range at all: the next
        # row after our latest receipt. Verify first; gaps/duplicates or a
        # differently located logical table can make this guess wrong.
        candidates.append(max((item['row'] for item in self.index.values()), default=1) + 1)
        for number in dict.fromkeys(candidates):
            if self._confirm_receipt_row(eid, number, encoded):
                b.app.logger.info('[INBOX RECEIPT VERIFIED] event=%s row=%s', eid, number)
                return number, True
        # No usable row in response. Scan only ID/state columns to find a
        # committed receipt, then verify its actual row before acknowledging.
        self.refresh_needed = True
        self._refresh_progress = None
        self.refresh()
        item = self.index.get(eid)
        if item and self._confirm_receipt_row(eid, item['row'], encoded):
            b.app.logger.info('[INBOX RECEIPT RECOVERED] event=%s row=%s', eid, item['row'])
            return item['row'], True
        raise RuntimeError('Inbox append receipt not found in column A; verify inbox A:H layout before retry')

    def receive(self, event, command=False):
        b = self.bot
        payload = event.as_json_dict()
        payload.pop('replyToken', None)
        eid = b._line_event_id(event)
        if not eid:
            stable = [payload.get('source'), payload.get('message'), payload.get('timestamp')]
            eid = 'fallback-' + hashlib.sha256(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        # A previous uncertain write must be reconciled before any re-append.
        try:
            if self.refresh_needed:
                self.refresh()
        except Exception:
            self.uncertain_receipts.add(eid)
            raise
        if eid in self.index:
            self.uncertain_receipts.discard(eid)
            return eid, False
        encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        if len(encoded) > 45000:
            self.uncertain_receipts.add(eid)
            raise ValueError('Event exceeds safe inbox cell size; refusing to acknowledge')
        now = b._taipei_now_iso()
        values = [eid, now, 'COMMAND' if command else 'PENDING', encoded, '', now, '0', '{}']
        escaped = self.tab.replace("'", "''")
        url = (f'https://sheets.googleapis.com/v4/spreadsheets/{b.BOT_RECORD_SHEET_ID}/values/'
               + b.quote(f"'{escaped}'!A1:H", safe='')
               + ':append?valueInputOption=RAW&insertDataOption=INSERT_ROWS')
        # Local quota denial happened before an HTTP request (or Sheets
        # explicitly rejected it with HTTP 429). It needs retry, but not a
        # full scan of the existing inbox because no append was accepted.
        try:
            response = b._google_request('POST', url, headers=b._google_headers(),
                                         json={'majorDimension': 'ROWS', 'values': [values]},
                                         retry=False, timeout=15, operation='INBOX RECEIVE')
        except SheetsBusy:
            self.uncertain_receipts.add(eid)
            raise
        except Exception:
            self.uncertain_receipts.add(eid)
            self.refresh_needed = True
            self._refresh_progress = None
            raise
        try:
            # A successful HTTP request with malformed/missing JSON is also
            # ambiguous: use read-back instead of retrying the append blindly.
            try:
                data = response.json()
            except (TypeError, ValueError):
                data = {}
            row_number, verified = self._recover_append_response(eid, data, encoded)
            if not verified:
                self.index[eid] = {'row': row_number, 'status': values[2]}
            self.uncertain_receipts.discard(eid)
        except Exception:
            self.uncertain_receipts.add(eid)
            self.refresh_needed = True
            # Keep a partial index scan for the next retry; it cannot have been
            # changed by another receipt in this single-worker service.
            raise
        return eid, True

    def read(self, eid):
        item = self.index[eid]
        escaped = self.tab.replace("'", "''")
        rows = self.bot._sheet_values(self.bot.BOT_RECORD_SHEET_ID,
                                      f"'{escaped}'!A{item['row']}:H{item['row']}")
        if not rows or str(rows[0][0]) != eid:
            raise RuntimeError('Inbox rows changed; do not sort/delete inbox rows')
        return (list(rows[0]) + [''] * 8)[:8]

    def status_update(self, eid, row, status, detail, result, attempts):
        values = [status, row[3], detail[:2000], datetime.now(timezone.utc).isoformat(timespec='seconds'), str(attempts),
                  json.dumps(result, ensure_ascii=False, separators=(',', ':'))]
        return {'updateCells': {
            'start': {'sheetId': self.sheet_ids[self.tab], 'rowIndex': self.index[eid]['row'] - 1, 'columnIndex': 2},
            'rows': [{'values': [cell(v) for v in values]}], 'fields': 'userEnteredValue',
        }}

    def batch(self, requests):
        b = self.bot
        # This batch contains appendCells. Transport failure is ambiguous, so the
        # caller MUST read the completion marker before deciding to retry.
        return b._google_request('POST', f'https://sheets.googleapis.com/v4/spreadsheets/{b.BOT_RECORD_SHEET_ID}:batchUpdate',
                                 headers=b._google_headers(), json={'requests': requests},
                                 retry=False, timeout=20, operation='ATOMIC ORDER COMMIT')

    def reload_after_failed_commit(self):
        if not self._event_reload_complete:
            self.bot.order_event_store.load(resume=True)
            self._event_reload_complete = True
        self.bot.line_order_store.load(resume=True)
        self._event_reload_complete = False
        self.dirty = False

    def process(self, eid):
        b = self.bot
        row = self.read(eid)
        if row[2] in FINAL:
            self.index[eid]['status'] = row[2]
            return json.loads(row[7] or '{}')
        if row[2] == 'COMMITTING':
            # Sheets can still be processing after an HTTP timeout. Do not race
            # that in-flight batch with another append, including after restart.
            updated = datetime.fromisoformat(row[5])
            if (datetime.now(timezone.utc) - updated).total_seconds() < 300:
                raise RetryLater('Unknown commit outcome: wait five minutes before retry')
        # Reload only after a failed/unknown batch. Partial in-memory mutations
        # must never be mistaken for committed orders on the next attempt.
        if self.dirty:
            self.reload_after_failed_commit()
        attempts = int(row[6] or 0) + 1
        commit_started = False
        try:
            event = b.MessageEvent.new_from_json_dict(json.loads(row[3]))
            b._order_write_batch = []
            result = b._plan_reliable_order(event)
            writes = b._order_write_batch
            b._order_write_batch = None
            status = 'REVIEW' if result['kind'] == 'review' else 'DONE'
            requests = []
            for tab, values in writes:
                requests.append({'appendCells': {'sheetId': self.sheet_ids[tab],
                                 'rows': [{'values': [cell(v) for v in values]}],
                                 'fields': 'userEnteredValue'}})
            requests.append(self.status_update(eid, row, status, result.get('detail', ''), result, attempts))
            self.batch([self.status_update(eid, row, 'COMMITTING', '寫入中；結果不明時等待五分鐘再核對', {}, attempts)])
            self.index[eid]['status'] = 'COMMITTING'
            commit_started = True
            self.batch(requests)
            self.index[eid]['status'] = status
            return result
        except Exception as exc:
            b._order_write_batch = None
            self.dirty = True
            self.last_error = type(exc).__name__
            # The server might have committed but the HTTP response was lost.
            # Read that SAME row before any replay, never append again blindly.
            try:
                observed = self.read(eid)
                if observed[2] in FINAL:
                    self.index[eid]['status'] = observed[2]
                    self.reload_after_failed_commit()
                    return json.loads(observed[7] or '{}')
                if not commit_started:
                    self.batch([self.status_update(eid, row, 'ERROR', type(exc).__name__, {}, attempts)])
                    self.index[eid]['status'] = 'ERROR'
                # Never overwrite an unresolved COMMITTING marker: a late
                # successful batch may still replace it with DONE atomically.
            except Exception:
                self.refresh_needed = True
                self._refresh_progress = None
            raise

    def drain(self, limit=3, budget=25, refresh=False):
        if time.monotonic() < self.retry_not_before:
            return {}
        if refresh or self.refresh_needed:
            try:
                self.refresh()
            except SheetsBusy as exc:
                self.retry_not_before = time.monotonic() + exc.retry_after
                self.last_error = type(exc).__name__
                self.bot.app.logger.warning("[INBOX INDEX COOLDOWN] retry_after=%s", exc.retry_after)
                return {}
        self.last_run = self.bot._taipei_now_iso()
        started = time.monotonic()
        results = {}
        pending = sorted(((eid, item) for eid, item in self.index.items()
                          if item['status'] not in FINAL), key=lambda pair: pair[1]['row'])
        for eid, _ in pending[:limit]:
            if time.monotonic() - started >= budget:
                break
            try:
                results[eid] = self.process(eid)
            except SheetsBusy as exc:
                self.retry_not_before = time.monotonic() + exc.retry_after
                self.last_error = type(exc).__name__
                self.bot.app.logger.warning("[INBOX COOLDOWN] retry_after=%s event=%s", exc.retry_after, eid)
                break
            except RetryLater:
                break
            except Exception:
                self.bot.app.logger.exception('[INBOX PENDING] event=%s', eid)
                break  # Preserve receipt order; do not overtake a failed event.
        return results

    def review_action(self, eid, admin_id, retry=False):
        self.refresh()
        if eid not in self.index:
            raise ValueError('找不到事件 ID')
        row = self.read(eid)
        if row[2] != 'REVIEW':
            raise ValueError('僅能對待人工確認的事件操作')
        status = 'PENDING' if retry else 'RESOLVED'
        result = json.loads(row[7] or '{}')
        result['reviewed_by'] = admin_id
        detail = '管理員要求重新解析原始事件' if retry else '管理員已人工核對並處理；此操作不會新增訂單'
        self.batch([self.status_update(eid, row, status, detail, result, int(row[6] or 0))])
        self.index[eid]['status'] = status

    def report(self):
        counts = {}
        for item in self.index.values():
            counts[item['status']] = counts.get(item['status'], 0) + 1
        return {'version': 'reliable-inbox-v1.2-receipt-recovery', 'counts': counts,
                'index_refresh_pending': self.refresh_needed,
                'uncertain_receipts': len(self.uncertain_receipts),
                'pending': sum(v for k, v in counts.items() if k not in FINAL),
                'last_replay': self.last_run, 'last_error_type': self.last_error,
                'review_event_ids': [eid for eid, item in self.index.items() if item['status'] == 'REVIEW'][:20]}
