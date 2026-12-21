"""Local artifact helpers. Mechanical checks never certify translation or visual quality."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from translation_routing import model_selection


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex[:8] + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def pdf_library():
    try:
        import pymupdf
    except ImportError:
        raise RuntimeError('PyMuPDF is required. Locate the available workspace Python runtime first.') from None
    return pymupdf


def new_directory(path):
    path = Path(path).resolve()
    path.mkdir(parents=True, exist_ok=False)
    return path


def initialize(args):
    fitz = pdf_library()
    source = Path(args.pdf).resolve(strict=True)
    source_hash = sha(source)
    with fitz.open(source) as document:
        if document.needs_pass:
            raise ValueError('The PDF requires a password.')
        page_info = [{'page': n + 1, 'width_pt': p.rect.width, 'height_pt': p.rect.height,
                      'rotation': p.rotation} for n, p in enumerate(document)]
    created = datetime.now(timezone.utc)
    run_id = created.strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    workspace_root, workspace = None, None
    if getattr(args, 'workspace', None):
        from paper_workspace import initialize_workspace, load_workspace
        initialize_workspace(args.workspace)
        workspace_root, workspace = load_workspace(args.workspace)
        output_root = workspace_root / workspace['folders']['runs']
    else:
        output_root = Path(args.output_root)
    run = new_directory(output_root / run_id)
    for name in ['source', 'figures', 'ocr', 'translation', 'project', 'qa', 'delivery']:
        (run / name).mkdir()
    selection = model_selection(args.model, args.thinking)
    manifest = {'schema_version': 1, 'run_id': run_id, 'source_pdf': str(source),
                'source_sha256': source_hash, 'source_pages': page_info,
                'source_filename': source.name, 'created_at_utc': created.isoformat(),
                'requested_model': selection.get('model'), 'requested_thinking': selection.get('thinking'),
                'stages': {key: 'pending' for key in ['crops', 'mathpix', 'translation', 'content_review',
                           'compile', 'mechanical_layout_review', 'visual_review', 'semantic_review', 'delivery']},
                'final_ready': False}
    if 'routing' in selection:
        manifest['translation_routing'] = selection['routing']
    if workspace is not None:
        snapshot = run / 'source' / 'original.pdf'
        shutil.copy2(source, snapshot)
        if sha(source) != source_hash or sha(snapshot) != source_hash:
            raise ValueError('Source changed during initialization; the new run is incomplete.')
        manifest.update(source_pdf=str(snapshot), original_source_pdf=str(source),
                        workspace_id=workspace['workspace_id'])
    elif sha(source) != source_hash:
        raise ValueError('Source changed during initialization; the new run is incomplete.')
    save(run / 'run.json', manifest)
    if workspace_root is not None:
        from paper_workspace import refresh_index
        refresh_index(workspace_root)
    return {'run': str(run), 'manifest': str(run / 'run.json'), 'source_sha256': manifest['source_sha256']}


def render(args):
    fitz = pdf_library()
    pdf = Path(args.pdf).resolve(strict=True)
    out = new_directory(args.out)
    records = []
    with fitz.open(pdf) as document:
        selected = list(range(len(document))) if not args.pages else sorted(set(int(n) - 1 for n in args.pages.split(',')))
        if not selected or any(n < 0 or n >= len(document) for n in selected):
            raise ValueError('Page numbers must be 1-based and within the source PDF.')
        for n in selected:
            image = out / f'page-{n+1:03d}.png'
            document[n].get_pixmap(matrix=fitz.Matrix(args.dpi / 72, args.dpi / 72), alpha=False).save(image)
            records.append({'page': n + 1, 'file': image.name, 'sha256': sha(image)})
    report = {'pdf': str(pdf), 'pdf_sha256': sha(pdf), 'renderer': 'PyMuPDF', 'dpi': args.dpi,
              'pages': records, 'visual_review': 'pending_actual_image_inspection'}
    save(out / 'render_manifest.json', report)
    return report


def outside_characters(page, tolerance=0.1):
    fitz = pdf_library()
    expanded = page.rect + (-tolerance, -tolerance, tolerance, tolerance)
    result = []
    for block in page.get_text('rawdict')['blocks']:
        for line in block.get('lines', []):
            for span in line['spans']:
                for char in span['chars']:
                    if char['c'].strip() and not expanded.contains(fitz.Rect(char['bbox'])):
                        result.append({'character': char['c'], 'bbox': char['bbox']})
    return result


def crop(args):
    fitz = pdf_library()
    source_path = Path(args.pdf).resolve(strict=True)
    specification = read(args.spec)
    source_hash = sha(source_path)
    if specification.get('source_sha256') != source_hash:
        raise ValueError('Crop coordinates must be bound to this exact source_sha256.')
    figures = specification.get('figures', [])
    if not figures:
        raise ValueError('The figure list is empty.')
    identifiers = [f['id'] for f in figures]
    if len(identifiers) != len(set(identifiers)) or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', name) for name in identifiers):
        raise ValueError('Figure IDs must be unique simple file stems.')
    out = new_directory(args.out)
    report = {'source_pdf': str(source_path), 'source_sha256': source_hash,
              'coordinate_system': 'Unrotated page points, top-left origin, x0 y0 x1 y1',
              'status': 'pending', 'figures': [], 'visual_review': 'pending'}
    try:
        with fitz.open(source_path) as source:
            for entry in figures:
                number = int(entry['page']) - 1
                if number < 0 or number >= len(source):
                    raise ValueError(f"Invalid page for {entry['id']}")
                original_page = source[number]
                if original_page.rotation != 0:
                    raise ValueError('Normalize rotated pages in a separate PDF and bind new coordinates before cropping.')
                bounds = fitz.Rect(entry['rect'])
                if bounds.is_empty or bounds.is_infinite or not original_page.rect.contains(bounds):
                    raise ValueError(f"Invalid figure rectangle: {entry['id']}")
                isolated = fitz.open()
                isolated.insert_pdf(source, from_page=number, to_page=number, links=False, annots=False)
                page = isolated[0]
                full = page.rect
                exterior = [fitz.Rect(full.x0, full.y0, full.x1, bounds.y0),
                            fitz.Rect(full.x0, bounds.y0, bounds.x0, bounds.y1),
                            fitz.Rect(bounds.x1, bounds.y0, full.x1, bounds.y1),
                            fitz.Rect(full.x0, bounds.y1, full.x1, full.y1)]
                for rectangle in exterior:
                    if not rectangle.is_empty:
                        page.add_redact_annot(rectangle, fill=None, cross_out=False)
                # PIXELS handles scans whose image extends beyond the requested figure.
                # Crossing vector paths may be removed: exact rendering check below then fails.
                page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS,
                                      graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                                      text=fitz.PDF_REDACT_TEXT_REMOVE)
                output_pdf = fitz.open()
                output_page = output_pdf.new_page(width=bounds.width, height=bounds.height)
                output_page.show_pdf_page(output_page.rect, isolated, 0, clip=bounds)
                candidate = out / (entry['id'] + '.candidate.pdf')
                output_pdf.save(candidate, garbage=4, deflate=True)
                output_pdf.close()
                reference = fitz.open()
                reference_page = reference.new_page(width=bounds.width, height=bounds.height)
                reference_page.show_pdf_page(reference_page.rect, source, number, clip=bounds)
                matrix = fitz.Matrix(3, 3)
                expected = reference_page.get_pixmap(matrix=matrix, alpha=False)
                with fitz.open(candidate) as actual:
                    observed = actual[0].get_pixmap(matrix=matrix, alpha=False)
                    expected.save(out / (entry['id'] + '-source.png'))
                    observed.save(out / (entry['id'] + '-candidate.png'))
                    same = (expected.width, expected.height, expected.samples) == (observed.width, observed.height, observed.samples)
                    escaped = outside_characters(actual[0])
                    if not same or escaped:
                        raise ValueError(f"Crop {entry['id']} changed visible content or retained crop-external text; inspect candidate PNGs and adjust the crop, do not accept it.")
                    detail = {'id': entry['id'], 'page': number + 1, 'rect': list(bounds),
                              'width_pt': bounds.width, 'height_pt': bounds.height,
                              'source_render_equal_at_dpi': 216, 'outside_text_characters': 0,
                              'vector_path_count': len(actual[0].get_drawings()),
                              'raster_placement_count': len(actual[0].get_image_info()), 'visual_review': 'pending'}
                final = out / (entry['id'] + '.pdf')
                candidate.rename(final)
                detail.update(file=final.name, sha256=sha(final))
                report['figures'].append(detail)
                reference.close()
                isolated.close()
                save(out / 'crop_manifest.json', report)
        if sha(source_path) != source_hash:
            raise ValueError('The original PDF changed during cropping.')
        report['status'] = 'mechanical_checks_passed_visual_review_pending'
    except Exception as error:
        report.update(status='failed', error=str(error))
        save(out / 'crop_manifest.json', report)
        raise
    save(out / 'crop_manifest.json', report)
    return report


def compile_tex(args):
    tex = Path(args.tex).resolve(strict=True)
    if tex.suffix.lower() != '.tex':
        raise ValueError('--tex must name a TeX source file.')
    executable = shutil.which(args.latexmk) or (str(Path(args.latexmk).resolve()) if Path(args.latexmk).is_file() else None)
    if not executable:
        raise ValueError('latexmk not found; pass --latexmk with the detected TeX Live executable.')
    build = new_directory(args.build)
    sensitive_variable = re.compile(r'(TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH|API.?KEY|PRIVATE.?KEY|APP.?KEY|^MATHPIX_|^VERTEX_)', re.I)
    env = {key: value for key, value in os.environ.items() if not sensitive_variable.search(key)}
    env['PATH'] = str(Path(executable).parent) + os.pathsep + env.get('PATH', '')
    env.update(shell_escape='f', openin_any='p', openout_any='p')
    command = [executable, '-norc', '-xelatex', '-interaction=nonstopmode', '-halt-on-error',
               '-file-line-error', '-synctex=1', '-latexoption=-no-shell-escape', '-outdir=' + str(build), tex.name]
    started = datetime.now(timezone.utc).isoformat()
    timed_out = False
    try:
        process = subprocess.run(command, cwd=tex.parent, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=args.timeout, check=False)
        returncode, raw = process.returncode, process.stdout
    except subprocess.TimeoutExpired as error:
        returncode, raw, timed_out = None, error.stdout or b'', True
    output = raw.decode('utf-8', errors='replace')
    (build / 'compile_stdout.log').write_text(output, encoding='utf-8')
    log_path = build / (tex.stem + '.log')
    log = log_path.read_text(encoding='utf-8', errors='replace') if log_path.exists() else output
    pdf_path = build / (tex.stem + '.pdf')
    overfull = re.findall(r'Overfull \\[hv]box[^\n]*', log)
    missing = re.findall(r'Missing character:[^\n]*', log)
    report = {'started_at_utc': started, 'tex': str(tex), 'tex_sha256': sha(tex), 'command': command,
              'returncode': returncode, 'timed_out': timed_out, 'pdf_exists': pdf_path.exists(),
              'pdf_sha256': sha(pdf_path) if pdf_path.exists() else None,
              'overfull_boxes': overfull, 'missing_characters': missing,
              'warnings': re.findall(r'(?:LaTeX|Package [\w-]+) Warning:[^\n]*', log),
              'shell_escape': False, 'visual_review': 'pending', 'semantic_review': 'pending'}
    report['status'] = ('compiled_needs_layout_review' if returncode == 0 and pdf_path.exists()
                        else 'compile_failed')
    save(build / 'compile_report.json', report)
    return report


def inspect(args):
    fitz = pdf_library()
    pdf = Path(args.pdf).resolve(strict=True)
    pdf_hash = sha(pdf)
    objects = read(args.objects) if args.objects else None
    if objects and objects.get('pdf_sha256') != pdf_hash:
        raise ValueError('Object geometry is stale: PDF SHA-256 does not match.')
    pages, outside_text, unembedded = [], [], set()
    with fitz.open(pdf) as document:
        for index, page in enumerate(document):
            for kind, bounds in page.get_bboxlog():
                if kind in ('fill-text', 'stroke-text') and not (page.rect + (-.1, -.1, .1, .1)).contains(fitz.Rect(bounds)):
                    outside_text.append({'page': index + 1, 'kind': kind, 'rect': list(bounds)})
            for font in page.get_fonts():
                if font[0] and not document.extract_font(font[0])[3]:
                    unembedded.add(font[3])
            pages.append({'page': index + 1, 'width_pt': page.rect.width, 'height_pt': page.rect.height,
                          'text_characters': len(page.get_text()), 'vector_path_count': len(page.get_drawings()),
                          'raster_placement_count': len(page.get_image_info())})
        overlaps, outside_objects = [], []
        placed = objects.get('objects', []) if objects else []
        for index, obj in enumerate(placed):
            page_number, bounds = int(obj['page']), fitz.Rect(obj['rect'])
            if page_number < 1 or page_number > len(document) or bounds.is_empty or bounds.is_infinite:
                raise ValueError('Invalid placed object page or rectangle.')
            if not document[page_number - 1].rect.contains(bounds):
                outside_objects.append(obj)
            for other in placed[index + 1:]:
                if obj['page'] == other['page'] and (bounds & fitz.Rect(other['rect'])).get_area() > 1:
                    overlaps.append({'page': page_number, 'objects': [obj['id'], other['id']]})
    report = {'pdf': str(pdf), 'pdf_sha256': pdf_hash, 'page_count': len(pages), 'pages': pages,
              'outside_text_paint': outside_text, 'unembedded_fonts': sorted(unembedded),
              'object_geometry_supplied': objects is not None, 'outside_objects': outside_objects,
              'object_overlap_candidates': overlaps, 'visual_review': 'pending', 'semantic_review': 'not_performed',
              'limits': ['Does not detect every text-text overlap or clipping inside page bounds.',
                         'Object checks cover only the explicitly supplied top-level boxes.',
                         'Zero findings is not visual or semantic acceptance.']}
    report['status'] = 'needs_review' if outside_text or unembedded or outside_objects or overlaps else 'mechanical_checks_passed_review_pending'
    destination = Path(args.report).resolve()
    if destination.exists():
        raise ValueError('Report exists; choose a new revision path to avoid overwriting previous evidence.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    save(destination, report)
    return report


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest='operation', required=True)
    init = commands.add_parser('init', help='Create a fresh independent run; never adopts an older completed run.')
    init.add_argument('--pdf', required=True)
    destination = init.add_mutually_exclusive_group(required=True)
    destination.add_argument('--output-root', help='Legacy explicit parent for standalone runs.')
    destination.add_argument('--workspace', help='Fixed workspace; initializes it and creates a fresh source snapshot under runs/.')
    init.add_argument('--model', help='Override content routing with a single translation model')
    init.add_argument('--thinking', help='Reasoning effort for a single-model override')
    init.set_defaults(handler=initialize)
    image = commands.add_parser('render', help='Render images for real visual inspection, not automatic approval.')
    image.add_argument('--pdf', required=True)
    image.add_argument('--out', required=True)
    image.add_argument('--dpi', type=int, default=160)
    image.add_argument('--pages', help='Comma-separated 1-based pages; omit for every page.')
    image.set_defaults(handler=render)
    figure = commands.add_parser('crop', help='Physically isolate a reviewed crop and compare its rendered pixels.')
    figure.add_argument('--pdf', required=True)
    figure.add_argument('--spec', required=True)
    figure.add_argument('--out', required=True)
    figure.set_defaults(handler=crop)
    compile_command = commands.add_parser('compile', help='Compile a reviewed local TeX project using detected TeX Live.')
    compile_command.add_argument('--tex', required=True)
    compile_command.add_argument('--build', required=True)
    compile_command.add_argument('--latexmk', default='latexmk')
    compile_command.add_argument('--timeout', type=int, default=300)
    compile_command.set_defaults(handler=compile_tex)
    audit = commands.add_parser('inspect', help='Inspect PDF paint bounds, fonts and optional known object boxes.')
    audit.add_argument('--pdf', required=True)
    audit.add_argument('--objects', help='JSON bound to pdf_sha256; top-level objects [{id,page,rect}].')
    audit.add_argument('--report', required=True)
    audit.set_defaults(handler=inspect)
    return result


def main():
    args = parser().parse_args()
    if hasattr(args, 'dpi') and not 72 <= args.dpi <= 600:
        raise ValueError('Rendering dpi must be between 72 and 600.')
    value = args.handler(args)
    print(json.dumps(value, ensure_ascii=False, indent=2))
    if value.get('status') == 'compile_failed':
        return 1
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, RuntimeError) as error:
        print(json.dumps({'status': 'failed', 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
