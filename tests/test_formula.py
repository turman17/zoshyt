"""Tests of finding formulas in Markdown and writing them as readable text."""

import io
import time

import pytest
from rich.console import Console
from rich.markdown import Markdown

from zoshyt.formula import Formula, split


def shown(markdown: str) -> str:
    """Return a document without drawn formulas as the terminal shows it."""
    pieces = split(markdown)
    assert all(isinstance(piece, str) for piece in pieces), pieces
    console = Console(file=io.StringIO(), width=200, color_system=None)
    console.print(Markdown("\n\n".join(pieces)))
    lines = console.file.getvalue().splitlines()
    return "\n".join(line.rstrip() for line in lines).strip("\n")


# Formulas to draw


@pytest.mark.parametrize(
    ("markdown", "source"),
    [
        ("$$x^2$$", "x^2"),
        ("  $$ x^2 $$  ", "x^2"),
        ("$$\nx^2\n$$", "x^2"),
        ("$$x\n+ y$$", "x\n+ y"),
        ("$$\na\n\n+ b\n- c\n= d\n\n    e\n> f\n# g\n$$", "a\n\n+ b\n- c\n= d\n\ne\n> f\n# g"),
        ("$$\n\\text{\\$5}\n$$", "\\text{\\$5}"),
        ("$$\r\nx\r\n$$\r\n", "x"),
        ("\\[x\\]", "x"),
        ("\\[\na \\\\[4pt]\nb\n\\]", "a \\\\[4pt]\nb"),
        ("$x$", "x"),
        ("$ x^2 $", "x^2"),
        ("  $x $  ", "x"),
        ("$\\text{\\$5}$", "\\text{\\$5}"),
        ("\\(x\\)", "x"),
    ],
)
def test_a_formula_on_its_own_lines_is_drawn(markdown: str, source: str) -> None:
    assert split(markdown) == [Formula(source)]


def test_the_document_stays_in_order() -> None:
    markdown = "# Title\n\nFirst:\n$$\na\n$$\nthen $b$ and\n\n$c$\n$d$\n\n- end\n"
    assert split(markdown) == [
        "# Title\n\nFirst:",
        Formula("a"),
        "then b and",
        Formula("c"),
        Formula("d"),
        "- end",
    ]


def test_text_without_formulas_is_not_changed() -> None:
    markdown = "# A *b*\n\n1. c\\_d\n\n   ```\n   x\n   ```\n\n| a | b |\n|---|---|\n| 1 | `2` |"
    assert split(markdown) == [markdown]
    assert split("") == split("\n\n") == []


def test_a_formula_after_a_list_is_drawn() -> None:
    assert split("- a\n$$b$$\n- c") == ["- a", Formula("b"), "- c"]


# Not formulas


@pytest.mark.parametrize(
    "markdown",
    [
        "```\n$$\nx\n$$\n$y$\n```",
        "~~~tex\n$x$\n~~~",
        "- a\n\n  ```\n  $$x$$\n  ```",
        "    $$x$$\n    $y$",
        "text `$x$` and ``a ` $y$`` more",
        "`$$x$$`",
        "a `code $x` and $y `more`",
        "<!--\n$$x$$\n\n$y$\n-->",
        "text <!-- $x$ --> more",
        "a \\$x$ b",
        "\\$$x$$ b",
        "a \\\\(x\\\\) b",
        "[link](http://example.com/$a$b)",
        "<http://example.com/$a$b>",
        "$5 and $10",
        "$5",
        "$1,200–$1,500",
        "from $5 to $10, or $20/month",
        "US$5 or US$6",
        "a $ x$ and $x $ b",
        "$ x $ and more",
        "$ $",
        "$$",
        "$$ is the process id",
        "$$ and $$ again",
        "kill $$ and $$ again",
        "$$$$",
        "$$\nnever closed",
        "\\[never closed",
        "see \\[1\\] and \\[note\\]",
        "$$ not closed\n\n```\necho $$\n```",
    ],
)
def test_other_text_is_not_changed(markdown: str) -> None:
    assert split(markdown) == [markdown]


# Readable text


