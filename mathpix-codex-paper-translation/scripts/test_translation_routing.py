"""Exercise the installed CLI and real request serialization with a local Responses transport."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from threading import Lock
from unittest.mock import patch

import openai_translate as api
import paper_artifacts
from translation_routing import first_pass_role


SOL = ("gpt-6.2-sol", "low")
MATH = ("gpt-6.1-terra", "xhigh")
REPAIR = ("gpt-6.1-terra", "max")


class LocalResponses:
    def __init__(self, change=None):
        self.change = change
        self.posts = []
        self.gets = []
        self.responses = {}
        self.lock = Lock()
        self.interrupt_repair = False

    def request(self, client, url, body=None):
        with self.lock:
            if body is None:
                response_id = url.rsplit("/", 1)[-1]
                self.gets.append((client.model, client.thinking, response_id))
                if self.interrupt_repair:
                    self.interrupt_repair = False
                    raise KeyboardInterrupt()
                return self.responses[response_id]
            request = json.loads(body)
            rows = json.loads(request["input"].split("来源单元：\n")[-1])
            profile = (request["model"], request["reasoning"]["effort"])
            ids = [r["id"] for r in rows]
            self.posts.append((profile, ids))
            reply = [{"id": r["id"], "text": "超低频振荡 " + " ".join(api.marker_sequence(r["text"]))} for r in rows]
            if self.change:
                reply = self.change(profile, reply)
            rid = f"resp_local_{len(self.posts)}"
            answer = {"id": rid, "model": profile[0], "reasoning": {"effort": profile[1]}, "status": "completed",
                      "output": [{"type": "message", "role": "assistant", "content": [
                          {"type": "output_text", "text": json.dumps({"translations": reply})}]}]}
            self.responses[rid] = answer
            if profile == REPAIR and self.interrupt_repair:
                return {"id": rid, "status": "in_progress"}
            return answer

    def installed(self):
        return patch.object(api.OpenAIClient, "_request_json", new=lambda client, url, body=None: self.request(client, url, body))


class RoutingTests(unittest.TestCase):
    def test_math_in_target_only(self):
        for s in (r"Response at 49.6 Hz in \ref{fig:3}.", r"Fig. 3 uses \cite{X}.", r"Price \$5 to \$8.", r"Heading\\[2pt]"):
            with self.subTest(s=s):
                self.assertEqual(first_pass_role({"source": s, "read_only": [{"kind": "equation", "text": r"\(x\)"}]}), "plain")
        for s in (r"$x+y$", r"\(a_b\)", r"\[E=mc^2\]", r"$$a=b$$", r"\ensuremath {x^2}", r"\begin{align*}a&=b\end{align*}"):
            with self.subTest(s=s):
                self.assertEqual(first_pass_role({"source": "Curve " + s}), "math")
                self.assertEqual(first_pass_role({"source": "Curve " + s, "protected": "Curve ZXQ0XQZ", "tokens": [s]}), "math")
        self.assertEqual(first_pass_role({"source": "Fig 8", "protected": "Fig ZXQ0XQZ", "tokens": ["8"]}), "plain")

    def test_init_plan_probes_routes_singleton_repairs_and_replay(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            pdf = root / "paper.pdf"
            with pymupdf.open() as doc:
                doc.new_page().insert_text((20, 30), "Wind power and frequency")
                doc.save(pdf)
            args = paper_artifacts.parser().parse_args(["init", "--pdf", str(pdf), "--workspace", str(root / "workspace")])
            run = Path(paper_artifacts.initialize(args)["run"])
            self.assertEqual(api.read_json(run / "run.json")["translation_routing"]["plain"]["model"], SOL[0])
            tex = run / "reviewed.tex"
            tex.write_text(r"""\begin{document}
Ordinary power delivery.

The frequency is 50 Hz.

The first bound is \(x>0\).

The other bound is \(z>0\).

