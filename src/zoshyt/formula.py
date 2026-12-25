"""Finds the formulas in a Markdown document.

A formula on lines of its own is cut out, to be drawn. One inside a sentence, list, quote or
table becomes readable text, such as `x²`, or stays as its source where that is not possible.
The document is untrusted: everything here takes time linear in its length.
"""

import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock


@dataclass(frozen=True, slots=True)
class Formula:
    """A formula to be drawn, as TeX without the marks around it."""

    source: str


def split(markdown: str) -> list[str | Formula]:
    """Return the document in order, as pieces of Markdown and formulas to be drawn.

    Pieces have no empty lines around them, and there are no empty pieces.
    """
    text = markdown.replace("\r\n", "\n").replace("\r", "\n")
    lines = [0, *(match.end() for match in re.finditer("\n", text)), len(text)]
    pieces: list[str | Formula] = []
    parts: list[str] = []  # of the current piece of Markdown
    done = 0

    def finish(end: int) -> None:
        piece = "".join((*parts, text[done:end])).strip("\n")
        parts.clear()
        if piece.strip():
            pieces.append(piece)

    in_table = False
    for token in _PARSER.parse(text):
        if token.type in ("table_open", "table_close"):
            in_table = token.type == "table_open"
        if token.type == "formula" and token.level == 0:
            finish(lines[token.map[0]])
            pieces.append(Formula(token.content))
            done = lines[token.map[1]]
            continue
        if token.type == "formula":
            start, end = token.meta
            edits = [(start, end, _in_text(token.content, text[start:end]))]
        elif token.type == "tr_open":
            # A cell ends at a bar, even inside code or a formula.
            cells = _CELL.finditer(text, lines[token.map[0]], lines[token.map[1]])
            edits = [e for c in cells for e in _in_sentences(c.group(), c.start(), table=True)]
        elif token.type == "inline" and token.map and not in_table:
            start, end = lines[token.map[0]], lines[token.map[1]]
            edits = _in_sentences(text[start:end], start)
        else:
            continue
        for start, end, new in edits:
            parts += (text[done:start], new)
            done = end
    finish(len(text))
    return pieces


# Finding formulas

_SINGLE = re.compile(r"\$((?:[^$\\`]|\\[\s\S])++)\$(?![\d$])")
_DOUBLE = re.compile(r"\$\$((?:[^$\\`]|\\[\s\S]|\$(?!\$))++)\$\$")
_ROUND = re.compile(r"\\\(((?:[^\\`]|\\[^()])++)\\\)")
_SQUARE = re.compile(r"\\\[((?:[^\\`]|\\[^\[\]])++)\\\]")
_CELL = re.compile(r"(?:[^|\\\n]|\\.)+")
_TEX_SIGN = re.compile(r"[\\^_=]")
# What can start a formula, and what can hide one: code, comments and addresses.
_START = re.compile(r"\\[\s\S]|\$+|`+|<!--|\]\([^\s()]*|<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*>")


def _formula_at(pattern: re.Pattern[str], text: str, at: int) -> re.Match[str] | None:
    """Return the formula that starts here, unless it looks like prices or other text."""
    match = pattern.match(text, at)
    if match is None or not match[1].strip():
        return None
    spaced = match[1] != match[1].strip()
    if pattern is _SINGLE and spaced:
        return None
    if pattern is _DOUBLE and spaced and not _TEX_SIGN.search(match[1]):
        return None  # `$$` is also the process id in a shell
    if pattern is _SQUARE and not _TEX_SIGN.search(match[1]):
        return None  # `\[1\]` is also a bracket that must not make a link
    return match