@pytest.mark.parametrize(
    ("source", "text"),
    [
        ("x", "x"),
        ("x^2", "x²"),
        ("x^{-1}", "x⁻¹"),
        ("x_i^2", "xᵢ²"),
        ("x_{ij}", "xᵢⱼ"),
        ("x_{\\text{max}}", "xₘₐₓ"),
        ("10^{12}", "10¹²"),
        ("x^12", "x¹2"),
        ("A^T", "Aᵀ"),
        ("A^\\top b", "Aᵀb"),
        ("x^*", "x*"),
        ("90^\\circ", "90°"),
        ("f'(x)", "f′(x)"),
        ("\\beta_i", "βᵢ"),
        ("\\alpha\\beta", "αβ"),
        ("\\Delta t", "Δt"),
        ("2\\pi r", "2πr"),
        ("a+b=c", "a + b = c"),
        ("a = -b", "a = −b"),
        ("-x + 1", "−x + 1"),
        ("(-1)^n", "(−1)ⁿ"),
        ("a\\le b", "a ≤ b"),
        ("x \\geq 0", "x ≥ 0"),
        ("x := 1", "x := 1"),
        ("a <= b", "a <= b"),
        ("x \\in \\mathbb{R}^n", "x ∈ ℝⁿ"),
        ("f: A \\to B", "f: A → B"),
        ("f(x, y)", "f(x, y)"),
        ("1{,}200", "1,200"),
        ("a \\times b", "a × b"),
        ("a \\cdot b", "a·b"),
        ("\\frac{a}{b}", "a/b"),
        ("\\frac12", "1/2"),
        ("\\frac{a+b}{2c}", "(a + b)/(2c)"),
        ("\\frac{1}{10}", "1/10"),
        ("\\frac{dy}{dx}", "dy/dx"),
        ("\\frac{\\partial f}{\\partial x}", "∂f/∂x"),
        ("\\frac{a}{b}c", "(a/b)c"),
        ("\\frac{a}{b}^2", "(a/b)²"),
        ("\\frac{\\frac{a}{b}}{c}", "(a/b)/c"),
        ("a/\\frac{b}{c}", "a/(b/c)"),
        ("{ab}^2", "(ab)²"),
        ("\\sqrt{x}", "√x"),
        ("\\sqrt{x+1}", "√(x + 1)"),
        ("\\sqrt[3]{x}", "∛x"),
        ("\\sqrt{x}y", "(√x)y"),
        ("\\sqrt{x}^2", "(√x)²"),
        ("\\sum_{i=1}^n x_i", "∑ᵢ₌₁ⁿ xᵢ"),
        ("\\frac{1}{n}\\sum_i x_i", "(1/n) ∑ᵢ xᵢ"),
        ("\\int_0^1 f(x)\\,dx", "∫₀¹ f(x) dx"),
        ("\\sin x", "sin x"),
        ("2\\sin(x)", "2 sin(x)"),
        ("\\sin\\frac{x}{2}", "sin(x/2)"),
        ("O(n \\log n)", "O(n log n)"),
        ("\\log_2 n", "log₂ n"),
        ("\\operatorname{softmax}(z)", "softmax(z)"),
        ("x \\text{ if } y", "x if y"),
        ("\\text{loss}_i", "lossᵢ"),
        ("\\mathbf{w}", "w"),
        ("\\mathcal{N}(0, 1)", "𝒩(0, 1)"),
        ("\\mathcal{L}", "ℒ"),
        ("\\hat{y}", "ŷ"),
        ("\\bar x", "x̄"),
        ("P(A \\mid B)", "P(A | B)"),
        ("P(A | B)", "P(A | B)"),
        ("|x|", "|x|"),
        ("\\left(\\frac{a}{b}\\right)^2", "(a/b)²"),
        ("\\{a, b\\}", "{a, b}"),
        ("\\|x\\|_2", "‖x‖₂"),
        ("1, \\ldots, n", "1, …, n"),
        ("95\\%", "95%"),
        ("|-x|", "|−x|"),
        ("\\lVert x - y \\rVert_2^2", "‖x − y‖₂²"),
        ("\\frac{\\partial L}{\\partial w_i}", "∂L/∂wᵢ"),
        ("\\frac{1}{dxy}", "1/(dxy)"),
        ("f\\colon A", "f: A"),
        ("|a - b| - |c|", "|a − b| − |c|"),
        ("\\frac{n(n+1)}{2}", "n(n + 1)/2"),
        ("\\frac{1}{(a+b)}", "1/(a + b)"),
        ("x^{2}y", "x²y"),
        ("f'' + g'^2", "f′′ + g′²"),
        ("a\n= b", "a = b"),
    ],
)
@pytest.mark.parametrize("marks", ["$%$", "\\(%\\)"])
def test_a_formula_in_a_sentence_is_readable(source: str, text: str, marks: str) -> None:
    assert shown(f"so {marks.replace('%', source)} holds") == f"so {text} holds"


