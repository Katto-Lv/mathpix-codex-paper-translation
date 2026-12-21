"""Publish the two reading copies for each accepted paper in a workspace."""
import hashlib
import json
import re
import shutil
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath


LIBRARY = '文献原文与译文'
ILLEGAL = str.maketrans('<>:"/\\|?*', '＜＞：＂／＼｜？＊')


def title_stem(title):
    if not isinstance(title, str):
        raise ValueError('A paper title must be text.')
    name = ' '.join(unicodedata.normalize('NFC', title).split()).translate(ILLEGAL)
    if not name or any(ord(ch) < 32 for ch in name):
        raise ValueError('A nonempty, printable paper title is required.')
    name = name.rstrip('.') + '．' * (len(name) - len(name.rstrip('.')))
    if PureWindowsPath(name + '.pdf').is_reserved():
        name = '_' + name
    # A Windows component holds 255 UTF-16 code units, including ".pdf".
    encoded = name.encode('utf-16-le')
    if len(encoded) > 502:
        suffix = '…' + hashlib.sha256(encoded).hexdigest()[:8]
        name = encoded[:502 - len(suffix.encode('utf-16-le'))].decode('utf-16-le', 'ignore') + suffix
    return name


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def child(parent, name):
    path = parent / name
    if path.parent != parent or path.resolve() != path:
        raise ValueError('Unexpected name or redirected archive path: ' + str(path))
    return path


def check_folder(folder, allowed):
    """Hash existing files before changing anything; leave unrelated work intact."""
    found = {}
    if folder.exists():
        for path in folder.iterdir():
            if path.name not in allowed or not child(folder, path.name).is_file():
                raise ValueError('Unexpected item in the paper folder: ' + str(path))
            found[path.name] = digest(path)
            if found[path.name] not in allowed[path.name]:
                raise ValueError('Existing PDF differs from the recorded copies: ' + str(path))
    return found


def publish(library, staging_root, run, manifest, titles, previous):
    source = (run / 'source' / 'original.pdf').resolve(strict=True)
    final = (run / (manifest.get('final_pdf') or titles['final_pdf'])).resolve(strict=True)
    if not (source.is_relative_to(run) and final.is_relative_to(run) and
            source != final and final.suffix.lower() == '.pdf'):
        raise ValueError('Invalid source or accepted PDF location in ' + run.name)
    src_name = title_stem(titles['paper_title']) + '.pdf'
    zh_name = title_stem(titles['paper_title_zh']) + '.pdf'
    if src_name.casefold() == zh_name.casefold():
        raise ValueError('The two titles produce the same PDF filename in ' + run.name)
    folder = child(library, zh_name[:-4])
    expected = {src_name: manifest['source_sha256'],
                zh_name: manifest.get('final_pdf_sha256') or titles['final_pdf_sha256']}
    if not all(isinstance(h, str) and re.fullmatch('[0-9a-f]{64}', h) for h in expected.values()):
        raise ValueError('Missing or invalid accepted PDF SHA-256 in ' + run.name)

    old_folder = child(library, previous['folder']) if previous else folder
    old_files = previous['files'] if previous else {}
    allowed = {name: {h} for name, h in expected.items()}
    if old_folder == folder:
        for name, h in old_files.items():
            allowed.setdefault(name, set()).add(h)
        found = check_folder(folder, allowed)
        wanted_paths = {child(folder, name) for name in expected}
        obsolete = [child(folder, name) for name in found if child(folder, name) not in wanted_paths]
    else:
        old = check_folder(old_folder, {name: {h} for name, h in old_files.items()})
        obsolete = [child(old_folder, name) for name in old]
        found = check_folder(folder, allowed)

    pending = {name: path for name, path in ((src_name, source), (zh_name, final))
               if found.get(name) != expected[name]}
    if pending:
        # Validate every staged file before publishing the pair. A retry can finish
        # an interrupted revision using either the prior or the new recorded digest.
        with tempfile.TemporaryDirectory(prefix='.paper-pair-', dir=staging_root) as temp:
            staged = Path(temp) / 'pair'
            staged.mkdir()
            for name, path in pending.items():
                shutil.copyfile(path, staged / name)
                if digest(staged / name) != expected[name]:
                    raise ValueError('PDF does not match its accepted SHA-256: ' + str(path))
            if folder.exists():
                for name in pending:
                    (staged / name).replace(child(folder, name))
            else:
                staged.rename(folder)
    for path in obsolete:
        path.unlink()
    if old_folder != folder and old_folder.exists():
        old_folder.rmdir()
    elif old_folder == folder and old_folder.name != folder.name:
        old_folder.rename(folder)
    return {'run_id': run.name, 'folder': folder.name, 'files': expected}, bool(pending or obsolete)


