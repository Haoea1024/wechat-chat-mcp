"""Parse WeChat merged forwarded chat records (type=49, app_type=19 / <recorditem>)."""
from datetime import datetime, timedelta, timezone
import html
from pathlib import Path
import re
from xml.etree import ElementTree as ET


BEIJING = timezone(timedelta(hours=8))
_UNSAFE_XML = re.compile(r'<!\s*(?:DOCTYPE|ENTITY)', re.IGNORECASE)
_ILLEGAL_XML_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_ILLEGAL_CHAR_ENTITIES = re.compile(r'&#(?:x0*[0-8bceBCE]|0*[0-8]|1[12456789]|2\d|3[01]);')
_BARE_AMP = re.compile(r'&(?!(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9._-]*);)')
_RECORD_MAX_LEN = 2 * 1024 * 1024
_MAX_DEPTH = 6

EMBEDDED_MEDIA_TYPES = {'2': '图片', '3': '语音', '4': '视频', '8': '文件'}


def _clean_text(value):
    text = str(value or '').strip()
    if text.startswith('<![CDATA[') and text.endswith(']]>'):
        text = text[9:-3]
    return html.unescape(text).strip()


def _parse_xml(raw):
    if not raw or len(raw) > _RECORD_MAX_LEN or _UNSAFE_XML.search(raw):
        return None
    start = raw.find('<')
    if start < 0:
        return None
    snippet = _ILLEGAL_CHAR_ENTITIES.sub('', _ILLEGAL_XML_CHARS.sub('', raw[start:]))
    try:
        return ET.fromstring(snippet)
    except ET.ParseError:
        try:
            return ET.fromstring(_BARE_AMP.sub('&amp;', snippet))
        except ET.ParseError:
            return None


def is_merged_record(raw):
    """Return True if raw XML represents a WeChat merged forwarded chat record (app_type=19)."""
    if not raw or '<appmsg' not in raw:
        return False
    if '<recorditem' in raw or '<type>19</type>' in raw:
        root = _parse_xml(raw)
        if root is None:
            return '<type>19</type>' in raw and '<recorditem' in raw
        appmsg = root.find('.//appmsg')
        if appmsg is None:
            return False
        app_type = (appmsg.findtext('type') or '').strip()
        return app_type == '19' or appmsg.find('recorditem') is not None
    return False


def _elem_text(elem, tag):
    child = elem.find(tag)
    if child is None or child.text is None:
        return ''
    return _clean_text(child.text)


def _format_item_time(item):
    sourcetime = _elem_text(item, 'sourcetime')
    if sourcetime:
        return sourcetime
    raw_ts = _elem_text(item, 'srcMsgCreateTime')
    if raw_ts.isdigit() and int(raw_ts) > 0:
        ts = int(raw_ts)
        if ts > 10**12:
            ts //= 1000
        return datetime.fromtimestamp(ts, BEIJING).strftime('%Y-%m-%d %H:%M')
    return ''


def _hex32(value):
    val = (value or '').strip().lower()
    return val if re.fullmatch(r'[0-9a-f]{32}', val) else ''


def _safe_filename(name):
    cleaned = _clean_text(name).replace('\r', '').replace('\n', '')
    if not cleaned:
        return ''
    leaf = cleaned.split('/')[-1].split('\\')[-1]
    if leaf in {'', '.', '..'} or any(ord(c) < 32 for c in leaf):
        return ''
    return leaf


def _extract_recordinfo(container):
    """Parse <recordinfo> whether stored as direct child element or CDATA/escaped text."""
    if container is None:
        return None
    direct = container.find('recordinfo')
    if direct is not None:
        return direct
    if container.tag == 'recordinfo':
        return container
    text = (container.text or '').strip()
    if not text:
        return None
    if '<recordinfo' not in text:
        text = html.unescape(text)
    if '<recordinfo' not in text:
        return None
    return _parse_xml(text)


