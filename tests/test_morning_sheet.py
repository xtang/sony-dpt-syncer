from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject

from app import sheet_pdf
from app.device import DeviceClient, DeviceError
from app.llm import ModelClient, ModelError, parse_drill
from app.morning_sheet import backoff
from app.pdf_notes import extract_annotations
from app.service import Service
from app.sheet_pdf import glyphless_font, render_sheet, sheet_filename
from app.store import Store
from dptrp1.dptrp1 import ResolveObjectFailed

ITEMS = [dict(kind='choice', question='「肩」の読み方として正しいものはどれですか。', options=['かた', 'せ', 'こし', 'はら'], answer='A',
              explanation='「肩」读作かた，指肩膀。', sources=[1]),
         dict(kind='choice', question='为什么指数退避还要加入随机抖动？', options=['让请求更快', '错开同时失败的客户端的重试时间'], answer='B',
              explanation='抖动把重试分散开。', sources=[2]),
         dict(kind='write', question='「腰」「腹」の読み方をひらがなで書いてください。', options=[], answer='こし・はら', explanation='', sources=[])]
HAS_FONT = any(Path(regular).is_file() for regular, _, _ in sheet_pdf.FONT_CANDIDATES)
FOLDER = 'Document/晨间练习'


def fake_render(day, zone, count, markdown, drill, key):
    return b'%PDF-1.4\n% fake sheet '+key.encode()+json.dumps(drill, ensure_ascii=False).encode()


class FakeReader:
    """Files by exact path, as an exclusive upload leaves them."""
    def __init__(self):
        self.files, self.uploads = {}, []
        self.fail_after_upload = False

    def document_info(self, device, path):
        return dict(entry_path=path, entry_id='id-'+path, entry_type='document', total_page=1) if path in self.files else None

    def download(self, device, metadata, destination):
        Path(destination).write_bytes(self.files[metadata['entry_path']])
        return destination

    def upload(self, path, folder, job=None, exclusive=False):
        remote = folder+'/'+Path(path).name
        if not exclusive or remote in self.files:
            raise AssertionError('a sheet upload must be exclusive and never land on an existing file')
        self.files[remote] = Path(path).read_bytes()
        self.uploads.append(remote)
        Path(path).unlink()
        if self.fail_after_upload:
            raise RuntimeError('文件已上传，但回读校验失败：读取超时')
        return {'message': 'ok', 'document_id': 'f'*24}


class SheetCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.reader = FakeReader()
        self.render = patch('app.morning_sheet.render_sheet', side_effect=fake_render)
        self.render.start()
        self.addCleanup(self.render.stop)
        self.service = self.make_service()
        self.service.save_settings({'sync_folders': ['Document'], 'model_name': 'test-model', 'daily_summary_timezone': 'UTC'})
        self.store = self.service.store
        self.day = (datetime.now(timezone.utc).date()-timedelta(days=1)).isoformat()
        self.doc = self.service.upsert_document(dict(entry_path='Document/study.pdf', entry_id='demo', total_page=1))
        self.snapshot = self.store.execute('INSERT INTO snapshots(document_id,sha256,pdf_path,captured_at) VALUES(?,?,?,?)',
                                          (self.doc, 'hash', 'unused.pdf', '2020-04-01T00:00:00Z'))

    def tearDown(self):
        self.service.stop_event.set()
        self.temp.cleanup()

    def make_service(self):
        service = Service(self.root/'data', self.root/'auth')
        service.model.summarize_day = Mock(return_value='## 学习概览\n\n复习了「肩」的读音。来源 #1。')
        service.model.drill = Mock(return_value=ITEMS)
        service.device.connect = Mock(return_value=object())
        service.device.document_info = self.reader.document_info
        service.device.download = self.reader.download
        service.device.probe = Mock(return_value={'online': False})
        service.upload = Mock(side_effect=self.reader.upload)
        return service

    def note(self, day=None, **answer):
        n = self.store.one('SELECT COUNT(*) AS n FROM notes')['n']+1
        return self.store.execute('''INSERT INTO notes(document_id,page,group_key,content_hash,annotation_ids,
            snapshot_id,title,transcript,question,device_modified,time_trusted,first_seen,last_seen)
            VALUES(?,1,?,?,'[]',?,'身体部位','8: 3 背','核对第8题',?,1,?,?)''',
            (self.doc, str(n), str(n), self.snapshot, (day or self.day)+'T02:00:00Z', '2020-04-01T00:00:00Z', '2020-04-01T00:00:00Z'))

    def enable(self, **values):
        self.service.save_settings(dict(dict(morning_sheet_enabled=True, morning_sheet_folder=FOLDER), **values))

    def ready_sheet(self):
        self.note()
        self.enable()
        result = self.service.daily.generate(self.day, 'UTC')
        self.assertIn('sheet_id', result)
        return result['sheet_id']

    def sheet(self, identifier):
        return self.service.sheets.row(identifier)

    def target(self):
        return FOLDER+'/'+sheet_filename(self.day)


