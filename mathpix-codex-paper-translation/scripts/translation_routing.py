"""Source-based routing shared by RUN initialization and the OpenAI translator."""

import re


DEFAULT_ROUTES = {
    "plain": {"model": "gpt-6.2-sol", "thinking": "low"},
    "math": {"model": "gpt-6.1-terra", "thinking": "xhigh"},
    "repair": {"model": "gpt-6.1-terra", "thinking": "max"},
}

MATH_ENVS = set(
    "align alignat aligned alignedat equation displaymath math gather gathered flalign multline "
    "eqnarray split subequations cases matrix pmatrix bmatrix smallmatrix".split()
)
MATH_TEX = re.compile(
    r"(?<!\\)(?:\\\(.*?\\\)|\\\[.*?\\\]|\\ensuremath\s*\{|"
    r"\\begin\s*\{(?:" + "|".join(sorted(MATH_ENVS)) + r")\*?\}|"
    r"\$\$(?:\\.|[^\\$]|\$(?!\$))+?\$\$|\$(?!\$)(?:\\.|[^\\$])+?\$)",
    re.S,
)


def model_selection(model=None, thinking=None):
    if model is None and thinking is None:
        return {"routing": DEFAULT_ROUTES}
    model = model or DEFAULT_ROUTES["math"]["model"]
    default = "low" if model == DEFAULT_ROUTES["plain"]["model"] else "max"
    return {"model": model, "thinking": thinking or default}


def first_pass_role(unit):
    """Inspect translation targets only. Notes, captions of other objects and citations are context."""
    if "math" in unit.get("token_types", ()):
        return "math"
    for token in unit.get("tokens", ()):
        if MATH_TEX.match(token.lstrip()):
            return "math"
    target = unit.get("protected", unit["source"])
    return "math" if MATH_TEX.search(target) else "plain"
