"""Validate the single, immutable Lean declaration used by proof search.

This is intentionally a restricted statement envelope, not a Lean parser. Lean
still checks the mathematical syntax and types. Keeping imports and one open
declaration separate prevents an axiom audit from checking a different theorem.
"""

from dataclasses import dataclass
import unicodedata


class StatementValidationError(ValueError):
    """The input is outside the supported single-statement envelope."""


@dataclass(frozen=True)
class LeanStatement:
    source: str
    kind: str
    name: str | None
    reference: str | None
    has_imports: bool
    declaration_start: int
    declaration_end: int


@dataclass(frozen=True)
class _Token:
    value: str
    start: int
    end: int
    kind: str = "symbol"


_DECLARATIONS = {"theorem", "lemma", "example"}
_COMMANDS = {
    "abbrev", "attribute", "axiom", "axioms", "builtin_initialize", "class",
    "constant", "constants", "declare_syntax_cat", "def", "deriving", "elab",
    "elab_rules", "end", "export", "include", "inductive", "initialize",
    "instance", "macro", "macro_rules", "mutual", "namespace", "noncomputable",
    "omit", "opaque", "open", "partial", "private", "protected", "public",
    "run_cmd", "scoped", "section", "set_option", "structure", "syntax",
    "universe", "universes", "unsafe", "variable", "variables",
    "termination_by", "decreasing_by", "where", "import", *_DECLARATIONS,
}
_OPENERS = {"(": ")", "[": "]", "#[": "]", "{": "}", "⦃": "⦄", "⟨": "⟩"}
_CLOSERS = set(_OPENERS.values())


def _identifier_start(char: str) -> bool:
    return char == "_" or char.isalpha() or unicodedata.category(char) == "Nl"


def _identifier_rest(char: str) -> bool:
    return (_identifier_start(char) or char.isdigit() or char in "'′?!"
            or unicodedata.category(char) in {"Mn", "Mc", "No"})