def _in_sentences(text: str, offset: int, table: bool = False) -> Iterator[tuple[int, int, str]]:
    """Yield (start, end, new text) for the formulas in running text that starts at `offset`."""
    runs: dict[int, list[int]] = {}  # where the runs of backticks start, by length, last first
    for run in reversed(list(re.finditer("`+", text))):
        runs.setdefault(len(run.group()), []).append(run.start())
    comments = True
    at = 0
    while found := _START.search(text, at):
        at, mark = found.end(), found.group()
        if mark[0] == "`":
            same = runs.get(len(mark), [])
            while same and same[-1] < at:
                same.pop()
            if same:
                at = same[-1] + len(mark)
            continue
        if mark == "<!--":
            end = text.find("-->", at) if comments else -1
            comments = end >= 0
            at = end + 3 if comments else at
            continue
        pattern = {"$": _SINGLE, "$$": _DOUBLE, "\\(": _ROUND, "\\[": _SQUARE}.get(mark)
        formula = _formula_at(pattern, text, found.start()) if pattern else None
        if formula is not None:
            at = formula.end()
            source = re.sub(r"\n[ \t>]*", " ", formula[1])  # without the marks of a quote
            if table:
                source = source.replace("\\|", "|")
            yield offset + formula.start(), offset + at, _in_text(source, formula.group())


def _formula_block(state: StateBlock, first: int, end: int, silent: bool) -> bool:
    """Take a formula on lines of its own, as a rule of the Markdown parser."""
    if state.is_code_block(first):
        return False
    start = state.bMarks[first] + state.tShift[first]
    text = state.src[start : state.eMarks[first]].rstrip()
    if text.startswith("$$$"):
        return False
    if text.startswith("$$"):
        found = _until(state, first, end, text, "$$")
    elif text.startswith("\\["):
        found = _until(state, first, end, text, "\\]")
    elif text.startswith(("$", "\\(")):
        # Alone on its line it is no price, so there may be spaces inside.
        match = (_SINGLE if text[0] == "$" else _ROUND).match(text)
        found = (match[1], first) if match and match.end() == len(text) else None
    else:
        return False
    if found is None or not found[0].strip():
        return False
    if not silent:
        source, last = found
        token = state.push("formula", "", 0)
        token.content = source.strip()
        token.map = [first, last + 1]
        token.meta = (start, state.eMarks[last])
        state.line = last + 1
    return True


def _until(
    state: StateBlock, line: int, end: int, text: str, closing: str
) -> tuple[str, int] | None:
    """Return the source up to the closing mark and its line, or None if there is none.

    Never looks further than the next formula, so many open ones do not add up.
    """
    opening, text = text[:2], text[2:]
    parts = []
    while True:
        for mark in re.finditer(r"\\[\s\S]|\$\$", text):
            if mark.group() == closing:
                if text[mark.end() :].strip():
                    return None
                return "\n".join((*parts, text[: mark.start()])), line
        parts.append(text)
        line += 1
        if line >= end or (not state.isEmpty(line) and state.sCount[line] < state.blkIndent):
            return None  # the end of the document, list item or quote
        text = state.src[state.bMarks[line] + state.tShift[line] : state.eMarks[line]]
        if text.startswith(("```", "~~~")) or (opening != closing and text.startswith(opening)):
            return None


def _parser() -> MarkdownIt:
    """Return a parser of blocks only: lists, code and so on, but not the text inside."""
    parser = MarkdownIt().enable("table")
    parser.core.ruler.enableOnly(["normalize", "block"])
    ends = ["paragraph", "reference", "blockquote", "list"]  # it needs no empty line before it
    parser.block.ruler.before("table", "formula", _formula_block, {"alt": ends})
    return parser


_PARSER = _parser()


# Writing formulas as text


def _in_text(source: str, original: str) -> str:
    """Return Markdown that shows the formula as readable text, or else as it was written."""
    try:
        text = _Reader(source).read()
    except _UnreadableError:
        text = re.sub(r"\n[\s>]*", " ", original)
    text = re.sub(r"[\\`*_\[\]<>&|~#$]", r"\\\g<0>", text)
    # At the start of a line these make a list or a heading, and after a bracket a link.
    text = re.sub(r"^[-+=(]", r"\\\g<0>", text)
    return re.sub(r"^(\d+)([.)])", r"\1\\\2", text)


