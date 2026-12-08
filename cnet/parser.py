"""classnet v0.1 —— 递归下降 + 优先级爬升（Pratt）语法分析器。

v0.1 不做名字解析与类型检查，类型标注只被语法识别并保存在 AST 里，
供后续版本的类型检查器使用。
"""

from . import nodes as N
from .lexer import Lexer, LexError


class ParseError(Exception):
    def __init__(self, message, line, filename='<source>'):
        super().__init__(message)
        self.message = message
        self.line = line
        self.filename = filename

    def render(self):
        return f'{self.filename}:{self.line}: 语法错误: {self.message}'


ASSIGN_OPS = ('=', '+=', '-=', '*=', '/=')
COMPARE_OPS = ('==', '!=', '<', '<=', '>', '>=', 'is')
TYPE_STOP = ('=', ',', ')', ']', '}', ':', '=>', '{')
TYPE_STOP_KW = ('NEWLINE', 'DEDENT', 'EOF')


class Parser:
    def __init__(self, tokens, filename='<source>'):
        self.tokens = tokens
        self.pos = 0
        self.filename = filename

    # ---------------------------------------------------------------- 基础
    @property
    def tok(self):
        return self.tokens[self.pos]

    def peek(self, k=1):
        idx = min(self.pos + k, len(self.tokens) - 1)
        return self.tokens[idx]

    def at(self, kind):
        return self.tok.kind == kind

    def at_op(self, value):
        return self.tok.kind == 'OP' and self.tok.value == value

    def advance(self):
        t = self.tokens[self.pos]
        if self.pos < len(self.tokens) - 1:
            self.pos += 1
        return t

    def match_kw(self, kw):
        if self.at(kw):
            self.advance()
            return True
        return False

    def match_op(self, value):
        if self.at_op(value):
            self.advance()
            return True
        return False

    def expect(self, kind, what=None):
        if not self.at(kind):
            self.error(f'期望 {what or kind}，实际遇到 {self.describe(self.tok)}')
        return self.advance()

    def expect_op(self, value):
        if not self.at_op(value):
            self.error(f'期望 {value!r}，实际遇到 {self.describe(self.tok)}')
        return self.advance()

    def error(self, msg, line=None):
        raise ParseError(msg, line if line is not None else self.tok.line, self.filename)

    @staticmethod
    def describe(tok):
        if tok.kind == 'EOF':
            return '文件结尾'
        if tok.kind in ('NEWLINE', 'INDENT', 'DEDENT'):
            return f'行结构 {tok.kind}'
        return f'{tok.kind} {tok.value!r}'

    def skip_newlines(self):
        while self.at('NEWLINE'):
            self.advance()

    # ------------------------------------------------------------ 源码区间
    def _mark(self, node, start):
        """把「从 token[start] 到最后一个已消费 token」的源码区间挂到 node 上。

        类型检查器用它来画诊断里的 `^^^^` 下划线，因此这里只做附加属性，
        不改变 AST 的既有字段，v0.1 的求值路径完全不受影响。
        """
        if node is None:
            return node
        last = len(self.tokens) - 1
        i0 = max(0, min(start, last))
        i1 = max(i0, min(self.pos - 1, last))
        t0 = self.tokens[i0]
        t1 = self.tokens[i1]
        try:
            node.col = t0.col
            node.end_line = t1.line
            node.end_col = t1.end_col
        except AttributeError:
            pass
        return node

    # ---------------------------------------------------------------- 入口
    def parse_program(self):
        stmts = []
        self.skip_newlines()
        while not self.at('EOF'):
            stmts.append(self.parse_stmt())
            self.skip_newlines()
        return N.Block(stmts)

    def parse_expr_only(self, tokens):
        """用于解析字符串插值里的子表达式。"""
        sub = Parser(tokens, self.filename)
        sub.skip_newlines()
        expr = sub.parse_expression()
        sub.skip_newlines()
        if not sub.at('EOF'):
            sub.error(f'无法解析的插值表达式残余: {sub.describe(sub.tok)}')
        return expr

    # ---------------------------------------------------------------- 语句
    def parse_stmt(self):
        start = self.pos
        return self._mark(self._parse_stmt(), start)

    def _parse_stmt(self):
        t = self.tok
        line = t.line

        if t.kind == 'import':
            return self.parse_import()
        if t.kind == 'type':
            self.advance()
            name = self.expect('NAME', '类型别名').value
            self.expect_op('=')
            type_ = self.parse_type_text()
            return N.TypeAlias(name, type_, line)
        if t.kind in ('let', 'var'):
            return self.parse_let()
        if t.kind == 'pub':
            self.advance()
            return self.parse_decl()
        if t.kind in ('fun', 'class', 'actor', 'data', 'sealed', 'trait'):
            return self.parse_decl()
        if t.kind == 'return':
            self.advance()
            value = None
            if not self.at('NEWLINE') and not self.at('DEDENT') and not self.at('EOF'):
                value = self.parse_expression()
            return N.Return(value, line)
        if t.kind == 'break':
            self.advance()
            return N.Break(line)
        if t.kind == 'continue':
            self.advance()
            return N.Continue(line)
        if t.kind == 'for':
            return self.parse_for()
        if t.kind == 'while':
            return self.parse_while()

        expr = self.parse_expression()
        return N.ExprStmt(expr, line)

    def parse_let(self):
        line = self.tok.line
        mutable = self.advance().kind == 'var'
        name = self.expect('NAME', '变量名').value
        type_ = None
        if self.match_op(':'):
            type_ = self.parse_type_text()
        value = None
        if self.match_op('='):
            value = self.parse_expression()
        return N.Let(name, mutable, type_, value, line)

    def parse_import(self):
        line = self.advance().line
        parts = [self.expect('NAME', '模块名').value]
        names = []
        while self.match_op('.'):
            if self.at_op('{'):
                self.advance()
                while not self.at_op('}'):
                    names.append(self.expect('NAME', '导入名').value)
                    if not self.match_op(','):
                        break
                self.expect_op('}')
                break
            parts.append(self.expect('NAME', '模块名').value)
        return N.Import('.'.join(parts), names, line)

    def parse_for(self):
        line = self.advance().line
        name = self.expect('NAME', '循环变量').value
        self.expect('in', "'in'")
        iterable = self.parse_expression()
        body = self.parse_block_after_colon()
        return N.For(name, iterable, body, line)

    def parse_while(self):
        line = self.advance().line
        cond = self.parse_expression()
        body = self.parse_block_after_colon()
        return N.While(cond, body, line)

    def parse_block_after_colon(self):
        self.expect_op(':')
        self.expect('NEWLINE', '换行')
        self.expect('INDENT', '缩进块')
        stmts = []
        self.skip_newlines()
        while not self.at('DEDENT') and not self.at('EOF'):
            stmts.append(self.parse_stmt())
            self.skip_newlines()
        self.expect('DEDENT', '块结束')
        return N.Block(stmts, stmts[0].line if stmts else 0)

    # ---------------------------------------------------------------- 声明
    def parse_decl(self):
        t = self.tok
        if t.kind == 'fun':
            fn = self.parse_fun()
            fn.name = fn.name
            return fn
        if t.kind == 'trait':
            self.advance()
            return self.parse_class('trait')
        if t.kind in ('data', 'sealed'):
            kind = self.advance().kind
            if not self.at('class'):
                self.error(f"'data' / 'sealed' 后面必须跟 'class'")
            self.advance()
            return self.parse_class(kind)
        if t.kind == 'class':
            self.advance()
            return self.parse_class('class')
        if t.kind == 'actor':
            self.advance()
            return self.parse_class('actor')
        self.error(f'无法识别的声明起始: {self.describe(t)}')

    def parse_fun(self):
        line = self.expect('fun', "'fun'").line
        name = self.expect('NAME', '函数名').value
        type_params = self.parse_type_params()
        params = self.parse_params()
        ret = None
        if self.match_op('->'):
            ret = self.parse_type_text()
        body = None
        expr_body = False
        if self.at_op(':'):
            body = self.parse_block_after_colon()
        elif self.at_op('=>'):
            self.advance()
            expr = self.parse_expression()
            body = N.Block([N.ExprStmt(expr, line)], line)
            expr_body = True
        return N.FunDecl(name, params, ret, body, expr_body, line, type_params)

    def parse_type_params(self):
        """解析 `fun describe[S: Shape](...)` 里的方括号类型参数。"""
        if not self.at_op('['):
            return []
        self.advance()
        out = []
        while not self.at_op(']') and not self.at('EOF'):
            name = self.expect('NAME', '类型参数名').value
            bound = None
            if self.match_op(':'):
                bound = self.parse_type_text()
            out.append((name, bound))
            if not self.match_op(','):
                break
        self.expect_op(']')
        return out

    def parse_params(self):
        self.expect_op('(')
        params = []
        if not self.at_op(')'):
            while True:
                line = self.tok.line
                name = self.expect('NAME', '参数名').value
                type_ = None
                if self.match_op(':'):
                    type_ = self.parse_type_text()
                default = None
                if self.match_op('='):
                    default = self.parse_expression()
                params.append(N.Param(name, type_, default))
                if not self.match_op(','):
                    break
        self.expect_op(')')
        return params

    def parse_class(self, kind):
        line = self.tok.line
        name = self.expect('NAME', '类型名').value
        trait = None
        if self.match_kw('impl'):
            trait = self.expect('NAME', 'trait 名').value
        self.expect_op(':')
        self.expect('NEWLINE', '换行')
        self.expect('INDENT', '缩进块')

        fields, methods, handlers, variants = [], [], [], []
        init = None
        self.skip_newlines()
        while not self.at('DEDENT') and not self.at('EOF'):
            public = self.match_kw('pub')
            mutable = self.match_kw('var')

            if self.at('fun'):
                methods.append(self.parse_fun())
            elif self.at('init'):
                init = self.parse_init()
            elif self.at('on'):
                handlers.append(self.parse_handler())
            elif self.at('case'):
                variants.append(self.parse_variant())
            elif self.at('delegate'):
                while not self.at('NEWLINE') and not self.at('EOF'):
                    self.advance()
            else:
                fields.append(self.parse_field(public, mutable))
            self.skip_newlines()

        self.expect('DEDENT', '块结束')
        return N.ClassDecl(name, kind, trait, fields, methods, init, variants, handlers, line)

    def parse_init(self):
        line = self.expect('init', "'init'").line
        params = self.parse_params()
        body = self.parse_block_after_colon()
        return N.FunDecl('init', params, None, body, False, line)

    def parse_field(self, public, mutable):
        line = self.tok.line
        name = self.expect('NAME', '字段名').value
        type_ = None
        if self.match_op(':'):
            type_ = self.parse_type_text()
        default = None
        if self.match_op('='):
            default = self.parse_expression()
        return N.Field(name, type_, default, mutable, public, line)

    def parse_handler(self):
        line = self.expect('on', "'on'").line
        name = self.expect('NAME', '消息名').value
        params = self.parse_params()
        ret = None
        if self.match_op('->'):
            ret = self.parse_type_text()
        body = self.parse_block_after_colon()
        return N.Handler(name, params, ret, body, line)

    def parse_variant(self):
        line = self.expect('case', "'case'").line
        name = self.expect('NAME', '变体名').value
        params = []
        if self.at_op('('):
            params = self.parse_params()
        return (name, params)

    # ---------------------------------------------------------------- 类型
    def parse_type_text(self):
        parts = []
        depth = 0
        while True:
            t = self.tok
            if t.kind in TYPE_STOP_KW:
                break
            if t.kind == 'OP':
                if t.value in ('[', '('):
                    depth += 1
                elif t.value in (']', ')'):
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and t.value in TYPE_STOP:
                    break
            if t.kind == 'dyn':
                parts.append('dyn ')
            else:
                parts.append(str(t.value))
            self.advance()
        return ''.join(parts)

    def skip_balanced(self, open_op, close_op):
        self.expect_op(open_op)
        depth = 1
        while depth > 0 and not self.at('EOF'):
            if self.at_op(open_op):
                depth += 1
            elif self.at_op(close_op):
                depth -= 1
            self.advance()

    # ---------------------------------------------------------------- 表达式
    def parse_expression(self):
        start = self.pos
        lam = self.try_lambda()
        if lam is not None:
            return self._mark(lam, start)
        return self._mark(self.parse_assignment(), start)

    def try_lambda(self):
        if self.at('NAME') and self.peek().kind == 'OP' and self.peek().value == '=>':
            line = self.tok.line
            name = self.advance().value
            self.advance()
            body = self.parse_expression()
            return N.Lambda([N.Param(name)], body, line)
        if self.at_op('('):
            depth = 0
            k = 0
            params = []
            ok = True
            while True:
                tk = self.peek(k)
                if tk.kind == 'EOF':
                    return None
                if tk.kind == 'OP' and tk.value == '(':
                    depth += 1
                    if depth > 1:
                        ok = False
                elif tk.kind == 'OP' and tk.value == ')':
                    depth -= 1
                    if depth == 0:
                        break
                elif depth == 1:
                    if tk.kind == 'NAME':
                        params.append(tk.value)
                    elif tk.kind == 'OP' and tk.value == ',':
                        pass
                    else:
                        ok = False
                k += 1
            closing = self.peek(k + 1)
            if ok and params and closing.kind == 'OP' and closing.value == '=>':
                line = self.tok.line
                self.skip_balanced('(', ')')
                self.expect_op('=>')
                body = self.parse_expression()
                return N.Lambda([N.Param(p) for p in params], body, line)
        return None

    def parse_assignment(self):
        start = self.pos
        left = self.parse_ternary()
        if self.tok.kind == 'OP' and self.tok.value in ASSIGN_OPS:
            op = self.advance().value
            value = self.parse_assignment()
            return self._mark(N.Assign(left, op, value, left.line), start)
        return left

    def parse_ternary(self):
        start = self.pos
        left = self.parse_coalesce()
        if self.at('if'):
            self.advance()
            cond = self.parse_coalesce()
            if not self.match_kw('else'):
                self.error("三元表达式缺少 'else'")
            orelse = self.parse_ternary()
            return self._mark(N.Conditional(cond, left, orelse, left.line), start)
        return left

    def parse_coalesce(self):
        start = self.pos
        left = self.parse_or()
        while self.at_op('??'):
            self.advance()
            right = self.parse_or()
            left = self._mark(N.Binary('??', left, right, left.line), start)
        return left

    def parse_or(self):
        start = self.pos
        left = self.parse_and()
        while self.at('or'):
            self.advance()
            right = self.parse_and()
            left = self._mark(N.Binary('or', left, right, left.line), start)
        return left

    def parse_and(self):
        start = self.pos
        left = self.parse_not()
        while self.at('and'):
            self.advance()
            right = self.parse_not()
            left = self._mark(N.Binary('and', left, right, left.line), start)
        return left

    def parse_not(self):
        start = self.pos
        if self.at('not'):
            line = self.advance().line
            return self._mark(N.Unary('not', self.parse_not(), line), start)
        return self.parse_comparison()

    def parse_comparison(self):
        start = self.pos
        left = self.parse_range()
        while self.tok.kind == 'OP' and self.tok.value in COMPARE_OPS or self.at('is'):
            op = self.advance().value
            right = self.parse_range()
            left = self._mark(N.Binary(op, left, right, left.line), start)
        return left

    def parse_range(self):
        start = self.pos
        left = self.parse_add()
        if self.tok.kind == 'OP' and self.tok.value in ('..', '..<', '..='):
            op = self.advance().value
            right = self.parse_add()
            return self._mark(N.Binary(op, left, right, left.line), start)
        return left

    def parse_add(self):
        start = self.pos
        left = self.parse_mul()
        while self.tok.kind == 'OP' and self.tok.value in ('+', '-'):
            op = self.advance().value
            right = self.parse_mul()
            left = self._mark(N.Binary(op, left, right, left.line), start)
        return left

    def parse_mul(self):
        start = self.pos
        left = self.parse_unary()
        while self.tok.kind == 'OP' and self.tok.value in ('*', '/', '%'):
            op = self.advance().value
            right = self.parse_unary()
            left = self._mark(N.Binary(op, left, right, left.line), start)
        return left

    def parse_unary(self):
        start = self.pos
        if self.at_op('-') or self.at('not'):
            line = self.advance().line
            return self._mark(N.Unary(self.tokens[self.pos - 1].value,
                                      self.parse_unary(), line), start)
        return self.parse_power()

    def parse_power(self):
        start = self.pos
        base = self.parse_postfix()
        if self.at_op('**'):
            self.advance()
            return self._mark(N.Binary('**', base, self.parse_unary(), base.line), start)
        return base

    def parse_postfix(self):
        start = self.pos
        expr = self.parse_primary()
        while True:
            if self.at_op('.'):
                self.advance()
                name = self.expect('NAME', '成员名').value
                expr = self._mark(N.Attr(expr, name, False, expr.line), start)
            elif self.at_op('?.'):
                self.advance()
                name = self.expect('NAME', '成员名').value
                expr = self._mark(N.Attr(expr, name, True, expr.line), start)
            elif self.at_op('('):
                args = self.parse_args()
                expr = self._mark(N.Call(expr, args, expr.line), start)
            elif self.at_op('['):
                self.advance()
                index = self.parse_expression()
                self.expect_op(']')
                expr = self._mark(N.Index(expr, index, expr.line), start)
            elif self.at_op('?'):
                self.advance()
                expr = self._mark(N.Try(expr, expr.line), start)
            else:
                break
        return expr

    def parse_args(self):
        self.expect_op('(')
        args = []
        if not self.at_op(')'):
            while True:
                name = None
                if self.at('NAME') and self.peek().kind == 'OP' and self.peek().value == ':':
                    name = self.advance().value
                    self.advance()
                args.append(N.Arg(name, self.parse_expression()))
                if not self.match_op(','):
                    break
        self.expect_op(')')
        return args

    def parse_primary(self):
        start = self.pos
        return self._mark(self._parse_primary(), start)

    def _parse_primary(self):
        t = self.tok
        line = t.line

        if t.kind == 'INT' or t.kind == 'FLOAT':
            self.advance()
            return N.Literal(t.value, line)
        if t.kind == 'STR':
            self.advance()
            return N.StrInterp(self.split_interp(t.value, line, t.col), line)
        if t.kind == 'true':
            self.advance()
            return N.Literal(True, line)
        if t.kind == 'false':
            self.advance()
            return N.Literal(False, line)
        if t.kind == 'None' or t.kind == 'none':
            self.advance()
            return N.Literal(None, line)
        if t.kind == 'self':
            self.advance()
            return N.Name('self', line)
        if t.kind == 'NAME':
            self.advance()
            return N.Name(t.value, line)
        if t.kind == 'if':
            return self.parse_if_expr()
        if t.kind == 'match':
            return self.parse_match_expr()
        if t.kind == 'spawn':
            self.advance()
            target = self.expect('NAME', 'actor 名').value
            args = self.parse_args()
            return N.Spawn(target, args, line)
        if t.kind in ('ask', 'send'):
            self.advance()
            ref = self.parse_expression()
            message = self.expect('NAME', '消息名').value
            args = self.parse_args()
            return N.MessageOp(t.kind, ref, message, args, line)
        if t.kind == 'await':
            self.advance()
            return N.Await(self.parse_unary(), line)
        if t.kind == 'select':
            return self.parse_select()
        if t.kind == 'OP' and t.value == '(':
            self.advance()
            items = [self.parse_expression()]
            while self.match_op(','):
                items.append(self.parse_expression())
            self.expect_op(')')
            if len(items) == 1:
                return items[0]
            return N.TupleLit(items, line)
        if t.kind == 'OP' and t.value == '[':
            return self.parse_list()
        if t.kind == 'OP' and t.value == '{':
            return self.parse_map()
        if t.kind == 'OP' and t.value == '|':
            self.advance()
            return self.parse_expression()

        self.error(f'无法解析的表达式起始: {self.describe(t)}')

    def parse_list(self):
        line = self.expect_op('[').line
        if self.at_op(']'):
            self.advance()
            return N.ListLit([], line)
        first = self.parse_expression()
        if self.at('for'):
            self.advance()
            name = self.expect('NAME', '循环变量').value
            self.expect('in', "'in'")
            iterable = self.parse_coalesce()
            guard = None
            if self.match_kw('if'):
                guard = self.parse_expression()
            self.expect_op(']')
            return N.Call(N.Name('__comprehension__', line),
                          [N.Arg(None, first), N.Arg(None, N.Name(name, line)),
                           N.Arg(None, iterable), N.Arg(None, guard)], line)
        items = [first]
        while self.match_op(','):
            if self.at_op(']'):
                break
            items.append(self.parse_expression())
        self.expect_op(']')
        return N.ListLit(items, line)

    def parse_map(self):
        line = self.expect_op('{').line
        pairs = []
        if not self.at_op('}'):
            while True:
                key = self.parse_expression()
                self.expect_op(':')
                value = self.parse_expression()
                pairs.append((key, value))
                if not self.match_op(','):
                    break
        self.expect_op('}')
        return N.MapLit(pairs, line)

    def parse_if_expr(self):
        line = self.advance().line
        branches = []
        cond = self.parse_expression()
        body = self.parse_block_after_colon()
        branches.append((cond, body))
        while self.at('elif'):
            self.advance()
            cond = self.parse_expression()
            body = self.parse_block_after_colon()
            branches.append((cond, body))
        orelse = None
        if self.at('else'):
            self.advance()
            orelse = self.parse_block_after_colon()
        return N.IfExpr(branches, orelse, line)

    def parse_match_expr(self):
        line = self.advance().line
        subject = self.parse_expression()
        self.expect_op(':')
        self.expect('NEWLINE', '换行')
        self.expect('INDENT', '缩进块')
        cases = []
        self.skip_newlines()
        while self.at('case'):
            case_line = self.advance().line
            pattern = self.parse_pattern()
            guard = None
            if self.match_kw('if'):
                guard = self.parse_expression()
            body = self.parse_block_after_colon()
            cases.append(N.MatchCase(pattern, guard, body))
            self.skip_newlines()
        self.expect('DEDENT', 'match 结束')
        if not cases:
            self.error('match 至少需要一个 case')
        return N.MatchExpr(subject, cases, line)

    def parse_pattern(self):
        t = self.tok
        line = t.line
        if t.kind == 'NAME':
            name = t.value
            self.advance()
            if name == '_':
                return N.PWildcard(line)
            if self.at_op('('):
                self.advance()
                subs = []
                if not self.at_op(')'):
                    while True:
                        subs.append(self.parse_pattern())
                        if not self.match_op(','):
                            break
                self.expect_op(')')
                return N.PType(name, subs, line)
            if name[0].isupper():
                return N.PType(name, [], line)
            return N.PBind(name, line)
        if t.kind in ('INT', 'FLOAT', 'STR'):
            self.advance()
            if t.kind == 'STR':
                return N.PLiteral(t.value, line)
            return N.PLiteral(t.value, line)
        if t.kind in ('true', 'false'):
            self.advance()
            return N.PLiteral(t.kind == 'true', line)
        if t.kind == 'None' or t.kind == 'none':
            self.advance()
            return N.PLiteral(None, line)
        self.error(f'无法解析的模式: {self.describe(t)}')

    def parse_select(self):
        line = self.advance().line
        self.expect_op(':')
        self.expect('NEWLINE', '换行')
        self.expect('INDENT', '缩进块')
        clauses = []
        timeout = None
        timeout_body = None
        self.skip_newlines()
        while not self.at('DEDENT') and not self.at('EOF'):
            if self.at('case'):
                self.advance()
                name = None
                if self.at('NAME') and self.peek().kind == 'OP' and self.peek().value == '=':
                    name = self.advance().value
                    self.advance()
                self.expect('await', "'await'")
                future = self.parse_expression()
                body = self.parse_block_after_colon()
                clauses.append(N.SelectClause(name, future, body))
            elif self.at('after'):
                self.advance()
                timeout = self.parse_expression()
                timeout_body = self.parse_block_after_colon()
            else:
                self.error(f'select 中只能出现 case 或 after，实际遇到 {self.describe(self.tok)}')
            self.skip_newlines()
        self.expect('DEDENT', 'select 结束')
        return N.Select(clauses, timeout, timeout_body, line)

    # ---------------------------------------------------------------- 插值
    def split_interp(self, text, line, col=1):
        parts = []
        buf = []
        i = 0
        n = len(text)
        while i < n:
            c = text[i]
            if c == '{':
                if i + 1 < n and text[i + 1] == '{':
                    buf.append('{')
                    i += 2
                    continue
                if buf:
                    parts.append(''.join(buf))
                    buf = []
                depth = 1
                j = i + 1
                while j < n and depth:
                    if text[j] == '{':
                        depth += 1
                    elif text[j] == '}':
                        depth -= 1
                    j += 1
                if depth != 0:
                    self.error('字符串插值缺少 `}`', line)
                inner = text[i + 1:j - 1]
                try:
                    sub_tokens = Lexer(inner, self.filename).tokenize()
                    # 插值里的子 AST 要落回外层字符串所在的行列，否则诊断会指错位置
                    for tok in sub_tokens:
                        tok.line += line - 1
                        tok.col = col
                        tok.end_col = col + 1
                    parts.append(self.parse_expr_only(sub_tokens))
                except LexError as e:
                    self.error(f'插值表达式词法错误: {e.message}', line)
                i = j
            elif c == '}':
                if i + 1 < n and text[i + 1] == '}':
                    buf.append('}')
                    i += 2
                    continue
                buf.append(c)
                i += 1
            else:
                buf.append(c)
                i += 1
        if buf:
            parts.append(''.join(buf))
        return parts


def parse_source(source, filename='<source>'):
    tokens = Lexer(source, filename).tokenize()
    return Parser(tokens, filename).parse_program()