def _walk_recordinfo(recordinfo, level_prefix='', depth=0):
    items = []
    if recordinfo is None or depth > _MAX_DEPTH:
        return items
    datalist = recordinfo.find('datalist')
    if datalist is None:
        return items
    for idx, elem in enumerate(datalist.findall('dataitem')):
        member_id = f'{level_prefix}_{idx}' if level_prefix else str(idx)
        datatype = (elem.attrib.get('datatype') or '').strip()
        sender = _elem_text(elem, 'sourcename') or '未知发送者'
        when = _format_item_time(elem)
        title = _elem_text(elem, 'datatitle')
        desc = _elem_text(elem, 'datadesc')
        datafmt = _elem_text(elem, 'datafmt').lstrip('.')
        md5 = _hex32(_elem_text(elem, 'fullmd5'))
        thumb_md5 = _hex32(_elem_text(elem, 'thumbfullmd5'))
        size_text = _elem_text(elem, 'datasize')
        size = int(size_text) if size_text.isdigit() else None
        filename = _safe_filename(title) if datatype == '8' else ''
        if datatype == '8' and filename and datafmt and '.' not in filename:
            filename = f'{filename}.{datafmt}'

        entry = dict(
            member=member_id,
            depth=depth,
            datatype=datatype,
            sender=sender,
            time=when,
            title=title,
            text='',
            md5=md5,
            thumb_md5=thumb_md5,
            fmt=datafmt,
            size=size,
            filename=filename,
            media_kind=EMBEDDED_MEDIA_TYPES.get(datatype),
        )

        if datatype == '1':
            body = desc or title
            refer = elem.find('refermsgitem')
            if refer is not None:
                ref_desc = _elem_text(refer, 'referdesc')
                if ref_desc:
                    body = f'{body}\n  ↳ 引用: {ref_desc}' if body else f'引用: {ref_desc}'
            entry['text'] = body or '[空文本]'
            items.append(entry)
        elif datatype == '2':
            meta = f' ({datafmt})' if datafmt else ''
            entry['text'] = f'[图片 member={member_id}]{meta}'
            items.append(entry)
        elif datatype == '3':
            detail = f' {desc}' if desc else ''
            entry['text'] = f'[语音 member={member_id}]{detail}'
            items.append(entry)
        elif datatype == '4':
            label = title or desc
            extra = f' {label}' if label else ''
            entry['text'] = f'[视频 member={member_id}]{extra}'
            items.append(entry)
        elif datatype == '5':
            web = elem.find('weburlitem')
            url = _elem_text(web, 'url') if web is not None else _elem_text(elem, 'link')
            wtitle = (_elem_text(web, 'title') if web is not None else '') or title
            wdesc = (_elem_text(web, 'desc') if web is not None else '') or desc
            pieces = [p for p in (wtitle, url) if p]
            if wdesc and wdesc not in (wtitle, url):
                pieces.append(wdesc)
            entry['text'] = '[链接] ' + ' · '.join(pieces) if pieces else '[链接]'
            items.append(entry)
        elif datatype == '6':
            loc = elem.find('locitem')
            poiname = _elem_text(loc, 'poiname') if loc is not None else ''
            label = _elem_text(loc, 'label') if loc is not None else ''
            place = ' '.join(p for p in (poiname, label) if p) or desc or title
            entry['text'] = f'[位置] {place}'.strip()
            items.append(entry)
        elif datatype == '8':
            display = filename or title or desc or (f'未命名.{datafmt}' if datafmt else '未命名文件')
            entry['text'] = f'[文件 member={member_id}] {display}'
            items.append(entry)
        elif datatype == '17':
            nested_title = title or '聊天记录'
            nested_root = _extract_recordinfo(elem.find('recordxml'))
            nested_items = _walk_recordinfo(nested_root, member_id, depth + 1) if nested_root is not None else []
            if nested_items:
                entry['text'] = f'[嵌套聊天记录] {nested_title}（共 {len(nested_items)} 条）'
                items.append(entry)
                items.extend(nested_items)
            else:
                fallback = f'\n{desc}' if desc else ''
                entry['text'] = f'[嵌套聊天记录] {nested_title}{fallback}'
                items.append(entry)
        elif datatype == '19':
            appbrand = elem.find('appbranditem')
            appname = _elem_text(appbrand, 'sourcedisplayname') if appbrand is not None else ''
            label = ' · '.join(p for p in (appname, title or desc) if p)
            entry['text'] = f'[小程序] {label}'.strip()
            items.append(entry)
        elif datatype == '37':
            entry['text'] = '[表情]'
            items.append(entry)
        else:
            finder = elem.find('finderFeed')
            fdesc = _elem_text(finder, 'desc') if finder is not None else ''
            body = ' · '.join(p for p in (title, desc, fdesc) if p)
            entry['text'] = body if body else f'[转发项 datatype={datatype or "unknown"}]'
            items.append(entry)
    return items


