#!/usr/bin/env python3
"""Export a source-bound Mathpix TeX project; reruns resume without a second POST."""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

API = "https://api.mathpix.com/v3"
OPTIONS = {"conversion_formats": {"tex.zip": True}, "include_equation_tags": True}
MAX_DOWNLOAD = 1024 * 1024 * 1024


class ExportError(Exception):
    pass


class Pending(ExportError):
    """Safe to resume this same run: no new submission is necessary."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def credentials(path: str | None) -> dict[str, str]:
    """Only explicit environment variables or an explicitly supplied JSON file."""
    if path:
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            pair = {k: raw.get(k) for k in ("app_id", "app_key")}
        except Exception:
            raise ExportError("Cannot read credential JSON (contents withheld).") from None
    else:
        pair = {"app_id": os.getenv("MATHPIX_APP_ID"), "app_key": os.getenv("MATHPIX_APP_KEY")}
    if any(not isinstance(v, str) or not v.strip() or "\n" in v or "\r" in v for v in pair.values()):
        raise ExportError("Set MATHPIX_APP_ID and MATHPIX_APP_KEY, or supply --credentials-json with app_id/app_key.")
    return pair


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trusted_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and parsed.port in (None, 443)
                and not parsed.username and not parsed.password
                and (host == "mathpix.com" or host.endswith(".mathpix.com")))
    except ValueError:
        return False


class Client:
    """No transport retries or credential-bearing redirects; errors omit bodies."""
    def __init__(self, headers: dict[str, str]):
        self.headers = headers
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method: str, path: str, body: bytes | None = None,
                content_type: str | None = None, timeout: float = 60,
                download: bool = False) -> bytes:
        url = API + path
        for _ in range(6):
            if not trusted_url(url):
                raise ExportError("Untrusted result redirect; download stopped without forwarding credentials.")
            headers = dict(self.headers) if urllib.parse.urlsplit(url).hostname == "api.mathpix.com" else {}
            if content_type:
                headers["Content-Type"] = content_type
            request = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    if response.status != 200:
                        raise Pending(f"Mathpix returned HTTP {response.status}; resume the same run later.")
                    limit = MAX_DOWNLOAD if download else 4 * 1024 * 1024
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise ExportError("Mathpix response exceeds the local size limit.")
                    return data
            except urllib.error.HTTPError as exc:
                if download and method == "GET" and exc.code in (301, 302, 303, 307, 308):
                    url = urllib.parse.urljoin(url, exc.headers.get("Location", ""))
                    continue
                # Never persist arbitrary response text: it can echo authentication.
                raise ExportError(f"Mathpix HTTP {exc.code}; response body withheld.") from None
            except (urllib.error.URLError, TimeoutError, OSError):
                raise ExportError("Mathpix network request failed; transport details withheld.") from None
        raise ExportError("Too many result redirects.")

    def json(self, method: str, path: str, **kwargs) -> dict:
        try:
            result = json.loads(self.request(method, path, **kwargs).decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise ExportError("Mathpix returned invalid JSON; response body withheld.") from None
        if not isinstance(result, dict):
            raise ExportError("Mathpix returned a non-object JSON response.")
        return result


def multipart(pdf_bytes: bytes) -> tuple[bytes, str]:
    boundary = "MathpixExport" + uuid.uuid4().hex
    start = (f'--{boundary}\r\nContent-Disposition: form-data; name="options_json"\r\n\r\n'
             + json.dumps(OPTIONS) + f'\r\n--{boundary}\r\n'
             + 'Content-Disposition: form-data; name="file"; filename="source.pdf"\r\n'
             + 'Content-Type: application/pdf\r\n\r\n').encode("ascii")
    return start + pdf_bytes + f"\r\n--{boundary}--\r\n".encode("ascii"), f"multipart/form-data; boundary={boundary}"


@contextlib.contextmanager
def run_lock(out: Path):
    """OS locks release after a crash; a surviving .run.lock file is harmless."""
    with (out / ".run.lock").open("a+b") as stream:
        stream.seek(0)
        if not stream.read(1):
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ExportError("Another process holds this run; do not submit concurrently.") from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def zip_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Validate every name before any extraction, including Windows aliases."""
    infos = archive.infolist()
    if len(infos) > 10000 or sum(i.file_size for i in infos) > 2 * MAX_DOWNLOAD:
        raise ExportError("Archive exceeds member/expanded-size limits.")
    names: dict[str, bool] = {}
    reserved = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)}
    for info in infos:
        name = info.orig_filename
        win = PureWindowsPath(name)
        parts = PurePosixPath(name).parts
        mode = (info.external_attr >> 16) & 0xFFFF
        if (not name or "\x00" in name or "\\" in name or ":" in name
                or name.startswith("/") or win.drive or win.is_absolute()
                or any(p in ("..", ".") for p in name.rstrip("/").split("/"))
                or any(not p or p[-1:] in (".", " ") or p.split(".")[0].lower() in reserved
                       or any(ord(c) < 32 for c in p) for p in parts)
                or stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
                or info.flag_bits & 1):
            raise ExportError("Unsafe or unsupported ZIP member path/type.")
        key = "/".join(parts).casefold()
        if key in names:
            raise ExportError("Duplicate or case-colliding ZIP member path.")
        names[key] = info.is_dir()
    for key in names:
        parent = PurePosixPath(key).parent
        while str(parent) != ".":
            if str(parent) in names and not names[str(parent)]:
                raise ExportError("ZIP file/directory path collision.")
            parent = parent.parent
    try:
        bad = archive.testzip()
    except (RuntimeError, OSError, zipfile.BadZipFile):
        raise ExportError("ZIP CRC or decompression validation failed.") from None
    if bad:
        raise ExportError("ZIP CRC validation failed.")
    return infos