@pytest.mark.parametrize(
    "source",
    [
        "x^q",
        "e^{x^2}",
        "2^{n/2}",
        "x_{i,j}",
        "\\lim_{x \\to 0} f",
        "\\begin{pmatrix} a & b \\\\ c & d \\end{pmatrix}",
        "\\unknown{x}",
        "\\binom{n}{k}",
        "a_*b_*c",
        "**a** __b__ ~~c~~ <b> &lt; [d](e) \\oint",
        "x^2^3",
        "\\frac{a}",
        "{a",
        "a}",
        "x^",
        "\\hat{abc}",
    ],
)
def test_a_formula_that_cannot_be_written_stays_as_its_source(source: str) -> None:
    assert shown(f"so ${source}$ holds") == f"so ${source}$ holds"


def test_one_unknown_formula_does_not_stop_the_others() -> None:
    assert shown("$x^2$, $x^q_1$, $\\beta$ and *$a$*") == "x², $x^q_1$, β and a"


def test_formulas_with_double_marks_in_a_sentence() -> None:
    assert shown("so $$x^2$$ holds") == "so x² holds"
    assert shown("so $$ x^2 $$ holds") == "so x² holds"
    assert shown("so \\[x^2\\] holds") == "so x² holds"
    assert shown("so $$\nx^2\n$$ holds") == "so x² holds"


@pytest.mark.parametrize(
    "source", ["+ a", "- a", "*", "1.", "1)", "\\# a", "= ", "a * b * c", "x < y > z", "a_1 | b"]
)
def test_readable_text_is_never_read_as_markdown(source: str) -> None:
    expected = {"- a": "−a", "+ a": "+a", "\\# a": "#a", "a * b * c": "a*b*c", "a_1 | b": "a₁ | b"}
    source = source.strip()
    assert shown(f"${source}$ holds") == f"{expected.get(source, source)} holds"


def test_a_readable_formula_makes_no_link() -> None:
    assert shown("[a]$(x)$ b") == "[a](x) b"


# Lists, quotes, tables and headings


def test_a_formula_in_a_list_does_not_tear_it_apart() -> None:
    markdown = "1. first\n\n   $$\n   x^2\n\n   + 1\n   $$\n\n2. $y_1$\n3. $$x^q$$\n   $z$"
    assert split(markdown) == ["1. first\n\n   x² + 1\n\n2. y₁\n3. \\$\\$x^q\\$\\$\n   z"]


def test_a_formula_in_a_quote_stays_in_it() -> None:
    markdown = "> a\n> $$\n> x^2\n> + 1\n> $$\n> and $a\n> b$ c"
    assert split(markdown) == ["> a\n> x² + 1\n> and ab c"]


def test_a_formula_does_not_reach_out_of_its_list() -> None:
    markdown = "- $$\n  a\n\ntext\n\n$$b$$"
    assert split(markdown) == ["- $$\n  a\n\ntext", Formula("b")]


def test_formulas_in_a_table_keep_its_cells() -> None:
    markdown = "| a | b |\n|---|---|\n| $x^2$ | $\\|x\\|$ |\n| $5 | 6$ |"
    assert split(markdown) == [
        "| a | b |\n|---|---|\n| x² | \\|x\\| |\n| $5 | 6$ |",
    ]


def test_a_formula_in_a_heading_is_readable() -> None:
    assert split("## The $x^2$ term") == ["## The x² term"]


# Hostile text


@pytest.mark.parametrize(
    "text",
    [
        "$" * 100_000,
        "$ " * 50_000,
        "$a " * 30_000,
        "$a$" * 30_000,
        "$$a " * 25_000,
        "$$\n" * 30_000 + "a",
        "$$ a\n" * 20_001,
        "$$ a\n\n" * 20_001,
        "- $$ a\n" * 10_001,
        "$x$\n" * 20_000,
        "\\(" * 50_000,
        "\\[a\n" * 20_000,
        "\\[a " * 20_000,
        "\\" * 100_001,
        "".join("`" * n + "$" for n in range(1, 440)),
        "a <!-- $" * 15_000,
        "a](" * 30_000,
        "a <http:" * 15_000,
        "$" + "{" * 100_000 + "$ a",
        "a $" + "\\sqrt" * 20_000 + "$",
        "a $" + "x^" * 50_000 + "$",
        "a $" + "\\frac{a}{" * 10_000 + "$",
        "> " * 50_000 + "$x$",
        "| $a$ " * 20_000,
        "a $x\n" + "\\$" * 50_000,
    ],
    ids=lambda text: repr(text[:8]),
)
def test_hostile_text_takes_linear_time(text: str) -> None:
    started = time.perf_counter()
    split(text)
    assert time.perf_counter() - started < 5  # quadratic ones take minutes


def test_the_parts_add_up_for_many_formulas() -> None:
    pieces = split("a $x^2$\n\n$$b$$\n\n" * 5_000)
    assert pieces == ["a x²", Formula("b")] * 5_000