class SheetSettingsTests(SheetCase):
    def test_defaults_are_off_and_values_are_validated_like_the_upload_folder(self):
        settings = self.service.settings()
        self.assertEqual((settings['morning_sheet_enabled'], settings['morning_sheet_folder'], settings['morning_sheet_focus']), (False, '', ''))
        for values in [{'morning_sheet_enabled': 1}, {'morning_sheet_enabled': True}, {'morning_sheet_folder': 'Document/../私人'},
                       {'morning_sheet_folder': 'Other/sheets'}, {'morning_sheet_folder': 'Document/a.pdf'}, {'morning_sheet_folder': 3},
                       {'morning_sheet_focus': 'x'*301}, {'morning_sheet_focus': ['x']}]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.service.save_settings(values)
        self.service.save_settings({'sync_folders': ['Document/学习']})
        with self.assertRaisesRegex(ValueError, '同步文件夹内'):
            self.service.save_settings({'morning_sheet_folder': 'Document/工作'})
        self.service.save_settings({'morning_sheet_enabled': True, 'morning_sheet_folder': 'Document/学习/晨间', 'morning_sheet_focus': '  多练易混概念  '})
        self.assertEqual(self.service.settings()['morning_sheet_focus'], '多练易混概念')
        # The whole settings form is saved at once; unrelated saves keep working.
        self.service.save_settings({'auto_sync': False, 'morning_sheet_folder': 'Document/学习/晨间', 'morning_sheet_enabled': True})
        # Like the upload folder, a scope change moves the sheet folder back inside the scope.
        self.service.save_settings({'sync_folders': ['Document/其他']})
        self.assertEqual(self.service.settings()['morning_sheet_folder'], 'Document/其他')
        self.assertTrue(self.service.settings()['morning_sheet_enabled'])
        restarted = Service(self.service.data, self.root/'auth')
        self.assertEqual(restarted.settings()['morning_sheet_focus'], '多练易混概念')
        self.service.save_settings({'morning_sheet_enabled': False, 'morning_sheet_folder': ''})


