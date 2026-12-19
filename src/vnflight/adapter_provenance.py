"""Informational adapter provenance; never an authorization or safety decision."""
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

SOURCE_NOTE = '.vnflight-mods-source.json'
RECEIPT_LIMIT = 512 * 1024


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _text(value):
    return (isinstance(value, str) and 0 < len(value) <= 32768
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def source_note(url, manifest_sha256):
    """Record the requested source, omitting URL credentials/query/fragment."""
    if not _text(url):
        raise ValueError('Invalid adapter source provenance')
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or parsed.password is not None
            or not _text(url) or not _digest(manifest_sha256)):
        raise ValueError('Invalid adapter source provenance')
    public_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', ''))
    row = dict(version=1, manifest_sha256=manifest_sha256, source_url=public_url)
    parts = parsed.path.strip('/').split('/')
    # Only a full Git object id in the known raw GitHub route names a commit.
    if (parsed.hostname == 'raw.githubusercontent.com' and len(parts) >= 4
            and re.fullmatch(r'[0-9a-fA-F]{40}', parts[2])):
        row['source_commit'] = parts[2].lower()
    return row


def manifest_record(path):
    path = Path(path).resolve()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(path=str(path), sha256=digest)
    note = path.parent / SOURCE_NOTE
    try:
        if note.is_symlink() or not note.is_file() or note.stat().st_size > 65536:
            return result
        row = json.loads(note.read_text(encoding='utf-8'))
        expected = source_note(row['source_url'], digest)
        if type(row.get('version')) is int and row == expected:
            result.update({key: value for key, value in row.items() if key.startswith('source_')})
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        pass  # A missing/stale note does not vouch for a source or block install.
    return result


def adapter_record(source, target, manifest=None):
    source = Path(source).resolve()
    result = dict(source=str(source), target=target,
                  sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    if manifest is not None:
        result['manifest'] = manifest_record(manifest)
    return result


def valid_adapter_records(rows):
    """Bound the receipt shape without trusting or executing its contents."""
    if not isinstance(rows, list) or len(rows) > 128:
        return False
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) - {'source', 'target', 'sha256', 'manifest'}
                or not _text(row.get('source')) or not _digest(row.get('sha256'))
                or not isinstance(row.get('target'), str)
                or not re.fullmatch(r'vnf_[A-Za-z0-9_-]+\.rpy', row['target'])
                or row['target'].casefold() in seen):
            return False
        seen.add(row['target'].casefold())
        if 'manifest' in row:
            manifest = row['manifest']
            if (not isinstance(manifest, dict)
                    or set(manifest) - {'path', 'sha256', 'source_url', 'source_commit'}
                    or not _text(manifest.get('path')) or not _digest(manifest.get('sha256'))):
                return False
            recorded = {key: value for key, value in manifest.items() if key.startswith('source_')}
            if recorded:
                try:
                    expected = source_note(recorded['source_url'], manifest['sha256'])
                except (KeyError, ValueError, TypeError):
                    return False
                if recorded != {key: value for key, value in expected.items() if key.startswith('source_')}:
                    return False
    return True