class _UnreadableError(Exception):
    """A part of a formula has no readable form."""


class _Atom(NamedTuple):
    """A part of a formula; its kind decides the spaces and brackets around it.

    word: a letter, number or text; group: several in braces; loose: a fraction or root, which
    needs brackets next to other factors; op, rel, func, open, close, bar; mark: , ; and :
    tight: / and others without spaces; space: one that was asked for; gap: one in the source.
    """

    text: str
    kind: str = "word"


_MAX_LENGTH = 2_000  # longer ones are not for a sentence
_MAX_DEPTH = 30
_TOKEN = re.compile(r"\\[A-Za-z]+|\\[\s\S]|\s+|[\s\S]")
_GAP = _Atom("", "gap")


def _table(kind: str, pairs: str) -> dict[str, _Atom]:
    words = pairs.split()
    return {
        f"\\{name}": _Atom(text, kind) for name, text in zip(words[::2], words[1::2], strict=True)
    }


_COMMANDS = {
    **_table(
        "word",
        "alpha α beta β gamma γ delta δ epsilon ε varepsilon ε zeta ζ eta η theta θ vartheta ϑ "
        "iota ι kappa κ lambda λ mu μ nu ν xi ξ pi π rho ρ varrho ϱ sigma σ varsigma ς tau τ "
        "upsilon υ phi φ varphi φ chi χ psi ψ omega ω Gamma Γ Delta Δ Theta Θ Lambda Λ Xi Ξ "
        "Pi Π Sigma Σ Upsilon Υ Phi Φ Psi Ψ Omega Ω partial ∂ nabla ∇ infty ∞ forall ∀ exists ∃ "
        "nexists ∄ emptyset ∅ varnothing ∅ hbar ℏ ell ℓ Re ℜ Im ℑ aleph ℵ neg ¬ lnot ¬ angle ∠ "
        "degree ° top ⊤ bot ⊥ dagger † prime ′ checkmark ✓ ldots … dots … dotsc … dotsb ⋯ "
        "cdots ⋯ uparrow ↑ downarrow ↓ # # & & $ $ _ _ % %",
    ),
    **_table(
        "op",
        "times × div ÷ pm ± mp ∓ cap ∩ cup ∪ wedge ∧ land ∧ vee ∨ lor ∨ oplus ⊕ ominus ⊖ "
        "otimes ⊗ odot ⊙ setminus ∖ circ ∘ star ⋆ ast ∗ bmod mod",
    ),
    **_table(
        "rel",
        "le ≤ leq ≤ leqslant ≤ ge ≥ geq ≥ geqslant ≥ ne ≠ neq ≠ lt < gt > ll ≪ gg ≫ approx ≈ "
        "equiv ≡ sim ∼ simeq ≃ cong ≅ propto ∝ to → rightarrow → longrightarrow ⟶ gets ← "
        "leftarrow ← leftrightarrow ↔ Rightarrow ⇒ implies ⇒ Leftarrow ⇐ Leftrightarrow ⇔ iff ⇔ "
        "mapsto ↦ in ∈ notin ∉ ni ∋ subset ⊂ subseteq ⊆ supset ⊃ supseteq ⊇ perp ⊥ parallel ∥ "
        "mid | vdash ⊢ models ⊨ coloneqq :=",
    ),
    **_table(
        "func",
        "sum ∑ prod ∏ int ∫ iint ∬ iiint ∭ oint ∮ bigcup ⋃ bigcap ⋂ "
        + " ".join(
            f"{name} {name}"
            for name in "sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh coth "
            "log ln lg exp lim max min sup inf arg argmax argmin det dim ker gcd deg hom Pr".split()
        ),
    ),
    **_table("open", "{ { langle ⟨ lfloor ⌊ lceil ⌈ lbrace { lbrack [ lvert | lVert ‖"),
    **_table("close", "} } rangle ⟩ rfloor ⌋ rceil ⌉ rbrace } rbrack ] rvert | rVert ‖"),
    **_table("bar", "| ‖ Vert ‖ vert |"),
    **_table("mark", "colon :"),
    **_table("tight", "cdot · slash /"),
    **{f"\\{name}": _Atom(" ", "space") for name in (*", ; : >".split(), " ", "quad", "qquad")},
    # These only change the looks.
    **dict.fromkeys(
        "\\! \\limits \\nolimits \\displaystyle \\textstyle \\big \\Big \\bigg \\Bigg "
        "\\bigl \\bigr \\Bigl \\Bigr \\middle".split(),
        _GAP,
    ),
}
_KINDS = {atom.text: atom for atom in _COMMANDS.values() if atom.kind in ("op", "rel")} | {
    **{c: _Atom(c, "rel") for c in "=<>"},
    **{c: _Atom(c, "open") for c in "(["},
    **{c: _Atom(c, "close") for c in ")]"},
    **{c: _Atom(c, "mark") for c in ",;:"},
    **{c: _Atom(c, "tight") for c in '/*.!?%@"'},
    "+": _Atom("+", "op"),
    "-": _Atom("−", "op"),
    "|": _Atom("|", "bar"),
    "~": _Atom(" ", "space"),
}
_SUPER = dict(
    zip(
        "0123456789+−=()abcdefghijklmnoprstuvwxyzABDEGHIJKLMNOPRTUVWβγδφχ⊤∘*∗′†°",
        "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂᵝᵞᵟᵠᵡᵀ°**′†°",
        strict=True,
    )
)
_SUB = dict(
    zip(
        "0123456789+−=()aehijklmnoprstuvxβγρφχ",
        "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓᵦᵧᵨᵩᵪ",
        strict=True,
    )
)
_FONTS = {"\\mathrm", "\\mathbf", "\\mathit", "\\mathsf", "\\boldsymbol", "\\bm", "\\symbf"}
_TEXTS = {"\\text", "\\textrm", "\\textbf", "\\textit", "\\mbox"}
_CAPITALS = {"\\mathbb": "DOUBLE-STRUCK", "\\mathcal": "SCRIPT"}
_ACCENTS = {
    "\\hat": "\u0302",
    "\\bar": "\u0304",
    "\\overline": "\u0304",
    "\\tilde": "\u0303",
    "\\vec": "\u20d7",
    "\\dot": "\u0307",
    "\\ddot": "\u0308",
}
_ROOTS = {"2": "√", "3": "∛", "4": "∜"}


