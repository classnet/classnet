"""classnet v0.1 —— 缩进感知的词法分析器。

设计要点：
  * 缩进必须是 4 空格的整数倍；出现 Tab 直接报错（不做自动转换）。
  * 括号内部换行被忽略，因此多行表达式不需要反斜杠。
  * 字符串中的 `{expr}` 由语法分析阶段处理插值，这里只负责解码转义。
"""

from dataclasses import dataclass

KEYWORDS = {
    'fun', 'class', 'actor', 'trait', 'data', 'sealed', 'enum', 'type', 'node',
    'let', 'var', 'const', 'pub', 'impl', 'delegate', 'remote',
    'if', 'elif', 'else', 'for', 'in', 'while', 'match', 'case',
    'return', 'break', 'continue',
    'spawn', 'send', 'ask', 'await', 'select', 'after', 'on', 'supervise', 'serve',
    'import', 'from', 'as', 'self', 'new', 'init',
    'not', 'and', 'or', 'is', 'true', 'false', 'None', 'none', 'panic', 'dyn',
}

OPERATORS = [
    '..<', '..=', '->', '=>', '??', '?.', '==', '!=', '<=', '>=',
    '+=', '-=', '*=', '/=', '**', '..',
    '=', '+', '-', '*', '/', '%', '<', '>', '?', ':',
    '.', ',', '(', ')', '[', ']', '{', '}', '@', '|',
]


@dataclass
class Token:
    kind: str
    value: object
    line: int
    col: int = 1
    end_col: int = 1

    def __repr__(self):
        return f'Token({self.kind},{self.value!r},L{self.line}:{self.col})'


class LexError(Exception):
    def __init__(self, message, line, filename='<source>'):
        super().__init__(message)
        self.message = message
        self.line = line
        self.filename = filename

    def render(self):
        return f'{self.filename}:{self.line}: 词法错误: {self.message}'


class Lexer:
    def __init__(self, source, filename='<source>'):
        self.src = source.replace('\r\n', '\n').replace('\r', '\n')
        self.filename = filename

    # ------------------------------------------------------------------
    def error(self, msg, line):
        raise LexError(msg, line, self.filename)

    def tokenize(self):
        src = self.src
        n = len(src)
        tokens = []
        indent_stack = [0]
        depth = 0
        i = 0
        line = 1
        line_start = True

        # 行首偏移表，用于把字符下标换算成 1 起始的列号（诊断需要精确到字符）
        starts = [0]
        for k in range(n):
            if src[k] == '\n':
                starts.append(k + 1)

        def col_of(idx):
            lo, hi = 0, len(starts) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if starts[mid] <= idx:
                    lo = mid
                else:
                    hi = mid - 1
            return idx - starts[lo] + 1

        def emit(kind, value, start, end, ln):
            tokens.append(Token(kind, value, ln, col_of(start), col_of(end)))

        while i < n:
            if line_start and depth == 0:
                i, line = self._handle_indent(i, line, tokens, indent_stack, col_of)
                if i >= n:
                    break
                line_start = False
                continue

            c = src[i]

            if c == '\n':
                if depth == 0:
                    if not tokens or tokens[-1].kind not in ('NEWLINE', 'INDENT', 'DEDENT'):
                        emit('NEWLINE', None, i, i, line)
                    line_start = True
                line += 1
                i += 1
                continue

            if c in ' \t':
                i += 1
                continue

            if c == '#':
                while i < n and src[i] != '\n':
                    i += 1
                continue

            if c == '"' or c == "'":
                tok, i = self._scan_string(i, line, col_of)
                tokens.append(tok)
                continue

            if c.isdigit():
                tok, i = self._scan_number(i, line, col_of)
                tokens.append(tok)
                continue

            if c.isalpha() or c == '_':
                j = i
                while j < n and (src[j].isalnum() or src[j] == '_'):
                    j += 1
                word = src[i:j]
                if word in KEYWORDS:
                    emit(word, word, i, j, line)
                else:
                    emit('NAME', word, i, j, line)
                i = j
                continue

            op = None
            for candidate in OPERATORS:
                if src.startswith(candidate, i):
                    op = candidate
                    break
            if op is None:
                self.error(f'无法识别的字符 {c!r}', line)
            if op in ('(', '[', '{'):
                depth += 1
            elif op in (')', ']', '}'):
                depth = max(0, depth - 1)
            emit('OP', op, i, i + len(op), line)
            i += len(op)

        if tokens and tokens[-1].kind not in ('NEWLINE', 'INDENT', 'DEDENT'):
            emit('NEWLINE', None, n, n, line)
        while len(indent_stack) > 1:
            indent_stack.pop()
            emit('DEDENT', 0, n, n, line)
        emit('EOF', None, n, n, line)
        return tokens

    # ------------------------------------------------------------------
    def _handle_indent(self, i, line, tokens, indent_stack, col_of):
        src = self.src
        n = len(src)
        while True:
            j = i
            col = 0
            while j < n and src[j] in ' \t':
                if src[j] == '\t':
                    self.error('缩进中不允许使用 Tab，请使用 4 个空格', line)
                col += 1
                j += 1
            if j >= n:
                return n, line
            if src[j] in '\n#':
                while j < n and src[j] != '\n':
                    j += 1
                if j < n:
                    j += 1
                    line += 1
                i = j
                continue
            if col % 4 != 0:
                self.error(f'缩进必须是 4 个空格的整数倍，当前为 {col} 个空格', line)
            if col > indent_stack[-1]:
                indent_stack.append(col)
                tokens.append(Token('INDENT', col, line, 1, 1))
            elif col < indent_stack[-1]:
                while len(indent_stack) > 1 and col < indent_stack[-1]:
                    indent_stack.pop()
                    tokens.append(Token('DEDENT', col, line, 1, 1))
                if col != indent_stack[-1]:
                    self.error('缩进不匹配，无法与任何外层块对齐', line)
            return j, line

    # ------------------------------------------------------------------
    def _scan_string(self, i, line, col_of):
        src = self.src
        n = len(src)
        quote = src[i]
        j = i + 1
        buf = []
        escapes = {'n': '\n', 't': '\t', 'r': '\r', '0': '\0',
                   '"': '"', "'": "'", '\\': '\\', '{': '{', '}': '}'}
        while j < n and src[j] != quote:
            ch = src[j]
            if ch == '\\':
                j += 1
                if j >= n:
                    break
                buf.append(escapes.get(src[j], src[j]))
                j += 1
            elif ch == '\n':
                self.error('字符串未闭合', line)
            else:
                buf.append(ch)
                j += 1
        if j >= n:
            self.error('字符串未闭合', line)
        return Token('STR', ''.join(buf), line, col_of(i), col_of(j + 1)), j + 1

    def _scan_number(self, i, line, col_of):
        src = self.src
        n = len(src)
        j = i
        while j < n and src[j].isdigit():
            j += 1
        is_float = False
        if j + 1 < n and src[j] == '.' and src[j + 1].isdigit():
            is_float = True
            j += 1
            while j < n and src[j].isdigit():
                j += 1
        text = src[i:j]
        if is_float:
            return Token('FLOAT', float(text), line, col_of(i), col_of(j)), j
        return Token('INT', int(text), line, col_of(i), col_of(j)), j