def extract_project(zip_path: Path, project: Path) -> dict:
    """Retain archive paths. Inspect, but never execute or compile, returned TeX."""
    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile):
        raise ExportError("Downloaded tex.zip is not a valid ZIP archive.") from None
    with archive:
        infos = zip_members(archive)
        files = [i for i in infos if not i.is_dir()]
        tex = [i.filename for i in files if i.filename.lower().endswith(".tex")]
        if not tex:
            raise ExportError("Mathpix ZIP contains no TeX source.")
        inventory = [{"path": i.filename, "bytes": i.file_size, "sha256": sha(archive.read(i))} for i in files]
        if project.exists():
            for item in inventory:
                path = project / item["path"]
                if path.is_symlink() or not path.is_file() or sha(path.read_bytes()) != item["sha256"]:
                    raise ExportError("Existing OCR project differs from the archive; preserve edits in a separate project.")
        else:
            stage = project.parent / (".extract-" + uuid.uuid4().hex)
            stage.mkdir()
            try:
                for info in files:
                    dest = stage.joinpath(*PurePosixPath(info.filename).parts)
                    if not dest.resolve().is_relative_to(stage.resolve()):
                        raise ExportError("ZIP extraction target escaped staging directory.")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open("xb") as stream:
                        stream.write(archive.read(info))
                stage.rename(project)
            finally:
                if stage.exists() and stage.resolve().parent == project.parent.resolve():
                    shutil.rmtree(stage)
        mains = []
        for item in tex:
            text = (project / item).read_text(encoding="utf-8", errors="replace")
            if re.search(r"\\documentclass(?:\[|\{)", text) and "\\begin{document}" in text:
                mains.append(item)
        return {"tex_files": tex, "main_tex_candidates": mains, "files": inventory,
                "compiled": False, "crc_verified": True}


def safe_status(raw: dict, converter: bool = False) -> dict:
    """Persist only known typed status fields; no raw responses or error prose."""
    allowed = {"received", "loaded", "split", "processing", "pending", "running", "completed", "error", "failed"}
    status = raw.get("status")
    result = {"status": status if isinstance(status, str) and status in allowed else "unknown"}
    for key in ("num_pages", "num_pages_completed", "percent_done"):
        if isinstance(raw.get(key), (int, float)):
            result[key] = raw[key]
    if converter:
        conversion = raw.get("conversion_status", {})
        fmt = conversion.get("tex.zip", {}) if isinstance(conversion, dict) else {}
        status = fmt.get("status") if isinstance(fmt, dict) else None
        result["tex_zip_status"] = status if isinstance(status, str) and status in allowed else "unknown"
    return result


