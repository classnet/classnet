"""classnet v0.2 —— 类型模型与类型串解析。

设计要点：
  * 类型是不可变值对象，用 `key()` 做结构相等；只有推断变量 `Var` 用身份相等。
  * 推断变量的绑定放在类型检查器维护的替换表 `subst` 里（键是 Var.uid，
    避免对象被回收后 id 复用导致串味）。
  * 类型串（`List[Int]`、`Result[Int, Str]`、`(A, B) -> C`）由本模块自己解析，
    与 AST 里保存的类型标注文本同源，语法分析器只负责拼串。
"""

import itertools
import re


# ---------------------------------------------------------------- 基类
class Ty:
    __slots__ = ()

    def key(self):
        return ()

    def __eq__(self, other):
        return type(self) is type(other) and self.key() == other.key()

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash((type(self).__name__, self.key()))

    def show(self):
        raise NotImplementedError


class Con(Ty):
    """基础类型：Int / Float / Bool / Str / Unit / Never / Error / Any / Bytes。"""

    __slots__ = ('name',)

    def __init__(self, name):
        self.name = name

    def key(self):
        return (self.name,)

    def show(self):
        return self.name


class App(Ty):
    """泛型应用：List[Int] / Map[Str, Int] / Result[Int, Str] ……"""

    __slots__ = ('name', 'args')

    def __init__(self, name, args):
        self.name = name
        self.args = tuple(args)

    def key(self):
        return (self.name, self.args)

    def show(self):
        return f"{self.name}[{', '.join(a.show() for a in self.args)}]"


class Nominal(Ty):
    """名义类型：class / data / sealed / actor / trait，以及内建的 CallError。"""

    __slots__ = ('name', 'args')

    def __init__(self, name, args=()):
        self.name = name
        self.args = tuple(args)

    def key(self):
        return (self.name, self.args)

    def show(self):
        if self.args:
            return f"{self.name}[{', '.join(a.show() for a in self.args)}]"
        return self.name


class Func(Ty):
    """函数类型。`typevars` 是泛型函数声明的类型参数名，调用点做实例化。"""

    __slots__ = ('params', 'ret', 'variadic', 'typevars')

    def __init__(self, params, ret, variadic=False, typevars=()):
        self.params = tuple(params)
        self.ret = ret
        self.variadic = variadic
        self.typevars = tuple(typevars)

    def key(self):
        return (self.params, self.ret, self.variadic, self.typevars)

    def show(self):
        if self.variadic and self.params:
            inner = f"{self.params[0].show()}, ..."
        else:
            inner = ', '.join(p.show() for p in self.params)
        return f"({inner}) -> {self.ret.show()}"


class Union(Ty):
    """错误联合：`type JobError = NetError | CallError`。构造时自动展平去重。"""

    __slots__ = ('members',)

    def __init__(self, members):
        flat = []
        for m in members:
            if isinstance(m, Union):
                for sub in m.members:
                    if sub not in flat:
                        flat.append(sub)
            elif m not in flat:
                flat.append(m)
        self.members = tuple(flat)

    def key(self):
        return (self.members,)

    def show(self):
        return ' | '.join(m.show() for m in self.members)


class Var(Ty):
    """推断变量。身份相等，绑定见 `subst`。"""

    __slots__ = ('uid', 'hint')
    _counter = itertools.count(1)

    def __init__(self, hint='t'):
        self.uid = next(Var._counter)
        self.hint = hint

    def key(self):
        return (self.uid,)

    def __eq__(self, other):
        return self is other

    def __ne__(self, other):
        return self is not other

    def __hash__(self):
        return hash(('Var', self.uid))

    def show(self):
        return f'_{self.hint}{self.uid}'


# ---------------------------------------------------------------- 常量
INT = Con('Int')
FLOAT = Con('Float')
BOOL = Con('Bool')
STR = Con('Str')
UNIT = Con('Unit')
NEVER = Con('Never')
BYTES = Con('Bytes')
# `Error` 是错误联合的顶类型：任何错误类型都能并进它，用于 main 的隐式返回类型。
ERROR = Con('Error')
# `Any` 只出现在「信息不足但必须继续检查」的位置，赋给任何类型都不报错。
ANY = Con('Any')

NUMERIC = ('Int', 'Float')


def list_of(t):
    return App('List', [t])


def set_of(t):
    return App('Set', [t])


def map_of(k, v):
    return App('Map', [k, v])


def tuple_of(items):
    return App('Tuple', list(items))


def option_of(t):
    return App('Option', [t])


def result_of(ok, err):
    return App('Result', [ok, err])


def future_of(t):
    return App('Future', [t])


def ref_of(t):
    return App('Ref', [t])


def range_of(t):
    return App('Range', [t])


CALL_ERROR = Nominal('CallError')


def is_con(t, name):
    return isinstance(t, Con) and t.name == name


def is_app(t, name):
    return isinstance(t, App) and t.name == name


# ---------------------------------------------------------------- 替换表
def resolve(t, subst):
    """沿替换表把类型里的推断变量全部展开。"""
    if isinstance(t, Var):
        bound = subst.get(t.uid)
        if bound is None:
            return t
        out = resolve(bound, subst)
        subst[t.uid] = out
        return out
    if isinstance(t, App):
        if not t.args:
            return t
        return App(t.name, [resolve(a, subst) for a in t.args])
    if isinstance(t, Func):
        return Func([resolve(p, subst) for p in t.params], resolve(t.ret, subst),
                    t.variadic, t.typevars)
    if isinstance(t, Union):
        return Union([resolve(m, subst) for m in t.members])
    if isinstance(t, Nominal) and t.args:
        return Nominal(t.name, [resolve(a, subst) for a in t.args])
    return t


