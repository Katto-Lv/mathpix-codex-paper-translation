"""Regression tests for semantic TeX plans, bounded scheduling, and unit recovery."""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
import json
import time
import unittest

import openai_translate as api
from semantic_batches import Context, pack, sentences, text_slices
from paper_units import CMD, group, math_at, Planner


class SemanticTests(unittest.TestCase):
    def test_sentence_and_directory_boundaries(self):
        text = (
            "The speed recovers accurately. Fig. 3 shows the rotor state. " * 180
        ).strip()
        spans = text_slices(
            text, 0, len(text), "paragraph", "Results", math_at, group, CMD
        )
        self.assertGreater(len(spans), 1)
        self.assertEqual("".join(text[a:b] for a, b, _ in spans), text)
        self.assertEqual(
            list(sentences("This is Fig. 3. It shows recovery.")),
            ["This is Fig. 3.", "It shows recovery."],
        )
        listing = r"2.1 Wind speed ... 1\\2.2 Rotor torque ... 2\\2.3 Frequency ... 3"
        self.assertEqual(
            [
                listing[a:b]
                for a, b, _ in text_slices(
                    listing,
                    0,
                    len(listing),
                    "paragraph",
                    "List of Figures",
                    math_at,
                    group,
                    CMD,
                )
            ],
            listing.split(r"\\"),
        )

    def test_tex_pipeline_source_context_and_names(self):
        import pymupdf

        with TemporaryDirectory() as td:
            r = Path(td)
            (r / "source").mkdir()
            with pymupdf.open() as doc:
                doc.new_page().insert_text((20, 30), "Wind speed control")
                doc.save(r / "source/original.pdf")
            api.write_json(
                r / "run.json",
                {
                    "source_sha256": api.digest(
                        (r / "source/original.pdf").read_bytes()
                    ),
                    "run_id": "test",
                },
            )
            tex = r / "reviewed.tex"
            tex.write_text(
                r"""\title{Wind speed control}
\begin{document}
\section{Control}
Han estimates mechanical power. Figure~\ref{fig:r} shows the speed curve.

The rotor speed is calculated below.
\begin{equation}P=T\omega\label{eq:r}\end{equation}
where \(T\) is torque.
\begin{figure}\caption{Rotor recovery curves}\label{fig:r}\end{figure}
\begin{table}\caption{Rated test values}\begin{tabular}{ll}
Name & Unit \\ Rotor velocity & rpm \\ Wind speed & m/s \\
\end{tabular}\end{table}
\section{References}
\begin{itemize}\item[] [1] O'Malley, M.: 'Wind turbine operation', IET, 2017.\end{itemize}
\end{document}""",
                encoding="utf-8",
            )
            api.write_json(r / "lex.json", {"terms": [], "names": ["Han"]})
            Planner(r, r / "lex.json", tex).make()
            plan = api.read_json(r / "translation/plan/units.json")
            us = api.validate_units(plan)
            api.check_run_source(r, plan)
            other_paper = dict(plan, meta=dict(plan["meta"], run="another-paper"))
            with self.assertRaisesRegex(api.WorkflowError, "source PDF"):
                api.check_run_source(r, other_paper)
            name = next(u for u in us if "mechanical" in u["source"])
            self.assertIn("mechanical", name["protected"])
            self.assertIn("Han", name["tokens"])
            self.assertEqual(
                next(u["source"] for u in us if u["kind"] == "reference-title"),
                "Wind turbine operation",
            )
            caption = next(u for u in us if u["kind"] == "figure-caption")
            self.assertIn("shows the speed curve", caption["read_only"][0]["text"])
            symbol = next(u for u in us if u["source"].startswith("where"))
            self.assertTrue(any("P=T" in e["text"] for e in symbol["read_only"]))
            row = next(u for u in us if u["source"] == "Rotor velocity")
            self.assertEqual(row["table_headers"], ["Name", "Unit"])
            read_only = Context(plan, []).select([symbol, row])["read_only"]
            self.assertTrue(
                any(
                    symbol["id"] in n["for_ids"] and n["kind"] == "equation"
                    for n in read_only
                )
            )
            self.assertTrue(
                any(
                    n["for_ids"] == [row["id"]] and "Name | Unit" in n["text"]
                    for n in read_only
                )
            )
            packs = pack(us)
            self.assertEqual(len(us), sum(map(len, packs)))
            self.assertTrue(
                any(name in b and any(u["kind"] == "heading" for u in b) for b in packs)
            )

    def test_only_bad_ids_retried_and_valid_results_resume_offline(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            out = root / "out"
            units = [
                {
                    "id": f"u{i}",
                    "source": "Power $P$.",
                    "protected": "Power ZXQ0XQZ.",
                    "tokens": ["$P$"],
                }
                for i in range(23)
            ]
            api.write_json(root / "u", {"units": units})
            api.write_json(root / "g", [])
            cfg = dict(
                model="gpt-6.1-terra",
                thinking="max",
                provider="openai",
                api="responses",
                background=True,
                expected_model_version=None,
                max_output_tokens=32768,
                batch_size=2,
                max_attempts=1,
                timeout=30,
                policy="semantic-v1",
                workers=3,
            )
            calls = []
            lock = Lock()
            running = 0
            peak = 0

            class Fake:
                def generate(self, prompt, system, budget, schema):
                    nonlocal peak, running
                    batch = json.loads(prompt.split("来源单元：\n")[-1])
                    ids = [u["id"] for u in batch]
                    with lock:
                        fail = "u1" in ids and all("u1" not in c for c in calls)
                        calls.append(ids)
                        running += 1
                        peak = max(peak, running)
                    time.sleep(0.015)
                    with lock:
                        running -= 1
                    rows = [
                        {"id": k, "text": "有功功率 ZXQ0XQZ。"}
                        for k in ids
                        if not (fail and k == "u1")
                    ]
                    return dict(
                        status="completed",
                        refusal=False,
                        visible_text=json.dumps({"translations": rows}),
                        model_version=cfg["model"],
                        reasoning_returned={"effort": "max"},
                        request_sha256=api.digest(
                            api.request_body(
                                prompt, system, budget, "max", schema, background=True
                            )
                        ),
                        response_id="resp_" + ids[0],
                        usage_metadata={"input_tokens": 10, "output_tokens": 50},
                    )

            result = api.run_translation(root / "u", root / "g", out, cfg, Fake)
            self.assertEqual(result["accepted_units"], 23)
            self.assertEqual(peak, 3)
            for u in units:
                self.assertEqual(
                    sum(u["id"] in c for c in calls), 2 if u["id"] == "u1" else 1
                )
            forbidden = lambda: self.fail("A verified response was resubmitted")
            metrics = (out / "request-metrics.json").read_bytes()
            self.assertEqual(
                api.run_translation(root / "u", root / "g", out, cfg, forbidden), result
            )
            self.assertEqual((out / "request-metrics.json").read_bytes(), metrics)

    def test_ambiguous_acronym(self):
        terms = [
            {
                "source": "high voltage alternating current",
                "target": "高压交流",
                "aliases": ["HVAC"],
            },
            {
                "source": "heating ventilation and air conditioning",
                "target": "暖通空调",
                "aliases": ["HVAC"],
            },
        ]
        unit = {
            "id": "u",
            "source": "HVAC is considered.",
            "section": "Introduction",
            "kind": "paragraph",
        }
        self.assertFalse(
            Context({"units": [unit]}, terms).select([unit])["expand_here"]
        )
        unit["source"] = "High voltage alternating current (HVAC) is considered."
        self.assertEqual(
            Context({"units": [unit]}, terms).select([unit])["expand_here"]["u"][0][
                "term"
            ],
            terms[0]["source"],
        )

    def test_brief_sections_do_not_merge_across_chapters_and_plural_acronyms_expand(
        self,
    ):
        units = [
            {
                "id": "a",
                "kind": "paragraph",
                "source": "DFIGs recover speed.",
                "section_path": ["Results"],
            },
            {
                "id": "b",
                "kind": "heading",
                "source": "Conclusion",
                "section_path": ["Conclusion"],
            },
            {
                "id": "c",
                "kind": "paragraph",
                "source": "This method is accurate.",
                "section_path": ["Conclusion"],
            },
        ]
        self.assertEqual(
            [[u["id"] for u in b] for b in pack(units)], [["a"], ["b", "c"]]
        )
        glossary = [
            {
                "source": "doubly-fed induction generator",
                "target": "双馈感应发电机",
                "aliases": ["DFIG"],
            }
        ]
        self.assertEqual(
            Context({"units": units}, glossary).select([units[0]])["expand_here"]["a"][
                0
            ]["acronym"],
            "DFIG",
        )
