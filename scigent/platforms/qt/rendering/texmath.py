"""Best-effort LaTeX maths without a web engine (see RENDERING_NOTES.md for the trade-off).

Two tiers:

1. **matplotlib mathtext** (only if matplotlib is importable — it is not part of the Qt bundle by
   default): the TeX subset mathtext understands is rasterised to a ``QImage`` at the device pixel
   ratio and embedded as a document image resource. Results are cached.
2. **Unicode fallback** (always available): a small TeX → Unicode/HTML translator. Greek letters,
   operators, relations, arrows, blackboard/calligraphic letters, accents, ``\\frac``, ``\\sqrt``,
   sub/superscripts (``<sub>``/``<sup>``), ``\\text``/``\\mathrm``/``\\mathbf`` and simple
   environments become readable inline math in a maths font. Unknown commands stay visible as
   ``\\name`` so nothing is silently lost.
"""

from __future__ import annotations

import functools
import html
import io
import re
import threading

__all__ = ["tex_to_html", "tex_to_image", "HAVE_MATHTEXT"]

try:  # optional
    import matplotlib  # noqa: F401

    HAVE_MATHTEXT = True
except ImportError:
    HAVE_MATHTEXT = False

_GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ϵ", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "omicron": "ο", "pi": "π", "varpi": "ϖ",
    "rho": "ρ", "varrho": "ϱ", "sigma": "σ", "varsigma": "ς", "tau": "τ", "upsilon": "υ",
    "phi": "ϕ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ",
    "Upsilon": "Υ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
}  # fmt: skip

_SYMBOLS = {
    # operators
    "sum": "∑", "prod": "∏", "coprod": "∐", "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
    "partial": "∂", "nabla": "∇", "infty": "∞", "pm": "±", "mp": "∓", "times": "×", "div": "÷",
    "cdot": "·", "cdots": "⋯", "ldots": "…", "dots": "…", "vdots": "⋮", "ddots": "⋱", "ast": "∗",
    "star": "⋆", "circ": "∘", "bullet": "•", "oplus": "⊕", "otimes": "⊗", "odot": "⊙",
    "cap": "∩", "cup": "∪", "bigcap": "⋂", "bigcup": "⋃", "wedge": "∧", "vee": "∨", "land": "∧",
    "lor": "∨", "neg": "¬", "lnot": "¬", "setminus": "∖", "emptyset": "∅", "varnothing": "∅",
    "forall": "∀", "exists": "∃", "nexists": "∄", "in": "∈", "notin": "∉", "ni": "∋",
    "subset": "⊂", "supset": "⊃", "subseteq": "⊆", "supseteq": "⊇", "angle": "∠", "perp": "⊥",
    "parallel": "∥", "mid": "∣", "prime": "′", "degree": "°", "hbar": "ℏ", "ell": "ℓ", "Re": "ℜ",
    "Im": "ℑ", "aleph": "ℵ", "wp": "℘", "sqrt": "√", "surd": "√", "top": "⊤", "bot": "⊥",
    # relations
    "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥", "neq": "≠", "ne": "≠", "approx": "≈",
    "sim": "∼", "simeq": "≃", "cong": "≅", "equiv": "≡", "propto": "∝", "ll": "≪", "gg": "≫",
    "prec": "≺", "succ": "≻", "preceq": "⪯", "succeq": "⪰", "doteq": "≐", "models": "⊨",
    "vdash": "⊢", "dashv": "⊣",
    # arrows
    "to": "→", "rightarrow": "→", "leftarrow": "←", "gets": "←", "leftrightarrow": "↔",
    "Rightarrow": "⇒", "Leftarrow": "⇐", "Leftrightarrow": "⇔", "implies": "⟹", "impliedby": "⟸",
    "iff": "⟺", "mapsto": "↦", "longrightarrow": "⟶", "longleftarrow": "⟵", "uparrow": "↑",
    "downarrow": "↓", "updownarrow": "↕", "nearrow": "↗", "searrow": "↘", "rightleftharpoons": "⇌",
    "hookrightarrow": "↪",
    # delimiters
    "langle": "⟨", "rangle": "⟩", "lceil": "⌈", "rceil": "⌉", "lfloor": "⌊", "rfloor": "⌋",
    "lvert": "|", "rvert": "|", "vert": "|", "Vert": "‖", "lVert": "‖", "rVert": "‖",
    "{": "{", "}": "}", "|": "‖", "%": "%", "$": "$", "&": "&", "#": "#", "_": "_",
    # spacing
    ",": " ", ":": " ", ";": " ", "!": "", "quad": " ", "qquad": "  ",
    " ": " ", "enspace": " ",
    # named functions rendered upright
    "sin": "sin", "cos": "cos", "tan": "tan", "cot": "cot", "sec": "sec", "csc": "csc",
    "arcsin": "arcsin", "arccos": "arccos", "arctan": "arctan", "sinh": "sinh", "cosh": "cosh",
    "tanh": "tanh", "log": "log", "ln": "ln", "lg": "lg", "exp": "exp", "lim": "lim",
    "liminf": "lim inf", "limsup": "lim sup", "max": "max", "min": "min", "sup": "sup",
    "inf": "inf", "det": "det", "dim": "dim", "ker": "ker", "deg": "deg", "gcd": "gcd",
    "arg": "arg", "Pr": "Pr", "argmax": "arg max", "argmin": "arg min",
}  # fmt: skip

