"""Build recoverable, source-bound translation units from balanced Mathpix TeX."""

from __future__ import annotations
import argparse, bisect, collections, hashlib, json, re, unicodedata
from pathlib import Path
import pymupdf
from semantic_batches import annotate, text_slices
from translation_routing import MATH_ENVS

MARK = re.compile(r"ZXQ(\d+)XQZ")
CMD = re.compile(r"\\([A-Za-z@]+\*?|.)", re.S)
HEADINGS = set("part chapter section subsection subsubsection paragraph subparagraph".split())
META = set(
    "title author date address affiliation keywords keyword thanks footnotetext footnote blfootnotetext".split()
)
OPAQUE = set(
    "label ref eqref pageref autoref cite citep citet bibcite url nolinkurl doi includegraphics graphicspath captionsetup bibliographystyle bibliography hspace vspace vskip hskip vphantom phantom hphantom textsuperscript ensuremath tag color textcolor rowcolor cellcolor cline cmidrule rule arraystretch setlength newlength addtocounter setcounter".split()
)
LAYOUT = set(
    "maketitle centering raggedright raggedleft noindent small footnotesize scriptsize normalsize hfill vfill newpage clearpage tableofcontents toprule midrule bottomrule hline tabularnewline footnoterule".split()
)
TEXT_CMDS = set(
    "textbf textit textsc textrm textsf texttt underline emph mbox MakeUppercase MakeLowercase textnormal superscript".split()
)
TOK_DATA = re.compile(
    r"(?:https?://|www\.)[^\s{}<>]+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<![A-Za-z0-9])10\.\d{4,9}/[-\w.()/;:]+|\[\s*\d+(?:\s*[,;–—-]\s*\d+)*\s*\](?:[-–—]\[\d+\])?|(?<![\w.])[+−-]?(?:\d+(?:[.,]\d+)*|\.\d+)(?:[eE][+-]?\d+)?(?:\\%|%)?(?![\w])",
    re.I,
)
WORDS = re.compile(r"[A-Za-zÀ-ž]+")
HARD = re.compile(r"^(?:\\[A-Za-z@]+|\\.)+$")


