"""Offline contract tests. No network or paid API calls are made."""
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import zipfile

import mathpix_export as mod


def archive_bytes(entries=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, value in (entries or [("paper/main.tex", r"\documentclass{article}\begin{document}x\end{document}"),
                                        ("paper/images/figure.png", b"synthetic-image")]):
            if isinstance(name, str):
                raw_name = name
                name = zipfile.ZipInfo(raw_name)
                # Windows zipfile normalizes backslashes when constructed. Keep
                # the actual hostile bytes, as an archive made elsewhere would.
                name.filename = raw_name
            archive.writestr(name, value)
    return buffer.getvalue()


class FakeClient:
    def __init__(self, fail_submit=False, processing=False):
        self.calls = []
        self.fail_submit = fail_submit
        self.processing = processing

    def json(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if method == "POST":
            if self.fail_submit:
                raise mod.ExportError("do-not-leak-secret-app-key")
            return {"pdf_id": "test_123", "app_key": "do-not-leak-secret-app-key"}
        if "converter" in path:
            return {"status": "completed", "conversion_status": {"tex.zip": {"status": "completed"}}}
        return {"status": "processing" if self.processing else "completed", "num_pages": 1,
                "percent_done": 100, "app_id": "do-not-leak-secret-app-id"}

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return archive_bytes() if path.endswith(".zip") else b"# Test paper\nEquation $x=1$."


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = self.root / "source.pdf"
        self.pdf.write_bytes(b"%PDF-1.4\nsynthetic fixture only\n%%EOF")
        self.out = self.root / "ocr"

    def tearDown(self):
        self.tmp.cleanup()

    def state(self):
        return json.loads((self.out / "mathpix_state.json").read_text(encoding="utf-8"))

    def test_normal_export_and_no_network_when_completed(self):
        client = FakeClient()
        result = mod.export(self.pdf, self.out, client)
        self.assertEqual(result["status"], "exported")
        self.assertEqual(result["main_tex_candidates"], ["paper/main.tex"])
        self.assertTrue(result["crc_verified"])
        self.assertFalse(result["compiled"])
        self.assertEqual(self.state()["source_sha256"], mod.sha(self.pdf.read_bytes()))
        self.assertEqual(sum(m == "POST" for m, _, _ in client.calls), 1)
        submit = client.calls[0][2]["body"]
        self.assertIn(b'"tex.zip": true', submit)
        self.assertIn(b'"include_equation_tags": true', submit)
        client.calls.clear()
        mod.export(self.pdf, self.out, client)
        self.assertEqual(client.calls, [])
        self.assertNotIn("do-not-leak", (self.out / "mathpix_state.json").read_text(encoding="utf-8"))

    def test_ambiguous_submit_persisted_and_never_repeated(self):
        client = FakeClient(fail_submit=True)
        with self.assertRaisesRegex(mod.ExportError, "outcome uncertain") as caught:
            mod.export(self.pdf, self.out, client)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(self.state()["status"], "submission_uncertain")
        self.assertEqual(self.state()["submission_attempts"], 1)
        client.calls.clear()
        with self.assertRaisesRegex(mod.ExportError, "Do not POST again"):
            mod.export(self.pdf, self.out, client)
        self.assertEqual(client.calls, [])
        client.fail_submit = False
        result = mod.export(self.pdf, self.out, client, pdf_id="test_123")
        self.assertEqual(result["status"], "exported")
        self.assertFalse(any(m == "POST" for m, _, _ in client.calls))
        self.assertIn("operator-asserted", self.state()["recovered_source_binding"])

    def test_crash_after_submission_intent_also_refuses_post(self):
        self.out.mkdir()
        mod.write_json(self.out / "mathpix_state.json", {"source_sha256": mod.sha(self.pdf.read_bytes()),
                        "options": mod.OPTIONS, "status": "submitting", "submission_attempts": 1})
        client = FakeClient()
        with self.assertRaisesRegex(mod.ExportError, "Do not POST again"):
            mod.export(self.pdf, self.out, client)
        self.assertEqual(client.calls, [])

    def test_changed_source_and_conflicting_pdf_id_do_not_make_requests(self):
        client = FakeClient()
        mod.export(self.pdf, self.out, client)
        client.calls.clear()
        with self.assertRaisesRegex(mod.ExportError, "conflicts"):
            mod.export(self.pdf, self.out, client, pdf_id="other_456")
        self.pdf.write_bytes(self.pdf.read_bytes() + b"changed")
        with self.assertRaisesRegex(mod.ExportError, "SHA256 differs"):
            mod.export(self.pdf, self.out, client)
        self.assertEqual(client.calls, [])

    def test_timeout_keeps_pdf_id_and_sleep_is_bounded(self):
        client = FakeClient(processing=True)
        now = [0]
        sleeps = []
        def sleep(value):
            sleeps.append(value)
            now[0] += value
        with self.assertRaises(mod.Pending):
            mod.export(self.pdf, self.out, client, timeout=11, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(self.state()["pdf_id"], "test_123")
        self.assertEqual(self.state()["status"], "pending_resume")
        self.assertTrue(sleeps and max(sleeps) <= 5)
        self.assertFalse(any(path.endswith(".zip") for _, path, _ in client.calls))
        client.processing = False
        client.calls.clear()
        mod.export(self.pdf, self.out, client)
        self.assertFalse(any(method == "POST" for method, _, _ in client.calls))

    def test_existing_unrelated_output_is_not_reused(self):
        self.out.mkdir()
        (self.out / "old.tex").write_text("prior task", encoding="utf-8")
        client = FakeClient()
        with self.assertRaisesRegex(mod.ExportError, "must be empty"):
            mod.export(self.pdf, self.out, client)
        self.assertEqual(client.calls, [])

    def test_malicious_zip_names_and_duplicates_are_rejected(self):
        bad_names = ["../evil.tex", "/tmp/evil.tex", "C:/evil.tex", "C:evil.tex", "\\\\host\\evil.tex",
                     "nested\\evil.tex", "nested/../evil.tex", "foo:stream", "NUL.tex", "space. /a.tex"]
        for number, name in enumerate(bad_names):
            with self.subTest(name=name):
                path = self.root / "bad.zip"
                project = self.root / f"project-{number}"
                path.write_bytes(archive_bytes([(name, "data")]))
                with self.assertRaises(mod.ExportError):
                    mod.extract_project(path, project)
                self.assertFalse(project.exists())
        for entries in [[("MAIN.tex", "a"), ("main.tex", "b")], [("p", "a"), ("p/a.tex", "b")]]:
            path.write_bytes(archive_bytes(entries))
            with self.assertRaises(mod.ExportError):
                mod.extract_project(path, self.root / "project")

    def test_zip_symlink_and_crc_damage_rejected(self):
        info = zipfile.ZipInfo("link.tex")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        path = self.root / "bad.zip"
        path.write_bytes(archive_bytes([(info, "../outside.tex")]))
        with self.assertRaises(mod.ExportError):
            mod.extract_project(path, self.root / "project")
        data = archive_bytes([("main.tex", "uniquefixturetext")])
        path.write_bytes(data.replace(b"uniquefixturetext", b"brokenfixturetxt"))
        with self.assertRaisesRegex(mod.ExportError, "CRC"):
            mod.extract_project(path, self.root / "project")

    def test_existing_edited_project_is_not_overwritten(self):
        mod.export(self.pdf, self.out, FakeClient())
        main = self.out / "project/paper/main.tex"
        main.write_text("user modification", encoding="utf-8")
        with self.assertRaisesRegex(mod.ExportError, "differs from the archive"):
            mod.export(self.pdf, self.out, FakeClient())
        self.assertEqual(main.read_text(encoding="utf-8"), "user modification")

    def test_transport_http_body_is_not_disclosed(self):
        client = mod.Client({"app_id": "secret-id", "app_key": "secret-key"})
        failure = urllib.error.HTTPError("https://api.mathpix.com/v3/pdf", 401, "secret-key", {}, io.BytesIO(b"secret-key"))
        with patch.object(client.opener, "open", side_effect=failure):
            with self.assertRaises(mod.ExportError) as caught:
                client.request("POST", "/pdf")
        self.assertNotIn("secret", str(caught.exception))

    def test_credential_json_is_explicit_and_not_modified(self):
        path = self.root / "credentials.json"
        value = b'{"app_id":"synthetic-id","app_key":"synthetic-key"}'
        path.write_bytes(value)
        self.assertEqual(mod.credentials(str(path))["app_key"], "synthetic-key")
        self.assertEqual(path.read_bytes(), value)
        with patch.dict(mod.os.environ, {}, clear=True):
            with self.assertRaises(mod.ExportError):
                mod.credentials(None)

    def test_download_redirect_trust_and_authentication_boundary(self):
        self.assertTrue(mod.trusted_url("https://cdn.mathpix.com/cropped/a.png"))
        for url in ("https://mathpix.com.evil.test/a", "http://api.mathpix.com/a", "https://user:pw@mathpix.com/a",
                    "https://127.0.0.1/a", "https://api.mathpix.com:444/a"):
            self.assertFalse(mod.trusted_url(url))
        requests = []
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, limit): return b"artifact"
        def open_response(request, **kwargs):
            requests.append(request)
            if len(requests) == 1:
                raise urllib.error.HTTPError(request.full_url, 302, "redirect", {"Location": "https://cdn.mathpix.com/a"}, None)
            return Response()
        client = mod.Client({"app_id": "synthetic-id", "app_key": "synthetic-key"})
        with patch.object(client.opener, "open", side_effect=open_response):
            self.assertEqual(client.request("GET", "/pdf/test.tex.zip", download=True), b"artifact")
        self.assertTrue(requests[0].has_header("App_key"))
        self.assertFalse(requests[1].has_header("App_key"))


if __name__ == "__main__":
    unittest.main()
