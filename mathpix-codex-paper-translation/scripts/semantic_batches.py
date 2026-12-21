"""Plan semantic request boundaries and select read-only context from the current paper."""

from __future__ import annotations

import math
import re
from collections import defaultdict

PROSE = {"paragraph", "abstract", "footnote", "list-item"}
DERIVATION = {
    "proof",
    "theorem",
    "lemma",
    "assumption",
    "proposition",
    "definition",
    "corollary",
}
SENTENCE = re.compile(r'(?<=[.!?])\s+(?=[A-Z“"])')
ABBREV = re.compile(
    r"(?:\b(?:figs?|eqs?|dr|mr|prof|vs|no|sec|ref|et al)|(?-i:\b[A-Z])|e\.g|i\.e)\.$",
    re.I,
)
POINTER = re.compile(
    r"^\s*(?:this|these|those|such|that|it\b|they\b|therefore|thus|hence|where\b|here\b|in this case|accordingly)",
    re.I,
)


# Conservative offline estimate of protected English text. Actual API usage is recorded separately.
def tokens(text):
    parts = re.findall(r"ZXQ\d+XQZ|[A-Za-z]+|\d+|[\u3400-\u9fff]|[^\w\s]", text)
    return sum(
        4
        if x.startswith("ZXQ") and x.endswith("XQZ")
        else max(1, math.ceil(len(x) / 5))
        if x.isalpha() and x.isascii()
        else max(1, math.ceil(len(x) / 3))
        for x in parts
    )


def text_slices(s, a, b, role, section, math_at, group, command):
    """Split only between complete, top-level sentences or numbered directory entries."""
    directory = bool(
        re.search(r"(contents|list of (figures|tables))\s*$", section, re.I)
    )
    if role not in PROSE | DERIVATION or (
        not directory and tokens(s[a:b]) <= (700 if role in DERIVATION else 1000)
    ):
        return [(a, b, role)]
    cuts = []
    i = a
    while i < b:
        end = math_at(s, i, b)
        if end:
            i = end
            continue
        if s[i] == "{":
            _, _, i = group(s, i)
            continue
        if (
            s.startswith(r"\\", i)
            and directory
            and re.match(
                r"\s*(?:(?:(?:Fig(?:ure)?|Table|Chapter)\.?\s+)?(?:[A-Z]\.)?\d+(?:[.\-]\d+)*\b|[A-Z][a-z]+.{0,80}\.{2,})",
                s[i + 2 : b],
                re.I,
            )
        ):
            cuts.append((i, i + 2))
            i += 2
            continue
        if s[i] == "\\":
            i = command.match(s, i).end()
            continue
        if (
            s[i].isspace()
            and i > a
            and s[i - 1] in ".!?"
            and SENTENCE.match(s, i, b)
            and not ABBREV.search(s[max(a, i - 14) : i])
        ):
            if not directory:
                cuts.append((i, i))
        i += 1
    if directory and cuts:
        spans = list(
            zip([a] + [right for _, right in cuts], [left for left, _ in cuts] + [b])
        )
        return [(x, y, "directory-entry") for x, y in spans if s[x:y].strip()]
    if not cuts:
        return [(a, b, role)]
    pieces = []
    begin = a
    prior = a
    limit = 700 if role in DERIVATION else 1000
    for left, _ in cuts + [(b, b)]:
        if prior > begin and tokens(s[begin:left]) > limit:
            pieces.append((begin, prior, role))
            begin = prior
        prior = left
    pieces.append((begin, b, role))
    return pieces


def sentences(raw):
    start = 0
    for m in SENTENCE.finditer(raw):
        if not ABBREV.search(raw[max(start, m.start() - 14) : m.start()]):
            yield raw[start : m.start()].strip()
            start = m.end()
    if raw[start:].strip():
        yield raw[start:].strip()


