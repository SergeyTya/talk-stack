import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

CONFIG = Path.home() / '.config/talk-archive/config.json'
CACHE = Path.home() / '.cache/talk-archive'
MAX_FILE = 30 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=('search', 'fetch'))
    parser.add_argument('--room', required=True)
    parser.add_argument('--query', default='')
    parser.add_argument('--message', type=int)
    parser.add_argument('--file-id')
    parser.add_argument('--pages', type=int, default=10)
    args = parser.parse_args()

    config = json.loads(CONFIG.read_text())
    if args.room not in config['allowed_rooms']:
        raise RuntimeError('Room is not enabled for this tool')
    if not 1 <= args.pages <= 100:
        raise RuntimeError('pages must be between 1 and 100')
    if args.operation == 'fetch' and args.message is None:
        raise RuntimeError('fetch requires --message')

    base = config['url'].rstrip('/')
    parsed = urllib.parse.urlsplit(base)
    if (
        parsed.scheme != 'https'
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError('Invalid HTTPS URL')

    auth = base64.b64encode(
        (config['username'] + ':' + config['password']).encode()
    ).decode()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirect(),
    )

    def request(url, method='GET', data=None, extra=None):
        headers = {
            'Authorization': 'Basic ' + auth,
            'Accept': 'application/json',
        }
        if extra:
            headers.update(extra)
        req = urllib.request.Request(
            url, method=method, data=data, headers=headers
        )
        return opener.open(req, timeout=30)

    def history():
        cursor = None
        for page in range(args.pages):
            params = {
                'format': 'json',
                'lookIntoFuture': 0,
                'limit': 200,
                'setReadMarker': 0,
                'noStatusUpdate': 1,
            }
            if cursor is not None:
                params['lastKnownMessageId'] = cursor
            url = (
                base + '/ocs/v2.php/apps/spreed/api/v1/chat/'
                + urllib.parse.quote(args.room, safe='')
                + '?' + urllib.parse.urlencode(params)
            )
            try:
                with request(
                    url, extra={'OCS-APIRequest': 'true'}
                ) as response:
                    result = json.load(response)['ocs']
                    next_cursor = response.headers.get(
                        'X-Chat-Last-Given'
                    )
            except urllib.error.HTTPError as error:
                if error.code == 304:
                    return
                raise
            code = int(result['meta']['statuscode'])
            if code != 100 and not 200 <= code < 300:
                raise RuntimeError('OCS status ' + str(code))
            messages = result['data']
            if not isinstance(messages, list):
                raise RuntimeError('Unexpected history format')
            for message in messages:
                yield message
            if (
                not messages
                or not next_cursor
                or next_cursor == cursor
            ):
                return
            cursor = next_cursor

    def files(message):
        parameters = message.get('messageParameters') or {}
        values = (
            parameters.values()
            if isinstance(parameters, dict)
            else parameters
        )
        return [
            value for value in values
            if isinstance(value, dict)
            and value.get('type') == 'file'
        ]

    def emit(value):
        print(json.dumps(value, ensure_ascii=False))

    query = args.query.casefold()
    scanned = 0

    for message in history():
        scanned += 1
        attachments = files(message)

        if args.operation == 'search':
            text = str(message.get('message', ''))
            names = ' '.join(
                str(item.get('name', '')) for item in attachments
            )
            if query and query not in (text + ' ' + names).casefold():
                continue
            emit({
                'message_id': message.get('id'),
                'timestamp': message.get('timestamp'),
                'text': text[:2000],
                'files': [
                    {
                        'id': item.get('id'),
                        'name': item.get('name'),
                        'size': item.get('size'),
                        'mimetype': item.get('mimetype'),
                    }
                    for item in attachments
                ],
            })
            continue

        if str(message.get('id')) != str(args.message):
            continue

        candidates = [
            item for item in attachments
            if args.file_id is None
            or str(item.get('id')) == args.file_id
        ]
        if len(candidates) != 1:
            raise RuntimeError(
                'Specify --file-id for exactly one attachment'
            )

        item = candidates[0]
        if item.get('hide-download') in (True, 1, '1', 'true'):
            raise RuntimeError('Download is disabled')

        relative = item.get('path')
        if not isinstance(relative, str) or not relative:
            raise RuntimeError('Missing file path')
        parts = relative.split('/')
        if any(part in ('', '.', '..') for part in parts):
            raise RuntimeError('Invalid file path')

        url = (
            base + '/remote.php/dav/files/'
            + urllib.parse.quote(config['username'], safe='')
            + '/' + urllib.parse.quote(relative, safe='/')
        )
        body = (
            '<d:propfind xmlns:d="DAV:" '
            'xmlns:oc="http://owncloud.org/ns">'
            '<d:prop><oc:fileid/><d:getcontentlength/>'
            '</d:prop></d:propfind>'
        ).encode()

        with request(
            url, method='PROPFIND', data=body,
            extra={
                'Depth': '0',
                'Content-Type': 'application/xml',
            },
        ) as response:
            tree = ET.fromstring(response.read())

        namespaces = {'d': 'DAV:'}
        properties = {}
        for propstat in tree.findall('.//d:propstat', namespaces):
            status = propstat.findtext(
                'd:status', '', namespaces
            )
            if ' 200 ' not in status:
                continue
            prop = propstat.find('d:prop', namespaces)
            if prop is not None:
                for value in prop:
                    properties[value.tag] = value.text

        actual_id = properties.get(
            '{http://owncloud.org/ns}fileid'
        )
        if actual_id != str(item.get('id')):
            raise RuntimeError('File ID mismatch')
        size = properties.get('{DAV:}getcontentlength')
        if size is None or not 0 < int(size) <= MAX_FILE:
            raise RuntimeError('Invalid size or file exceeds 30 MiB')

        directory = CACHE / args.room / str(args.message)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = directory / (str(actual_id) + '.pdf')
        temporary = directory / (str(actual_id) + '.part')

        total = 0
        digest = hashlib.sha256()
        try:
            with request(url) as response:
                with temporary.open('wb') as output:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_FILE:
                            raise RuntimeError('Download exceeds limit')
                        digest.update(chunk)
                        output.write(chunk)
            with temporary.open('rb') as downloaded:
                if downloaded.read(5) != b'%PDF-':
                    raise RuntimeError('Only PDF is supported')
            if total != int(size):
                raise RuntimeError('Downloaded size mismatch')
            temporary.chmod(0o600)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

        emit({
            'message_id': args.message,
            'file_id': actual_id,
            'name': item.get('name'),
            'local_path': str(target),
            'bytes': total,
            'sha256': digest.hexdigest(),
        })
        return

    if args.operation == 'fetch':
        raise RuntimeError(
            'Message not found within scan limit; increase --pages'
        )
    emit({
        'scanned_messages': scanned,
        'page_limit': args.pages,
        'note': 'Search covers message text and filenames, not PDF content',
    })


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main()
    except Exception as error:
        print(
            'ERROR: ' + type(error).__name__ + ': ' + str(error),
            file=sys.stderr,
        )
        raise SystemExit(1)