def _tokens(source: str):
    """Lex comments/strings before looking for commands or delimiters."""
    i = 0
    while i < len(source):
        start = i
        if source[i].isspace():
            i += 1
        elif source.startswith("--", i):
            end = source.find("\n", i + 2)
            i = len(source) if end < 0 else end + 1
        elif source.startswith("/-", i):
            depth = 1
            i += 2
            while i < len(source) and depth:
                if source.startswith("/-", i):
                    depth += 1
                    i += 2
                elif source.startswith("-/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth:
                raise StatementValidationError("Unterminated Lean block comment.")
        elif source[i] == '"':
            i += 1
            while i < len(source):
                if source[i] == "\\":
                    i += 2
                elif source[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            else:
                raise StatementValidationError("Unterminated Lean string literal.")
            yield _Token(source[start:i], start, i, "string")
        elif source[i] == "'":
            # A leading apostrophe introduces a character literal; apostrophes
            # within names have already been consumed by the identifier branch.
            i += 1
            if i < len(source) and source[i] == "\\":
                i += 2
                if i <= len(source) and source[i - 1:i] in {"u", "x"}:
                    i += 4 if source[i - 1:i] == "u" else 2
            else:
                i += 1
            if i >= len(source) or source[i] != "'":
                raise StatementValidationError("Unsupported or unterminated Lean character literal.")
            i += 1
            yield _Token(source[start:i], start, i, "string")
        elif source[i] == "«":
            end = source.find("»", i + 1)
            if end < 0:
                raise StatementValidationError("Unterminated quoted Lean identifier.")
            i = end + 1
            yield _Token(source[start:i], start, i, "quoted")
        elif _identifier_start(source[i]):
            i += 1
            while i < len(source) and _identifier_rest(source[i]):
                i += 1
            yield _Token(source[start:i], start, i, "identifier")
        elif source.startswith((":=", "#["), i):
            i += 2
            yield _Token(source[start:i], start, i)
        else:
            i += 1
            yield _Token(source[start:i], start, i)


def _name(tokens, offset):
    """Read an ordinary (possibly Unicode and qualified) declaration name."""
    if offset >= len(tokens) or tokens[offset].kind != "identifier":
        raise StatementValidationError("Use an ordinary Lean identifier for the declaration or module name.")
    start = offset
    parts = [tokens[offset].value]
    offset += 1
    while (offset + 1 < len(tokens) and tokens[offset].value == "."
           and tokens[offset + 1].kind == "identifier"):
        parts.append(tokens[offset + 1].value)
        offset += 2
    return ".".join(parts), start, offset


def looks_like_lean_statement(source: str) -> bool:
    """Routing hint only: malformed Lean should not trigger a paid translation."""
    if not isinstance(source, str):
        return False
    try:
        first = next(_tokens(source), None)
    except StatementValidationError:
        # A comment-shaped input with no terminator is malformed Lean source.
        return source.lstrip().startswith(("/-", "--"))
    return bool(first and first.value in _COMMANDS | {"#"})


def parse_lean_statement(source: str) -> LeanStatement:
    """Accept optional imports and exactly one declaration ending in ``:= by``.

    Comments, string literals, Unicode/qualified names and nested term syntax are
    supported. Additional declarations, command directives and scope changes are
    rejected. This deliberately does not admit a general Lean source file.
    """
    if not isinstance(source, str) or not source.strip():
        raise StatementValidationError("A non-empty Lean statement is required.")
    source = source.strip()
    tokens = list(_tokens(source))
    if not tokens:
        raise StatementValidationError("A Lean theorem, lemma or example is required.")

    offset = 0
    has_imports = False
    while offset < len(tokens) and tokens[offset].value == "import":
        has_imports = True
        offset += 1
        count = 0
        while offset < len(tokens) and tokens[offset].value not in _COMMANDS:
            _, _, offset = _name(tokens, offset)
            count += 1
        if not count:
            raise StatementValidationError("Each import must name at least one Lean module.")

    if offset >= len(tokens) or tokens[offset].value not in _DECLARATIONS:
        raise StatementValidationError("Expected optional imports followed by one theorem, lemma or example.")
    declaration = tokens[offset]
    offset += 1
    name = reference = None
    if declaration.value != "example":
        name, start, offset = _name(tokens, offset)
        reference = source[tokens[start].start:tokens[offset - 1].end]
        if name.startswith("_root_."):
            name = name[len("_root_."):]

    tail = tokens[offset:]
    if len(tail) < 3 or [token.value for token in tail[-2:]] != [":=", "by"]:
        raise StatementValidationError("The selected statement must end with ':= by' and contain no proof body.")

    stack = []
    has_type = False
    for index, token in enumerate(tail):
        value = token.value
        if token.kind in {"string", "quoted"}:
            continue
        if value in _COMMANDS:
            raise StatementValidationError(
                f"Only one open declaration is supported; '{value}' is not allowed inside the statement."
            )
        if value in {"#", "`"}:
            raise StatementValidationError("Lean command directives and syntax quotations are not supported in statements.")
        if value in _OPENERS:
            stack.append(_OPENERS[value])
        elif value in _CLOSERS:
            if not stack or stack.pop() != value:
                raise StatementValidationError("Unbalanced delimiters in the Lean statement.")
        elif not stack:
            if value == ":":
                has_type = True
            elif value == ":=" and index != len(tail) - 2:
                raise StatementValidationError("Only the selected declaration's final ':= by' is allowed at top level.")
            elif value == "by" and index != len(tail) - 1:
                raise StatementValidationError("The statement must not contain a top-level proof body.")
    if stack:
        raise StatementValidationError("Unbalanced delimiters in the Lean statement.")
    if not has_type:
        raise StatementValidationError("The selected declaration must have an explicit result type after ':'.")
    return LeanStatement(source, declaration.value, name, reference, has_imports,
                         declaration.start, declaration.end)
