"""Morning sheets: yesterday's summary and a short drill, built once and sent to the reader once."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from pypdf import PdfReader

from .daily_summary import study_day, summary_zone
from .sheet_pdf import render_sheet, sheet_filename
from .store import encode, now

PROBE_INTERVAL = timedelta(minutes=5)


def backoff(attempts):
    # 15 min, 30 min, 1 h, 2 h, then every 4 h until the sheet goes stale.
    return min(timedelta(hours=4), timedelta(minutes=15)*2**max(0, attempts-1))


class MorningSheets:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.render_lock = threading.Lock()
        self.probe_after = None

    def row(self, identifier):
        return self.store.one('''SELECT s.*,d.study_date,d.timezone,d.markdown,d.sources,d.note_count
            FROM morning_sheets s JOIN daily_summaries d ON d.id=s.summary_id WHERE s.id=?''', (identifier,))

    def public(self, summary_id):
        row = self.store.one('SELECT * FROM morning_sheets WHERE summary_id=?', (summary_id,))
        if row is not None:
            row['drill'] = json.loads(row['drill'])
        return row

    @staticmethod
    def stale(day, zone, instant=None):
        """Automatic delivery ends once the day after the study date is over in the summary's time zone."""
        deadline = datetime.combine(study_day(day)+timedelta(days=2), time.min, summary_zone(zone))
        return (instant or datetime.now(timezone.utc)) >= deadline

    def claim(self, summary_id, manual=False):
        config = self.service.settings()
        with self.store.transaction():
            summary = self.store.one('SELECT study_date,timezone,status FROM daily_summaries WHERE id=?', (summary_id,))
            if not summary or summary['status'] != 'ready' or self.store.one('SELECT id FROM morning_sheets WHERE summary_id=?', (summary_id,)):
                return None
            if not manual and (not config['morning_sheet_enabled'] or self.stale(summary['study_date'], summary['timezone'])):
                return None
            return self.store.execute('''INSERT INTO morning_sheets(summary_id,drill_status,focus,created_at,updated_at)
                VALUES(?,'building',?,?,?)''', (summary_id, config['morning_sheet_focus'], now(), now()))

    def build(self, identifier):
        """Generate the drill once; a failure leaves a summary-only sheet."""
        row = self.row(identifier)
        if not row or row['drill_status'] != 'building':
            return {}
        try:
            items = self.service.model.drill(row['study_date'], json.loads(row['sources']), row['markdown'], row['focus'])
            self.store.execute("UPDATE morning_sheets SET drill=?,drill_status='ready',model=?,updated_at=? WHERE id=? AND drill_status='building'",
                               (encode(items), self.service.settings()['model_name'], now(), identifier))
            return {'sheet_id': identifier, 'sheet': f'晨间练习已生成，共 {len(items)} 道题'}
        except Exception as error:
            self.store.execute("UPDATE morning_sheets SET drill_status='error',drill_error=?,updated_at=? WHERE id=? AND drill_status='building'",
                               (self.service.safe_error(error), now(), identifier))
            self.store.event('morning_sheet', f"{row['study_date']} 的练习题未能生成，晨间练习只包含总结")
            return {'sheet_id': identifier, 'sheet': '练习题未能生成，晨间练习只包含总结'}

    def attach(self, summary_id):
        # Runs in the summary's model job after the summary is saved; nothing here can undo it.
        try:
            identifier = self.claim(summary_id)
            return self.build(identifier) if identifier else {}
        except Exception as error:
            self.store.event('error', '晨间练习创建失败：'+self.service.safe_error(error))
            return {}

    def create(self, summary_id, manual=False):
        identifier = self.claim(summary_id, manual)
        if identifier is None:
            existing = self.store.one('SELECT id FROM morning_sheets WHERE summary_id=?', (summary_id,))
            if not existing:
                return {'message': '晨间练习已关闭、已过期或总结不可用，已跳过'}
            identifier, result = existing['id'], {'message': '这一天已有晨间练习', 'sheet_id': existing['id']}
        else:
            result = dict(self.build(identifier), message=self.build_message(identifier))
        if manual:
            self.service.enqueue('morning_sheet', dict(id=identifier, manual=True))
        return result

    def build_message(self, identifier):
        row = self.row(identifier)
        return '晨间练习已生成，正在排队发送' if row['drill_status'] == 'ready' else '练习题未能生成，将只发送总结'

    def key(self, row):
        return hashlib.sha256(encode([row['id'], row['study_date'], row['timezone'], row['markdown'], row['drill'], row['drill_status']]).encode()).hexdigest()[:32]

    def pdf(self, identifier):
        """Render once and reuse the file, so downloads and the reader get the same bytes."""
        row = self.row(identifier)
        if not row:
            raise FileNotFoundError('晨间练习不存在')
        if row['drill_status'] == 'building':
            raise ValueError('练习题仍在生成，请稍后再试')
        path = self.service.data/'morning-sheets'/f"{identifier}-{row['study_date']}.pdf"
        with self.render_lock:
            if not path.is_file():
                data = render_sheet(row['study_date'], row['timezone'], row['note_count'], row['markdown'],
                                    dict(items=json.loads(row['drill'])), self.key(row))
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                temporary = path.with_suffix('.part')
                temporary.write_bytes(data)
                temporary.replace(path)
        return path

    def check_folder(self):
        folder = self.service.settings()['morning_sheet_folder']
        if not folder or not self.service.in_scope(folder):
            raise ValueError('请先在设置中填写晨间练习的设备目录，并确保它位于同步范围内')
        return folder

    def validate_send(self, row):
        if row['delivery'] == 'delivered':
            raise ValueError('这份晨间练习已送达阅读器，不会重复发送')
        if row['drill_status'] == 'building':
            raise ValueError('练习题仍在生成，请稍后再发送')
        self.check_folder()

    def validate_create(self, summary_id):
        summary = self.store.one('SELECT status FROM daily_summaries WHERE id=?', (summary_id,))
        if not summary:
            raise FileNotFoundError('总结不存在')
        if summary['status'] != 'ready':
            raise ValueError('只有包含笔记且已生成的总结可以制作晨间练习')
        if self.store.one('SELECT id FROM morning_sheets WHERE summary_id=?', (summary_id,)):
            raise ValueError('这一天已有晨间练习')
        self.check_folder()

    def tick(self, instant=None):
        instant = instant or datetime.now(timezone.utc)
        config = self.service.settings()
        if config['morning_sheet_enabled']:
            zone = config['daily_summary_timezone']
            day = (instant.astimezone(summary_zone(zone)).date()-timedelta(days=1)).isoformat()
            # Sheets switched on after yesterday's summary was saved still get this morning's sheet.
            missing = self.store.one('''SELECT id FROM daily_summaries WHERE study_date=? AND timezone=? AND status='ready'
                AND id NOT IN (SELECT summary_id FROM morning_sheets)''', (day, zone))
            if missing:
                self.service.enqueue('morning_sheet_build', dict(summary_id=missing['id']))
        for row in self.store.query('''SELECT s.id,s.delivery,s.next_attempt_at,d.study_date,d.timezone FROM morning_sheets s
                JOIN daily_summaries d ON d.id=s.summary_id WHERE s.delivery IN ('waiting','sending') AND s.drill_status!='building' ORDER BY s.id'''):
            if self.service.queued('morning_sheet', row['id']):
                continue
            if self.stale(row['study_date'], row['timezone'], instant):
                self.expire(row)
                continue
            if not config['morning_sheet_enabled'] or (row['next_attempt_at'] and instant < datetime.fromisoformat(row['next_attempt_at'])):
                continue
            if self.service.online is not True and not self.reachable(instant):
                continue
            self.service.enqueue('morning_sheet', dict(id=row['id']))

    def reachable(self, instant):
        """Probe the sleeping reader cheaply instead of queueing jobs that fail and fill the job list."""
        if self.probe_after and instant < self.probe_after:
            return False
        self.probe_after = instant+PROBE_INTERVAL
        try:
            self.service.online = bool(self.service.device.probe()['online'])
        except Exception:
            self.service.online = False
        return self.service.online

    def expire(self, row):
        with self.store.transaction():
            current = self.store.one('SELECT delivery FROM morning_sheets WHERE id=?', (row['id'],))
            if current['delivery'] not in ('waiting', 'sending'):
                return
            self.store.execute("UPDATE morning_sheets SET delivery='stale',updated_at=? WHERE id=?", (now(), row['id']))
        self.store.event('morning_sheet', f"{row['study_date']} 的晨间练习未能在次日送达，已停止自动发送；仍可在笔记回顾中手动发送")

    def deliver(self, id, manual=False, job=None):
        row = self.row(id)
        if not row:
            raise ValueError('晨间练习不存在')
        if row['delivery'] == 'delivered':
            return {'message': '这份晨间练习已送达阅读器，不会重复发送'}
        if row['drill_status'] == 'building':
            return {'message': '练习题仍在生成，稍后发送'}
        if not manual:
            if not self.service.settings()['morning_sheet_enabled'] or row['delivery'] not in ('waiting', 'sending'):
                return {'message': '晨间练习自动发送已关闭或需要手动处理，已跳过'}
            if self.stale(row['study_date'], row['timezone']):
                self.expire(row)
                return {'message': f"{row['study_date']} 的晨间练习已过期，未自动发送"}
        self.store.execute('UPDATE morning_sheets SET attempts=attempts+1,updated_at=? WHERE id=?', (now(), id))
        try:
            return self.send(self.row(id), job)
        except Exception as error:
            retry = datetime.now(timezone.utc)+backoff(row['attempts']+1)
            self.store.execute('UPDATE morning_sheets SET error=?,next_attempt_at=?,updated_at=? WHERE id=?',
                               (self.service.safe_error(error), retry.isoformat(timespec='seconds'), now(), id))
            raise

    def send(self, row, job=None):
        folder = self.check_folder()
        built = self.pdf(row['id'])
        target = folder+'/'+sheet_filename(row['study_date'])
        if job:
            self.store.update_job(job, message='连接 DPT，发送晨间练习')
        with self.service.device.lock:
            try:
                device = self.service.device.connect()
            except Exception:
                self.service.online = False
                raise
            self.service.online = True
            # An earlier attempt may have reached the reader before it failed or the service restarted.
            for remote in dict.fromkeys(path for path in (row['remote_path'], target) if path):
                info = self.service.device.document_info(device, remote)
                if info:
                    return self.adopt(row, device, info, built)
            # Recorded before any byte is sent, so every later attempt checks this path first.
            self.store.execute("UPDATE morning_sheets SET delivery='sending',remote_path=?,error='',updated_at=? WHERE id=?",
                               (target, now(), row['id']))
            staged = self.service.data/'uploads'/os.urandom(8).hex()/Path(target).name
            staged.parent.mkdir(parents=True, mode=0o700)
            shutil.copyfile(built, staged)
            # upload() deletes the staged copy; the built sheet stays for downloads and matching.
            result = self.service.upload(staged, folder, job, exclusive=True)
        return self.delivered(row, target, result['document_id'])

    def adopt(self, row, device, info, built):
        """A file already at the sheet's path is never overwritten or duplicated; it is matched or reported."""
        with tempfile.TemporaryDirectory(prefix='dpt-sheet-') as work:
            copy = self.service.device.download(device, info, Path(work)/'reader.pdf')
            if self.matches(row, copy, built):
                return self.delivered(row, info['entry_path'], self.service.upsert_document(info))
        message = f"阅读器的 {info['entry_path']} 已有同名文件，无法确认是这份晨间练习；为避免重复发送已暂停，请在设备上改名或删除后再手动发送"
        self.store.execute("UPDATE morning_sheets SET delivery='conflict',remote_path=?,updated_at=? WHERE id=?",
                           (info['entry_path'], now(), row['id']))
        raise ValueError(message)

    def matches(self, row, candidate, built):
        # Handwriting changes the bytes; the first PDF /ID entry is meant to survive later saves.
        if Path(candidate).read_bytes() == Path(built).read_bytes():
            return True
        try:
            value = PdfReader(candidate).trailer['/ID'][0]
            return bytes(getattr(value, 'original_bytes', value)) == bytes.fromhex(self.key(row))
        except Exception:
            return False

    def delivered(self, row, remote, document):
        self.store.execute('''UPDATE morning_sheets SET delivery='delivered',remote_path=?,document_id=?,delivered_at=?,
            error='',next_attempt_at=NULL,updated_at=? WHERE id=?''', (remote, document, now(), now(), row['id']))
        self.store.event('morning_sheet', f"{row['study_date']} 的晨间练习已发送到 {remote}")
        return {'message': f'晨间练习已发送到 {remote}，设备回读校验通过', 'document_id': document}
