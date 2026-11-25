"""Quote-aware shell tokenizer for the command-approval analyzer.

This is a non-executing, budget-bounded approximation of the POSIX shell
lexer plus the pieces the analyzer needs to see through spelling tricks:

* quoting and backslash escapes are removed so a word reads as the shell
  would spell it (``r\\m`` -> ``rm``, ``r''m`` -> ``rm``);
* ANSI-C ``$'...'`` spans are decoded (hex/octal/unicode escapes);
* ``$IFS`` / ``${IFS...}`` expansions end the current word (word splitting);
* other unquoted parameter expansions are kept as ``$NAME`` placeholders and
  reported, so the analyzer can decide whether they made a word unresolvable;
* ``$(...)``, backticks and ``<(...)``/``>(...)`` are recorded as substitutions
  with their bodies, so the caller can analyze the code they would run;
* heredoc bodies are skipped and recorded, so data lines are never read as
  commands while a shell-fed heredoc stays visible;
* raw newlines inside quotes are recorded as data (they are not command
  boundaries) instead of being mistaken for separators.
"""

from __future__ import annotations

from dataclasses import dataclass

from .parser_budget import BudgetGuard, ParserBudget

_PLACEHOLDER = "\ufffd"

_NAMED_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}
_HEX = frozenset("0123456789abcdefABCDEF")
_OCT = frozenset("01234567")


@dataclass(frozen=True, slots=True)
class Token:
    """One shell word with quoting removed (``text``) and its source (``raw``)."""

    text: str
    raw: str
    start: int
    end: int
    quoted: bool


@dataclass(frozen=True, slots=True)
class Segment:
    """One simple command: its words plus the operator that introduced it."""

    tokens: tuple[Token, ...]
    start: int
    end: int
    operator: str


@dataclass(frozen=True, slots=True)
class Substitution:
    """Code-bearing substitution: ``dollar_paren``, ``backtick`` or ``process_sub``."""

    kind: str
    body: str
    offset: int


@dataclass(frozen=True, slots=True)
class Heredoc:
    """A heredoc body and the segment whose command owns the redirection.

    ``quoted`` is True for a quoted delimiter (``<<'EOF'``, ``<<"EOF"``,
    ``<<\\EOF``): the body is literal text and no expansion runs inside it.
    """

    delimiter: str
    strip_tabs: bool
    quoted: bool
    body: str
    consumer: int


@dataclass(frozen=True, slots=True)
class ScanResult:
    segs: tuple[Segment, ...]
    substitutions: tuple[Substitution, ...]
    heredocs: tuple[Heredoc, ...]
    quoted_newlines: tuple[tuple[int, int], ...]
    ansi_c_spans: tuple[tuple[int, int, str, bool], ...]
    param_expansions: tuple[tuple[str, int, bool], ...]
    ifs_splits: tuple[int, ...]
    unterminated_quote: bool
    unterminated_substitution: bool
    unterminated_heredoc: bool
    token_count: int

    @property
    def segments(self) -> tuple[Segment, ...]:
        return self.segs


def decode_ansi_c(body: str) -> tuple[str, bool]:
    """Decode a ``$'...'`` body the way bash does; return ``(text, had_escape)``."""
    out: list[str] = []
    escaped = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        escaped = True
        nxt = body[i + 1]
        if nxt == "x":
            j = i + 2
            digits = ""
            while j < n and len(digits) < 2 and body[j] in _HEX:
                digits += body[j]
                j += 1
            if digits:
                out.append(chr(int(digits, 16)))
                i = j
                continue
            out.append("\\x")
            i += 2
            continue
        if nxt in _OCT:
            j = i + 1
            digits = ""
            while j < n and len(digits) < 3 and body[j] in _OCT:
                digits += body[j]
                j += 1
            out.append(chr(int(digits, 8) & 0xFF))
            i = j
            continue
        if nxt in ("u", "U"):
            limit = 4 if nxt == "u" else 8
            j = i + 2
            digits = ""
            while j < n and len(digits) < limit and body[j] in _HEX:
                digits += body[j]
                j += 1
            if digits:
                code = int(digits, 16)
                if code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
                    out.append(chr(code))
                    i = j
                    continue
            out.append("\\" + nxt)
            i += 2
            continue
        if nxt == "c" and i + 2 < n:
            out.append(chr(ord(body[i + 2].upper()) & 0x1F))
            i += 3
            continue
        if nxt in _NAMED_ESCAPES:
            out.append(_NAMED_ESCAPES[nxt])
            i += 2
            continue
        # Unknown escape: bash keeps both characters.
        out.append("\\" + nxt)
        i += 2
    return "".join(out), escaped


