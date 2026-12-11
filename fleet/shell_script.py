"""A conservative reader for shell scripts, used by the Colab eligibility classifier.

``parse_shell_script(text)`` returns every simple command in a bash, sh or zsh script with
the line it is on: the words of each command and the files it redirects to. The classifier
then applies to each of those commands the same rules it applies to each command of a
``bash -c`` snippet.

It understands the constructs listed under ``_Parser`` and nothing else. Anything else is a
``ScriptSyntaxError`` naming the line, and the classifier refuses the script: a heredoc whose
consumer it cannot read, a process substitution, a parameter expansion holding a command.
That is deliberate. A script is read so that nothing in it runs on Colab unexamined, so the
safe answer to a construct this reader cannot follow is "no".

A heredoc fed to ``cat``, ``echo`` or ``printf`` is data and is not parsed. One fed to an
eligible interpreter (``python3 - <<EOF``, and the same for node, julia and R) is that
interpreter's source. One fed to ``bash``, ``sh`` or ``zsh`` is a shell script and is read
as one. Any other consumer is refused.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re

# Stands for one command substitution inside a word. A script may not contain it.
SUB = "\x01"
MAX_SCRIPT_BYTES = 256 * 1024


class ScriptSyntaxError(ValueError):
    """The reader cannot follow the script. ``line`` is 1-based, ``why`` says what it met."""

    def __init__(self, line: int, why: str) -> None:
        super().__init__(f"line {line}: {why}")
        self.line = line
        self.why = why


@dataclass
class SimpleCommand:
    line: int
    words: list[str]
    redirects: list[str] = field(default_factory=list)
    # True when the command is inside a branch, loop, function, subshell, pipeline or after
    # ``&&`` / ``||``. An assignment there does not settle a command name.
    conditional: bool = False
    # ``(language, source)`` for a heredoc fed to an interpreter. Empty for a data heredoc.
    inputs: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class ParsedScript:
    commands: list[SimpleCommand] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    # (line, inner text) of every command substitution. A word holding one carries
    # ``SUB`` followed by its index here, so the caller can read what the substitution runs.
    subs: list[tuple[int, str]] = field(default_factory=list)
    # For each substitution, the commands it is made of (same index as ``subs``).
    sub_cmds: dict[int, list[SimpleCommand]] = field(default_factory=dict)


@dataclass
class _Tok:
    kind: str  # "word" | "op" | "io" (a file-descriptor number before a redirection)
    text: str
    line: int
    adj: bool  # nothing separates this token from the one before it


_WORD_DELIM = " \t\r\n;&|<>"
_FILE_REDIRECTS = frozenset({"<", ">", ">>", "<>", ">|", "&>", "&>>"})
_ALL_REDIRECTS = _FILE_REDIRECTS | {"<&", ">&", ">>&", "<<<", "<<", "<<-"}
# A heredoc's body is data for these, source for an interpreter, and a shell script for a shell.
_HEREDOC_DATA = frozenset({"cat", "echo", "printf"})
_HEREDOC_SHELLS = frozenset({"bash", "sh", "zsh"})
_HEREDOC_PY = re.compile(r"^python3?(?:\.\d+)?$")
_HEREDOC_LANG = {"node": "node", "julia": "julia", "R": "r", "Rscript": "r"}
_SEPARATORS = frozenset({"\n", ";", "&"})
_CASE_ENDS = frozenset({";;", ";&", ";;&"})
_CLOSING_WORDS = frozenset({"then", "else", "elif", "fi", "do", "done", "esac", "in"})
_ARRAY_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=$")
_ANSI_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v",
    "e": "\x1b", "E": "\x1b", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


def _is_delim(ch: str) -> bool:
    return ch == "" or ch in _WORD_DELIM


class _Lexer:
    def __init__(self, src: str, line0: int, subs: list[tuple[int, str]]) -> None:
        self.src = src
        self.n = len(src)
        self.i = 0
        self.line = line0
        self.toks: list[_Tok] = []
        self.subs: list[tuple[int, str]] = subs  # (line, inner text) of every command substitution
        self.buf: list[str] = []
        self.buf_line = line0
        self.open = False  # a word has started, even an empty one ("")
        self.quoted = False  # part of it came from quotes
        self.buf_start = 0
        self.tok_end = 0  # where the last token ended
        self.pending: list[tuple[str, bool, int]] = []  # (delimiter, strip tabs, line)
        self.heredocs: list[str] = []  # bodies, in the order the operators appeared

    # --- emitting ---
    def _flush(self) -> None:
        if self.buf or self.open:
            adj = bool(self.toks) and self.buf_start == self.tok_end
            self.toks.append(_Tok("word", "".join(self.buf), self.buf_line, adj))
            self.tok_end = self.i
        self.buf = []
        self.open = False
        self.quoted = False

    def _mark(self, inner: str) -> None:
        """A command substitution inside a word: a marker naming its entry in ``subs``."""
        self._add(SUB + str(len(self.subs)))
        self.subs.append((self.line, inner))

    def _emit(self, kind: str, text: str, start: int) -> None:
        self.toks.append(_Tok(kind, text, self.line, bool(self.toks) and start == self.tok_end))
        self.tok_end = self.i

    def _add(self, text: str) -> None:
        if not self.open:
            self.open = True
            self.buf_line = self.line
        self.buf.append(text)

    # --- regions that become part of a word; each leaves self.i just past the region ---
    def _single_quoted(self) -> None:
        self.quoted = True
        end = self.src.find("'", self.i + 1)
        if end < 0:
            raise ScriptSyntaxError(self.line, "unterminated single quote")
        text = self.src[self.i + 1 : end]
        self.line += text.count("\n")
        self._add(text)
        self.i = end + 1

    def _double_quoted(self) -> None:
        self.quoted = True
        self.i += 1
        while True:
            if self.i >= self.n:
                raise ScriptSyntaxError(self.line, "unterminated double quote")
            ch = self.src[self.i]
            nxt = self.src[self.i + 1 : self.i + 2]
            if ch == "\\" and nxt and nxt in '$`"\\\n':
                if nxt == "\n":
                    self.line += 1
                else:
                    self._add(nxt)
                self.i += 2
            elif ch == '"':
                self.i += 1
                return
            elif ch == "`":
                self._backquote()
            elif ch == "$" and nxt == "(":
                self._substitution()
            elif ch == "$" and nxt == "{":
                self._parameter()
            else:
                if ch == "\n":
                    self.line += 1
                self._add(ch)
                self.i += 1

    def _match_paren(self, start: int, depth: int) -> int:
        """Index of the ``)`` that brings ``depth`` to zero, counting parentheses outside quotes
        (and skipping nested substitutions), or -1."""
        i = start
        sq = dq = False
        while i < self.n:
            ch = self.src[i]
            if sq:
                if ch == "'":
                    sq = False
            elif ch == "\\":
                i += 2
                continue
            elif dq:
                if ch == '"':
                    dq = False
                elif ch in "$`":
                    i = self._skip_expansion(i)
                    continue
            elif ch == "'":
                sq = True
            elif ch == '"':
                dq = True
            elif ch in "$`":
                i = self._skip_expansion(i)
                continue
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        return -1

    def _substitution(self) -> None:
        """``$(...)``, or ``$((...))`` when no space follows. A command's text is kept to be
        read later; arithmetic may not hold a command."""
        src = self.src
        arithmetic = src[self.i + 1 : self.i + 3] == "((" and src[self.i + 2 : self.i + 3] not in ("", " ", "\t")
        start = self.i + 3 if arithmetic else self.i + 2
        close = self._match_paren(start, 2 if arithmetic else 1)
        if close < 0:
            raise ScriptSyntaxError(self.line, "unterminated $(" + ("((...))" if arithmetic else "(...)"))
        inner = src[start:close]
        if arithmetic:
            if "$(" in inner or "`" in inner:
                raise ScriptSyntaxError(self.line, "arithmetic holding a command")
        else:
            self._mark(inner)
        self.i = close + 1

    def _skip_expansion(self, i: int) -> int:
        """Index just past a ``$(...)``, backtick or ``${...}`` that starts at ``i``, or ``i + 1``
        for a bare ``$``. Used inside a substitution, whose whole text is read again later."""
        nxt = self.src[i + 1 : i + 2]
        if self.src[i] == "`":
            j = i + 1
            while j < self.n and self.src[j] != "`":
                j += 2 if self.src[j] == "\\" else 1
            if j >= self.n:
                raise ScriptSyntaxError(self.line, "unterminated backquote")
            return j + 1
        if nxt == "(":
            close = self._match_paren(i + 2, 1)
            if close < 0:
                raise ScriptSyntaxError(self.line, "unterminated command substitution")
            return close + 1
        if nxt == "{":
            return self._brace_end(i + 1)
        return i + 1

    def _brace_end(self, open_idx: int) -> int:
        """Index just past the ``}`` closing the ``{`` at ``open_idx``. Braces between quotes
        do not count."""
        depth = 0
        i = open_idx
        quote = ""
        while i < self.n:
            ch = self.src[i]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in "'\"":
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise ScriptSyntaxError(self.line, "unterminated parameter expansion")

    def _parameter(self) -> None:
        """``${...}``: kept as text. It may not hold a command or a subexpression."""
        end = self._brace_end(self.i + 1)
        text = self.src[self.i : end]
        if "$(" in text or "`" in text:
            raise ScriptSyntaxError(self.line, "parameter expansion holding a command")
        if "(" in text:
            raise ScriptSyntaxError(self.line, "parameter expansion holding a subexpression")
        self._add(text)
        self.i = end

    def _ansi_c(self) -> None:
        self.quoted = True
        end = self.i + 2
        while end < self.n and self.src[end] != "'":
            end += 2 if self.src[end] == "\\" else 1
        if end >= self.n:
            raise ScriptSyntaxError(self.line, "unterminated $'...' string")
        raw = self.src[self.i + 2 : end]
        out: list[str] = []
        j = 0
        while j < len(raw):
            ch = raw[j]
            if ch != "\\" or j + 1 >= len(raw):
                out.append(ch)
                j += 1
                continue
            nxt = raw[j + 1]
            if nxt == "x":
                m = re.match(r"[0-9A-Fa-f]{1,2}", raw[j + 2 :])
                out.append(chr(int(m.group(0), 16)) if m else "x")
                j += 2 + (len(m.group(0)) if m else 0)
            elif nxt in "01234567":
                m = re.match(r"[0-7]{1,3}", raw[j + 1 :])
                out.append(chr(int(m.group(0), 8)))
                j += 1 + len(m.group(0))
            else:
                out.append(_ANSI_ESCAPES.get(nxt, "\\" + nxt))
                j += 2
        self._add("".join(out))
        self.i = end + 1

    def _backquote(self) -> None:
        j = self.i + 1
        start_line = self.line
        while j < self.n and self.src[j] != "`":
            if self.src[j] == "\n":
                self.line += 1
            j += 2 if self.src[j] == "\\" else 1
        if j >= self.n:
            raise ScriptSyntaxError(start_line, "unterminated backquote")
        self._mark(self.src[self.i + 1 : j])
        self.i = j + 1

    def _heredoc_delimiter(self) -> tuple[str, bool]:
        """The word after ``<<`` or ``<<-``, and whether quotes make it literal."""
        src, n = self.src, self.n
        while self.i < n and src[self.i] in " \t":
            self.i += 1
        if self.i >= n or src[self.i] == "\n":
            raise ScriptSyntaxError(self.line, "heredoc (<<) has no delimiter")
        quoted = False
        if src[self.i] in "'\"":
            quote = src[self.i]
            end = src.find(quote, self.i + 1)
            if end < 0:
                raise ScriptSyntaxError(self.line, "unterminated heredoc delimiter")
            word = src[self.i + 1 : end]
            self.i = end + 1
            quoted = True
        else:
            start = self.i
            if src[self.i] == "\\":
                quoted = True
                self.i += 1
                start = self.i
            while self.i < n and not _is_delim(src[self.i]):
                self.i += 1
            word = src[start : self.i]
        if not word:
            raise ScriptSyntaxError(self.line, "heredoc (<<) has no delimiter")
        return word, quoted

    def _read_heredoc_body(self, delim: str, strip_tabs: bool, start_line: int) -> str:
        """Lines after the command, up to but not including a line that is ``delim``."""
        src, n = self.src, self.n
        chunks: list[str] = []
        while self.i < n:
            end = src.find("\n", self.i)
            if end < 0:
                raw = src[self.i :]
                self.i = n
                newline = False
            else:
                raw = src[self.i : end]
                self.i = end + 1
                self.line += 1
                newline = True
            check = raw.lstrip("\t") if strip_tabs else raw
            if check == delim:
                return "".join(chunks)
            chunks.append(raw + ("\n" if newline else ""))
        raise ScriptSyntaxError(start_line, "unterminated heredoc")

    def _read_pending_heredocs(self) -> None:
        for delim, strip_tabs, start_line in self.pending:
            self.heredocs.append(self._read_heredoc_body(delim, strip_tabs, start_line))
        self.pending.clear()

    def _redirect(self, start: int) -> None:
        """Read the redirection operator at ``self.i`` (``<`` or ``>``)."""
        self._flush()
        src = self.src
        ch = src[self.i]
        nxt = src[self.i + 1 : self.i + 2]
        if ch == "<" and nxt == "<":
            if src[self.i + 2 : self.i + 3] == "<":
                op, size = "<<<", 3
                self.i += size
                self._emit("op", op, start)
                return
            strip_tabs = src[self.i + 2 : self.i + 3] == "-"
            self.i += 3 if strip_tabs else 2
            delim, _quoted = self._heredoc_delimiter()
            self.pending.append((delim, strip_tabs, self.line))
            self._emit("op", "<<-" if strip_tabs else "<<", start)
            self._emit("word", delim, self.line)
            return
        elif nxt == "(":
            raise ScriptSyntaxError(self.line, f"process substitution ({ch}(...))")
        elif ch == "<" and nxt == "&":
            op, size = "<&", 2
        elif ch == "<" and nxt == ">":
            op, size = "<>", 2
        elif ch == ">" and nxt == ">":
            op, size = (">>&", 3) if src[self.i + 2 : self.i + 3] == "&" else (">>", 2)
        elif ch == ">" and nxt == "&":
            op, size = ">&", 2
        elif ch == ">" and nxt == "|":
            op, size = ">|", 2
        else:
            op, size = ch, 1
        self.i += size
        self._emit("op", op, start)

    # --- the loop ---
    def lex(self) -> None:
        src, n = self.src, self.n
        while self.i < n:
            start = self.i
            ch = src[self.i]
            if ch == "\\" and src[self.i + 1 : self.i + 2] == "\n":
                self._flush()
                self.i += 2
                self.line += 1
                continue
            if ch in " \t\r":
                self._flush()
                self.i += 1
                continue
            if ch == "\n":
                self._flush()
                self.i += 1
                self._emit("op", "\n", start)
                self.line += 1
                if self.pending:
                    self._read_pending_heredocs()
                continue
            if ch == "#" and not self.buf and not self.open:
                while self.i < n and src[self.i] != "\n":
                    self.i += 1
                continue
            self.buf_start = start
            fresh = not self.buf and not self.open
            if ch == "'":
                self._single_quoted()
            elif ch == '"':
                self._double_quoted()
            elif ch == "$" and src[self.i + 1 : self.i + 2] == "(":
                self._substitution()
            elif ch == "$" and src[self.i + 1 : self.i + 2] == "{":
                self._parameter()
            elif ch == "$" and src[self.i + 1 : self.i + 2] == "'":
                self._ansi_c()
            elif ch == "`":
                self._backquote()
            elif ch in "<>":
                digits = "".join(self.buf)
                if digits.isdigit() and not self.quoted:
                    # 2>err: the number is the file descriptor, not a word ("2">err is a word)
                    self.buf = []
                    self.open = False
                    self._emit("io", digits, start)
                self._redirect(start)
            elif ch == ";":
                self._flush()
                three, two = src[self.i : self.i + 3], src[self.i : self.i + 2]
                op = ";;&" if three == ";;&" else (";;" if two == ";;" else (";&" if two == ";&" else ";"))
                self.i += len(op)
                self._emit("op", op, start)
            elif ch == "&":
                self._flush()
                two, three = src[self.i : self.i + 2], src[self.i : self.i + 3]
                if three == "&>>":
                    op, size = "&>>", 3
                elif two == "&&":
                    op, size = "&&", 2
                elif two == "&>":
                    op, size = "&>", 2
                else:
                    op, size = "&", 1
                self.i += size
                self._emit("op", op, start)
            elif ch == "|":
                self._flush()
                two = src[self.i : self.i + 2]
                op = "||" if two == "||" else ("|&" if two == "|&" else "|")
                self.i += len(op)
                self._emit("op", op, start)
            elif ch in "()":
                self._flush()
                self.i += 1
                self._emit("op", ch, start)
            elif ch == "{":
                if _is_delim(src[self.i + 1 : self.i + 2]):
                    self._flush()
                    self.i += 1
                    self._emit("op", "{", start)
                else:
                    self._add(ch)
                    self.i += 1
            elif ch == "}" and fresh:
                self.i += 1
                self._emit("op", "}", start)
            elif ch == "[" and fresh and src[self.i + 1 : self.i + 2] == "[" and _is_delim(src[self.i + 2 : self.i + 3]):
                self.i += 2
                self._emit("op", "[[", start)
            elif ch == "]" and fresh and src[self.i + 1 : self.i + 2] == "]" and _is_delim(src[self.i + 2 : self.i + 3]):
                self.i += 2
                self._emit("op", "]]", start)
            else:
                self._add(ch)
                self.i += 1
        self._flush()
        if self.pending:
            self._read_pending_heredocs()


class _Parser:
    """Reads the commands of one token list.

    Understood: simple commands with their assignments, array assignments and redirections;
    ``&&``, ``||``, pipes, ``;``, ``&`` and newlines; ``if`` / ``elif`` / ``else``, ``for``
    (including the C-style form), ``while``, ``until``, ``case``, brace groups, subshells,
    ``[[ ]]``, ``(( ))``, function definitions, ``!`` and ``time``; here-strings.

    Reserved words count only where a command starts, so ``echo done`` is one command.
    """

    def __init__(self, toks: list[_Tok], heredocs: list[str] | None = None) -> None:
        self.t = toks
        self.i = 0
        self.commands: list[SimpleCommand] = []
        self.functions: list[str] = []
        self.heredoc_bodies = list(heredocs or [])
        self._heredoc_here: list[str] = []
        self._accepting_heredoc = False
        # False inside a branch, loop, function, subshell, pipeline or after && / ||.
        self.persist = True

    def peek(self, k: int = 0) -> _Tok | None:
        j = self.i + k
        return self.t[j] if j < len(self.t) else None

    def next(self) -> _Tok | None:
        tok = self.peek()
        if tok is not None:
            self.i += 1
        return tok

    def at_op(self, *texts: str) -> bool:
        tok = self.peek()
        return tok is not None and tok.kind == "op" and tok.text in texts

    def at_word(self, *texts: str) -> bool:
        tok = self.peek()
        return tok is not None and tok.kind == "word" and tok.text in texts

    def skip_newlines(self) -> None:
        while self.at_op("\n"):
            self.next()

    def _expect(self, text: str) -> None:
        """Consume the keyword or operator ``text``, or say what was found in its place."""
        if not (self.at_op(text) or self.at_word(text)):
            tok = self.peek()
            if tok is None:
                raise ScriptSyntaxError(self.t[-1].line if self.t else 0, f"'{text}' is missing: the script ends first")
            raise ScriptSyntaxError(tok.line, f"expected '{text}' and found '{tok.text}'")
        self.next()

    def _scoped(self, persist: bool, fn) -> None:
        old = self.persist
        self.persist = persist
        try:
            fn()
        finally:
            self.persist = old

    def _redirect(self, line: int, out: list[str]) -> None:
        """Consume one redirection, from its operator. ``out`` takes each file it names."""
        opn = self.next().text  # type: ignore[union-attr]
        target = self.peek()
        if target is None or target.kind == "op":
            raise ScriptSyntaxError(line, f"redirection '{opn}' names no target")
        self.next()
        if opn in ("<<", "<<-"):
            if not self._accepting_heredoc or not self.heredoc_bodies:
                raise ScriptSyntaxError(line, "heredoc (<<): what follows it cannot be read as commands")
            self._heredoc_here.append(self.heredoc_bodies.pop(0))
            return
        if opn in _FILE_REDIRECTS:
            out.append(target.text)

    # --- grammar ---
    def parse(self) -> None:
        self.parse_list(frozenset())
        tok = self.peek()
        if tok is not None:
            raise ScriptSyntaxError(tok.line, f"unexpected '{tok.text}'")

    def parse_list(self, stop: frozenset[str]) -> None:
        """Commands until a token in ``stop`` (left unread) or the end."""
        while True:
            self.skip_newlines()
            tok = self.peek()
            if tok is None or tok.text in stop:
                return
            if tok.kind == "op" and tok.text in _SEPARATORS | _CASE_ENDS:
                self.next()
                continue
            if (tok.kind == "op" and tok.text in (")", "}", "]]")) or tok.text in _CLOSING_WORDS:
                raise ScriptSyntaxError(tok.line, f"unexpected '{tok.text}'")
            self.parse_and_or()
            tok = self.peek()
            if tok is None or tok.text in stop:
                return
            if tok.kind == "op" and tok.text in _SEPARATORS | _CASE_ENDS:
                self.next()
                continue
            raise ScriptSyntaxError(tok.line, f"expected ';' or a newline and found '{tok.text}'")

    def parse_and_or(self) -> None:
        self.parse_pipeline()
        while self.at_op("&&", "||"):
            self.next()
            self.skip_newlines()
            self._scoped(False, self.parse_pipeline)

    def parse_pipeline(self) -> None:
        before = len(self.commands)
        self.parse_term()
        if not self.at_op("|", "|&"):
            return
        for cmd in self.commands[before:]:
            cmd.conditional = True
        while self.at_op("|", "|&"):
            self.next()
            self.skip_newlines()
            self._scoped(False, self.parse_term)

    def parse_term(self) -> None:
        """One command with the ``!`` or ``time`` before it and the redirections after it."""
        tok = self.peek()
        line = tok.line if tok else 0
        while self.at_word("!", "time", "-p"):
            self.next()
        self.parse_command()
        redirects: list[str] = []
        while True:
            tok = self.peek()
            if tok is not None and tok.kind == "io":
                self.next()
            elif tok is None or tok.kind != "op" or tok.text not in _ALL_REDIRECTS:
                break
            self._redirect(line, redirects)
        if redirects:
            self.commands.append(SimpleCommand(line, [], redirects))

    def _at_arithmetic(self) -> bool:
        nxt = self.peek(1)
        return self.at_op("(") and nxt is not None and nxt.kind == "op" and nxt.text == "(" and nxt.adj

    def parse_arithmetic(self) -> None:
        """``(( ... ))``. Its substitutions were read in the lexer; nothing else in it is a command."""
        self.next()
        self.next()
        depth = 2
        while True:
            tok = self.next()
            if tok is None:
                raise ScriptSyntaxError(self.t[-1].line, "unterminated (( ))")
            if tok.kind == "op" and tok.text == "(":
                depth += 1
            elif tok.kind == "op" and tok.text == ")":
                depth -= 1
                if depth == 0:
                    return

    def parse_command(self) -> None:
        tok = self.peek()
        if tok is None:
            raise ScriptSyntaxError(self.t[-1].line if self.t else 0, "a command is missing")
        if tok.kind == "op":
            if tok.text == "(":
                if self._at_arithmetic():
                    self.parse_arithmetic()
                    return
                self.next()
                self._scoped(False, lambda: self.parse_list(frozenset({")"})))
                self._expect(")")
                return
            if tok.text == "{":
                self.next()
                self.parse_list(frozenset({"}"}))
                self._expect("}")
                return
            if tok.text == "[[":
                self.next()
                depth = 1
                while depth:
                    inner = self.next()
                    if inner is None:
                        raise ScriptSyntaxError(tok.line, "unterminated [[ ... ]]")
                    if inner.kind == "op" and inner.text == "[[":
                        depth += 1
                    elif inner.kind == "op" and inner.text == "]]":
                        depth -= 1
                return
            raise ScriptSyntaxError(tok.line, f"unexpected '{tok.text}'")
        word = tok.text
        if word == "if":
            self.parse_if()
        elif word == "for":
            self.parse_for()
        elif word in ("while", "until"):
            self.next()
            self._scoped(False, lambda: self.parse_list(frozenset({"do"})))
            self._expect("do")
            self._scoped(False, lambda: self.parse_list(frozenset({"done"})))
            self._expect("done")
        elif word == "case":
            self.parse_case()
        elif word == "function":
            self.next()
            if not (self.peek() is not None and self.peek().kind == "word"):
                raise ScriptSyntaxError(tok.line, "function without a name")
            self.functions.append(self.next().text)  # type: ignore[union-attr]
            if self.at_op("("):
                self.next()
                self._expect(")")
            self._scoped(False, self.parse_command)
        elif word in ("select", "coproc"):
            raise ScriptSyntaxError(tok.line, f"'{word}': what follows it cannot be read as commands")
        elif word in _CLOSING_WORDS:
            raise ScriptSyntaxError(tok.line, f"unexpected '{word}'")
        else:
            nxt, third = self.peek(1), self.peek(2)
            is_function = (
                nxt is not None and nxt.kind == "op" and nxt.text == "("
                and third is not None and third.kind == "op" and third.text == ")"
            )
            if is_function:
                self.functions.append(word)
                self.next()
                self.next()
                self.next()
                self._scoped(False, self.parse_command)
                return
            self.parse_simple()

    def parse_if(self) -> None:
        self.next()
        self._scoped(False, lambda: self.parse_list(frozenset({"then"})))
        self._expect("then")
        while True:
            self._scoped(False, lambda: self.parse_list(frozenset({"elif", "else", "fi"})))
            tok = self.next()
            if tok is None:
                raise ScriptSyntaxError(self.t[-1].line, "'fi' is missing: the script ends first")
            if tok.text == "fi":
                return
            if tok.text != "elif":
                self._scoped(False, lambda: self.parse_list(frozenset({"fi"})))
                self._expect("fi")
                return
            self._scoped(False, lambda: self.parse_list(frozenset({"then"})))
            self._expect("then")

    def parse_for(self) -> None:
        self.next()
        while self.peek() is not None and self.peek().kind == "word" and self.peek().text not in ("in", "do"):
            self.next()
        if self._at_arithmetic():
            self.parse_arithmetic()
        elif self.at_word("in"):
            self.next()
            while self.peek() is not None and not (
                self.at_op("\n", ";", "&") or self.at_word("do")
            ):
                self.next()
        while self.at_op("\n", ";", "&"):
            self.next()
        self._expect("do")
        self._scoped(False, lambda: self.parse_list(frozenset({"done"})))
        self._expect("done")

    def parse_case(self) -> None:
        line = self.next().line  # type: ignore[union-attr]
        tok = self.next()
        if tok is None or tok.kind != "word":
            raise ScriptSyntaxError(line, "case without a word")
        self._expect("in")
        self.skip_newlines()
        while True:
            tok = self.peek()
            if tok is None:
                raise ScriptSyntaxError(line, "unterminated case: 'esac' is missing")
            if self.at_word("esac"):
                self.next()
                return
            if self.at_op("("):
                self.next()
            while not self.at_op(")"):
                tok = self.next()
                if tok is None or (tok.kind == "word" and tok.text == "esac"):
                    raise ScriptSyntaxError(line, "a case pattern is missing its ')'")
            self.next()
            self.skip_newlines()
            self._scoped(False, lambda: self.parse_list(_CASE_ENDS | {"esac"}))
            if self.at_op(*_CASE_ENDS):
                self.next()
            self.skip_newlines()

    def _command_name(self, words: list[str]) -> str:
        """The program a simple command runs, skipping assignments and ``command``."""
        for word in words:
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", word):
                continue
            base = word.rsplit("/", 1)[-1]
            if base in ("command", "builtin"):
                continue
            return base
        return ""

    def _heredoc_kind(self, words: list[str]) -> str | None:
        """``''`` when the body is data, a language name, ``shell``, or None to refuse."""
        name = self._command_name(words)
        if name in _HEREDOC_DATA:
            return ""
        if name in _HEREDOC_SHELLS:
            return "shell"
        if _HEREDOC_PY.match(name):
            return "python"
        return _HEREDOC_LANG.get(name)

    def _finish_simple(self, line: int, words: list[str], redirects: list[str]) -> None:
        bodies = self._heredoc_here
        self._heredoc_here = []
        persists = self.persist
        if not bodies:
            if words or redirects:
                self.commands.append(SimpleCommand(line, words, redirects, conditional=not persists))
            return
        kind = self._heredoc_kind(words)
        if kind is None:
            raise ScriptSyntaxError(line, "heredoc (<<): what follows it cannot be read as commands")
        if kind == "shell":
            for body in bodies:
                inner = parse_shell_script(body, line0=line)
                for cmd in inner.commands:
                    if not persists:
                        cmd.conditional = True
                    self.commands.append(cmd)
                self.functions.extend(inner.functions)
            if redirects:
                self.commands.append(SimpleCommand(line, [], redirects, conditional=not persists))
            return
        inputs = [] if kind == "" else [(kind, body) for body in bodies]
        self.commands.append(SimpleCommand(
            line, words, redirects, conditional=not persists, inputs=inputs,
        ))

    def parse_simple(self) -> None:
        words: list[str] = []
        redirects: list[str] = []
        line = self.peek().line  # type: ignore[union-attr]
        self._heredoc_here = []
        self._accepting_heredoc = True
        try:
            self._parse_simple_words(words, redirects, line)
        finally:
            self._accepting_heredoc = False
        self._finish_simple(line, words, redirects)

    def _parse_simple_words(self, words: list[str], redirects: list[str], line: int) -> None:
        while True:
            tok = self.peek()
            if tok is None:
                break
            if tok.kind == "io":
                self.next()
                self._redirect(line, redirects)
                continue
            if tok.kind == "op":
                if tok.text in _ALL_REDIRECTS:
                    self._redirect(line, redirects)
                    continue
                break
            self.next()
            words.append(tok.text)
            # name=(a b) and name+=(c): one assignment, not a subshell
            if _ARRAY_ASSIGN.match(tok.text) and self.at_op("(") and self.peek() is not None and self.peek().adj:
                depth = 0
                while True:
                    inner = self.next()
                    if inner is None:
                        raise ScriptSyntaxError(line, "unterminated array assignment")
                    if inner.kind == "op" and inner.text == "(":
                        depth += 1
                    elif inner.kind == "op" and inner.text == ")":
                        depth -= 1
                        if depth == 0:
                            break


def parse_shell_script(text: str, *, name: str = "script", line0: int = 1) -> ParsedScript:
    """Every simple command of ``text`` (a shell script or a ``bash -c`` snippet).

    Raises ``ScriptSyntaxError`` for anything the reader cannot follow, so that the caller
    refuses the script rather than run an unread part of it.
    """
    if len(text.encode("utf-8", errors="replace")) > MAX_SCRIPT_BYTES:
        raise ScriptSyntaxError(0, f"{name} is larger than {MAX_SCRIPT_BYTES // 1024} KB")
    if SUB in text or "\x00" in text:
        raise ScriptSyntaxError(0, f"{name} holds a control character")
    out = ParsedScript()
    # Each command substitution is read as a script of its own, from the line it starts on.
    queue: list[tuple[int, str, int | None]] = [(line0, text, None)]
    while queue:
        start_line, chunk, sub_idx = queue.pop(0)
        before = len(out.subs)
        lexer = _Lexer(chunk, start_line, out.subs)
        lexer.lex()
        parser = _Parser(lexer.toks, lexer.heredocs)
        parser.parse()
        out.commands.extend(parser.commands)
        out.functions.extend(parser.functions)
        if sub_idx is not None:
            out.sub_cmds[sub_idx] = list(parser.commands)
        for i in range(before, len(out.subs)):
            queue.append((out.subs[i][0], out.subs[i][1], i))
    out.commands.sort(key=lambda c: c.line)
    return out
