"""Return exact attachment text and images to the current client, without a model API."""
import base64
import hashlib
import io
import json
import time
import zipfile
from pathlib import Path

from .archive import verified_backup
from .documents import read_document
from .images import decode_dat, find_image_keys, normalized_image
from .knowledge import digest, message_digest
from .records import is_merged_record, paginate_merged_record
from .video import VIDEO_SUFFIXES, read_video


def file_digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def delivery_image(path):
    """Bound transport size; keep full resolution separately and disclose resizing."""
    from PIL import Image, ImageOps
    with Image.open(path) as original:
        img = ImageOps.exif_transpose(original).convert('RGB')
        original_size = list(img.size)
        img.thumbnail((2560, 2560))
        data = io.BytesIO()
        img.save(data, format='PNG')
        mime = 'image/png'
        if data.tell() > 2 * 1024 * 1024:
            data = io.BytesIO()
            img.save(data, format='JPEG', quality=90)
            mime = 'image/jpeg'
        while data.tell() > 2 * 1024 * 1024:
            img.thumbnail((max(1, img.width * 3 // 4), max(1, img.height * 3 // 4)))
            data = io.BytesIO()
            img.save(data, format='JPEG', quality=90)
            mime = 'image/jpeg'
        target = Path(path).with_name(Path(path).stem + '.delivery' + ('.png' if mime == 'image/png' else '.jpg'))
        target.write_bytes(data.getvalue())
        return {'path': str(target), 'original_path': str(path), 'mime_type': mime,
                'original_size': original_size, 'delivered_size': list(img.size),
                'resized': original_size != list(img.size), 'sha256': file_digest(target)}


def read_for_client(reader, message, start, member, visual_offset, force=False):
    mid = message['id']
    result = {'message_id': mid, 'kind': message['kind'], 'member': member, 'text': '',
              'detail': {}, 'images': []}
    try:
        loc = json.loads(message.get('locator') or '{}')
        folder = reader.root / 'media' / str(mid) / message_digest(message)[:16] / 'client'
        folder.mkdir(parents=True, exist_ok=True)
        try:
            backup = verified_backup(reader.store, message)
        except FileNotFoundError as exc:
            backup = None
            result['detail']['backup_note'] = str(exc)
        kind = loc['type'] & 0xffffffff
        merged_record = kind == 49 and is_merged_record(message.get('raw') or '')
        if not backup and not (merged_record and not member) and loc['account'] != reader.source.account:
            raise ValueError('当前连接账户与这条消息的账户不同。')
        images = []
        def collect(path):
            images.append(Path(path))
            return f'[附图 {len(images)}，交由当前客户端识读；此标记不是图片正文]'

        is_video_content = False
        receipt_path = None
        listing = False
        if kind == 3:
            if start or member:
                raise ValueError('图片不使用 start/member；附图分页使用 visual_offset。')
            if backup:
                path = Path(backup['path'])
                quality = backup['quality']
            else:
                original, quality = reader._image_path(loc)
                data = original.read_bytes()
                keys = find_image_keys(reader.root, Path(reader.source.db_dir).parent) if data[:6] == bytes.fromhex('070856320807') else (None, None)
                path = normalized_image(decode_dat(data, *keys), folder / 'image.png')
            images.append(path)
            document = {'start': 0, 'total_units': 1, 'next_start': None, 'unit': 'image', 'parts': []}
            result['detail']['quality'] = quality
        elif kind == 43:
            if member:
                raise ValueError('视频消息不使用 member；视频分段使用 start，同段附图使用 visual_offset。')
            is_video_content = True
            if backup:
                original = path = Path(backup['path'])
                quality = backup['quality']
            else:
                original, quality = reader._video_path(message, loc)
                path = original
            result['detail']['quality'] = quality
            if quality == 'thumbnail':
                if start > 0:
                    raise ValueError('本机仅有视频封面缩略图，没有更多视频片段；请先在微信下载原视频后重试。')
                path = reader._decode_image_file(original, folder / 'thumbnail.png')
                images.append(path)
                document = {
                    'start': 0, 'total_units': 1, 'next_start': None,
                    'unit': '视频封面缩略图（原视频未下载）',
                    'parts': [{'index': 0, 'text': '[仅本地封面缩略图] 视频原文件尚未在微信下载或已被清理，无法转写语音或抽取其他画面；请先在微信中点击播放/下载该视频后重试 read_attachment(force=true)。'}],
                }
                result['detail']['video_downloaded'] = False
            else:
                source_hash = file_digest(path)
                folder = folder / source_hash[:16] / 'video' / str(start)
                folder.mkdir(parents=True, exist_ok=True)
                document = read_video(path, folder, collect, transcribe=reader._transcribe_wav, start=start, count=1, force=force)
                if file_digest(path) != source_hash:
                    raise ValueError('读取期间视频附件发生变化，请重试。')
                result['detail']['video_downloaded'] = True
                result['detail']['video_path'] = str(path)
        elif merged_record:
            if not member:
                document = paginate_merged_record(message['raw'], start=start)
                folder = folder / 'record' / str(start)
                folder.mkdir(parents=True, exist_ok=True)
                page_file = folder / 'page.txt'
                page_file.write_text('\n\n'.join(p['text'] for p in document['parts']), 'utf-8')
                path = page_file
                receipt_path = page_file
                result['detail']['record_title'] = document['title']
            else:
                item, target_path, quality, inner_zip_member = reader._record_member_path(message, loc, member)
                result['detail'].update(
                    record_member=item['member'], record_item_kind=item['media_kind'],
                    record_sender=item['sender'], record_time=item['time'], quality=quality,
                )
                m_hash = hashlib.sha256(member.encode()).hexdigest()[:16]
                if item['datatype'] == '2':
                    if start > 0:
                        raise ValueError('图片不使用 start；附图分页使用 visual_offset。')
                    folder = folder / 'record_member' / m_hash
                    folder.mkdir(parents=True, exist_ok=True)
                    path = reader._decode_image_file(target_path, folder / 'image.png')
                    images.append(path)
                    document = {'start': 0, 'total_units': 1, 'next_start': None, 'unit': '合并转发内嵌图片', 'parts': []}
                elif item['datatype'] == '4':
                    is_video_content = True
                    path = target_path
                    if quality == 'thumbnail':
                        if start > 0:
                            raise ValueError('本机仅有视频封面缩略图，没有更多视频片段；请先在微信下载原视频后重试。')
                        folder = folder / 'record_member' / m_hash
                        folder.mkdir(parents=True, exist_ok=True)
                        path = reader._decode_image_file(target_path, folder / 'thumbnail.png')
                        images.append(path)
                        document = {
                            'start': 0, 'total_units': 1, 'next_start': None,
                            'unit': '视频封面缩略图（原视频未下载）',
                            'parts': [{'index': 0, 'text': '[仅本地封面缩略图] 合并转发中的原视频尚未在微信下载或已被清理，请先在微信中打开加载后重试。'}],
                        }
                        result['detail']['video_downloaded'] = False
                    else:
                        source_hash = file_digest(path)
                        folder = folder / 'record_member' / m_hash / source_hash[:16] / str(start)
                        folder.mkdir(parents=True, exist_ok=True)
                        document = read_video(path, folder, collect, transcribe=reader._transcribe_wav, start=start, count=1, force=force)
                        if file_digest(path) != source_hash:
                            raise ValueError('读取期间视频附件发生变化，请重试。')
                        result['detail']['video_downloaded'] = True
                        result['detail']['video_path'] = str(path)
                else:
                    path = target_path
                    source_hash = file_digest(path)
                    folder = folder / 'record_member' / m_hash / source_hash[:16] / str(start)
                    folder.mkdir(parents=True, exist_ok=True)
                    target = path
                    if inner_zip_member:
                        with zipfile.ZipFile(path) as archive:
                            info = archive.getinfo(inner_zip_member)
                            if info.file_size > 100 * 1024 * 1024:
                                raise ValueError('此压缩包成员超过 100 MB，请先单独提取后处理。')
                            blob = archive.read(inner_zip_member)
                        target = folder / ('member' + Path(inner_zip_member).suffix)
                        target.write_bytes(blob)
                    is_video_content = target.suffix.lower() in VIDEO_SUFFIXES
                    document = read_document(target, folder, collect, start, count=1, transcribe=reader._transcribe_wav, force=force)
                    if is_video_content:
                        result['detail']['video_downloaded'] = True
                        result['detail']['video_path'] = str(target)
                    if file_digest(path) != source_hash:
                        raise ValueError('读取期间附件发生变化，请重试。')
                    listing = not inner_zip_member and path.suffix.lower() == '.zip'
        else:
            path = Path(backup['path']) if backup else reader._file_path(message, loc)
            source_hash = file_digest(path)
            # Separate each source version/member/page to avoid one page overwriting
            # another page's evidence artifacts.
            folder = folder / source_hash[:16] / (hashlib.sha256(member.encode()).hexdigest()[:16] if member else 'document') / str(start)
            folder.mkdir(parents=True, exist_ok=True)
            target = path
            if member:
                with zipfile.ZipFile(path) as archive:
                    info = archive.getinfo(member)
                    if info.file_size > 100 * 1024 * 1024:
                        raise ValueError('此压缩包成员超过 100 MB，请先单独提取后处理。')
                    blob = archive.read(member)
                target = folder / ('member' + Path(member).suffix)
                target.write_bytes(blob)
            is_video_content = target.suffix.lower() in VIDEO_SUFFIXES
            document = read_document(target, folder, collect, start, count=1, transcribe=reader._transcribe_wav, force=force)
            if is_video_content:
                result['detail']['video_downloaded'] = True
                result['detail']['video_path'] = str(target)
            if file_digest(path) != source_hash:
                raise ValueError('读取期间附件发生变化，请重试。')
            listing = not member and path.suffix.lower() == '.zip'
        if visual_offset > len(images) or (images and visual_offset == len(images)):
            raise ValueError('visual_offset 超出当前页的附图范围。')
        selected = images[visual_offset:visual_offset + 2]
        result['images'] = [dict(index=visual_offset+i+1, **delivery_image(p)) for i, p in enumerate(selected)]
        result['path'] = '' if (merged_record and not member) else str(path)
        result['text'] = '\n\n'.join(p['text'] for p in document['parts'])
        result['status'] = 'listed' if listing else 'prepared' if images else 'partial' if document['next_start'] is not None else 'ready'
        result['detail'].update({k: v for k, v in document.items() if k != 'parts'})
        if is_video_content:
            if result['detail'].get('quality') == 'thumbnail':
                method = '仅本地视频封面缩略图，交由当前客户端识读；原视频尚未下载。'
                note = 'prepared 只表示封面缩略图已准备，不代表已读完完整视频。请先在微信下载原视频后再读取音轨和分段画面。'
            else:
                method = '视频音轨本地 Whisper 转写；关键帧交由当前客户端识读，无需 Codex CLI。'
                note = 'prepared 只表示本段关键帧已准备。必须实际看到图片才能引用画面内容；未展示时用当前客户端读图工具打开 images[].original_path（支持视频的客户端也可查看 video_path）。先按 next_visual_offset 补齐本段附图，再按 next_start 读取下一段视频。'
        elif merged_record and not member:
            method = '合并转发聊天记录 XML 本地解析与分页提取。'
            note = ('合并转发聊天记录正文已按页提取。内嵌图片/文件/视频尚未读取正文，需要时传 member="<编号>" 调用 read_attachment 读取。'
                    if document.get('embedded_attachments') else '合并转发聊天记录正文已按页提取；按 next_start 翻页。')
        else:
            method = '文本本地提取；附图由当前客户端识读，无需 Codex CLI。'
            note = 'prepared 只表示图片已准备。必须实际看到图片才能引用图中内容；未展示时用当前客户端读图工具打开 original_path。缩小图看不清时补读原图，不猜字。先读完当前页附图，再按 next_start 继续。'
        result['detail'].update(filename=(document.get('title', '聊天记录') if (merged_record and not member) else path.name),
                                archive_members_only=listing,
                                visual_offset=visual_offset, total_images=len(images),
                                next_visual_offset=visual_offset+len(selected) if visual_offset+len(selected)<len(images) else None,
                                method=method, note=note)
        # Store prepared state for local preview/backup, never pretend it is OCR.
        with reader.store.connect() as db:
            current = db.execute('SELECT * FROM messages WHERE id=?', (mid,)).fetchone()
            if current is None or message_digest(dict(current)) != message_digest(message):
                raise ValueError('读取期间消息发生变化，请重试。')
            db.execute('INSERT OR REPLACE INTO media VALUES (?,?,?,?,?,?,?)',
                       (mid, result['status'], message['kind'], result['path'], result['text'],
                        json.dumps(result['detail'], ensure_ascii=False), int(time.time())))
        if not listing and (result['text'] or selected):
            source_file = receipt_path or path
            files = {str(source_file): file_digest(source_file)}
            files.update({i['path']: i['sha256'] for i in result['images']})
            coverage = {'kind': 'client_content', 'member': member, 'indices': [start],
                        'image_indices': [i['index'] for i in result['images']],
                        'total_units': document['total_units'],
                        'note': '仅封面缩略图已提供，原视频未下载。' if result['detail'].get('quality') == 'thumbnail'
                                else '仅凭据所列文本页/视频片段及附图内容已提供；不证明客户端已成功识读，不代表整份附件读完。'}
            if 'quality' in result['detail']:
                coverage['quality'] = result['detail']['quality']
            body = dict(message_id=mid, message_digest=message_digest(message),
                        coverage=coverage,
                        files=files, content_digest=digest({'text': result['text'], 'files': files}))
            token = digest(body)
            with reader.store.connect() as db:
                db.execute('INSERT OR IGNORE INTO attachment_receipts VALUES (?,?,?)',
                           (token, mid, json.dumps(body, ensure_ascii=False)))
            result['attachment_receipt'] = dict(token=token, **body)
    except FileNotFoundError as exc:
        result.update(status='missing', images=[])
        result['detail']['error'] = str(exc)
    except Exception as exc:
        result.update(status='error', images=[])
        result['detail']['error'] = str(exc)
    return result


def tool_result(result):
    from mcp.types import CallToolResult, ImageContent, TextContent
    content = [TextContent(type='text', text=json.dumps(result, ensure_ascii=False))]
    for picture in result.get('images', []):
        data = Path(picture['path']).read_bytes()
        if hashlib.sha256(data).hexdigest() != picture['sha256']:
            raise ValueError('附图在返回前发生变化，请重试。')
        content.append(ImageContent(type='image', data=base64.b64encode(data).decode(), mimeType=picture['mime_type']))
    return CallToolResult(content=content, structuredContent=result, isError=result.get('status') in {'error','missing'})