def _decode_ansi_c_span(
    text: str, quote_index: int, guard: BudgetGuard
) -> tuple[int, str, bool, bool]:
    """Return ``(end, decoded, had_escape, closed)`` for the ``$'`` at *quote_index*."""
    body: list[str] = []
    i = quote_index + 1
    n = len(text)
    closed = False
    while i < n:
        guard.charge()
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            body.append(text[i : i + 2])
            i += 2
            continue
        if ch == "'":
            closed = True
            i += 1
            break
        body.append(ch)
        i += 1
    decoded, escaped = decode_ansi_c("".join(body))
    return (i if closed else n), decoded, escaped, closed


def _find_close_paren(text: str, open_index: int, guard: BudgetGuard) -> int | None:
    """Offset just past the ``)`` matching the ``(`` at *open_index*, or None."""
    depth = 0
    quote: str | None = None
    i = open_index
    n = len(text)
    while i < n:
        guard.charge()
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "`":
            close = _find_backtick_end(text, i, guard)
            i = close if close is not None else n
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _find_backtick_end(text: str, open_index: int, guard: BudgetGuard) -> int | None:
    i = open_index + 1
    n = len(text)
    while i < n:
        guard.charge()
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            return i + 1
        i += 1
    return None


def _find_param_end(text: str, open_brace: int, guard: BudgetGuard) -> int | None:
    depth = 0
    i = open_brace
    n = len(text)
    while i < n:
        guard.charge()
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _is_word_separator(ch: str) -> bool:
    return ch.isspace() or ch in ";|&<>()'\"`\\"


def _brace_transition(text: str, index: int) -> bool:
    """True when the brace at *index* is a shell group opener/closer.

    ``{}`` is the ``find -exec`` placeholder and ``{rm,-rf,/}`` is a brace
    expansion word, so only a brace followed/preceded by whitespace and a real
    group body counts.
    """
    char = text[index]
    prev = text[index - 1] if index > 0 else " "
    nxt = text[index + 1] if index + 1 < len(text) else " "
    prev_ok = prev.isspace() or prev in ";|&("
    if char == "{":
        return prev_ok and nxt.isspace()
    return prev_ok and (nxt.isspace() or nxt in ";|&}" or index + 1 >= len(text))


def _comment_start(text: str, index: int) -> bool:
    if text[index] != "#" or index == 0:
        return index == 0 and text[index] == "#"
    prev = text[index - 1]
    return prev.isspace() or prev in ";|&(\n{}"


