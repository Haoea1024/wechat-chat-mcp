import asyncio
import base64
from contextlib import closing
import hashlib
import html
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from wechat_assistant.client_media import tool_result
from wechat_assistant.knowledge import receipt_current, save_brief
from wechat_assistant.media import MediaReader, record_dir_identifier
from wechat_assistant.records import (
    format_merged_record_text,
    is_merged_record,
    paginate_merged_record,
    parse_merged_record,
)
from wechat_assistant.retrieval import attachments, is_attachment, search_messages
from wechat_assistant.store import Store
from wechat_assistant.work import configure_project


def _pb_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field, data):
    return _pb_varint((field << 3) | 2) + _pb_varint(len(data)) + data


def _make_record_xml(title, items_xml, escaped=True):
    recordinfo = f'<recordinfo><title>{title}</title><datalist count="1">{items_xml}</datalist></recordinfo>'
    inner = html.escape(recordinfo) if escaped else f'<![CDATA[{recordinfo}]]>'
    return f'<msg><appmsg><title>{title}</title><type>19</type><recorditem>{inner}</recorditem></appmsg></msg>'


def _make_video(target, duration=2, color='green'):
    import imageio_ffmpeg
    proc = subprocess.run([
        imageio_ffmpeg.get_ffmpeg_exe(), '-nostdin', '-v', 'error', '-y',
        '-f', 'lavfi', '-i', f'color=c={color}:s=64x48:r=2:d={duration}',
        '-c:v', 'mpeg4', '-pix_fmt', 'yuv420p', str(target),
    ], stdin=subprocess.DEVNULL, capture_output=True, timeout=60, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode('utf-8', errors='replace'))
    return Path(target)


class MergedRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.now = int(time.time())
        self.reader = MediaReader(self.root, {'provider': 'client'}, self.store)

    def _add_merged(self, raw, text='[链接/文件] 聊天记录', locator=None):
        mid = self.store.status()['total'] + 1
        loc = locator or {
            'account': 'test', 'chat': 'group1@chatroom', 'shard': 'message/message_0.db',
            'local_id': mid, 'server_id': 2000 + mid, 'time': self.now, 'type': 49,
        }
        self.store.ingest('test', [dict(
            uid=str(mid), chat_id='test:group1@chatroom', chat_name='项目讨论群',
            sender='王老师', ts=self.now, kind='链接/文件', text=text, raw=raw,
            locator=json.dumps(loc),
        )], mid, self.now)
        return mid

    def test_parses_escaped_cdata_quotes_links_nested_and_large_xml(self):
        nested_info = (
            '<recordinfo><title>内层记录</title><datalist count="2">'
            '<dataitem datatype="2" dataid="n0"><sourcename>乙</sourcename><sourcetime>2026-12-01 10:00</sourcetime><datafmt>jpg</datafmt></dataitem>'
            '<dataitem datatype="1" dataid="n1"><sourcename>甲</sourcename><sourcetime>2026-12-01 10:01</sourcetime><datadesc>内层结论确认</datadesc></dataitem>'
            '</datalist></recordinfo>'
        )
        items = (
            f'<dataitem datatype="17" dataid="0"><sourcename>甲</sourcename><datatitle>内层记录</datatitle>'
            f'<recordxml>{nested_info}</recordxml></dataitem>'
            '<dataitem datatype="1" dataid="1"><sourcename>凌</sourcename><sourcetime>2026-12-02 13:20</sourcetime>'
            '<datadesc>对当前报价没有疑义，关注健康管理智能体能力。</datadesc>'
            '<refermsgitem><referdesc>上周沟通纪要</referdesc></refermsgitem></dataitem>'
            '<dataitem datatype="5" dataid="2"><sourcename>凌</sourcename>'
            '<weburlitem><title>参考文档</title><url>https://example.com/doc</url></weburlitem></dataitem>'
            '<dataitem datatype="8" dataid="3"><sourcename>凌</sourcename><datatitle>补充方案.txt</datatitle><datafmt>txt</datafmt><datasize>42</datasize></dataitem>'
        )
        raw = 'wxid_sender:\n' + _make_record_xml('凌的聊天记录', items, escaped=True)
        self.assertTrue(is_merged_record(raw))
        parsed = parse_merged_record(raw)
        self.assertEqual('凌的聊天记录', parsed['title'])
        self.assertEqual(['0_0', '3'], [e['member'] for e in parsed['embedded']])
        rendered = format_merged_record_text(raw)
        self.assertIn('对当前报价没有疑义', rendered)
        self.assertIn('引用: 上周沟通纪要', rendered)
        self.assertIn('内层结论确认', rendered)
        self.assertIn('[图片 member=0_0]', rendered)
        self.assertIn('[文件 member=3] 补充方案.txt', rendered)
        self.assertIn('https://example.com/doc', rendered)

        # Large >25KB merged record parses and paginates cleanly
        many = ''.join(
            f'<dataitem datatype="1" dataid="{i}"><sourcename>测试员</sourcename>'
            f'<datadesc>第{i}条记录：{"长内容" * 200}</datadesc></dataitem>'
            for i in range(45)
        )
        big_raw = _make_record_xml('超长聊天记录', many, escaped=False)
        self.assertGreater(len(big_raw), 25000)
        p0 = paginate_merged_record(big_raw, start=0)
        self.assertGreater(p0['total_units'], 1)
        self.assertEqual(1, p0['next_start'])
        p1 = paginate_merged_record(big_raw, start=1)
        self.assertIn('第', p1['parts'][0]['text'])

    def test_store_backfills_legacy_placeholders_and_enables_search(self):
        raw = _make_record_xml(
            '凌的聊天记录',
            '<dataitem datatype="1" dataid="0"><sourcename>凌</sourcename>'
            '<datadesc>基本对当前报价没有疑义，关注康总Agent健康管理能力</datadesc></dataitem>',
        )
        mid = self._add_merged(raw, text='[链接/文件] 凌的聊天记录')
        # Simulate stale error in media table before upgrade
        with self.store.connect() as db:
            db.execute("INSERT INTO media VALUES (?,?,?,?,?,?,?)", (mid, 'error', '链接/文件', '', '', '{"error":"old"}', self.now))
        # Reopening Store backfills placeholder text and clears stale error
        upgraded_store = Store(self.root)
        row = upgraded_store.evidence([mid])[0]
        self.assertIn('康总Agent健康管理能力', row['text'])
        self.assertTrue(is_attachment(row))
        self.assertEqual([], upgraded_store.rows('SELECT * FROM media WHERE message_id=?', (mid,)))
        hits = search_messages(upgraded_store, query='康总Agent')
        self.assertEqual([mid], [m['id'] for m in hits['messages']])
        self.assertEqual([mid], [m['id'] for m in attachments(upgraded_store)['messages']])

    def test_read_attachment_reads_record_text_offline_and_embedded_rec_media(self):
        account_dir = self.root / 'wx_account'
        db_dir = account_dir / 'db_storage'
        db_dir.mkdir(parents=True)
        month = datetime.fromtimestamp(self.now).strftime('%Y-%m')
        chat_hash = hashlib.md5(b'group1@chatroom').hexdigest()
        rec_name = '9a6ad8f012345678'
        rec_dir = account_dir / 'msg' / 'attach' / chat_hash / month / 'Rec' / rec_name
        (rec_dir / 'F' / '1').mkdir(parents=True)
        (rec_dir / 'F' / '2').mkdir(parents=True)
        (rec_dir / 'Img').mkdir(parents=True)
        (rec_dir / 'V').mkdir(parents=True)

        # Embedded file (item 1)
        doc_path = rec_dir / 'F' / '1' / '说明.txt'
        doc_path.write_text('内嵌文档正文：最终确认交付范围。', 'utf-8')
        doc_md5 = hashlib.md5(doc_path.read_bytes()).hexdigest()

        # Embedded ZIP (item 2)
        zip_path = rec_dir / 'F' / '2' / '资料包.zip'
        with zipfile.ZipFile(zip_path, 'w') as zf:
            zf.writestr('notes/detail.txt', '压缩包内详细条款')

        # Embedded extensionless XOR-encrypted image (item 3) — mirrors real Rec/*/Img/3!
        png_buf = io.BytesIO()
        Image.new('RGB', (32, 24), 'green').save(png_buf, format='PNG')
        xor_key = 0x5A
        (rec_dir / 'Img' / '3').write_bytes(bytes(b ^ xor_key for b in png_buf.getvalue()))

        # Embedded nested image (item 0_0)
        png_buf2 = io.BytesIO()
        Image.new('RGB', (20, 20), 'blue').save(png_buf2, format='PNG')
        (rec_dir / 'Img' / '0_0').write_bytes(png_buf2.getvalue())

        # Embedded video (item 4) and thumbnail-only video (item 5)
        _make_video(rec_dir / 'V' / '4.mp4', duration=2, color='red')
        Image.new('RGB', (40, 30), 'yellow').save(rec_dir / 'Img' / '5_t', format='PNG')

        nested_xml = (
            '<recordinfo><title>子聊天</title><datalist count="1">'
            '<dataitem datatype="2" dataid="0_0"><sourcename>乙</sourcename><datafmt>png</datafmt></dataitem>'
            '</datalist></recordinfo>'
        )
        items_xml = (
            f'<dataitem datatype="17" dataid="0"><sourcename>甲</sourcename><datatitle>子聊天</datatitle><recordxml>{nested_xml}</recordxml></dataitem>'
            f'<dataitem datatype="8" dataid="1"><sourcename>凌</sourcename><datatitle>说明.txt</datatitle><datafmt>txt</datafmt><fullmd5>{doc_md5}</fullmd5></dataitem>'
            '<dataitem datatype="8" dataid="2"><sourcename>凌</sourcename><datatitle>资料包.zip</datatitle><datafmt>zip</datafmt></dataitem>'
            '<dataitem datatype="2" dataid="3"><sourcename>凌</sourcename><datafmt>png</datafmt></dataitem>'
            '<dataitem datatype="4" dataid="4"><sourcename>凌</sourcename><datatitle>演示.mp4</datatitle></dataitem>'
            '<dataitem datatype="4" dataid="5"><sourcename>凌</sourcename><datatitle>未下载.mp4</datatitle></dataitem>'
            '<dataitem datatype="8" dataid="6"><sourcename>凌</sourcename><datatitle>缺失.pdf</datatitle><datafmt>pdf</datafmt></dataitem>'
        )
        raw = _make_record_xml('测试合并记录', items_xml, escaped=True)
        mid = self._add_merged(raw, text=format_merged_record_text(raw))

        # PackedInfoData field 9 -> field 1 = rec_name
        packed = _pb_bytes(9, _pb_bytes(1, rec_name.encode()))
        self.assertEqual(rec_name, record_dir_identifier(packed))
        msg_db = self.root / 'message_0.db'
        table = 'Msg_' + chat_hash
        with closing(sqlite3.connect(msg_db)) as db:
            db.execute(f'CREATE TABLE [{table}] (local_id INT, create_time INT, server_id INT, packed_info_data BLOB)')
            db.execute(f'INSERT INTO [{table}] VALUES (?, ?, ?, ?)', (mid, self.now, 2000 + mid, packed))
            db.commit()

        # 1. Reading merged record text (member=None) works completely offline without WeChatSource!
        self.reader._source = None
        res_text = self.reader.read(mid)
        self.assertEqual('ready', res_text['status'])
        self.assertEqual(7, len(res_text['detail']['embedded_attachments']))
        self.assertIn('说明.txt', res_text['text'])
        tok = res_text['attachment_receipt']['token']
        self.assertIsNotNone(receipt_current(self.store, tok))
        configure_project(self.store, '合并项目')
        saved = save_brief(
            self.store, '合并项目', 0,
            [dict(key='merged_note', section='status', basis='reported', text='已核对合并聊天记录', attachment_tokens=[tok])],
            [], '仅读取合并转发正文'
        )
        self.assertTrue(saved['saved'])

        # Wire fake WeChatSource for embedded Rec/ attachments
        self.reader._source = SimpleNamespace(
            account='test',
            db_dir=str(db_dir),
            cache=SimpleNamespace(get=lambda rel: str(msg_db) if rel == 'message/message_0.db' else None),
        )

        # 2. Embedded file (member="1")
        res_doc = self.reader.read(mid, member='1')
        self.assertEqual('ready', res_doc['status'])
        self.assertIn('最终确认交付范围', res_doc['text'])

        # 3. Embedded ZIP listing (member="2") and inner member (member="2::notes/detail.txt")
        res_zip_list = self.reader.read(mid, member='2')
        self.assertEqual('listed', res_zip_list['status'])
        self.assertIn('notes/detail.txt', res_zip_list['text'])
        res_zip_item = self.reader.read(mid, member='2::notes/detail.txt')
        self.assertEqual('ready', res_zip_item['status'])
        self.assertIn('压缩包内详细条款', res_zip_item['text'])

        # 4. Embedded extensionless encrypted image (member="3") -> decoded ImageContent
        res_img = self.reader.read(mid, member='3')
        self.assertEqual('prepared', res_img['status'])
        proto = tool_result(res_img)
        self.assertEqual(['text', 'image'], [c.type for c in proto.content])
        with Image.open(io.BytesIO(base64.b64decode(proto.content[1].data))) as im:
            self.assertEqual((0, 128, 0), im.getpixel((0, 0)))

        # 5. Embedded nested image (member="0_0")
        res_nested_img = self.reader.read(mid, member='0_0')
        self.assertEqual('prepared', res_nested_img['status'])
        self.assertEqual(1, len(res_nested_img['images']))

        # 6. Embedded video (member="4") and thumbnail-only video (member="5")
        res_vid = self.reader.read(mid, member='4')
        self.assertEqual('prepared', res_vid['status'])
        self.assertTrue(res_vid['detail']['video_downloaded'])
        self.assertGreaterEqual(len(res_vid['images']), 1)
        res_vid_thumb = self.reader.read(mid, member='5')
        self.assertEqual('prepared', res_vid_thumb['status'])
        self.assertEqual('thumbnail', res_vid_thumb['detail']['quality'])
        self.assertFalse(res_vid_thumb['detail']['video_downloaded'])

        # 7. Missing embedded file (member="6") returns missing cleanly
        res_missing = self.reader.read(mid, member='6')
        self.assertEqual('missing', res_missing['status'])

        # 8. backup_attachment refuses composite merged record with clear message
        with self.assertRaisesRegex(ValueError, '合并转发聊天记录'):
            self.reader.backup(mid)

    def test_real_stdio_mcp_reads_merged_chat_record(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        raw = _make_record_xml(
            '项目同步记录',
            '<dataitem datatype="1" dataid="0"><sourcename>凌</sourcename>'
            '<sourcetime>2026-12-02 13:20</sourcetime><datadesc>接口联调已确认</datadesc></dataitem>',
        )
        mid = self._add_merged(raw, text='[链接/文件] 项目同步记录')

        async def run():
            params = StdioServerParameters(command=sys.executable, args=['-m', 'wechat_assistant.cli', '--data-dir', str(self.root), 'mcp'])
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    found = await session.call_tool('search_messages', {'query': '接口联调已确认'})
                    self.assertFalse(found.isError, str(found))
                    found_json = json.loads(found.content[0].text)
                    self.assertEqual([mid], [m['id'] for m in found_json['messages']])
                    res = await session.call_tool('read_attachment', {'message_id': mid})
                    self.assertFalse(res.isError, str(res))
                    payload = json.loads(res.content[0].text)
                    self.assertEqual('ready', payload['status'])
                    self.assertIn('接口联调已确认', payload['text'])
                    self.assertIn('attachment_receipt', payload)

        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