def parse_merged_record(raw):
    """Parse a merged forwarded chat record XML into structured title, items, and embedded attachments."""
    root = _parse_xml(raw)
    if root is None:
        return None
    appmsg = root.find('.//appmsg')
    if appmsg is None:
        return None
    app_type = (appmsg.findtext('type') or '').strip()
    ri_elem = appmsg.find('recorditem')
    if app_type != '19' and ri_elem is None:
        return None
    title = _clean_text(appmsg.findtext('title') or '') or '聊天记录'
    fallback_desc = _clean_text(appmsg.findtext('des') or '')
    recordinfo = _extract_recordinfo(ri_elem)
    if recordinfo is not None:
        r_title = _elem_text(recordinfo, 'title')
        if r_title:
            title = r_title
        r_desc = _elem_text(recordinfo, 'desc') or _elem_text(recordinfo, 'info')
        if r_desc and not fallback_desc:
            fallback_desc = r_desc
    items = _walk_recordinfo(recordinfo) if recordinfo is not None else []
    if not items and fallback_desc:
        for idx, line in enumerate(l.strip() for l in fallback_desc.splitlines() if l.strip()):
            items.append(dict(
                member=str(idx), depth=0, datatype='1', sender='', time='',
                title='', text=line, md5='', thumb_md5='', fmt='', size=None,
                filename='', media_kind=None,
            ))
    embedded = [
        dict(
            member=it['member'],
            kind=it['media_kind'],
            name=it['filename'] or it['title'] or f'{it["media_kind"]} #{it["member"]}',
            fmt=it['fmt'],
            size=it['size'],
            md5=it['md5'],
            thumb_md5=it['thumb_md5'],
            sender=it['sender'],
            time=it['time'],
        )
        for it in items if it['media_kind']
    ]
    return dict(title=title, items=items, embedded=embedded, fallback_desc=fallback_desc)


def format_record_line(item):
    indent = '  ' * item['depth']
    prefix_parts = [p for p in (f'[{item["time"]}]' if item['time'] else '', item['sender']) if p]
    prefix = ' '.join(prefix_parts)
    body = item['text']
    if prefix:
        return f'{indent}{prefix}: {body}'
    return f'{indent}{body}'


def format_merged_record_text(raw):
    """Render full readable text of a merged chat record for messages.text indexing & search."""
    parsed = parse_merged_record(raw)
    if not parsed:
        return ''
    count = len(parsed['items'])
    media_count = len(parsed['embedded'])
    meta = f'共 {count} 条' + (f'，含 {media_count} 个内嵌附件' if media_count else '')
    header = f'[聊天记录] {parsed["title"]}（{meta}）' if count else f'[聊天记录] {parsed["title"]}'
    lines = [header, *(format_record_line(it) for it in parsed['items'])]
    return '\n'.join(lines)


def paginate_merged_record(raw, start=0, page_size=20, max_chars=8000):
    """Split a merged chat record into bounded readable pages for read_attachment."""
    parsed = parse_merged_record(raw)
    if not parsed:
        raise ValueError('无法解析此合并转发聊天记录的 XML 内容。')
    lines = [format_record_line(it) for it in parsed['items']]
    pages = []
    buf = []
    buf_chars = 0
    for line in lines:
        if buf and (len(buf) >= page_size or buf_chars + len(line) + 1 > max_chars):
            pages.append('\n'.join(buf))
            buf = []
            buf_chars = 0
        buf.append(line)
        buf_chars += len(line) + 1
    if buf:
        pages.append('\n'.join(buf))
    if not pages:
        pages = [f'[聊天记录] {parsed["title"]}（无可读条目）']
    total = len(pages)
    if start < 0 or start >= total:
        raise ValueError(f'start 超出合并转发聊天记录页数范围（共 {total} 页）。')
    header = f'[聊天记录] {parsed["title"]}（第 {start + 1}/{total} 页，共 {len(parsed["items"])} 条'
    if parsed['embedded']:
        header += f'，含 {len(parsed["embedded"])} 个内嵌附件'
    header += '）'
    parts = [dict(index=start, text=header + '\n' + pages[start])]
    return dict(
        title=parsed['title'],
        parts=parts,
        total_units=total,
        unit='合并转发记录页',
        start=start,
        next_start=start + 1 if start + 1 < total else None,
        page_size=1,
        item_count=len(parsed['items']),
        embedded_attachments=[
            {k: v for k, v in e.items() if k not in {'md5', 'thumb_md5'}}
            for e in parsed['embedded']
        ],
    )