def save_plan(directory, documents):
    """Preflight the whole plan before publishing any revision or replacing any file."""
    from openai_translate import write_json

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / ".planning.lock"
    handle = lock.open("x", encoding="utf-8")
    try:
        with handle:
            for name, document in documents.items():
                path = directory / name
                if path.exists() and read(path) != document:
                    raise ValueError(
                        "Existing plan differs; select a new --output directory for this revision"
                    )
            for name, document in documents.items():
                path = directory / name
                if not path.exists():
                    write_json(path, document)
    finally:
        lock.unlink(missing_ok=True)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def h(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def group(s, i, op="{", cl="}"):
    while i < len(s) and s[i].isspace():
        i += 1
    if i >= len(s) or s[i] != op:
        raise ValueError(f"expected {op} at {i}: {s[i : i + 65]!r}")
    start = i + 1
    depth = 1
    i += 1
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if op == "[" and c == "{":
            _, _, i = group(s, i)
            continue
        if c == op:
            depth += 1
        if c == cl:
            depth -= 1
            if depth == 0:
                return start, i, i + 1
        i += 1
    raise ValueError(f"unterminated group at {start - 1}: {s[start : start + 45]!r}")


def skip_space(s, i):
    while i < len(s) and s[i].isspace():
        i += 1
    return i


def options(s, i):
    while (j := skip_space(s, i)) < len(s) and s[j] == "[":
        _, _, i = group(s, j, "[", "]")
    return i


def macro_args(s, i, n=1):
    i = options(s, i)
    for _ in range(n):
        j = skip_space(s, i)
        if j >= len(s) or s[j] != "{":
            break
        _, _, i = group(s, j)
    return i


def math_at(s, i, limit):
    for opening, closing in [(r"\(", r"\)"), (r"\[", r"\]"), ("$$", "$$"), ("$", "$")]:
        if s.startswith(opening, i):
            j = i + len(opening)
            while (k := s.find(closing, j, limit)) >= 0:
                if not (opening.startswith("$") and k > 0 and s[k - 1] == "\\"):
                    return k + len(closing)
                j = k + 1
            raise ValueError(f"unclosed {opening!r} at {i}: {s[i : i + 100]!r}")
    return None


def env_end(s, start, name):
    pattern = re.compile(r"\\(begin|end)\s*\{" + re.escape(name) + r"\}")
    level = 1
    for m in pattern.finditer(s, start):
        level += 1 if m[1] == "begin" else -1
        if level == 0:
            return m.start(), m.end()
    raise ValueError(f"unclosed environment {name!r} at {start}")


def normalize(text):
    text = unicodedata.normalize("NFKC", text).replace("ﬁ", "fi").replace("ﬂ", "fl")
    text = re.sub(r"([A-Za-z])-\s*\n\s*([A-Za-z])", r"\1\2", text)
    return " ".join(w.lower() for w in WORDS.findall(text))


def trimmed(s, a, b):
    while a < b and s[a].isspace():
        a += 1
    while b > a and s[b - 1].isspace():
        b -= 1
    return a, b


class Planner:
    def __init__(self, path, glossary_file, tex=None, output=None):
        self.run = Path(path).resolve()
        self.record = read(self.run / "run.json")
        self.pdf = self.run / "source/original.pdf"
        if h(self.pdf.read_bytes()) != self.record["source_sha256"]:
            raise ValueError("source PDF hash changed")
        candidates = (
            [Path(tex).resolve()] if tex else list((self.run / "ocr/project").rglob("*.tex"))
        )
        if len(candidates) != 1:
            raise ValueError(f"expected 1 Mathpix TeX, got {len(candidates)}: {candidates}")
        self.ocr = candidates[0]
        self.s = self.ocr.read_text(encoding="utf-8-sig")
        self.lines = [i + 1 for i, c in enumerate(self.s) if c == "\n"]
        self.data = read(glossary_file)
        self.names = self.data.get("names", [])
        self.name_regex = (
            re.compile(
                r"(?<![A-Za-zÀ-ž])(?:"
                + "|".join(map(re.escape, sorted(self.names, key=len, reverse=True)))
                + r")(?![A-Za-zÀ-ž])",
                re.I,
            )
            if self.names
            else None
        )
        self.units = []
        self.objects = []
        self.notes = []
        self.section = "Front matter"
        self.refs = False
        self.out = Path(output) if output else self.run / "translation/plan"
        self.heading_stack = {}
        self.section_path = ["Front matter"]
        with pymupdf.open(self.pdf) as d:
            self.pages = [normalize(p.get_text()) for p in d]
        self.page_words = collections.defaultdict(list)
        for i, page in enumerate(self.pages, 1):
            words = page.split()
            for n in [3, 5]:
                for k in range(len(words) - n + 1):
                    key = tuple(words[k : k + n])
                    if i not in self.page_words[key]:
                        self.page_words[key].append(i)

    def span(self, a, b):
        return dict(
            start=a,
            end=b,
            line_start=bisect.bisect_right(self.lines, a) + 1,
            line_end=bisect.bisect_right(self.lines, max(a, b - 1)) + 1,
        )

    def location(self, words):
        ws = normalize(words).split()
        for n in (5, 3):
            counter = collections.Counter()
            for k in range(len(ws) - n + 1):
                pages = self.page_words.get(tuple(ws[k : k + n]))
                if pages and len(pages) == 1:
                    counter[pages[0]] += 1
            if counter:
                best = counter.most_common(1)[0][1]
                return sorted(p for p, w in counter.items() if w >= max(1, best * 0.45))
        return []

    def object(self, kind, a, b, **more):
        self.objects.append(dict(kind=kind, source_span=self.span(a, b), **more))

    def output_unit(self, kind, a, b):
        s = self.s
        a, b = trimmed(s, a, b)
        if a >= b:
            return
        source = s[a:b]
        if MARK.search(source) or "ZXQ" in source or "XQZ" in source:
            raise ValueError("input collides with token namespace")
        tokens = []
        text = []
        types = []
        i = a

        def token(what, first, last):
            types.append(what)
            text.append("ZXQ" + str(len(tokens)) + "XQZ")
            tokens.append(s[first:last])

        while i < b:
            end = math_at(s, i, b)
            if end:
                token("math", i, end)
                i = end
                continue
            if s[i] == "\\":
                match = CMD.match(s, i)
                cmd = match[1].rstrip("*")
                end = match.end()
                if cmd == "href":
                    end = macro_args(s, end)
                    j = skip_space(s, end)
                    if j < b and s[j] == "{":
                        end = j + 1
                elif cmd in OPAQUE:
                    end = macro_args(
                        s,
                        end,
                        2
                        if cmd in {"setlength", "setcounter", "addtocounter", "rule", "textcolor"}
                        else 1,
                    )
                elif cmd in {"begin", "end"}:
                    end = macro_args(s, end)
                elif cmd in TEXT_CMDS:
                    j = skip_space(s, end)
                    if j < b and s[j] == "{":
                        end = j + 1
                elif cmd == "\\":
                    end = options(s, end)
                elif cmd == "multicolumn" or cmd == "multirow":
                    end = macro_args(s, end, 2)
                    j = skip_space(s, end)
                    if j < b and s[j] == "{":
                        end = j + 1
                elif cmd.isalpha() and cmd not in LAYOUT:
                    self.notes.append(
                        {
                            "action": "inspect-inline-macro",
                            "macro": cmd,
                            "source_line": self.span(i, end)["line_start"],
                        }
                    )
                    j = skip_space(s, end)
                    if j < b and s[j] == "{":
                        end = j + 1
                if end > b:
                    end = match.end()
                token("tex", i, end)
                i = end
                continue
            if self.name_regex and (m := self.name_regex.match(s, i, b)):
                token("name", i, m.end())
                i = m.end()
                continue
            if m := TOK_DATA.match(s, i, b):
                end = m.end()
                if (
                    s[i:end].lower().startswith(("http:", "https:", "www.", "10."))
                    and "/" in s[i:end]
                ):
                    while end > i + 1 and s[end - 1] in ".,;":
                        end -= 1
                token("data", i, end)
                i = end
                continue
            if s[i] in "{}&#_^~":
                token("tex", i, i + 1)
                i += 1
                continue
            text.append(s[i])
            i += 1
        protected = "".join(text)
        if MARK.sub(lambda m: tokens[int(m[1])], protected) != source:
            raise ValueError("roundtrip failed")
        natural = MARK.sub(" ", protected)
        if not re.search(r"[A-Za-zÀ-ž]{2,}", natural):
            self.object("literal", a, b, role=kind)
            return
        uid = f"u{len(self.units) + 1:04}"
        pages = self.location(natural)
        self.units.append(
            dict(
                id=uid,
                kind=kind,
                section=self.section,
                source=source,
                source_span=self.span(a, b),
                source_sha256=h(source),
                section_path=list(self.section_path),
                protected=protected,
                tokens=tokens,
                token_types=types,
                source_pdf_pages=pages,
                page_evidence="PDF text n-gram match" if pages else "not localized",
            )
        )
        self.object("unit", a, b, role=kind, id=uid)

    def reference(self, a, b):
        s = self.s[a:b]
        options = [
            (r"""(?<![\w])[\x27‘](.+?)[\x27’](?=\s*[,.;])""", 1),
            (r'["“]([^"”]+)["”]', 1),
            (r"\(\s*(?:19|20)\d{2}[a-z]?\s*\)\s*\.\s*(.+?)(?=\.\s+(?:[A-Z]|\\))", 1),
            (r"(?<=\w)\.\s+([A-Z][a-z][^.\n]{9,}?)(?=\.\s+[A-Z])", 1),
            (r"(?:^|,\s*)([A-Z][A-Za-z-]{2,}\s+[a-z][^,\n]{7,})(?=,\s*(?:[A-Z]|\\))", 1),
            (
                r"(?:\.\s+|\:\s+)([A-Z][a-z]+(?:\s+|\S){8,}?)(?=\.\s+(?:In\b|[A-Z][a-z]{1,10}\.|\w+\s*\d|[A-Z][a-z]+\s+Trans))",
                1,
            ),
        ]
        for expr, g in options:
            if m := re.search(expr, s, re.S):
                c, d = m.span(g)
                while d > c and s[d - 1] in " ,":
                    d -= 1
                if len(WORDS.findall(s[c:d])) >= 2:
                    self.object(
                        "reference", a, b, title_span=self.span(a + c, a + d), mode="title-only"
                    )
                    self.output_unit("reference-title", a + c, a + d)
                    return
        self.object("reference", a, b, mode="original-plus-translated-entry")
        self.output_unit("reference-entry", a, b)
        self.notes.append(
            {
                "action": "review-unquoted-reference-title",
                "source_line": self.span(a, b)["line_start"],
            }
        )

    def prose(self, a, b, mode):
        s = self.s
        a, b = trimmed(s, a, b)
        if a >= b:
            return
        if self.refs and mode in {"body", "list-item", "reference"}:
            entries = list(re.finditer(r"(?m)^[ \t]*(?=\[\s*\d+\s*\])", s[a:b]))
            if len(entries) > 1:
                bounds = sorted(set([a] + [a + m.start() for m in entries] + [b]))
                for first, last in zip(bounds, bounds[1:]):
                    first, last = trimmed(s, first, last)
                    if s[first:last].endswith(r"\\"):
                        last -= 2
                    if last > first:
                        self.reference(first, last)
            else:
                self.reference(a, b)
            return
        role = "paragraph" if mode == "body" else mode
        for first, last, kind in text_slices(s, a, b, role, self.section, math_at, group, CMD):
            self.output_unit(kind, first, last)

    def table_walk(self, a, b):
        start = a
        i = a
        row = 0
        cells = []
        first_unit = len(self.units)
        headers = []

        def cell(end):
            first = len(self.units)
            self.prose(start, end, "table-cell")
            value = self.s[start:end].strip()
            if value:
                cells.append(value)
            for unit in self.units[first:]:
                unit.update(table_id=f"table-at-{a}", table_row=row)

        def end_row():
            nonlocal row
            if cells and not headers:
                headers.extend(cells)
            if cells:
                row += 1
            cells.clear()

        while i < b:
            if end := math_at(self.s, i, b):
                i = end
                continue
            if self.s[i] == "{":
                _, _, i = group(self.s, i)
                continue
            if self.s[i] == "&" or self.s.startswith(r"\\", i):
                cell(i)
                if self.s[i] != "&":
                    end_row()
                i += 1 if self.s[i] == "&" else 2
                if self.s[i : i + 1] == "[":
                    _, _, i = group(self.s, i, "[", "]")
                start = i
                continue
            if self.s[i] == "\\":
                m = CMD.match(self.s, i)
                cmd = m[1].rstrip("*")
                if cmd in {"hline", "toprule", "midrule", "bottomrule", "cline", "cmidrule"}:
                    cell(i)
                    i = macro_args(self.s, m.end()) if cmd in {"cline", "cmidrule"} else m.end()
                    start = i
                    continue
                i = m.end()
                continue
            i += 1
        cell(b)
        end_row()
        for unit in self.units[first_unit:]:
            unit["table_headers"] = headers

    def walk(self, a, b, mode="body", parents=()):
        s = self.s
        i = a
        start = a

        def flush(end):
            self.prose(start, end, mode)

        while i < b:
            if s.startswith(r"\[", i) or s.startswith("$$", i):
                end = math_at(s, i, b)
                flush(i)
                self.object("display-math", i, end, environment="display")
                i = end
                start = i
                continue
            if end := math_at(s, i, b):
                i = end
                continue
            if s[i] == "%" and (i == 0 or s[i - 1] != "\\"):
                end = s.find("\n", i, b)
                if end < 0:
                    end = b
                flush(i)
                i = end
                start = i
                continue
            if s[i] == "\n":
                m = re.match(r"\n(?:[ \t]*\n)+", s[i:b])
                if m:
                    flush(i)
                    i += len(m[0])
                    start = i
                    continue
            if s[i] == "{":
                _, _, i = group(s, i)
                continue
            if s[i] != "\\":
                i += 1
                continue
            m = CMD.match(s, i)
            cmd = m[1].rstrip("*")
            j = m.end()
            if cmd == "begin":
                p, q, j = group(s, j)
                name = s[p:q]
                k, end = env_end(s, j, name)
                if end > b:
                    raise ValueError(f"environment {name} exceeds enclosing argument at {i}")
                flush(i)
                base = name.rstrip("*")
                if base in MATH_ENVS:
                    self.object("display-math", i, end, environment=name)
                else:
                    j = options(s, j)
                    if base in {"table", "figure", "tabular", "tabularx", "longtable", "array"}:
                        self.object(base, i, end, environment=name)
                    if base in {"tabular", "tabularx", "longtable", "array"}:
                        j = macro_args(s, j, 2 if base == "tabularx" else 1)
                        self.table_walk(j, k)
                    elif base in {"thebibliography"}:
                        j = macro_args(s, j)
                        self.refs = True
                        self.walk(j, k, "reference", parents + (name,))
                    else:
                        new_mode = (
                            "abstract"
                            if base == "abstract"
                            else (
                                "list-item"
                                if base in {"itemize", "enumerate", "description"}
                                else mode
                            )
                        )
                        if base in {
                            "proof",
                            "theorem",
                            "lemma",
                            "assumption",
                            "proposition",
                            "corollary",
                            "definition",
                        }:
                            new_mode = base
                        self.walk(j, k, new_mode, parents + (name,))
                i = end
                start = i
                continue
            if cmd in HEADINGS or cmd in META or cmd in {"caption", "captionof"}:
                flush(i)
                j = options(s, j)
                if cmd == "captionof":
                    j = macro_args(s, j)
                p, q, end = group(s, j)
                if cmd in HEADINGS:
                    self.section = re.sub(r"\s+", " ", s[p:q]).strip()
                    level = (
                        "part",
                        "chapter",
                        "section",
                        "subsection",
                        "subsubsection",
                        "paragraph",
                        "subparagraph",
                    ).index(cmd)
                    self.heading_stack = {k: v for k, v in self.heading_stack.items() if k < level}
                    self.heading_stack[level] = self.section
                    self.section_path = list(self.heading_stack.values())
                    self.refs = bool(
                        re.fullmatch(
                            r"(?:[IVX.\d ]+)?(?:References|Bibliography)", self.section, re.I
                        )
                    )
                    self.output_unit("heading", p, q)
                elif cmd in {"caption", "captionof"}:
                    role = (
                        "figure-caption"
                        if any(z.startswith("figure") for z in parents)
                        else "table-caption"
                        if any(z.startswith("table") for z in parents)
                        else "caption"
                    )
                    self.output_unit(role, p, q)
                elif cmd in {"footnote", "thanks", "footnotetext", "blfootnotetext"}:
                    self.walk(p, q, "footnote", parents)
                else:
                    self.output_unit(cmd, p, q)
                i = end
                start = i
                continue
            if (
                cmd
                in {
                    "item",
                    "bibitem",
                    "includegraphics",
                    "captionsetup",
                    "maketitle",
                    "label",
                    "graphicspath",
                }
                or cmd in LAYOUT
            ):
                flush(i)
                end = options(s, j)
                if cmd in {"bibitem", "includegraphics", "captionsetup", "label", "graphicspath"}:
                    end = macro_args(s, end)
                if cmd == "includegraphics":
                    self.object("image", i, end, command=s[i:end])
                i = end
                start = i
                continue
            if cmd == "href":
                i = macro_args(s, j, 2)
                continue
            if cmd in OPAQUE or cmd in TEXT_CMDS:
                i = macro_args(s, j)
                continue
            i = j
        flush(b)

    def make(self):
        s = self.s
        first = re.search(r"\\begin\s*\{document\}", s)
        last = list(re.finditer(r"\\end\s*\{document\}", s))
        if not first or not last:
            raise ValueError("missing document boundaries")
        for match in re.finditer(
            r"(?m)^[ \t]*\\(title|author|date|affiliation|address|keywords)\*?\s*(?=\[|\{)",
            s[: first.start()],
        ):
            a, b, end = group(s, options(s, match.end()))
            self.output_unit(match[1], a, b)
        self.walk(first.end(), last[-1].start())
        spans = sorted([(u["source_span"]["start"], u["source_span"]["end"]) for u in self.units])
        if any(x[1] > y[0] for x, y in zip(spans, spans[1:])):
            raise ValueError("overlapping units")
        # A placeholder must reproduce its unchanged source bytes exactly; fields used in batching are tied to this OCR.
        meta = dict(
            run=self.record["run_id"],
            source_pdf_sha256=self.record["source_sha256"],
            source_tex=str(self.ocr.relative_to(self.run).as_posix()),
            source_tex_sha256=h(self.ocr.read_bytes()),
            offset_encoding="Unicode code point; UTF-8 with universal newline decoding",
            title_id=next((u["id"] for u in self.units if u["kind"] == "title"), None),
        )
        annotate(self.units, self.objects, s)
        glossary = []
        for item in self.data["terms"]:
            en, zh, *rest = item
            aliases = rest[0] if rest else []
            evidence = []
            pats = [
                re.compile(
                    r"(?<![A-Za-z])" + re.escape(term).replace(r"\ ", r"[\s-]+") + r"(?![A-Za-z])",
                    re.I,
                )
                for term in [en] + aliases
            ]
            for u in self.units:
                if any(p.search(u["source"]) for p in pats):
                    evidence.append(
                        {
                            "unit": u["id"],
                            "source_line": u["source_span"]["line_start"],
                            "pages": u["source_pdf_pages"],
                        }
                    )
                    if len(evidence) >= 2:
                        break
            if evidence:
                glossary.append(
                    {
                        "source": en,
                        "target": zh,
                        "aliases": aliases,
                        "context": self.data.get("context", ""),
                        "source_evidence": evidence,
                        "status": "matched in current source",
                    }
                )
        meta["paper_title"] = next(
            (u["source"] for u in self.units if u["kind"] == "title"),
            self.record.get("paper_title", ""),
        )
        flow = []
        prose = [
            u for u in self.units if u["kind"] in {"paragraph", "abstract", "footnote", "list-item"}
        ]
        previous = None
        for u in prose:
            if previous and u["section"] == previous["section"]:
                lo, hi = previous["source_span"]["end"], u["source_span"]["start"]
                gap = s[lo:hi]
                v = previous["source"].rstrip()
                if (
                    re.search(
                        r"\\(?:begin\s*\{(?:figure|table|center)|includegraphics|footnotetext)", gap
                    )
                    and not re.search(r'[.!?:;]["”]?\s*$', v)
                    and re.match(r"^[a-z]", u["source"])
                ):
                    flow.append(
                        {
                            "first": previous["id"],
                            "next": u["id"],
                            "joined_source": previous["source"] + " " + u["source"],
                            "interruption_span": self.span(lo, hi),
                        }
                    )
            if u["kind"] != "footnote":
                previous = u
        notes = list({json.dumps(x, sort_keys=True): x for x in self.notes}.values())
        inspection = dict(
            meta=meta,
            counts=dict(collections.Counter(u["kind"] for u in self.units)),
            object_counts=dict(collections.Counter(x["kind"] for x in self.objects)),
            reviews=notes,
        )
        save_plan(
            self.out,
            {
                "structure.json": dict(meta=meta, objects=self.objects),
                "glossary.json": glossary,
                "continuations.json": flow,
                "inspection.json": inspection,
                "units.json": dict(meta=meta, units=self.units),
            },
        )
        print(
            self.run.name,
            len(self.units),
            "units",
            len(glossary),
            "source-linked terms",
            collections.Counter(u["kind"] for u in self.units),
        )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("run", type=Path)
    ap.add_argument("--lexicon", type=Path, required=True)
    ap.add_argument(
        "--tex",
        type=Path,
        help="Source-checked TeX inside the run; defaults to the single Mathpix main file",
    )
    ap.add_argument("--output", type=Path, help="Defaults to RUN/translation/plan")
    args = ap.parse_args()
    Planner(args.run, args.lexicon, args.tex, args.output).make()