class _Reader:
    """Reads TeX once from left to right. Raises _UnreadableError if a part has no text form."""

    def __init__(self, source: str) -> None:
        if len(source) > _MAX_LENGTH:
            raise _UnreadableError
        self._tokens = _TOKEN.findall(source)
        self._at = 0
        self._depth = 0

    def read(self) -> str:
        text = _join(self._atoms(None)).strip()
        if not text:
            raise _UnreadableError
        return text

    def _next(self) -> str:
        if self._at == len(self._tokens):
            raise _UnreadableError
        self._at += 1
        return self._tokens[self._at - 1]

    def _peek(self) -> str:
        """Skip spaces and return the next token without taking it, "" at the end."""
        while self._at < len(self._tokens) and self._tokens[self._at].isspace():
            self._at += 1
        return self._tokens[self._at] if self._at < len(self._tokens) else ""

    def _atoms(self, end: str | None) -> list[_Atom]:
        """Read up to and including the token `end`, or everything."""
        atoms = []
        while self._at < len(self._tokens) or end is not None:
            token = self._next()
            if token == end:
                break
            if token.isspace():
                atoms.append(_GAP)
                continue
            self._at -= 1
            base = _Atom("") if token in ("^", "_", "'") else self._atom(whole=True)
            atoms.append(self._with_scripts(base))
        return atoms

    def _with_scripts(self, base: _Atom) -> _Atom:
        text, kind = base
        if kind == "gap":
            return base
        seen = set()
        before = self._at
        while (mark := self._peek()) in ("^", "_", "'"):
            if mark in seen and mark != "'":
                raise _UnreadableError
            if not seen and kind in ("group", "loose"):
                text, kind = f"({text})", "word"
            seen.add(mark)
            self._at += 1
            if mark == "'":
                text += "′"
                before = self._at
                continue
            script = "".join(atom.text for atom in self._argument())
            letters = _SUPER if mark == "^" else _SUB
            if not script or any(c not in letters for c in script):
                raise _UnreadableError
            text += "".join(letters[c] for c in script)
            before = self._at
        self._at = before  # a space in the source counts next to some atoms
        return _Atom(text, kind)

    def _argument(self) -> list[_Atom]:
        """Read what a command or script applies to: a group or a single symbol."""
        if self._peek() == "{":
            self._at += 1
            return self._nested("}")
        return [self._atom(whole=False)]

    def _nested(self, end: str) -> list[_Atom]:
        self._depth += 1
        if self._depth > _MAX_DEPTH:
            raise _UnreadableError
        atoms = self._atoms(end)
        self._depth -= 1
        return [atom for atom in atoms if atom.kind != "gap"] if _is_plain(atoms) else atoms

    def _atom(self, whole: bool) -> _Atom:
        """Read one part without its scripts; `whole` takes all digits of a number."""
        self._depth += 1
        if self._depth > _MAX_DEPTH:
            raise _UnreadableError
        atom = self._read_atom(self._next(), whole)
        self._depth -= 1
        return atom

    def _read_atom(self, token: str, whole: bool) -> _Atom:
        if token in _COMMANDS:
            return _COMMANDS[token]
        if token == "{":
            atoms = self._nested("}")
            return atoms[0] if len(atoms) == 1 else _Atom(_join(atoms), "group")
        if token == ":" and self._tokens[self._at : self._at + 1] == ["="]:
            self._at += 1
            return _Atom(":=", "rel")
        if token in _KINDS:
            return _KINDS[token]
        if token.isdecimal():
            while whole and re.match(r"\d|\.\d", "".join(self._tokens[self._at : self._at + 2])):
                token += self._next()
            return _Atom(token)
        if len(token) == 1 and (token.isalpha() or (not token.isascii() and token.isprintable())):
            return _Atom(token)
        return self._command(token)

    def _command(self, name: str) -> _Atom:
        if name in ("\\frac", "\\dfrac", "\\tfrac"):
            above, below = self._argument(), self._argument()
            return _Atom(f"{_above(above)}/{_factor(below)}", "loose")
        if name == "\\sqrt":
            root = "√"
            if self._peek() == "[":
                self._at += 1
                root = _ROOTS.get(_join(self._nested("]")), "")
            if not root:
                raise _UnreadableError
            return _Atom(root + _factor(self._argument()), "loose")
        if name in ("\\left", "\\right"):
            kind = "open" if name == "\\left" else "close"
            if self._peek() == ".":
                self._at += 1
                return _Atom("", kind)
            atom = self._atom(whole=False)
            if atom.kind not in ("open", "close", "bar"):
                raise _UnreadableError
            return _Atom(atom.text, kind)
        if name in _TEXTS:
            return _Atom(self._text())
        if name == "\\operatorname":
            return _Atom(self._text(), "func")
        if name in _FONTS:
            atoms = self._argument()
            if len(atoms) == 1:
                return atoms[0]
            return _Atom(_join(atoms), "word" if _is_plain(atoms) else "group")
        if name in _CAPITALS:
            letters = "".join(atom.text for atom in self._argument())
            return _Atom("".join(_capital(_CAPITALS[name], letter) for letter in letters))
        if name in _ACCENTS:
            text = _join(self._argument())
            if len(text) != 1 or not text.isalpha():
                raise _UnreadableError
            return _Atom(unicodedata.normalize("NFC", text + _ACCENTS[name]))
        if name == "\\pmod":
            return _Atom(f" (mod {_join(self._argument())})")
        raise _UnreadableError

    def _text(self) -> str:
        """Read a group as it is, with its spaces."""
        if self._peek() != "{":
            raise _UnreadableError
        self._at += 1
        text = ""
        while (token := self._next()) != "}":
            if token[0] == "\\" and token[1] in "_%$&#{} ":
                text += token[1]
            elif token[0] in "\\{$":
                raise _UnreadableError
            else:
                text += " " if token.isspace() else token
        return text