def occurs(var, t, subst, seen=None):
    """出现检查：防止 `T := List[T]` 这类无限类型。"""
    t = resolve(t, subst)
    if isinstance(t, Var):
        return t.uid == var.uid
    if isinstance(t, (App, Nominal)):
        if isinstance(t, Nominal) and not t.args:
            return False
        return any(occurs(var, a, subst, seen) for a in t.args)
    if isinstance(t, Func):
        return any(occurs(var, p, subst, seen) for p in t.params) or occurs(var, t.ret, subst, seen)
    if isinstance(t, Union):
        return any(occurs(var, m, subst, seen) for m in t.members)
    return False


# ---------------------------------------------------------------- 显示
def show(t, subst=None):
    if subst is not None:
        t = resolve(t, subst)
    if isinstance(t, Var):
        return f'_{t.hint}{t.uid}'
    if isinstance(t, Func):
        if t.variadic and t.params:
            inner = f'{show(t.params[0], subst)}, ...'
        else:
            inner = ', '.join(show(p, subst) for p in t.params)
        return f'({inner}) -> {show(t.ret, subst)}'
    if isinstance(t, App):
        return f"{t.name}[{', '.join(show(a, subst) for a in t.args)}]"
    if isinstance(t, Union):
        return ' | '.join(show(m, subst) for m in t.members)
    if isinstance(t, Nominal) and t.args:
        return f"{t.name}[{', '.join(show(a, subst) for a in t.args)}]"
    return t.show()


# ---------------------------------------------------------------- 类型串
class TypeSyntaxError(Exception):
    pass


_TOKEN_RE = re.compile(r'\s*(->|[A-Za-z_][A-Za-z0-9_]*|\[\]|[\[\](),|?])')

# 复合类型的固定元数，用于在标注里发现 `List[Int, Str]` 之类的错误
ARITY = {'List': 1, 'Set': 1, 'Option': 1, 'Future': 1, 'Ref': 1, 'Range': 1,
         'Map': 2, 'Result': 2, 'Tuple': None}


class _TypeStrParser:
    def __init__(self, text, hook):
        self.text = text
        self.hook = hook
        self.tokens = []
        pos = 0
        while pos < len(text):
            m = _TOKEN_RE.match(text, pos)
            if not m:
                raise TypeSyntaxError(f'无法解析的类型片段 {text[pos:]!r}')
            self.tokens.append(m.group(1))
            pos = m.end()
        self.pos = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def next(self):
        tok = self.peek()
        if tok is None:
            raise TypeSyntaxError('类型标注意外结束')
        self.pos += 1
        return tok

    def eat(self, value):
        if self.peek() == value:
            self.pos += 1
            return True
        return False

    def expect(self, value):
        if not self.eat(value):
            raise TypeSyntaxError(f"类型标注里缺少 {value!r}")

    def parse(self):
        if not self.tokens:
            raise TypeSyntaxError('类型标注为空')
        t = self.parse_union()
        if self.peek() is not None:
            raise TypeSyntaxError(f'类型标注里有多余内容 {self.peek()!r}')
        return t

    def parse_union(self):
        members = [self.parse_atom()]
        while self.eat('|'):
            members.append(self.parse_atom())
        return members[0] if len(members) == 1 else Union(members)

    def parse_atom(self):
        tok = self.peek()
        if tok is None:
            raise TypeSyntaxError('类型标注意外结束')
        if tok == 'dyn':
            # v0.2 不区分静态/动态分发，`dyn Trait` 与 `Trait` 同型
            self.next()
            return self.parse_atom()
        if tok == '?':
            self.next()
            return option_of(self.parse_atom())
        if tok == '(':
            self.next()
            if self.eat(')'):
                if self.eat('->'):
                    return Func([], self.parse_union())
                return UNIT
            items = [self.parse_union()]
            while self.eat(','):
                items.append(self.parse_union())
            self.expect(')')
            if self.eat('->'):
                return Func(items, self.parse_union())
            if len(items) == 1:
                return items[0]
            return tuple_of(items)
        if tok == '[':
            self.next()
            items = []
            while not self.eat(']'):
                items.append(self.parse_union())
                if not self.eat(','):
                    self.expect(']')
                    break
            return App('List', items) if items else list_of(ANY)
        if tok in ('[', ']', ')', ',', '|', '->'):
            raise TypeSyntaxError(f'类型标注里出现了意外的 {tok!r}')
        name = self.next()
        args = []
        if self.peek() == '[':
            self.next()
            if not self.eat(']'):
                args = [self.parse_union()]
                while self.eat(','):
                    args.append(self.parse_union())
                self.expect(']')
        return self.make(name, args)

    def make(self, name, args):
        if self.hook is not None:
            custom = self.hook(name, args)
            if custom is not None:
                return custom
        prim = {'Int': INT, 'Float': FLOAT, 'Bool': BOOL, 'Str': STR, 'Unit': UNIT,
                'Never': NEVER, 'Error': ERROR, 'Any': ANY, 'Bytes': BYTES}
        if name in prim:
            if args:
                raise TypeSyntaxError(f'基础类型 {name} 不接受类型参数')
            return prim[name]
        if name in ARITY:
            need = ARITY[name]
            if need is not None and len(args) != need:
                raise TypeSyntaxError(
                    f'{name} 需要 {need} 个类型参数，实际给了 {len(args)} 个')
            if name == 'Tuple':
                return tuple_of(args)
            return App(name, args)
        return Nominal(name, args)


def parse_type_string(text, hook=None):
    """把标注文本解析成 Ty。`hook` 用于注入类型别名 / 泛型参数。"""
    return _TypeStrParser(text, hook).parse()