def annotate(units, objects, tex):
    """Persist all source-only dependencies needed to reconstruct requests on resume."""
    for u in units:
        u.setdefault("read_only", [])

    def attach(unit, kind, value):
        record = {"kind": kind, "text": value.strip()}
        if value.strip() and record not in unit["read_only"]:
            unit["read_only"].append(record)

    def pos(obj, edge):
        return obj["source_span"][edge]

    for obj in objects:
        kind = obj["kind"]
        a, b = pos(obj, "start"), pos(obj, "end")
        if kind in {"table", "figure"}:
            inside = [u for u in units if a <= pos(u, "start") < b]
            caption = next((u for u in inside if "caption" in u["kind"]), None)
            if caption:
                for u in inside:
                    u["object_id"] = f"{kind}-{a}"
                    if u != caption and kind == "table":
                        attach(u, "table_title", caption["source"])
                m = re.search(
                    r"(?:fig(?:ure)?|table)\.?\s*(\d+)", caption["source"], re.I
                )
                labels = re.findall(r"\\label\s*\{([^{}]+)\}", tex[a:b])
                patterns = [
                    r"\\(?:ref|autoref|cref|Cref)\s*\{\s*" + re.escape(label) + r"\s*\}"
                    for label in labels
                ]
                if m:
                    noun = r"fig(?:ure)?s?" if kind == "figure" else r"tables?"
                    patterns.append(r"\b(?:" + noun + r")\.?[\s~]*" + m[1] + r"(?!\d)")
                if patterns:
                    objref = re.compile("|".join(patterns), re.I)
                    discussion = next(
                        (
                            sent
                            for u in units
                            if u["kind"] == "paragraph"
                            for sent in sentences(u["source"])
                            if objref.search(sent)
                        ),
                        None,
                    )
                    if discussion:
                        attach(caption, "first_discussion", discussion)
        if kind != "display-math":
            continue
        formula = tex[a:b]
        before = next((u for u in reversed(units) if pos(u, "end") <= a), None)
        after = next((u for u in units if pos(u, "start") >= b), None)
        nearby = []
        for u, gap in [
            (before, tex[pos(before, "end") : a] if before else ""),
            (after, tex[b : pos(after, "start")] if after else ""),
        ]:
            if u and u["kind"] in PROSE | DERIVATION and not gap.strip():
                attach(u, "equation", formula)
                nearby.append(u)
        if len(nearby) == 2 and before["section"] == after["section"]:
            before.setdefault("links", []).append(after["id"])
        tag = re.search(r"\\(?:tag|label)\{([^{}]+)\}", formula)
        if tag:
            key = re.escape(tag[1])
            ref = re.compile(r"\\(?:eqref|ref)\{" + key + r"\}|\(" + key + r"\)")
            for u in units:
                if (
                    u not in nearby
                    and u["kind"] in PROSE | DERIVATION
                    and ref.search(u["source"])
                ):
                    attach(u, "referenced_equation", formula)
    previous = None
    theorem = None
    for u in units:
        if u["kind"] in DERIVATION - {"proof"}:
            theorem = u
        if u["kind"] == "proof" and theorem:
            attach(u, "statement", theorem["source"])
        if u["kind"] not in PROSE | DERIVATION:
            continue
        if previous and previous.get("section") == u.get("section"):
            gap = tex[pos(previous, "end") : pos(u, "start")]
            if (
                re.search(
                    r"\\(?:begin\{(?:figure|table)|includegraphics|footnotetext)", gap
                )
                and not re.search(r'[.!?:;]["”]?\s*$', previous["source"])
                and re.match(r"^[a-z]", u["source"])
            ):
                attach(u, "sentence_start", list(sentences(previous["source"]))[-1])
                attach(previous, "sentence_end", next(sentences(u["source"])))
        if u["kind"] != "footnote":
            previous = u


def kind(u):
    typ = u.get("kind", "paragraph")
    if typ.startswith("reference") or typ == "directory-entry":
        return "entries"
    if typ.startswith("table") or u.get("table_id"):
        return "table"
    if "caption" in typ:
        return "caption"
    if typ in DERIVATION or any(
        x["kind"] == "equation" for x in u.get("read_only", [])
    ):
        return "derivation"
    return "body"


def atoms(units):
    """Atomic groups bind headings, complete table rows and related formula explanations."""
    result = []
    leading = []
    for u in units:
        if u.get("kind") == "heading":
            leading.append(u)
            continue
        group = leading + [u]
        leading = []
        if result and len(group) == 1:
            prev = result[-1][-1]
            same_row = (
                u.get("table_id")
                and u.get("table_id") == prev.get("table_id")
                and u.get("table_row") == prev.get("table_row")
            )
            linked = (
                u["id"] in prev.get("links", [])
                or prev.get("kind") in DERIVATION - {"proof"}
                and u.get("kind") == "proof"
            )
            if same_row or (
                linked
                and len(result[-1]) < 5
                and sum(size(x) for x in result[-1]) + size(u) <= 850
            ):
                result[-1].append(u)
                continue
        result.append(group)
    if leading:
        result.append(leading)
    return result