def _capital(font: str, letter: str) -> str:
    # The common ones, such as ℝ, came into Unicode before the others and have shorter names.
    if "A" <= letter <= "Z":
        for prefix in ("", "MATHEMATICAL "):
            try:
                return unicodedata.lookup(f"{prefix}{font} CAPITAL {letter}")
            except KeyError:
                pass
    raise _UnreadableError


def _is_plain(atoms: Sequence[_Atom]) -> bool:
    """Return whether these are only letters and numbers, where spaces mean nothing."""
    return all(atom.kind in ("word", "gap") for atom in atoms)


def _outer(atoms: Sequence[_Atom]) -> list[_Atom]:
    """Return the atoms that are not inside brackets, with the brackets."""
    outer, depth = [], 0
    for atom in atoms:
        depth -= atom.kind == "close"
        if depth <= 0 and atom.kind != "gap":
            outer.append(atom)
        depth += atom.kind == "open"
    return outer


def _above(atoms: Sequence[_Atom]) -> str:
    """Return the upper part of a fraction, in brackets unless it is a product."""
    text = _join(atoms)
    if not text:
        raise _UnreadableError
    simple = all(a.kind in ("word", "open", "close") and " " not in a.text for a in _outer(atoms))
    return text if simple else f"({text})"


def _factor(atoms: Sequence[_Atom]) -> str:
    """Return what is below a fraction or in a root, in brackets unless it is a single thing."""
    text = _join(atoms)
    if not text:
        raise _UnreadableError
    outer = _outer(atoms)
    kinds = [atom.kind for atom in outer]
    simple = kinds == ["word"] and " " not in text or kinds == ["open", "close"]
    derivative = kinds == ["word"] * 2 and outer[0].text in ("d", "∂")
    return text if simple or derivative else f"({text})"