\begin{figure}\caption{Recovery at 49.8 Hz}\end{figure}
\begin{table}\caption{Results for \(\alpha=1\)}\end{table}
\end{document}""", encoding="utf-8")
            lex = run / "terms.json"
            api.write_json(lex, {"terms": [], "names": []})
            api.main(["plan", "--run", str(run), "--lexicon", str(lex), "--tex", str(tex)])
            base = run / "translation"
            units = api.read_json(base / "plan/units.json")["units"]
            self.assertEqual(len(units), 6)
            plain_bad = next(u["id"] for u in units if "50 Hz" in u["source"])
            math_bad = next(u["id"] for u in units if "first bound" in u["source"])
            def break_two(profile, reply):
                if profile == SOL and any(r["id"] == plain_bad for r in reply):
                    reply.append(next(r for r in reply if r["id"] == plain_bad))
                if profile == MATH:
                    for r in reply:
                        if r["id"] == math_bad:
                            r["text"] = "公式标记丢失"
                return reply
            wire = LocalResponses(break_two)
            probe = ["probe", "--output", str(base / "probe-v1")]
            translate = ["translate", "--run", str(run)]
            with wire.installed():
                api.main(probe)
                self.assertCountEqual(wire.posts, [(SOL, ["probe"]), (MATH, ["probe"])])
                api.main(translate)
            requests = [(p, ids) for p, ids in wire.posts if ids != ["probe"]]
            self.assertCountEqual([ids for p, ids in requests if p == REPAIR], [[plain_bad], [math_bad]])
            for u in units:
                first = MATH if r"\(" in u["source"] else SOL
                calls = [p for p, ids in requests if u["id"] in ids]
                self.assertEqual(calls, [first, REPAIR] if u["id"] in (plain_bad, math_bad) else [first])
            self.assertTrue(any(len(ids) > 1 and plain_bad in ids for p, ids in requests if p == SOL))
            result = api.read_json(base / "openai-v1/translations.json")
            self.assertTrue(result["all_restored"])
            for u, receipt in zip(units, result["translations"], strict=True):
                event = api.read_json(base / "openai-v1" / receipt["response_path"])
                self.assertEqual(event["requested_model"], receipt["model"])
                self.assertEqual(event["thinking_level"], receipt["thinking_level"])
                self.assertEqual(receipt["model_version"], receipt["model"])
                self.assertEqual(event["request_role"], "repair" if u["id"] in (plain_bad, math_bad) else first_pass_role(u))
            with patch.object(api.OpenAIClient, "_request_json", side_effect=AssertionError("Duplicate network request")):
                api.main(probe)
                api.main(translate)
            self.assertEqual(api.read_json(base / "openai-v1/translations.json"), result)

    def test_interrupted_repair_gets_original_max_response(self):
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            unit = {"id": "bad", "source": "Wind at 5 Hz", "protected": "Wind at ZXQ0XQZ Hz", "tokens": ["5"]}
            api.write_json(root / "u", {"units": [unit, {"id": "good", "source": "Power output"}]})
            api.write_json(root / "g", [])
            args = ["translate", "--input", str(root / "u"), "--glossary", str(root / "g"), "--output", str(root / "out")]
            def drop_first(profile, reply):
                return [r for r in reply if r["id"] != "bad"] if profile != REPAIR else reply
            wire = LocalResponses(drop_first)
            wire.interrupt_repair = True
            with wire.installed(), patch.object(api.time, "sleep", return_value=None):
                with self.assertRaises(KeyboardInterrupt):
                    api.main(args)
                sent = list(wire.posts)
                api.main(args)
            self.assertEqual(wire.posts, sent)
            self.assertEqual(wire.posts, [(SOL, ["bad", "good"]), (REPAIR, ["bad"])])
            self.assertEqual(wire.gets, [(*REPAIR, "resp_local_2")] * 2)
            self.assertTrue(api.read_json(root / "out/translations.json")["all_restored"])

    def test_failed_max_stops_and_legacy_fixed_config_resumes(self):
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            api.write_json(root / "u", {"units": [{"id": "one", "source": "Read the result"}]})
            api.write_json(root / "g", [])
            args = ["translate", "--input", str(root / "u"), "--glossary", str(root / "g"), "--output", str(root / "out")]
            broken = LocalResponses(lambda profile, rows: [])
            with broken.installed():
                for _ in range(2):
                    with self.assertRaisesRegex(api.WorkflowError, "Saved 0/1"):
                        api.main(args)
            self.assertEqual(broken.posts, [(SOL, ["one"]), (REPAIR, ["one"])])
            state = api.read_json(root / "out/state.json")
            self.assertEqual(state["unresolved_ids"], ["one"])
            self.assertIn("one", state["validation_issues"])
            args[-1] = str(root / "fixed")
            good = LocalResponses()
            with good.installed():
                api.main(args + ["--model", "gpt-6.1-terra", "--thinking", "high", "--workers", "1", "--max-output-tokens", "9555"])
                api.main(args)
            self.assertEqual(good.posts, [(("gpt-6.1-terra", "high"), ["one"])])
            saved = api.read_json(root / "fixed/manifest.json")["binding"]["config"]
            self.assertNotIn("routing", saved)
            self.assertEqual(saved["max_output_tokens"], 9555)


if __name__ == "__main__":
    unittest.main()