_UPRIGHT_FUNCS = {
    "sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh",
    "log", "ln", "lg", "exp", "lim", "liminf", "limsup", "max", "min", "sup", "inf", "det", "dim",
    "ker", "deg", "gcd", "arg", "Pr", "argmax", "argmin",
}  # fmt: skip

_BB = {c: chr(0x1D538 + i) for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")}
_BB.update({"C": "ℂ", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ"})
_CAL = {c: chr(0x1D49C + i) for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")}
_CAL.update({"B": "ℬ", "E": "ℰ", "F": "ℱ", "H": "ℋ", "I": "ℐ", "L": "ℒ", "M": "ℳ", "R": "ℛ"})
_ACCENTS = {
    "hat": "̂", "widehat": "̂", "bar": "̄", "overline": "̅", "tilde": "̃",
    "widetilde": "̃", "vec": "⃗", "dot": "̇", "ddot": "̈", "breve": "̆",
    "check": "̌", "acute": "́", "grave": "̀", "underline": "̲",
}  # fmt: skip
_DROP = {"left", "right", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "displaystyle",
         "textstyle", "limits", "nolimits", "nonumber", "notag", "label", "tag"}  # fmt: skip
_FONT_CMDS = {"mathrm", "text", "textrm", "operatorname", "mathbf", "textbf", "boldsymbol", "bm",
              "mathit", "textit", "mathsf", "mathtt", "texttt", "mathbb", "mathcal", "mathscr",
              "mathfrak", "emph"}  # fmt: skip


class _Parser:
    """Tiny recursive-descent TeX reader producing HTML."""

    def __init__(self, src: str) -> None:
        self.src = src
        self.pos = 0

    def _skip_ws(self) -> None:
        while self.pos < len(self.src) and self.src[self.pos].isspace():
            self.pos += 1

    def _group_raw(self) -> str:
        """Raw text of the next ``{...}`` group (or next char/command)."""
        self._skip_ws()
        if self.pos >= len(self.src):
            return ""
        if self.src[self.pos] == "{":
            depth, start = 0, self.pos
            while self.pos < len(self.src):
                ch = self.src[self.pos]
                if ch == "\\":
                    self.pos += 2
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        self.pos += 1
                        return self.src[start + 1 : self.pos - 1]
                self.pos += 1
            return self.src[start + 1 :]
        if self.src[self.pos] == "\\":
            m = re.match(r"\\([A-Za-z]+|.)", self.src[self.pos :])
            if m:
                self.pos += m.end()
                return m.group(0)
        ch = self.src[self.pos]
        self.pos += 1
        return ch

    def _arg(self) -> str:
        return _Parser(self._group_raw()).parse()

    def _optional(self) -> str | None:
        self._skip_ws()
        if self.pos < len(self.src) and self.src[self.pos] == "[":
            end = self.src.find("]", self.pos)
            if end > 0:
                inner = self.src[self.pos + 1 : end]
                self.pos = end + 1
                return inner
        return None

    def parse(self) -> str:
        out: list[str] = []
        src = self.src
        while self.pos < len(src):
            ch = src[self.pos]
            if ch == "\\":
                if src.startswith("\\\\", self.pos):
                    self.pos += 2
                    out.append("<br/>")
                    continue
                m = re.match(r"\\([A-Za-z]+|.)", src[self.pos :])
                self.pos += m.end()
                out.append(self._command(m.group(1)))
            elif ch == "{":
                out.append(_Parser(self._group_raw()).parse())
            elif ch == "}":
                self.pos += 1
            elif ch in "^_":
                self.pos += 1
                arg = self._arg()
                tag = "sup" if ch == "^" else "sub"
                out.append(f"<{tag}>{arg}</{tag}>")
            elif ch == "&":
                self.pos += 1
                out.append(" ")
            elif ch == "~":
                self.pos += 1
                out.append(" ")
            elif ch.isspace():
                self.pos += 1
                if out and not out[-1].endswith(" "):
                    out.append(" ")
            elif ch == "'":
                self.pos += 1
                out.append("′")
            elif ch == "-":
                self.pos += 1
                out.append("−")
            elif ch.isalpha():
                self.pos += 1
                out.append(f"<i>{html.escape(ch)}</i>")
            elif ch in "=<>+":
                self.pos += 1
                out.append(f" {html.escape(ch)} " if ch != "+" or out else ch)
            else:
                self.pos += 1
                out.append(html.escape(ch))
        return "".join(out)

    def _command(self, name: str) -> str:
        if name in _DROP:
            if name in ("label", "tag"):
                self._group_raw()
            return ""
        if name == "frac" or name in ("dfrac", "tfrac", "cfrac"):
            num, den = self._arg(), self._arg()
            return f"{_wrap(num)}⁄{_wrap(den)}"
        if name == "binom":
            a, b = self._arg(), self._arg()
            return f"({a} choose {b})"
        if name == "sqrt":
            index = self._optional()
            arg = self._arg()
            root = {"3": "∛", "4": "∜"}.get((index or "").strip(), "√")
            prefix = f"<sup>{html.escape(index)}</sup>" if index and root == "√" else ""
            return f'{prefix}{root}<span style="text-decoration:overline">{arg}</span>'
        if name in _FONT_CMDS:
            raw = self._group_raw()
            if name == "mathbb":
                return "".join(_BB.get(c, c) for c in raw)
            if name in ("mathcal", "mathscr"):
                return "".join(_CAL.get(c, c) for c in raw)
            if name in ("text", "textrm", "mathrm", "operatorname", "mathsf", "emph", "textit"):
                inner = html.escape(raw) if name.startswith("text") or name == "emph" else _upright(raw)
                return f"<i>{inner}</i>" if name in ("textit", "emph") else f"<span>{inner}</span>"
            if name in ("mathtt", "texttt"):
                return f"<code>{html.escape(raw)}</code>"
            if name == "mathit":
                return f"<i>{html.escape(raw)}</i>"
            return f"<b>{_Parser(raw).parse()}</b>"
        if name in _ACCENTS:
            arg = self._group_raw()
            mark = _ACCENTS[name]
            text = _Parser(arg).parse()
            # Put the combining mark directly after the base letter (inside its <i>), not after a tag.
            if len(arg) == 1 and arg.isalpha():
                return f"<i>{html.escape(arg)}{mark}</i>"
            if arg.startswith("\\") and arg[1:] in _GREEK:
                return f"<i>{_GREEK[arg[1:]]}{mark}</i>"
            if len(arg) == 1:
                return f"{html.escape(arg)}{mark}"
            return (
                f'<span style="text-decoration:overline">{text}</span>'
                if name
                in (
                    "overline",
                    "bar",
                )
                else f"{text}{mark}"
            )
        if name in ("begin", "end"):
            env = self._group_raw()
            if name == "begin" and env in ("array", "tabular"):
                self._group_raw()  # column spec
            if env in ("pmatrix", "bmatrix", "vmatrix", "Bmatrix"):
                opener, closer = {"pmatrix": "()", "bmatrix": "[]", "vmatrix": "||", "Bmatrix": "{}"}[env]
                return f" {opener} " if name == "begin" else f" {closer} "
            if env == "cases":
                return "{ " if name == "begin" else ""
            return ""
        if name in _GREEK:
            return f"<i>{_GREEK[name]}</i>" if name[0].islower() else _GREEK[name]
        if name in _SYMBOLS:
            sym = _SYMBOLS[name]
            if name in _UPRIGHT_FUNCS:
                return f"{sym} "
            if name in ("leq", "le", "geq", "ge", "neq", "ne", "approx", "sim", "equiv", "to", "rightarrow",
                        "Rightarrow", "implies", "iff", "in", "notin", "subset", "subseteq", "propto",
                        "mapsto", "times", "pm", "cdot", "cong", "simeq", "leftrightarrow", "Leftrightarrow"):  # fmt: skip
                return f" {sym} "
            return html.escape(sym)
        return f'<span style="font-style:normal">\\{html.escape(name)}</span>'


def _upright(raw: str) -> str:
    return html.escape(raw)


def _wrap(fragment: str) -> str:
    plain = re.sub(r"<[^>]+>", "", fragment)
    return f"({fragment})" if len(plain.strip()) > 1 else fragment


@functools.lru_cache(maxsize=1024)
def _tex_inner(tex: str) -> str:
    try:
        out = _Parser(tex.strip()).parse()
    except Exception:  # noqa: BLE001 - never let a formula break a message
        out = html.escape(tex)
    return re.sub(r" {2,}", " ", out).strip()


def tex_to_html(tex: str, *, display: bool = False, family: str | None = None, color: str | None = None) -> str:
    """LaTeX → Qt rich-text HTML (Unicode fallback). Inline span, or a centred paragraph for display."""
    inner = _tex_inner(tex)
    fam = f"font-family:'{html.escape(family)}';" if family else ""
    col = f"color:{color};" if color else ""
    if display:
        return f'<p align="center" style="{fam}{col}margin-top:6px; margin-bottom:6px">{inner}</p>'
    return f'<span style="{fam}{col}">{inner}</span>'


_MATHTEXT_LOCK = threading.Lock()


@functools.lru_cache(maxsize=256)
def _mathtext_png(tex: str, fontsize: float, color: str, dpi: int) -> bytes | None:
    if not HAVE_MATHTEXT:
        return None
    try:
        from matplotlib import mathtext
        from matplotlib.font_manager import FontProperties

        buf = io.BytesIO()
        with _MATHTEXT_LOCK:  # matplotlib is not thread-safe
            mathtext.math_to_image(
                f"${tex}$", buf, prop=FontProperties(size=fontsize), dpi=dpi, format="png", color=color
            )
        return buf.getvalue()
    except Exception:  # noqa: BLE001 - mathtext supports a TeX subset; fall back to Unicode
        return None


def tex_to_image(tex: str, *, point_size: float = 11.0, color: str | None = None, device_pixel_ratio: float = 1.0):
    """Rasterise ``tex`` with matplotlib mathtext → ``QImage`` (with DPR set), or ``None``.

    ``color`` defaults to the light theme's document text colour.

    ``None`` when matplotlib is absent or mathtext cannot parse the formula (callers then use
    :func:`tex_to_html`).
    """
    if color is None:
        from .theme import LIGHT

        color = LIGHT.doc_text
    dpi = int(round(96 * max(1.0, device_pixel_ratio)))
    data = _mathtext_png(tex.strip(), float(point_size), color, dpi)
    if not data:
        return None
    from PySide6.QtGui import QImage

    image = QImage()
    if not image.loadFromData(data):
        return None
    image.setDevicePixelRatio(dpi / 96 if device_pixel_ratio >= 1 else 1.0)
    return image