def _join(atoms: Sequence[_Atom]) -> str:
    """Return the atoms as one text, with spaces and brackets where they are needed."""
    text = ""
    last = ""  # the kind of the atom before
    gap = False
    bars = 0
    solid = [atom for atom in atoms if atom.kind != "gap"]
    count = 0
    for atom in atoms:
        if atom.kind == "gap":
            gap = True
            continue
        count += 1
        following = solid[count].kind if count < len(solid) else ""
        new, kind = atom
        signs = ("", "op", "rel", "open", "mark", "sign")
        # After the first of two bars it is a sign, after the second it is not: |−x| − 1.
        if kind == "op" and (last in signs or (last == "bar" and bars % 2)):
            kind = "sign"
        if kind == "loose" and (
            last == "func"
            or text.endswith("/")
            or following in ("word", "group", "loose", "open", "func")
        ):
            new, kind = f"({new})", "open" if last == "func" else "close"
        text += _space(last, kind, gap, new) + new
        last = "close" if atom.kind == "loose" else kind
        bars += kind == "bar"
        gap = False
    return text


def _space(last: str, kind: str, gap: bool, new: str) -> str:
    """Return the space between two atoms, by their kinds; `gap` is whether the source has one."""
    if not last or "space" in (last, kind) or last == "sign" or last == kind == "rel":
        return ""
    if {last, kind} & {"op", "rel"}:
        return " "
    if last == "mark" or "bar" in (last, kind) or new == ":":
        return " " if gap else ""
    if last == "func":
        return " " if kind in ("word", "group", "func", "sign") else ""
    if kind == "func":
        return " " if last in ("word", "group", "close") else ""
    return ""