class SheetGenerationTests(SheetCase):
    def test_ready_summary_builds_the_drill_in_the_same_job_once(self):
        self.enable(morning_sheet_focus='重点练读音')
        self.note()
        result = self.service.daily.generate(self.day, 'UTC')
        sheet = self.sheet(result['sheet_id'])
        self.assertEqual((sheet['drill_status'], sheet['delivery']), ('ready', 'waiting'))
        self.assertEqual(json.loads(sheet['drill']), ITEMS)
        day, sources, markdown, focus = self.service.model.drill.call_args.args
        self.assertEqual((day, focus, sources[0]['transcript']), (self.day, '重点练读音', '8: 3 背'))
        self.assertIn('学习概览', markdown)
        self.service.daily.generate(self.day, 'UTC')
        self.service.sheets.build(sheet['id'])
        self.service.sheets.create(sheet['summary_id'])
        self.service.model.drill.assert_called_once()
        self.assertEqual(len(self.store.query('SELECT id FROM morning_sheets')), 1)
        exported = self.service.export()['daily_summaries'][0]['sheet']
        self.assertEqual((exported['id'], exported['drill'][0]['answer']), (sheet['id'], 'A'))

    def test_no_sheet_on_empty_days_when_disabled_or_for_old_days(self):
        self.note()
        old = (datetime.now(timezone.utc).date()-timedelta(days=5)).isoformat()
        self.note(old)
        self.service.daily.generate(self.day, 'UTC')  # Sheets are off by default.
        self.assertEqual(self.service.daily.record(self.day, 'UTC')['status'], 'ready')
        self.enable()
        empty = (datetime.now(timezone.utc).date()-timedelta(days=3)).isoformat()
        self.service.daily.generate(empty, 'UTC')
        self.assertEqual(self.service.daily.record(empty, 'UTC')['status'], 'empty')
        result = self.service.daily.generate(old, 'UTC')
        self.assertEqual(self.service.daily.record(old, 'UTC')['status'], 'ready')
        self.assertNotIn('sheet_id', result)
        self.service.model.drill.assert_not_called()
        self.assertEqual(self.store.query('SELECT id FROM morning_sheets'), [])

    def test_drill_failure_keeps_the_summary_and_sends_the_summary_alone(self):
        self.service.model.drill.side_effect = ModelError('模型未返回可用的练习题，请稍后重试')
        identifier = self.ready_sheet()
        self.assertEqual(self.service.daily.record(self.day, 'UTC')['status'], 'ready')
        sheet = self.sheet(identifier)
        self.assertEqual((sheet['drill_status'], sheet['delivery']), ('error', 'waiting'))
        self.assertIn('练习题', sheet['drill_error'])
        self.service.sheets.deliver(identifier)
        self.assertEqual(self.sheet(identifier)['delivery'], 'delivered')
        self.assertIn(b'"items": []', self.reader.files[self.target()])

    def test_unexpected_sheet_error_never_rolls_back_the_summary(self):
        self.enable()
        self.note()
        with patch.object(self.service.sheets, 'claim', side_effect=RuntimeError('database is locked')):
            result = self.service.daily.generate(self.day, 'UTC')
        self.assertEqual(self.service.daily.record(self.day, 'UTC')['status'], 'ready')
        self.assertNotIn('sheet_id', result)

    def test_restart_during_the_drill_leaves_a_summary_only_sheet(self):
        identifier = self.ready_sheet()
        self.store.execute("UPDATE morning_sheets SET drill_status='building',drill='[]'")
        self.assertIn('仍在生成', self.service.sheets.deliver(identifier)['message'])
        Store(self.store.path)
        self.assertEqual(self.sheet(identifier)['drill_status'], 'error')
        self.assertIn('只包含总结', self.sheet(identifier)['drill_error'])
        self.service.sheets.build(identifier)
        self.service.model.drill.assert_called_once()

    def test_scheduler_builds_a_missing_sheet_for_yesterday_once_enabled(self):
        self.note()
        summary = self.service.daily.generate(self.day, 'UTC')['summary_id']
        self.service.sheets.tick()
        self.assertTrue(self.service.model_tasks.empty())
        self.enable()
        self.service.sheets.tick()
        self.service.sheets.tick()
        self.assertEqual(self.service.model_tasks.qsize(), 1)
        _, kind, argument, key = self.service.model_tasks.get_nowait()
        self.assertEqual((kind, argument), ('morning_sheet_build', {'summary_id': summary}))
        self.service.pending.discard(key)
        self.service.sheets.create(**argument)
        self.service.sheets.tick()
        self.assertTrue(self.service.model_tasks.empty())