def size(u):
    return tokens(u.get("protected", u["source"]))


LIMITS = {
    "body": (800, 1300, 5),
    "derivation": (450, 850, 2),
    "entries": (1200, 1800, 24),
    "table": (800, 1300, 12),
    "caption": (600, 1100, 5),
}


def pack(units, scales=None, max_units=None):
    scales = scales or {}
    out = []
    batch = []
    count = 0
    used = 0
    family = None
    scope = None
    chapter = None
    for atom in atoms(units):
        last = atom[-1]
        f = kind(last)
        new_scope = last.get("table_id") or last.get("section", "")
        new_chapter = (last.get("section_path") or [last.get("section", "")])[0]
        if f == "table":
            new_scope = last.get("object_id") or new_scope
        weight = sum(size(x) for x in atom)
        low, high, cap = LIMITS[f]
        factor = scales.get(f, 1)
        limit = max(1, int(high * factor))
        exceeds = (
            used + weight > limit
            or count >= cap
            or max_units is not None
            and len(batch) + len(atom) > max_units
        )
        section_break = new_scope != scope and (used >= low * factor or f == "table")
        chapter_break = f in {"body", "derivation"} and chapter != new_chapter
        if batch and (family != f or exceeds or section_break or chapter_break):
            out.append(batch)
            batch = []
            used = 0
            count = 0
        batch.extend(atom)
        used += weight
        count += 1
        family = f
        scope = new_scope
        chapter = new_chapter
    if batch:
        out.append(batch)
    # A paper can have many tiny floats. Combine complete small objects without
    # moving target IDs or cells out of their own caption/table context.
    merged = []
    slots = {}
    for batch in out:
        family = kind(batch[-1])
        if family in {"caption", "table"} and sum(map(size, batch)) < LIMITS[family][0]:
            previous = slots.get(family)
            if previous is not None:
                merged_ids = len(merged[previous]) + len(batch)
                limit = max_units or (48 if family == "table" else 12)
                if merged_ids <= limit and sum(
                    map(size, merged[previous] + batch)
                ) <= LIMITS[family][1] * scales.get(family, 1):
                    merged[previous].extend(batch)
                    continue
            slots[family] = len(merged)
        merged.append(batch)
    return merged