def valid_pdf_id(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise ExportError("Missing or invalid Mathpix pdf_id; response body withheld.")
    return value


def export(pdf: Path, out: Path, client: Client, *, pdf_id: str | None = None,
           timeout: float = 1800, poll_interval: float = 5,
           clock=time.monotonic, sleep=time.sleep) -> dict:
    if timeout <= 0 or not 0 < poll_interval <= 5:
        raise ExportError("Use a positive timeout and a poll interval in (0, 5] seconds.")
    source = pdf.read_bytes()
    if not source.startswith(b"%PDF-"):
        raise ExportError("Source is not a PDF (missing PDF header).")
    fingerprint = sha(source)
    out.mkdir(parents=True, exist_ok=True)
    with run_lock(out):
        state_path = out / "mathpix_state.json"
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if state.get("source_sha256") != fingerprint:
                raise ExportError("Source SHA256 differs from this run. Use a new output directory for a new source.")
            if state.get("options") != OPTIONS:
                raise ExportError("Stored OCR options differ; use a new run instead of changing an existing submission.")
        else:
            if any(p.name != ".run.lock" for p in out.iterdir()):
                raise ExportError("New OCR output must be empty; existing completed work is not reused as a new task.")
            state = {"run_id": str(uuid.uuid4()), "started_utc": utc(), "source_pdf": str(pdf.resolve()),
                     "source_sha256": fingerprint, "source_bytes": len(source), "options": OPTIONS,
                     "status": "prepared", "submission_attempts": 0}
            write_json(state_path, state)
        if pdf_id:
            pdf_id = valid_pdf_id(pdf_id)
            if state.get("pdf_id") and state["pdf_id"] != pdf_id:
                raise ExportError("Explicit pdf_id conflicts with this run's saved pdf_id.")
            if not state.get("pdf_id"):
                state.update(pdf_id=pdf_id, status="submitted", recovered_pdf_id=True,
                             recovered_source_binding="operator-asserted; service does not return source SHA256")
                write_json(state_path, state)
        if not state.get("pdf_id") and (state.get("submission_attempts", 0) or state["status"] != "prepared"):
            raise ExportError("Submission outcome is uncertain. Do not POST again. Recover with --pdf-id or explicitly choose a new run.")
        deadline = clock() + timeout

        def remaining() -> float:
            value = deadline - clock()
            if value <= 0:
                raise Pending("Time limit reached; rerun the same command to resume this run.")
            return min(60, value)

        try:
            if not state.get("pdf_id"):
                body, content_type = multipart(source)
                request_timeout = remaining()
                # Persist intent BEFORE crossing the network boundary. Even a crash
                # between POST and receipt cannot cause an automatic second POST.
                state.update(status="submitting", submission_attempts=1)
                write_json(state_path, state)
                try:
                    response = client.json("POST", "/pdf", body=body, content_type=content_type, timeout=request_timeout)
                    candidate_id = valid_pdf_id(response.get("pdf_id"))
                    state.update(status="submitted", pdf_id=candidate_id, submitted_utc=utc())
                    write_json(state_path, state)
                except BaseException:
                    state.update(status="submission_uncertain")
                    write_json(state_path, state)
                    raise ExportError("Submission outcome uncertain; no automatic POST retry. Recover the pdf_id before resuming.") from None
            identifier = valid_pdf_id(state["pdf_id"])
            for stage, path, donekey in (("pdf", f"/pdf/{identifier}", "status"),
                                          ("converter", f"/converter/{identifier}", "tex_zip_status")):
                if state.get(stage + "_status", {}).get(donekey) == "completed":
                    continue
                while True:
                    status = safe_status(client.json("GET", path, timeout=remaining()), stage == "converter")
                    state.update(status="processing", **{stage + "_status": status})
                    write_json(state_path, state)
                    if status[donekey] == "completed":
                        break
                    if status[donekey] in {"error", "failed"}:
                        raise ExportError(f"Mathpix {stage} processing failed; resume only after checking the saved pdf_id.")
                    sleep(min(poll_interval, remaining()))
            for suffix, name in (("tex.zip", "source.tex.zip"), ("mmd", "source.mmd")):
                destination = out / name
                existing = state.get("downloads", {}).get(name)
                if existing and destination.is_file() and sha(destination.read_bytes()) == existing["sha256"]:
                    continue
                data = client.request("GET", f"/pdf/{identifier}.{suffix}", timeout=remaining(), download=True)
                if not data or (suffix == "mmd" and data.lstrip().startswith((b"{", b"<!DOCTYPE", b"<html"))):
                    raise ExportError("Unexpected result body; not saved as a completed artifact.")
                temporary = destination.with_suffix(destination.suffix + ".tmp")
                temporary.write_bytes(data)
                temporary.replace(destination)
                state.setdefault("downloads", {})[name] = {"sha256": sha(data), "bytes": len(data)}
                write_json(state_path, state)
            inventory = extract_project(out / "source.tex.zip", out / "project")
            write_json(out / "export_inventory.json", {"source_sha256": fingerprint, "pdf_id": identifier, **inventory})
            state.update(status="exported", finished_utc=utc(), inventory="export_inventory.json")
            write_json(state_path, state)
            return {"status": "exported", "run_id": state["run_id"], "pdf_id": identifier,
                    "source_sha256": fingerprint, "out": str(out.resolve()), **inventory}
        except Pending:
            state.update(status="pending_resume")
            write_json(state_path, state)
            raise
        except ExportError:
            if state["status"] != "submission_uncertain":
                state.update(status="failed_resume_available")
                write_json(state_path, state)
            raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="Empty directory for new tasks; same directory to resume this run.")
    parser.add_argument("--pdf-id", help="Explicit recovery ID; never triggers a new POST.")
    parser.add_argument("--credentials-json", help="Explicit user-provided JSON with app_id and app_key; never copied.")
    parser.add_argument("--timeout-seconds", type=float, default=1800)
    parser.add_argument("--poll-interval", type=float, default=5)
    args = parser.parse_args(argv)
    try:
        result = export(args.pdf, args.out, Client(credentials(args.credentials_json)), pdf_id=args.pdf_id,
                        timeout=args.timeout_seconds, poll_interval=args.poll_interval)
        print(json.dumps({k: result[k] for k in ("status", "run_id", "pdf_id", "source_sha256", "out", "main_tex_candidates")}, ensure_ascii=False))
        return 0
    except Pending as exc:
        print(json.dumps({"status": "pending_resume", "message": str(exc)}, ensure_ascii=False))
        return 2
    except ExportError as exc:
        print(json.dumps({"status": "stopped", "message": str(exc)}, ensure_ascii=False))
        return 1
    except (OSError, ValueError, KeyError):
        print(json.dumps({"status": "stopped", "message": "Local I/O or state validation failed; details withheld."}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