def tokenize(text: str, guard: BudgetGuard | None = None) -> ScanResult:
    """Tokenize *text* into segments with a full :class:`ScanResult`."""
    if guard is None:
        guard = BudgetGuard(ParserBudget())
    n = len(text)
    segs: list[Segment] = []
    tokens: list[Token] = []
    substitutions: list[Substitution] = []
    heredocs: list[Heredoc] = []
    quoted_newlines: list[tuple[int, int]] = []
    ansi_spans: list[tuple[int, int, str, bool]] = []
    params: list[tuple[str, int, bool]] = []
    ifs_splits: list[int] = []
    buf: list[str] = []
    tok_start: int | None = None
    tok_quoted = False
    segment_operator = ""
    token_count = 0
    unterminated_quote = False
    unterminated_sub = False
    unterminated_heredoc = False
    pending_heredocs: list[tuple[str, bool, bool]] = []

    def flush(end: int) -> None:
        nonlocal buf, tok_start, tok_quoted, token_count
        if tok_start is None:
            buf = []
            return
        tokens.append(
            Token(
                text="".join(buf),
                raw=text[tok_start:end],
                start=tok_start,
                end=end,
                quoted=tok_quoted,
            )
        )
        token_count += 1
        guard.token()
        buf = []
        tok_start = None
        tok_quoted = False

    def finish(operator: str, at: int) -> None:
        nonlocal tokens, segment_operator
        flush(at)
        if tokens:
            segs.append(Segment(tuple(tokens), tokens[0].start, tokens[-1].end, segment_operator))
        tokens = []
        segment_operator = operator

    def put(value: str, at: int, quoted: bool = False) -> None:
        nonlocal tok_start, tok_quoted
        if tok_start is None:
            tok_start = at
        buf.append(value)
        if quoted:
            tok_quoted = True

    def record_quoted_newlines(inner: str, base: int) -> None:
        for offset, char in enumerate(inner):
            if char in "\r\n":
                quoted_newlines.append((base + offset, base + offset + 1))

    i = 0
    while i < n:
        guard.charge()
        ch = text[i]

        if ch == "\n" or ch == "\r":
            step = 1
            if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                step = 2
            finish("\n", i)
            i += step
            if pending_heredocs:
                consumer = len(segs) - 1
                pos = i
                for delimiter, strip_tabs, quoted_delimiter in pending_heredocs:
                    body_start = pos
                    found = False
                    while pos < n:
                        line_end = text.find("\n", pos)
                        if line_end < 0:
                            line_end = n
                        line = text[pos:line_end]
                        guard.charge_span(line_end - pos + 1)
                        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                            found = True
                            pos = min(line_end + 1, n)
                            break
                        pos = line_end + 1
                    if not found:
                        unterminated_heredoc = True
                    heredocs.append(
                        Heredoc(
                            delimiter,
                            strip_tabs,
                            quoted_delimiter,
                            text[body_start:pos],
                            consumer,
                        )
                    )
                pending_heredocs = []
                i = pos
            continue

        if ch == "\\":
            if i + 1 >= n:
                put("\\", i)
                i += 1
                continue
            nxt = text[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
                continue
            put(nxt, i + 1)
            i += 2
            continue

        if ch == "'":
            end = text.find("'", i + 1)
            if end < 0:
                unterminated_quote = True
                inner = text[i + 1 :]
                guard.charge_span(len(inner))
                record_quoted_newlines(inner, i + 1)
                put(inner, i + 1, quoted=True)
                i = n
                continue
            inner = text[i + 1 : end]
            guard.charge_span(len(inner) + 1)
            record_quoted_newlines(inner, i + 1)
            put(inner, i + 1, quoted=True)
            i = end + 1
            continue

        if ch == '"':
            i += 1
            closed = False
            while i < n:
                guard.charge()
                c = text[i]
                if c == '"':
                    closed = True
                    i += 1
                    break
                if c == "\\":
                    if i + 1 >= n:
                        put("\\", i, quoted=True)
                        i += 1
                        continue
                    nxt = text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                        i += 3
                        continue
                    if nxt in '$`"\\':
                        put(nxt, i + 1, quoted=True)
                        i += 2
                        continue
                    put("\\", i, quoted=True)
                    put(nxt, i + 1, quoted=True)
                    i += 2
                    continue
                if c in "\r\n":
                    quoted_newlines.append((i, i + 1))
                    put(" ", i, quoted=True)
                    i += 1
                    continue
                if c == "`":
                    close = _find_backtick_end(text, i, guard)
                    if close is None:
                        unterminated_sub = True
                        substitutions.append(Substitution("backtick", text[i + 1 :], i))
                        put(_PLACEHOLDER, i, quoted=True)
                        i = n
                        continue
                    substitutions.append(Substitution("backtick", text[i + 1 : close - 1], i))
                    put(_PLACEHOLDER, i, quoted=True)
                    i = close
                    continue
                if c == "$" and i + 1 < n and text[i + 1] == "(":
                    close = _find_close_paren(text, i + 1, guard)
                    if close is None:
                        unterminated_sub = True
                        substitutions.append(Substitution("dollar_paren", text[i + 2 :], i))
                        put(_PLACEHOLDER, i, quoted=True)
                        i = n
                        continue
                    substitutions.append(Substitution("dollar_paren", text[i + 2 : close - 1], i))
                    put(_PLACEHOLDER, i, quoted=True)
                    i = close
                    continue
                if c == "$" and i + 1 < n and text[i + 1] == "{":
                    end = _find_param_end(text, i + 1, guard)
                    if end is None:
                        unterminated_sub = True
                        put(text[i:], i, quoted=True)
                        i = n
                        continue
                    put(text[i:end], i, quoted=True)
                    i = end
                    continue
                put(c, i, quoted=True)
                i += 1
            if not closed:
                unterminated_quote = True
            continue

        if ch == "`":
            close = _find_backtick_end(text, i, guard)
            if close is None:
                unterminated_sub = True
                substitutions.append(Substitution("backtick", text[i + 1 :], i))
                put(_PLACEHOLDER, i)
                i = n
                continue
            substitutions.append(Substitution("backtick", text[i + 1 : close - 1], i))
            put(_PLACEHOLDER, i)
            i = close
            continue

        if ch == "$":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt == "(":
                close = _find_close_paren(text, i + 1, guard)
                if close is None:
                    unterminated_sub = True
                    substitutions.append(Substitution("dollar_paren", text[i + 2 :], i))
                    put(_PLACEHOLDER, i)
                    i = n
                    continue
                substitutions.append(Substitution("dollar_paren", text[i + 2 : close - 1], i))
                put(_PLACEHOLDER, i)
                i = close
                continue
            if nxt == "'":
                end, decoded, escaped, closed = _decode_ansi_c_span(text, i + 1, guard)
                if not closed:
                    unterminated_quote = True
                ansi_spans.append((i, end, decoded, escaped))
                put(decoded, i, quoted=True)
                i = end
                continue
            if nxt == '"':
                # Locale translation string: a double-quoted string with a `$` prefix.
                i += 1
                continue
            if nxt == "{":
                end = _find_param_end(text, i + 1, guard)
                if end is None:
                    unterminated_sub = True
                    put(text[i:], i)
                    i = n
                    continue
                raw = text[i:end]
                name = raw[2:-1].split(":", 1)[0].rstrip("}")
                if name == "IFS":
                    ifs_splits.append(i)
                    flush(i)
                else:
                    attached_before = bool(buf)
                    put(raw, i)
                    attached = attached_before or (end < n and not _is_word_separator(text[end]))
                    params.append((name, i, attached))
                i = end
                continue
            if nxt and (nxt.isalpha() or nxt == "_"):
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] == "_"):
                    j += 1
                name = text[i + 1 : j]
                if name == "IFS":
                    ifs_splits.append(i)
                    flush(i)
                    i = j
                    continue
                attached_before = bool(buf)
                put(text[i:j], i)
                attached = attached_before or (j < n and not _is_word_separator(text[j]))
                params.append((name, i, attached))
                i = j
                continue
            if nxt in "@*":
                put(text[i : i + 2], i)
                params.append((nxt, i, True))
                i += 2
                continue
            if nxt in "#?$!-0123456789":
                put(text[i : i + 2], i)
                i += 2
                continue
            put("$", i)
            i += 1
            continue

        if ch == "<" and text.startswith("<<", i) and not text.startswith("<<<", i):
            flush(i)
            j = i + 2
            strip_tabs = False
            if j < n and text[j] == "-":
                strip_tabs = True
                j += 1
            while j < n and text[j] in " \t":
                j += 1
                guard.charge()
            if j < n and text[j] in "'\"":
                quote = text[j]
                quoted_delimiter = True
                end = text.find(quote, j + 1)
                if end < 0:
                    delimiter = text[j + 1 :]
                    j = n
                else:
                    delimiter = text[j + 1 : end]
                    j = end + 1
                guard.charge_span(j - i)
            else:
                quoted_delimiter = False
                k = j
                while k < n and not (text[k].isspace() or text[k] in ";&|<>()"):
                    k += 1
                delimiter = text[j:k]
                if delimiter.startswith("\\"):
                    quoted_delimiter = True
                    delimiter = delimiter[1:]
                guard.charge_span(k - i)
                j = k
            if delimiter:
                pending_heredocs.append((delimiter, strip_tabs, quoted_delimiter))
                i = j
                continue
            put("<<", i)
            i += 2
            continue

        if ch in "<>" and i + 1 < n and text[i + 1] == "(":
            close = _find_close_paren(text, i + 1, guard)
            if close is None:
                unterminated_sub = True
                substitutions.append(Substitution("process_sub", text[i + 2 :], i))
                put(_PLACEHOLDER, i)
                i = n
                continue
            substitutions.append(Substitution("process_sub", text[i + 2 : close - 1], i))
            put(_PLACEHOLDER, i)
            i = close
            continue

        if ch == ";":
            finish(";", i)
            i += 1
            continue

        if ch == "&":
            if i + 1 < n and text[i + 1] == "&":
                finish("&&", i)
                i += 2
                continue
            if i + 1 < n and text[i + 1] == ">":
                put("&>", i)
                i += 2
                continue
            finish("&", i)
            i += 1
            continue

        if ch == "|":
            if i + 1 < n and text[i + 1] == "|":
                finish("||", i)
                i += 2
                continue
            if i + 1 < n and text[i + 1] == "&":
                finish("|&", i)
                i += 2
                continue
            finish("|", i)
            i += 1
            continue

        if ch == "(":
            finish("(", i)
            i += 1
            continue
        if ch == ")":
            finish(")", i)
            i += 1
            continue
        if ch in "{}" and _brace_transition(text, i):
            finish(ch, i)
            i += 1
            continue

        if ch == "#" and _comment_start(text, i):
            end = text.find("\n", i)
            if end < 0:
                end = n
            guard.charge_span(end - i)
            i = end
            continue

        if ch.isspace():
            flush(i)
            i += 1
            continue

        put(ch, i)
        i += 1

    finish("", n)
    return ScanResult(
        segs=tuple(segs),
        substitutions=tuple(substitutions),
        heredocs=tuple(heredocs),
        quoted_newlines=tuple(quoted_newlines),
        ansi_c_spans=tuple(ansi_spans),
        param_expansions=tuple(params),
        ifs_splits=tuple(ifs_splits),
        unterminated_quote=unterminated_quote,
        unterminated_substitution=unterminated_sub,
        unterminated_heredoc=unterminated_heredoc,
        token_count=token_count,
    )