class Context:
    def __init__(self, plan, glossary):
        self.units = plan["units"]
        self.index = {u["id"]: i for i, u in enumerate(self.units)}
        self.title = (plan.get("meta") or {}).get("paper_title") or next(
            (u["source"] for u in self.units if u.get("kind") == "title"), ""
        )
        terms = glossary.get("terms", []) if isinstance(glossary, dict) else glossary
        self.terms = {}
        self.first = defaultdict(list)
        self.references = defaultdict(list)
        seen = set()
        senses = defaultdict(set)
        for item in terms:
            if isinstance(item, dict) and item.get("source"):
                for form in [*item.get("aliases", []), item.get("acronym", "")]:
                    if form and form.rstrip("s").isupper():
                        senses[form.rstrip("s")].add(item["source"])
        scope_sense = {}
        for u in self.units:
            key = u["id"]
            typ = u.get("kind", "paragraph")
            scope = "body"
            if typ in {"abstract", "title", "author", "footnote"}:
                scope = typ
            if "caption" in typ or typ.startswith("table") or u.get("object_id"):
                scope = u.get("object_id") or u.get("table_id") or key
            if typ.startswith("reference"):
                scope = "references"
            if re.search(
                r"nomenclature|abbreviations|notation", u.get("section", ""), re.I
            ):
                scope = "notation"
            matched = []
            for item in terms:
                if (
                    not isinstance(item, dict)
                    or "source" not in item
                    or "target" not in item
                ):
                    continue
                candidates = [item["source"], *item.get("aliases", [])]
                if item.get("acronym"):
                    candidates.append(item["acronym"])

                def found(t):
                    plural = "s?" if re.fullmatch(r"[A-Z][A-Z0-9/-]+", t) else ""
                    return re.search(
                        r"(?<![A-Za-z])"
                        + re.escape(t).replace(r"\ ", r"[\s-]+")
                        + plural
                        + r"(?![A-Za-z])",
                        u["source"],
                        0 if t.isupper() else re.I,
                    )

                if not any(found(t) for t in candidates if t):
                    continue
                matched.append(
                    {
                        k: item[k]
                        for k in (
                            "source",
                            "target",
                            "aliases",
                            "acronym",
                            "sense_id",
                            "disallowed_equivalents",
                            "context",
                        )
                        if k in item
                    }
                )
                for ab in candidates:
                    acronym = ab[:-1] if ab.endswith("s") and ab[:-1].isupper() else ab
                    if len(senses.get(acronym, ())) > 1:
                        exact = [sense for sense in senses[acronym] if found(sense)]
                        if len(exact) == 1:
                            scope_sense[(scope, acronym)] = exact[0]
                        if scope_sense.get((scope, acronym)) != item["source"]:
                            continue
                    if (
                        re.fullmatch(r"[A-Z][A-Z0-9/-]{1,15}", acronym)
                        and found(ab)
                        and (scope, acronym) not in seen
                    ):
                        seen.add((scope, acronym))
                        self.first[key].append(
                            {"scope": scope, "acronym": acronym, "term": item["source"]}
                        )
            self.terms[key] = matched
            # Retrieve an earlier sentence naming the object for demonstrative references.
            if typ == "paragraph":
                for sent in sentences(u["source"]):
                    for noun in (
                        "strategy",
                        "controller",
                        "observer",
                        "method",
                        "approach",
                        "condition",
                        "mode",
                        "algorithm",
                        "scheme",
                        "model",
                    ):
                        if re.search(
                            r"\b" + noun + r"\b", sent, re.I
                        ) and not POINTER.match(sent):
                            self.references[noun].append((self.index[key], sent))

    def select(self, batch):
        keys = {u["id"] for u in batch}
        terms = []
        notes = []
        first = {}
        paths = {}
        used = 0
        for u in batch:
            k = u["id"]
            paths[k] = u.get("section_path") or [u.get("section", "")]
            for t in self.terms[k]:
                if t not in terms:
                    terms.append(t)
            if self.first[k]:
                first[k] = self.first[k]

        def add(key, role, text, required=False):
            nonlocal used
            if not text:
                return
            for note in notes:
                if (note["kind"], note["text"]) == (role, text):
                    if key not in note["for_ids"]:
                        note["for_ids"].append(key)
                    return
            n = tokens(text)
            if used + n > 350 and not required:
                return
            notes.append({"kind": role, "text": text, "for_ids": [key]})
            used += n

        for u in batch:
            for n in u.get("read_only", []):
                if n["kind"] in {
                    "equation",
                    "statement",
                    "sentence_start",
                    "sentence_end",
                    "table_title",
                    "first_discussion",
                }:
                    add(u["id"], n["kind"], n["text"], True)
            if u.get("table_headers"):
                add(
                    u["id"],
                    "column_headers_and_units",
                    " | ".join(u["table_headers"]),
                    True,
                )
        for u in batch:
            for n in u.get("read_only", []):
                if n["kind"] == "referenced_equation":
                    add(u["id"], n["kind"], n["text"])
            idx = self.index[u["id"]]
            if idx and POINTER.match(u["source"]):
                noun = re.match(
                    r"^(?:this|that|such|the)\s+(?:\w+\s+)?(strategy|controller|observer|method|approach|condition|mode|algorithm|scheme|model)\b",
                    u["source"],
                    re.I,
                )
                if noun:
                    for j, sent in reversed(self.references[noun[1].lower()]):
                        if j < idx and self.units[j]["id"] not in keys:
                            add(u["id"], "named_antecedent", sent)
                            break
                for prev in reversed(self.units[:idx]):
                    if prev.get("kind", "paragraph") in PROSE | DERIVATION and prev.get(
                        "section"
                    ) == u.get("section"):
                        if prev["id"] not in keys:
                            add(
                                u["id"],
                                "preceding_sentence",
                                list(sentences(prev["source"]))[-1],
                            )
                        break
        return {
            "paper_title": self.title,
            "section_paths": paths,
            "matched_terms": terms,
            "expand_here": first,
            "read_only": notes,
            "objects": {
                u["id"]: {
                    "object": u.get("object_id") or u["table_id"],
                    "headers": u.get("table_headers", []),
                }
                for u in batch
                if u.get("object_id") or u.get("table_id")
            },
            "guidance": "只译目标单元。结合只读原文判明指代、变量与条件。每个 ID 原位回填，逐字保留自身占位符。expand_here 仅按该范围首次出现的已核定术语展开为中文名称（English full name，ABBR）。同一缩写有多个词义且原文未能消歧时保留缩写供复核。参考文献只译题名。",
        }