class SheetDeliveryTests(SheetCase):
    def test_delivery_uploads_a_staged_copy_once_and_keeps_the_built_sheet(self):
        identifier = self.ready_sheet()
        result = self.service.sheets.deliver(identifier)
        self.assertIn('已发送', result['message'])
        self.assertEqual(self.reader.uploads, [self.target()])
        staged, folder, _ = self.service.upload.call_args.args
        self.assertEqual((folder, self.service.upload.call_args.kwargs), (FOLDER, {'exclusive': True}))
        self.assertEqual(Path(staged).parent.parent, self.service.data/'uploads')
        built = self.service.sheets.pdf(identifier)
        self.assertEqual(built.read_bytes(), self.reader.files[self.target()])
        sheet = self.sheet(identifier)
        self.assertEqual((sheet['delivery'], sheet['remote_path'], sheet['document_id']), ('delivered', self.target(), 'f'*24))
        self.assertIn(self.day, built.name)
        for manual in (False, True):
            self.assertIn('不会重复发送', self.service.sheets.deliver(identifier, manual=manual)['message'])
        self.assertEqual(self.reader.uploads, [self.target()])
        self.assertEqual(len(self.store.query("SELECT id FROM events WHERE kind='morning_sheet'")), 1)

    def test_failure_after_upload_and_restart_never_send_a_second_copy(self):
        identifier = self.ready_sheet()
        self.reader.fail_after_upload = True
        with self.assertRaisesRegex(RuntimeError, '回读校验失败'):
            self.service.sheets.deliver(identifier)
        sheet = self.sheet(identifier)
        self.assertEqual((sheet['delivery'], sheet['remote_path']), ('sending', self.target()))
        self.assertIn('回读', sheet['error'])
        self.assertGreater(datetime.fromisoformat(sheet['next_attempt_at']), datetime.now(timezone.utc)+timedelta(minutes=14))
        self.reader.fail_after_upload = False
        # A restart keeps the in-doubt state; the next attempt finds the copy instead of uploading again.
        restarted = self.make_service()
        self.assertEqual(restarted.sheets.row(identifier)['delivery'], 'sending')
        restarted.sheets.deliver(identifier, manual=True)
        self.assertEqual(restarted.sheets.row(identifier)['delivery'], 'delivered')
        self.assertEqual(self.reader.uploads, [self.target()])
        self.assertEqual(restarted.store.document_at(self.target())['device_entry_id'], 'id-'+self.target())

    def test_claim_without_upload_sends_once_and_old_path_is_checked_first(self):
        identifier = self.ready_sheet()
        old = 'Document/旧目录/'+sheet_filename(self.day)
        self.store.execute("UPDATE morning_sheets SET delivery='sending',remote_path=? WHERE id=?", (old, identifier))
        self.service.sheets.deliver(identifier)
        self.assertEqual(self.reader.uploads, [self.target()])
        # An in-doubt copy at an earlier folder is adopted rather than sent again to the new folder.
        self.store.execute("UPDATE morning_sheets SET delivery='sending',remote_path=? WHERE id=?", (old, identifier))
        self.reader.files[old] = self.reader.files.pop(self.target())
        self.service.sheets.deliver(identifier, manual=True)
        self.assertEqual((self.sheet(identifier)['delivery'], self.sheet(identifier)['remote_path']), ('delivered', old))
        self.assertEqual(len(self.reader.uploads), 1)

    def test_foreign_file_at_the_path_is_a_conflict_until_the_user_clears_it(self):
        identifier = self.ready_sheet()
        foreign = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=594, height=792)
        writer.write(foreign)
        self.reader.files[self.target()] = foreign.getvalue()
        with self.assertRaisesRegex(ValueError, '同名文件'):
            self.service.sheets.deliver(identifier)
        self.assertEqual(self.sheet(identifier)['delivery'], 'conflict')
        self.assertEqual(self.reader.uploads, [])
        self.service.device.probe.return_value = {'online': True}
        self.service.sheets.tick()
        self.assertTrue(self.service.tasks.empty(), 'conflicts wait for the user')
        del self.reader.files[self.target()]
        self.service.sheets.deliver(identifier, manual=True)
        self.assertEqual(self.reader.uploads, [self.target()])

    @unittest.skipUnless(HAS_FONT, 'needs a CJK font')
    def test_annotated_copy_on_the_reader_is_recognised_by_its_pdf_id(self):
        self.render.stop()
        identifier = self.ready_sheet()
        built = self.service.sheets.pdf(identifier)
        annotated = self.root/'annotated.pdf'
        writer = PdfWriter(built, incremental=True)
        ink = DictionaryObject({NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Ink'),
                                NameObject('/Rect'): ArrayObject([FloatObject(v) for v in (100, 600, 140, 620)]),
                                NameObject('/InkList'): ArrayObject([ArrayObject([FloatObject(v) for v in (100, 600, 140, 620)])])})
        writer.pages[1][NameObject('/Annots')] = ArrayObject([writer._add_object(ink)])
        writer.write(annotated)
        self.assertNotEqual(annotated.read_bytes(), built.read_bytes())
        self.reader.files[self.target()] = annotated.read_bytes()
        self.service.sheets.deliver(identifier)
        self.assertEqual(self.sheet(identifier)['delivery'], 'delivered')
        self.assertEqual(self.reader.uploads, [])
        self.render.start()

    def test_offline_reader_records_the_error_and_backs_off(self):
        identifier = self.ready_sheet()
        self.service.online = True
        self.service.device.connect.side_effect = DeviceError('连接或配对失败')
        with self.assertRaises(DeviceError):
            self.service.sheets.deliver(identifier)
        self.assertIs(self.service.online, False)
        sheet = self.sheet(identifier)
        self.assertEqual((sheet['delivery'], sheet['attempts'], sheet['remote_path']), ('waiting', 1, ''))
        self.assertEqual([backoff(n) for n in (1, 2, 3, 4, 5, 9)], [timedelta(minutes=m) for m in (15, 30, 60, 120, 240, 240)])

    def test_folder_outside_scope_is_refused_before_contacting_the_reader(self):
        identifier = self.ready_sheet()
        self.service.config['morning_sheet_folder'] = 'Document/外面'
        self.service.config['sync_folders'] = ['Document/学习']
        with self.assertRaisesRegex(ValueError, '同步范围'):
            self.service.sheets.deliver(identifier, manual=True)
        self.service.device.connect.assert_not_called()

    def test_scheduler_probes_instead_of_queueing_backs_off_and_expires(self):
        identifier = self.ready_sheet()
        self.service.online = None
        start = datetime.now(timezone.utc)
        jobs = lambda: self.store.query("SELECT * FROM jobs WHERE kind='morning_sheet'")
        self.service.sheets.tick(start)
        self.service.sheets.tick(start+timedelta(minutes=2))
        self.assertEqual(jobs(), [], 'a sleeping reader creates no jobs')
        self.assertEqual(self.service.device.probe.call_count, 1, 'probes are spaced out')
        self.assertIs(self.service.online, False)
        self.service.device.probe.return_value = {'online': True}
        self.service.sheets.tick(start+timedelta(minutes=6))
        self.service.sheets.tick(start+timedelta(minutes=6))
        self.assertEqual(self.service.tasks.qsize(), 1)
        job, kind, argument, key = self.service.tasks.get_nowait()
        self.assertEqual((kind, argument), ('morning_sheet', {'id': identifier}))
        # The queued job is not expired underneath its worker.
        self.service.sheets.tick(start+timedelta(days=3))
        self.assertEqual(self.sheet(identifier)['delivery'], 'waiting')
        self.service.pending.discard(key)
        self.service.device.connect.side_effect = DeviceError('asleep')
        with self.assertRaises(DeviceError):
            self.service.sheets.deliver(**argument)
        self.service.device.connect.side_effect = None
        retry = datetime.fromisoformat(self.sheet(identifier)['next_attempt_at'])
        probes = self.service.device.probe.call_count
        self.service.sheets.tick(retry-timedelta(minutes=1))
        self.assertTrue(self.service.tasks.empty())
        self.assertEqual(self.service.device.probe.call_count, probes, 'backoff comes before probing')
        self.service.online = True
        self.service.sheets.tick(retry)
        self.assertEqual(self.service.device.probe.call_count, probes, 'an online reader is not probed')
        self.assertEqual(self.service.tasks.qsize(), 1)
        _, _, _, key = self.service.tasks.get_nowait()
        self.service.pending.discard(key)
        self.service.save_settings({'morning_sheet_enabled': False})
        self.service.sheets.tick(retry)
        self.assertTrue(self.service.tasks.empty())
        self.assertIn('已关闭', self.service.sheets.deliver(identifier)['message'])
        self.enable()
        deadline = datetime.combine(datetime.fromisoformat(self.day).date()+timedelta(days=2), time.min, timezone.utc)
        self.service.sheets.tick(deadline-timedelta(seconds=1))
        _, _, _, key = self.service.tasks.get_nowait()
        self.service.pending.discard(key)
        self.service.sheets.tick(deadline)
        self.service.sheets.tick(deadline+timedelta(hours=1))
        self.assertEqual(self.sheet(identifier)['delivery'], 'stale')
        self.assertTrue(self.service.tasks.empty())
        self.assertEqual(len(self.store.query("SELECT id FROM events WHERE message LIKE '%未能在次日送达%'")), 1)
        self.assertIn('需要手动', self.service.sheets.deliver(identifier)['message'])
        self.assertEqual(self.reader.uploads, [])
        # A stale sheet can still be sent by hand, once.
        self.service.sheets.deliver(identifier, manual=True)
        self.service.sheets.deliver(identifier, manual=True)
        self.assertEqual(self.reader.uploads, [self.target()])

    def test_exclusive_device_upload_never_renames_into_a_second_copy(self):
        device = Mock()
        client = DeviceClient(lambda: {'device_address': '192.0.2.1'}, self.root/'auth')
        client.connect = Mock(return_value=device)
        device.list_document_info.return_value = dict(entry_path=FOLDER+'/a.pdf')
        with self.assertRaisesRegex(DeviceError, '同名'):
            client.upload(self.root/'a.pdf', FOLDER, exclusive=True)
        device.upload_file.assert_not_called()
        device.list_document_info.side_effect = [ResolveObjectFailed('missing'), dict(entry_path=FOLDER+'/a.pdf')]
        client.upload(self.root/'a.pdf', FOLDER, exclusive=True)
        self.assertEqual(device.upload_file.call_args.args[1], FOLDER+'/a.pdf')
        device.list_document_info.side_effect = ResolveObjectFailed('missing')
        self.assertIsNone(client.document_info(device, FOLDER+'/b.pdf'))