def read_optional(path):
    data = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    if not isinstance(data, dict):
        raise ValueError('Expected a JSON object in ' + str(path))
    return data


def edition_order(manifest):
    for key in ('completed_at_utc', 'accepted_at_utc', 'updated_at_utc', 'created_at_utc'):
        if isinstance(manifest.get(key), str):
            try:
                dt = datetime.fromisoformat(manifest[key].replace('Z', '+00:00'))
            except ValueError:
                continue
            return (dt.replace(tzinfo=dt.tzinfo or timezone.utc), manifest['run_id'])
    return (datetime.min.replace(tzinfo=timezone.utc), manifest['run_id'])


def sync_pairs(root, ready, atomic_text):
    library = child(root, LIBRARY)
    library.mkdir(exist_ok=True)
    delivery = root / 'deliveries'
    historical = read_optional(child(delivery, 'pdf_titles.json'))
    ledger = child(delivery, 'pdf_pairs.json')
    previous = read_optional(ledger)
    receipts = dict(previous)
    errors, needs_titles = [], []
    newest = {}
    for run, manifest in ready:
        if not isinstance(manifest.get('source_sha256'), str) or not re.fullmatch('[0-9a-f]{64}', manifest['source_sha256']):
            errors.append({'run_id': run.name, 'reason': 'Missing or invalid source SHA-256.'})
            continue
        # A different subset translated from the same book is a distinct work.
        scope = manifest.get('paper_scope') or historical.get(run.name, {}).get('paper_scope', '')
        identity = manifest['source_sha256'] + (':' + str(scope) if scope else '')
        if identity not in newest or edition_order(manifest) > edition_order(newest[identity][1]):
            newest[identity] = (run, manifest)

    claimed = {r['folder'].casefold(): k for k, r in previous.items()}
    changed = 0
    for identity, (run, manifest) in newest.items():
        try:
            titles = {**historical.get(run.name, {}), **{
                k: manifest[k] for k in ('paper_title', 'paper_title_zh', 'final_pdf', 'final_pdf_sha256')
                if manifest.get(k)}}
            if not titles.get('paper_title') or not titles.get('paper_title_zh'):
                needs_titles.append(run.name)
                continue
            folder = title_stem(titles['paper_title_zh']).casefold()
            if folder in claimed and claimed[folder] != identity:
                raise ValueError('Different works share a Chinese folder title: ' + titles['paper_title_zh'])
            old = previous.get(identity)
            receipt, wrote_files = publish(library, delivery, run, manifest, titles, old)
            if old:
                claimed.pop(old['folder'].casefold(), None)
            claimed[folder] = identity
            receipts[identity] = receipt
            changed += int(wrote_files)
        except (KeyError, OSError, TypeError, ValueError) as error:
            errors.append({'run_id': run.name, 'reason': str(error)})
    if receipts != previous:
        atomic_text(ledger, json.dumps(receipts, ensure_ascii=False, indent=2, sort_keys=True) + '\n')
    return {'folder': str(library), 'papers': len(receipts), 'changed': changed,
            'needs_titles': needs_titles, 'errors': errors}
