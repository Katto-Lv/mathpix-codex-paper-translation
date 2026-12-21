"""Offline tests: fake model calls, temporary synthetic inputs/credentials only."""
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

import vertex_translate as vt


def config(**changes):
    value = {"model": "gemini-3.8-flash", "thinking": "HIGH", "location": "global",
             "expected_model_version": None, "max_output_tokens": 2048,
             "batch_size": 2, "max_attempts": 3, "timeout": 30}
    value.update(changes)
    return value


def response(text, **changes):
    value = {"visible_text": text, "finish_reason": "STOP", "candidate_count": 1,
             "model_version": "gemini-3.8-flash", "usage_metadata": {"totalTokenCount": 12},
             "response_id": "fake-response",
             "request_sha256": vt.digest(vt.request_body("text", vt.SYSTEM, 2048, "HIGH"))}
    value.update(changes)
    return value


class EchoClient:
    def __init__(self):
        self.calls = 0

    def generate(self, prompt, system, max_tokens, schema):
        self.calls += 1
        rows = json.loads(prompt.split("\n来源单元：\n", 1)[1])
        return response(json.dumps({"translations": [{"id": r["id"], "text": "译文 " + r["text"]} for r in rows]}),
                        request_sha256=vt.digest(vt.request_body(prompt, system, max_tokens, "HIGH", schema)))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.plan = self.root / "plan.json"
        self.glossary = self.root / "glossary.json"
        self.output = self.root / "run"
        vt.write_json(self.plan, {"units": [{"id": "a", "source": "frequency"},
                                            {"id": "b", "source": "$x$ value", "protected": "ZXQ0000XQZ value", "tokens": ["$x$"]}]})
        vt.write_json(self.glossary, {"terms": [{"source": "frequency", "target": "频率"}]})

    def tearDown(self):
        self.temp.cleanup()

    def run_plan(self, client=None, cfg=None, **kwargs):
        client = client or EchoClient()
        return vt.run_translation(self.plan, self.glossary, self.output, cfg or config(), lambda: client, sleep=lambda _: None, **kwargs)

    def test_order_restoration_and_no_network_on_resume(self):
        client = EchoClient()
        result = self.run_plan(client)
        self.assertEqual(client.calls, 1)
        self.assertEqual([x["id"] for x in result["translations"]], ["a", "b"])
        self.assertEqual(result["translations"][1]["translation"], "译文 $x$ value")
        self.assertTrue(result["all_restored"])
        factory = Mock(side_effect=AssertionError("No client should be created for completed cache"))
        result2 = vt.run_translation(self.plan, self.glossary, self.output, config(), factory)
        factory.assert_not_called()
        self.assertEqual(result2["new_successful_batches"], 0)
        self.assertEqual(result2["semantic_review"], "not_performed")

    def test_bound_changes_reject_before_network_and_do_not_overwrite(self):
        self.run_plan()
        old = (self.output / "translations.json").read_bytes()
        for cfg in [config(model="gemini-3.5-flash"), config(thinking="MEDIUM"), config(batch_size=1)]:
            with self.subTest(cfg=cfg), self.assertRaisesRegex(vt.WorkflowError, "different input"):
                self.run_plan(cfg=cfg)
        vt.write_json(self.glossary, {"terms": []})
        with self.assertRaisesRegex(vt.WorkflowError, "different input"):
            self.run_plan()
        self.assertEqual(old, (self.output / "translations.json").read_bytes())

    def test_input_byte_change_rejects_resume(self):
        self.run_plan()
        self.plan.write_bytes(self.plan.read_bytes() + b"\n")
        with self.assertRaisesRegex(vt.WorkflowError, "different input"):
            self.run_plan()

    def test_partial_resume_preserves_accepted_unit_and_requests_only_remaining(self):
        client = Mock()
        prompt = vt.batch_prompt(vt.read_json(self.plan)["units"][:1], vt.read_json(self.glossary))
        first = response(json.dumps({"translations": [{"id": "a", "text": "频率"}]}),
                         request_sha256=vt.digest(vt.request_body(prompt, vt.SYSTEM, 2048, "HIGH", vt.SCHEMA)))
        client.generate.side_effect = [first, vt.RequestError(403, "generate")]
        with self.assertRaises(vt.RequestError):
            self.run_plan(client, config(batch_size=1))
        receipts = list((self.output / "units").glob("*.json"))
        self.assertEqual(len(receipts), 1)
        before = receipts[0].read_bytes()
        resumed = EchoClient()
        result = self.run_plan(resumed, config(batch_size=1))
        self.assertEqual(resumed.calls, 1)
        self.assertEqual(result["translations"][0]["translation"], "频率")
        self.assertEqual(before, receipts[0].read_bytes())

    def test_400_401_403_404_not_retried(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                c = Mock()
                c.generate.side_effect = vt.RequestError(status, "generate")
                with self.assertRaises(vt.RequestError):
                    vt.request_with_retries(c, "text", config(), Path(folder), ["a"], None, lambda _: None)
                self.assertEqual(c.generate.call_count, 1)

    def test_retry_429_and_5xx_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            c = Mock()
            c.generate.side_effect = [vt.RequestError(429, "generate"), vt.RequestError(503, "generate"), response("OK")]
            got, _ = vt.request_with_retries(c, "text", config(), Path(folder), ["a"], None, lambda _: None)
            self.assertEqual(got["visible_text"], "OK")
            self.assertEqual(c.generate.call_count, 3)
        with tempfile.TemporaryDirectory() as folder:
            c = Mock()
            c.generate.side_effect = vt.RequestError(500, "generate")
            with self.assertRaises(vt.RequestError):
                vt.request_with_retries(c, "text", config(), Path(folder), ["a"], None, lambda _: None)
            self.assertEqual(c.generate.call_count, 3)

    def test_unknown_network_stops_then_needs_explicit_retry(self):
        c = Mock()
        c.generate.side_effect = vt.RequestError(0, "generate", unknown=True)
        with self.assertRaises(vt.RequestError):
            self.run_plan(c)
        self.assertEqual(c.generate.call_count, 1)
        with self.assertRaisesRegex(vt.WorkflowError, "retry-uncertain"):
            self.run_plan()
        self.assertEqual(self.run_plan(retry_uncertain=True)["accepted_units"], 2)

    def test_in_flight_interruption_is_not_assumed_successful(self):
        self.output.mkdir()
        binding = vt.make_binding(self.plan.read_bytes(), self.glossary.read_bytes(), config())
        vt.write_json(self.output / "manifest.json", {"fingerprint": vt.digest(vt.encoded(binding)), "binding": binding})
        vt.write_json(self.output / "responses" / "interrupted.json", {"status": "in_flight", "unit_ids": ["a"]})
        with self.assertRaisesRegex(vt.WorkflowError, "retry-uncertain"):
            self.run_plan()

    def test_non_stop_wrong_model_and_missing_model_fail(self):
        for change in ({"finish_reason": "MAX_TOKENS"}, {"model_version": "gemini-3.5-flash"}, {"model_version": None}):
            with self.subTest(change=change):
                with self.assertRaises(vt.WorkflowError):
                    vt.validate_response(response("OK", **change), config())

    def test_version_suffix_is_narrow_not_any_product_prefix(self):
        self.assertTrue(vt.model_matches("gemini-3.8-flash", "gemini-3.8-flash-001"))
        self.assertFalse(vt.model_matches("gemini-3.8-flash", "gemini-3.8-flash-cyber"))
        self.assertFalse(vt.model_matches("gemini-3.8-flash", "gemini-3.8-flash-lite"))
        self.assertTrue(vt.model_matches("model", "model-preview-known", "model-preview-known"))

    def test_missing_duplicate_unknown_out_of_order_placeholder_fail(self):
        unit = {"source": "x", "protected": "ZXQ0XQZ ZXQ1XQZ", "tokens": ["$x$", "$y$"]}
        for bad in ("ZXQ0XQZ", "ZXQ0XQZ ZXQ0XQZ", "ZXQ0XQZ ZXQ2XQZ", "ZXQ1XQZ ZXQ0XQZ"):
            with self.subTest(bad=bad), self.assertRaises(vt.WorkflowError):
                vt.check_translation(unit, bad)
        self.assertEqual(vt.check_translation(unit, "ZXQ0XQZ 与 ZXQ1XQZ"), ("$x$ 与 $y$", True))
        self.assertEqual(vt.check_translation({"source": "$x$", "protected": "ZXQ0XQZ"}, "ZXQ0XQZ"), ("ZXQ0XQZ", False))

    def test_duplicate_missing_and_extra_ids_fail_batch_atomically(self):
        for ids in (["a", "a"], ["a"], ["a", "b", "c"], ["b", "a"]):
            with self.subTest(ids=ids), tempfile.TemporaryDirectory() as folder:
                client = Mock()
                prompt = vt.batch_prompt(vt.read_json(self.plan)["units"], vt.read_json(self.glossary))
                client.generate.return_value = response(json.dumps({"translations": [{"id": i, "text": "内容"} for i in ids]}),
                    request_sha256=vt.digest(vt.request_body(prompt, vt.SYSTEM, 2048, "HIGH", vt.SCHEMA)))
                with self.assertRaises(vt.WorkflowError):
                    vt.run_translation(self.plan, self.glossary, Path(folder), config(), lambda: client)
                self.assertEqual(list((Path(folder) / "units").glob("*.json")), [])

    def test_corrupt_cache_fails_before_new_request(self):
        self.run_plan()
        target = next((self.output / "units").glob("*.json"))
        record = vt.read_json(target)
        record["translation"] = "changed"
        vt.write_json(target, record)
        with self.assertRaisesRegex(vt.WorkflowError, "modified"):
            self.run_plan()

    def test_formula_map_must_restore_source_before_client_creation(self):
        plan = {"units": [{"id": "math", "source": "$x$", "protected": "ZXQ0XQZ", "tokens": ["$y$"]}]}
        vt.write_json(self.plan, plan)
        factory = Mock(side_effect=AssertionError("Must reject before authentication"))
        with self.assertRaisesRegex(vt.WorkflowError, "exactly reproduce source"):
            vt.run_translation(self.plan, self.glossary, self.output, config(), factory)
        factory.assert_not_called()

    def test_malformed_added_markers_cannot_hide_from_sequence_check(self):
        unit = {"source": "$x$", "protected": "ZXQ0XQZ", "tokens": ["$x$"]}
        for suffix in ("ZXQoopsXQZ", "ZXQ", "XQZ", "ZXQ12XQ", "ZXQ１XQZ"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(vt.WorkflowError, "malformed"):
                vt.check_translation(unit, "ZXQ0XQZ " + suffix)
        with self.assertRaisesRegex(vt.WorkflowError, "malformed"):
            vt.validate_units({"units": [{"id": "bad", "source": "text", "protected": "ZXQoopsXQZ"}]})

    def test_received_response_survives_crash_before_unit_receipts(self):
        original_write = vt.write_json
        def crash_before_receipt(path, value):
            if Path(path).parent.name == "units":
                raise OSError("Simulated disk interruption")
            original_write(path, value)
        with patch.object(vt, "write_json", side_effect=crash_before_receipt):
            with self.assertRaises(OSError):
                self.run_plan()
        self.assertEqual(len(list((self.output / "units").glob("*.json"))), 0)
        event = vt.read_json(next((self.output / "responses").glob("*.json")))
        self.assertEqual(event["status"], "received")
        factory = Mock(side_effect=AssertionError("Received response must recover without any API"))
        result = vt.run_translation(self.plan, self.glossary, self.output, config(), factory)
        factory.assert_not_called()
        self.assertEqual(result["recovered_units_from_received"], 2)
        self.assertEqual(result["new_successful_batches"], 0)

    def test_receipt_rehashed_forgery_rejected_against_original_response(self):
        self.run_plan()
        path = next((self.output / "units").glob("000000-*.json"))
        receipt = vt.read_json(path)
        receipt["translation"] = receipt["protected_translation"] = "完全不同的内容"
        receipt["translation_sha256"] = vt.digest(receipt["translation"])
        vt.write_json(path, receipt)
        factory = Mock(side_effect=AssertionError("Altered cache must not trigger API"))
        with self.assertRaisesRegex(vt.WorkflowError, "original received response"):
            vt.run_translation(self.plan, self.glossary, self.output, config(), factory)
        factory.assert_not_called()

    def test_received_batch_binding_failure_stops_without_resending(self):
        self.run_plan()
        event_path = next((self.output / "responses").glob("*.json"))
        event = vt.read_json(event_path)
        event["unit_hashes"]["a"] = "0" * 64
        vt.write_json(event_path, event)
        factory = Mock(side_effect=AssertionError("Unbound evidence must not trigger API"))
        with self.assertRaisesRegex(vt.WorkflowError, "cannot be bound"):
            vt.run_translation(self.plan, self.glossary, self.output, config(), factory)
        factory.assert_not_called()
        self.assertEqual(vt.read_json(self.output / "state.json")["status"], "response_recovery_blocked")

    def test_invalid_received_response_blocks_default_resend(self):
        client = EchoClient()
        original = client.generate
        def bad_output(*args):
            received = original(*args)
            received["visible_text"] = "not JSON"
            return received
        client.generate = bad_output
        with self.assertRaises(vt.WorkflowError):
            self.run_plan(client)
        factory = Mock(side_effect=AssertionError("Invalid saved received output requires review, not new generation"))
        with self.assertRaisesRegex(vt.WorkflowError, "Translation JSON"):
            vt.run_translation(self.plan, self.glossary, self.output, config(), factory)
        factory.assert_not_called()

    def test_duplicate_input_id_and_bad_token_map_rejected(self):
        for plan in ({"units": [{"id": "a", "source": "1"}, {"id": "a", "source": "2"}]},
                     {"units": [{"id": "a", "source": "x", "protected": "ZXQ9XQZ", "tokens": ["x"]}]}):
            with self.assertRaises(vt.WorkflowError):
                vt.validate_units(plan)

    def test_output_lock_prevents_concurrent_paid_requests(self):
        self.output.mkdir()
        (self.output / ".translation.lock").write_text("active")
        with self.assertRaisesRegex(vt.WorkflowError, "locked"):
            self.run_plan()
        self.assertEqual((self.output / ".translation.lock").read_text(), "active")


class TransportTests(unittest.TestCase):
    def test_no_redirect_and_no_arbitrary_endpoint(self):
        client = vt.VertexClient("not-read.json", "gemini-3.8-flash", "HIGH")
        self.assertIsNone(vt.NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://attacker.example"))
        with self.assertRaisesRegex(vt.WorkflowError, "approved Google endpoint"):
            client._request("https://attacker.example/token", b"payload", {}, "oauth")

    def test_real_jwt_with_synthetic_key_uses_fixed_oauth_and_masks_errors(self):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
        except ImportError:
            self.skipTest("cryptography not installed")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "synthetic.json"
            vt.write_json(path, {"type": "service_account", "project_id": "test-project",
                                "client_email": "test@test-project.iam.gserviceaccount.com", "private_key": pem,
                                "token_uri": "https://attacker.example/token"})
            client = vt.VertexClient(path, "gemini-3.8-flash", "HIGH")
            fake = Mock()
            data = [json.dumps({"access_token": "synthetic-token", "expires_in": 3600}).encode(),
                    json.dumps({"candidates": [{"content": {"parts": [{"text": "hidden", "thought": True}, {"text": "OK"}]},
                                                 "finishReason": "STOP"}], "modelVersion": "gemini-3.8-flash"}).encode()]
            fake.open.side_effect = [io.BytesIO(x) for x in data]
            client.opener = fake
            got = client.generate("probe", "system", 2048)
            first, second = [call.args[0] for call in fake.open.call_args_list]
            self.assertEqual(first.full_url, vt.OAUTH_URL)
            self.assertTrue(second.full_url.startswith("https://aiplatform.googleapis.com/v1/projects/test-project/"))
            self.assertEqual(got["visible_text"], "OK")
            self.assertNotIn("hidden", json.dumps(got))
            self.assertNotIn("synthetic-token", json.dumps(got))
            self.assertNotIn("PRIVATE KEY", json.dumps(got))
            error = urllib.error.HTTPError(vt.OAUTH_URL, 403, "raw-sensitive-message", {}, io.BytesIO(b"raw-sensitive-body"))
            fake.open.side_effect = error
            with self.assertRaises(vt.RequestError) as caught:
                client._request(vt.OAUTH_URL, b"x", {}, "oauth")
            self.assertEqual(str(caught.exception), "oauth: HTTP 403")


if __name__ == "__main__":
    unittest.main()