class DrillParsingTests(unittest.TestCase):
    WELL_FORMED = '''Q: 「肩」の読み方はどれですか。
A) かた
B) せ
C) こし
ANSWER: A
WHY: 「肩」读作かた。
SOURCE: #1, #99

Q: 写出「腰」的读音。
ANSWER: こし
WHY: 身体部位。
SOURCE: #2'''

    def test_well_formed_drill(self):
        items = parse_drill(self.WELL_FORMED, [1, 2])
        self.assertEqual(items[0], dict(kind='choice', question='「肩」の読み方はどれですか。', options=['かた', 'せ', 'こし'],
                                        answer='A', explanation='「肩」读作かた。', sources=[1]))
        self.assertEqual((items[1]['kind'], items[1]['answer'], items[1]['options'], items[1]['sources']), ('write', 'こし', [], [2]))

    def test_tolerates_local_model_variations(self):
        text = '''<think>先想想出什么题。</think>
好的，下面是练习：
---
**Q1:** 下列哪个读作「せ」？
（Ａ）肩
（Ｂ）背
ANSWER：ｂ
**WHY:** 背读作せ。

1. Q2. 哪个选项正确？
a. 甲
b. 乙
c. 丙
答案：选 C

Q3：
A：明日、暇？　B：うん。
この会話の「暇」の読み方は？
A) ひま
B) いとま
ANSWER: ひま
解析：日常会话中读ひま，
  不读いとま。
```'''
        items = parse_drill(text, [])
        self.assertEqual(len(items), 3)
        self.assertEqual((items[0]['question'], items[0]['options'], items[0]['answer'], items[0]['explanation']),
                         ('下列哪个读作「せ」？', ['肩', '背'], 'B', '背读作せ。'))
        self.assertEqual((items[1]['options'], items[1]['answer']), (['甲', '乙', '丙'], 'C'))
        self.assertIn('A：明日、暇？', items[2]['question'], 'dialogue lines stay in the stem')
        self.assertEqual((items[2]['options'], items[2]['answer'], items[2]['explanation']), (['ひま', 'いとま'], 'A', '日常会话中读ひま， 不读いとま。'))
        fenced = parse_drill('```text\n'+self.WELL_FORMED+'\n```', [1, 2])
        self.assertEqual(len(fenced), 2)

    def test_malformed_items_are_dropped_not_guessed(self):
        text = '''Q: 答案不在选项里
A) 一
B) 二
ANSWER: D

Q: 只有一个选项
A) 一
ANSWER: A

Q: 重复字母
A) 一
A) 二
ANSWER: A

Q: 没有答案
A) 一
B) 二

Q: 多个字母
A) 一
B) 二
ANSWER: A 或 B

Q: 正常题
A) 一
B) 二
ANSWER: B

Q: 正常题
A) 一
B) 二
ANSWER: A

Q: 第二道正常题
ANSWER: 参考答案'''
        items = parse_drill(text)
        self.assertEqual([(item['question'], item['answer']) for item in items], [('正常题', 'B'), ('第二道正常题', '参考答案')])
        for bad in ['', '{"items":[{"question":"x","answer":"A"}]}', '下面没有按格式输出。', 'Q: 只有一道\nANSWER: A',
                    '<think>Q: 思考里的题\nANSWER: A\nQ: 另一道\nANSWER: B']:
            with self.subTest(bad=bad), self.assertRaises(ModelError):
                parse_drill(bad)
        many = '\n\n'.join(f'Q: 题目 {n}\nANSWER: {n}' for n in range(14))
        self.assertEqual(len(parse_drill(many)), 10)
        long = parse_drill('Q: '+'长'*900+'\nA) '+'选'*300+'\nB) 二\nANSWER: A\nWHY: '+'解'*900+'\n\nQ: x\nANSWER: y')
        self.assertEqual((len(long[0]['question']), len(long[0]['options'][0]), len(long[0]['explanation'])), (400, 160, 400))

    def test_drill_request_prioritises_wrong_answers_and_follows_the_notes(self):
        client = ModelClient(lambda: {})
        client.completion = Mock(return_value=self.WELL_FORMED)
        wrong = dict(summary='需要订正', exercise_reviews=[dict(verdict='incorrect', question='第8题', user_answer='3 背', suggested_answer='4 肩', knowledge_points=['肩（かた）'])])
        notes = [dict(id=1, document='d', page=1, title='普通', transcript='a', question='', anchor='', status='answered', confirmation_stale=False, answer={'summary': 'ok'}),
                 dict(id=2, document='d', page=1, title='待确认', transcript='b', question='', anchor='', status='needs_review', confirmation_stale=False, answer=None),
                 dict(id=3, document='d', page=1, title='答错', transcript='c', question='', anchor='', status='answered', confirmation_stale=False, answer=wrong)]
        items = client.drill('2020-04-01', notes, '## 总结', '多练读音')
        self.assertEqual(len(items), 2)
        messages = client.completion.call_args.args[0]
        self.assertEqual(client.completion.call_args.kwargs, dict(thinking=False, structured=False))
        payload = json.loads(messages[1]['content'])
        self.assertEqual([note['id'] for note in payload['notes']], [3, 2, 1])
        self.assertEqual((payload['notes'][0]['priority'], payload['focus']), ('答错', '多练读音'))
        for word in ('JLPT', '日语', 'Japanese', '日本語'):
            self.assertNotIn(word, messages[0]['content'])
        with self.assertRaises(ModelError):
            client.drill('2020-04-01', [], '', '')


@unittest.skipUnless(HAS_FONT, 'needs a CJK font')
class SheetPdfTests(unittest.TestCase):
    MARKDOWN = '''# 2026-11-29 学习总结

时区：Asia/Shanghai · 2 条笔记

依据：当前同步范围内的笔记。

## 学习概览

复习了「〜ようになる」和汉字读音。来源 #1。

- **積極的**（せっきょくてき）：主动、积极。

## 来源笔记

- #1 · 语法 · P1'''

    def test_sheet_has_cjk_text_layer_answer_key_last_and_reader_page_size(self):
        identifier = '0123456789abcdef0123456789abcdef'
        data = render_sheet('2026-11-29', 'Asia/Shanghai', 2, self.MARKDOWN, dict(items=ITEMS), identifier)
        self.assertEqual(data, render_sheet('2026-11-29', 'Asia/Shanghai', 2, self.MARKDOWN, dict(items=ITEMS), identifier))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/sheet_filename('2026-11-29')
            path.write_bytes(data)
            self.assertIn('2026-11-29', path.name)
            reader = PdfReader(path, strict=True)
            self.assertEqual([float(v) for v in reader.pages[0].mediabox], [0, 0, 594, 792])
            self.assertEqual(bytes(getattr(reader.trailer['/ID'][0], 'original_bytes', b'')), bytes.fromhex(identifier))
            first, *drill, key = [page.extract_text() for page in reader.pages]
            self.assertIn('晨间练习 · 2026-11-29', first)
            self.assertIn('复习了「〜ようになる」和汉字读音。来源 #1。', first)
            self.assertIn('積極的（せっきょくてき）', first)
            for hidden in ('依据：', '来源笔记', '时区：'):
                self.assertNotIn(hidden, first)
            drill = '\n'.join(drill)
            for text in ('1.', '「肩」の読み方として正しいものはどれですか。', 'かた', '3.', '「腰」「腹」の読み方'):
                self.assertIn(text, drill)
            self.assertNotIn('答案与解析', drill)
            self.assertNotIn('指肩膀', drill, 'explanations stay on the answer page')
            self.assertIn('答案与解析', key)
            self.assertIn('参考答案：こし・はら', key)
            self.assertIn('指肩膀', key)
            # The note pipeline reads the same text as page context for handwriting on the sheet.
            _, _, texts = extract_annotations(path)
            self.assertIn('「肩」の読み方として正しいものはどれですか。', texts[2])
            result = subprocess.run(['pdftoppm', '-f', '2', '-l', '2', '-r', '50', '-png', str(path), str(Path(folder)/'page')], capture_output=True)
            self.assertEqual((result.returncode, result.stderr), (0, b''))

    def test_summary_only_sheet_and_missing_font(self):
        data = render_sheet('2026-11-29', 'UTC', 2, self.MARKDOWN, dict(items=[]), 'ab'*16)
        reader = PdfReader(io.BytesIO(data))
        text = '\n'.join(page.extract_text() for page in reader.pages)
        self.assertIn('今天没有练习题', text)
        self.assertNotIn('答案与解析', text)
        with patch.object(sheet_pdf, 'FONT_CANDIDATES', [('/nonexistent/font.ttc', None, {})]):
            with self.assertRaisesRegex(ValueError, '未找到可显示中日文的字体'):
                render_sheet('2026-11-29', 'UTC', 2, self.MARKDOWN, dict(items=ITEMS), 'ab'*16)

    def test_glyphless_text_font_is_a_valid_truetype_file(self):
        font = ImageFont.truetype(io.BytesIO(glyphless_font()), 40)
        self.assertEqual(font.getname(), ('MojiGlyphLess', 'Regular'))
        self.assertEqual(font.getlength('漢'), 40)


if __name__ == '__main__':
    unittest.main()
