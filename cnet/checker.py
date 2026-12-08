"""classnet v0.2 —— 类型检查器：双向推断 + 穷尽性检查。

不生成代码，只做两件事：
  1. 推导每个表达式的类型，并检查它是否满足上下文期望的类型（双向检查）；
  2. 检查 sealed / Option / Result / Bool 上的 match 是否覆盖全部分支。

诊断格式遵循设计文档 §7.2：错误码 + 精确到字符的定位 + 为什么错 + 怎么改。
"""

import difflib

from . import nodes as N
from . import types as T
from .types import (ANY, BOOL, CALL_ERROR, ERROR, FLOAT, INT, NEVER, STR, UNIT,
                    App, Con, Func, Nominal, TypeSyntaxError, Union, Var,
                    future_of, list_of, map_of, option_of, parse_type_string,
                    range_of, resolve, result_of, show, tuple_of)


# ---------------------------------------------------------------- 诊断
class Diagnostic:
    """一条类型诊断。渲染格式与 `cn build` 的输出保持一致。"""

    def __init__(self, code, message, line=0, col=1, end_col=None, end_line=None,
                 label=None, note=None, help=None, filename='<source>'):
        self.code = code
        self.message = message
        self.line = line
        self.col = col
        self.end_col = end_col
        self.end_line = end_line
        self.label = label
        self.note = note
        self.help = help
        self.filename = filename

    def render(self, lines):
        out = [f'error[{self.code}]: {self.message}']
        head = f'  --> {self.filename}:{self.line}:{self.col}'
        out.append(head)
        if self.line and 0 < self.line <= len(lines):
            text = lines[self.line - 1]
            width = len(str(self.line))
            out.append(f"  {'':>{width}} |")
            out.append(f'  {self.line:>{width}} | {text}')
            col = max(1, self.col)
            if self.end_line and self.end_line != self.line:
                span = max(1, len(text) - col + 1)
            elif self.end_col and self.end_col > col:
                span = self.end_col - col
            else:
                span = max(1, len(text.rstrip()) - col + 1)
            span = max(1, min(span, max(1, len(text) - col + 1)))
            bar = ' ' * (col - 1) + '^' * span
            if self.label:
                bar += ' ' + self.label
            out.append(f"  {'':>{width}} | {bar}")
        if self.note:
            out.append(f"  {'':>{len(str(self.line))}} |")
            out.append(f'   = 说明：{self.note}')
        if self.help:
            if not self.note:
                out.append(f"  {'':>{len(str(self.line))}} |")
            out.append(f'   = 帮助：{self.help}')
        return '\n'.join(out)


# ---------------------------------------------------------------- 符号表
class Param:
    __slots__ = ('name', 'ty', 'has_default')

    def __init__(self, name, ty, has_default=False):
        self.name = name
        self.ty = ty
        self.has_default = has_default


class FuncSig:
    __slots__ = ('name', 'params', 'ret', 'kind', 'owner', 'type_params', 'node', 'line')

    def __init__(self, name, params, ret, kind='fun', owner=None,
                 type_params=(), node=None, line=0):
        self.name = name
        self.params = params
        self.ret = ret
        self.kind = kind
        self.owner = owner
        self.type_params = tuple(type_params)
        self.node = node
        self.line = line or getattr(node, 'line', 0)

    def func_type(self):
        return Func([p.ty for p in self.params], self.ret,
                    typevars=[n for n, _ in self.type_params])


class FieldInfo:
    __slots__ = ('name', 'ty', 'mutable', 'public', 'has_default', 'node')

    def __init__(self, name, ty, mutable, public, has_default, node):
        self.name = name
        self.ty = ty
        self.mutable = mutable
        self.public = public
        self.has_default = has_default
        self.node = node


class ClassInfo:
    def __init__(self, name, kind, trait, node):
        self.name = name
        self.kind = kind
        self.trait = trait
        self.node = node
        self.line = getattr(node, 'line', 0)
        self.fields = {}
        self.field_order = []
        self.methods = {}
        self.handlers = {}
        self.variants = {}
        self.init = None


class Binding:
    __slots__ = ('ty', 'mutable', 'node')

    def __init__(self, ty, mutable, node=None):
        self.ty = ty
        self.mutable = mutable
        self.node = node


class Scope:
    def __init__(self, parent=None):
        self.parent = parent
        self.vars = {}

    def define(self, name, ty, mutable, node=None):
        self.vars[name] = Binding(ty, mutable, node)

    def lookup(self, name):
        s = self
        while s is not None:
            b = s.vars.get(name)
            if b is not None:
                return b
            s = s.parent
        return None

    def names(self):
        out = set()
        s = self
        while s is not None:
            out.update(s.vars)
            s = s.parent
        return out


BUILTIN_NAMES = ('print', 'len', 'panic', 'abs', 'Ok', 'Err', 'Some', 'None')


def _builtin_value(name):
    """内建可调用值。每次取用都造一份新的，避免推断变量在多次调用间串味。"""
    if name == 'print':
        return Func([ANY], UNIT, variadic=True)
    if name == 'len':
        return Func([ANY], INT)
    if name == 'panic':
        return Func([ANY], NEVER)
    if name == 'abs':
        v = Var('n')
        return Func([v], v)
    if name == 'Ok':
        return Func([Var('ok')], result_of(Var('ok'), Var('e')))
    if name == 'Err':
        return Func([Var('err')], result_of(Var('ok'), Var('err')))
    if name == 'Some':
        return Func([Var('s')], option_of(Var('s')))
    if name == 'None':
        return option_of(Var('opt'))
    return None


# ---------------------------------------------------------------- 内建方法
def builtin_method(recv, name):
    """复合类型上的方法表。返回 Func 或 None。"""
    if not isinstance(recv, App):
        return None
    n = recv.name
    if n == 'List':
        e = recv.args[0]
        table = {
            'len': lambda: Func([], INT),
            'is_empty': lambda: Func([], BOOL),
            'push': lambda: Func([e], UNIT),
            'pop': lambda: Func([], e),
            'first': lambda: Func([], option_of(e)),
            'last': lambda: Func([], option_of(e)),
            'sum': lambda: Func([], e),
            'join': lambda: Func([STR], STR),
            'collect': lambda: Func([], list_of(e)),
            'contains': lambda: Func([e], BOOL),
            'sort': lambda: Func([], list_of(e)),
            'reverse': lambda: Func([], list_of(e)),
            'slice': lambda: Func([INT, INT], list_of(e)),
        }
        if name in table:
            return table[name]()
        if name == 'map':
            u = Var('u')
            return Func([Func([e], u)], list_of(u))
        if name == 'filter':
            return Func([Func([e], BOOL)], list_of(e))
        return None
    if n == 'Map':
        k, v = recv.args
        table = {
            'len': lambda: Func([], INT),
            'is_empty': lambda: Func([], BOOL),
            'get': lambda: Func([k], option_of(v)),
            'keys': lambda: Func([], list_of(k)),
            'values': lambda: Func([], list_of(v)),
            'contains': lambda: Func([k], BOOL),
        }
        return table[name]() if name in table else None
    if n in ('Set',):
        e = recv.args[0]
        table = {
            'len': lambda: Func([], INT),
            'is_empty': lambda: Func([], BOOL),
            'contains': lambda: Func([e], BOOL),
            'collect': lambda: Func([], list_of(e)),
        }
        return table[name]() if name in table else None
    if n == 'Range':
        e = recv.args[0]
        table = {
            'len': lambda: Func([], INT),
            'contains': lambda: Func([e], BOOL),
        }
        return table[name]() if name in table else None
    if n == 'Option':
        e = recv.args[0]
        table = {
            'is_some': lambda: Func([], BOOL),
            'is_none': lambda: Func([], BOOL),
            'unwrap_or': lambda: Func([e], e),
        }
        if name in table:
            return table[name]()
        if name == 'map':
            u = Var('u')
            return Func([Func([e], u)], option_of(u))
        return None
    if n == 'Result':
        ok, err = recv.args
        table = {
            'is_ok': lambda: Func([], BOOL),
            'is_err': lambda: Func([], BOOL),
            'unwrap_or': lambda: Func([ok], ok),
        }
        if name in table:
            return table[name]()
        if name == 'map':
            u = Var('u')
            return Func([Func([ok], u)], result_of(u, err))
        return None
    return None


def primitive_method(prim, name):
    table = {
        'len': lambda: Func([], INT),
        'chars': lambda: Func([], list_of(STR)),
        'upper': lambda: Func([], STR),
        'lower': lambda: Func([], STR),
        'trim': lambda: Func([], STR),
        'split': lambda: Func([STR], list_of(STR)),
        'contains': lambda: Func([STR], BOOL),
        'starts_with': lambda: Func([STR], BOOL),
        'ends_with': lambda: Func([STR], BOOL),
        'replace': lambda: Func([STR, STR], STR),
        'to_int': lambda: Func([], result_of(INT, STR)),
        'to_float': lambda: Func([], result_of(FLOAT, STR)),
    }
    if prim.name == 'Str':
        return table[name]() if name in table else None
    numeric = {
        'to_float': lambda: Func([], FLOAT),
        'to_int': lambda: Func([], INT),
        'to_str': lambda: Func([], STR),
        'abs': lambda: Func([], prim),
        'sqrt': lambda: Func([], FLOAT),
        'round': lambda: Func([], prim),
        'seconds': lambda: Func([], FLOAT),
        'milliseconds': lambda: Func([], FLOAT),
        'min': lambda: Func([prim], prim),
        'max': lambda: Func([prim], prim),
    }
    if prim.name in ('Int', 'Float'):
        return numeric[name]() if name in numeric else None
    return None


# ---------------------------------------------------------------- 检查器
class Checker:
    def __init__(self, program, filename='<source>', source=''):
        self.program = program
        self.filename = filename
        self.lines = source.split('\n') if source else []
        self.diags = []
        self._seen = set()

        self.subst = {}
        self.funcs = {}
        self.classes = {}
        self.aliases = {}
        self.variant_map = {}      # 变体名 -> (父类型名, FuncSig|None)

        self.module_scope = Scope()
        self.cur_func = None
        self.cur_class = None
        self.in_init = False
        self.loop_depth = 0
        self.type_env = {}
        self.empty_collections = []   # (node, Var, 文本)
        self.nested_funcs = []

    # ------------------------------------------------------------ 诊断
    def err(self, code, node, message, label=None, note=None, help=None):
        line = getattr(node, 'line', 0) or 0
        col = getattr(node, 'col', 1) or 1
        key = (code, line, col, message)
        if key in self._seen:
            return
        self._seen.add(key)
        self.diags.append(Diagnostic(
            code, message, line, col,
            getattr(node, 'end_col', None), getattr(node, 'end_line', None),
            label, note, help, self.filename))

    def show_type(self, ty):
        text = show(ty, self.subst)
        # 未推断出来的变量对用户没有意义，统一显示成 `_`
        out = []
        i = 0
        while i < len(text):
            if text[i] == '_' and i + 1 < len(text) and text[i + 1].isalpha():
                j = i + 1
                while j < len(text) and (text[j].isalnum() or text[j] == '_'):
                    j += 1
                if j < len(text) and text[j].isdigit():
                    while j < len(text) and text[j].isdigit():
                        j += 1
                    out.append('_')
                    i = j
                    continue
            out.append(text[i])
            i += 1
        return ''.join(out)

    def suggest(self, name, candidates):
        pool = [c for c in candidates if c and c != name]
        hits = difflib.get_close_matches(name, pool, n=1, cutoff=0.6)
        return hits[0] if hits else None

    # ------------------------------------------------------------ 类型运算
    def resolve(self, ty):
        return resolve(ty, self.subst)

    def _occurs(self, var, ty):
        ty = self.resolve(ty)
        if isinstance(ty, Var):
            return ty.uid == var.uid
        if isinstance(ty, (App, Nominal)):
            return any(self._occurs(var, a) for a in ty.args)
        if isinstance(ty, Func):
            return (any(self._occurs(var, p) for p in ty.params)
                    or self._occurs(var, ty.ret))
        if isinstance(ty, Union):
            return any(self._occurs(var, m) for m in ty.members)
        return False

    def unify(self, a, b):
        snapshot = dict(self.subst)
        if self._unify(a, b):
            return True
        self.subst.clear()
        self.subst.update(snapshot)
        return False

    def _unify(self, a, b):
        a = self.resolve(a)
        b = self.resolve(b)
        if a == b:
            return True
        if isinstance(a, Var):
            if self._occurs(a, b):
                return False
            self.subst[a.uid] = b
            return True
        if isinstance(b, Var):
            if self._occurs(b, a):
                return False
            self.subst[b.uid] = a
            return True
        if isinstance(a, Con) and a.name in ('Any', 'Error'):
            return True
        if isinstance(b, Con) and b.name in ('Any', 'Error'):
            return True
        if isinstance(a, Con) and a.name == 'Never':
            return True
        if isinstance(b, Con) and b.name == 'Never':
            return True
        if isinstance(a, Union):
            return any(self._unify(m, b) for m in a.members)
        if isinstance(b, Union):
            return any(self._unify(a, m) for m in b.members)
        if type(a) is not type(b):
            return False
        if isinstance(a, App):
            if a.name != b.name or len(a.args) != len(b.args):
                return False
            return all(self._unify(x, y) for x, y in zip(a.args, b.args))
        if isinstance(a, Nominal):
            if a.name != b.name or len(a.args) != len(b.args):
                return False
            return all(self._unify(x, y) for x, y in zip(a.args, b.args))
        if isinstance(a, Func):
            if len(a.params) != len(b.params) or a.variadic != b.variadic:
                return False
            return (all(self._unify(x, y) for x, y in zip(a.params, b.params))
                    and self._unify(a.ret, b.ret))
        return False

    def implements(self, src_name, dst_name):
        if src_name == dst_name:
            return True
        info = self.classes.get(src_name)
        if info is None:
            return False
        seen = set()
        while info is not None and info.trait and info.trait not in seen:
            if info.trait == dst_name:
                return True
            seen.add(info.trait)
            info = self.classes.get(info.trait)
        return False

    def assignable(self, src, dst):
        s = self.resolve(src)
        d = self.resolve(dst)
        if isinstance(s, Con) and s.name in ('Any', 'Error'):
            return True
        if isinstance(d, Con) and d.name in ('Any', 'Error'):
            return True
        if isinstance(s, Con) and s.name == 'Never':
            return True
        if s == d:
            return True
        if isinstance(d, Var):
            return self.unify(s, d)
        if isinstance(s, Var):
            return self.unify(s, d)
        if isinstance(d, Union):
            return any(self.assignable(s, m) for m in d.members)
        if isinstance(s, Union):
            return all(self.assignable(m, d) for m in s.members)
        if type(s) is not type(d):
            return False
        if isinstance(s, App):
            if s.name != d.name or len(s.args) != len(d.args):
                return False
            return all(self.assignable(x, y) for x, y in zip(s.args, d.args))
        if isinstance(s, Nominal):
            if s.name == d.name:
                return True
            return self.implements(s.name, d.name)
        if isinstance(s, Func):
            if len(s.params) != len(d.params):
                return False
            ok = all(self.assignable(dp, sp) for sp, dp in zip(s.params, d.params))
            return ok and self.assignable(s.ret, d.ret)
        return False

    def join(self, types, node, what='分支'):
        out = None
        for ty in types:
            out = ty if out is None else self.join2(out, ty, node, what)
        return out if out is not None else UNIT

    def join2(self, a, b, node, what='分支'):
        a = self.resolve(a)
        b = self.resolve(b)
        if a == b:
            return a
        if isinstance(a, Con) and a.name == 'Never':
            return b
        if isinstance(b, Con) and b.name == 'Never':
            return a
        if isinstance(a, Con) and a.name in ('Any', 'Error'):
            return b if isinstance(b, Con) and b.name in ('Any', 'Error') else a
        if isinstance(b, Con) and b.name in ('Any', 'Error'):
            return a
        if isinstance(a, Var):
            self.unify(a, b)
            return self.resolve(a)
        if isinstance(b, Var):
            self.unify(b, a)
            return self.resolve(b)
        if isinstance(a, Union) and any(self.assignable(b, m) for m in a.members):
            return a
        if isinstance(b, Union) and any(self.assignable(a, m) for m in b.members):
            return b
        if self.unify(a, b):
            return self.resolve(a)
        self.err('CN0419', node,
                 f'{what}类型不一致：{self.show_type(a)} 与 {self.show_type(b)}',
                 note='classnet 不会自动把不同类型并成联合类型，'
                      '不同分支必须返回同一种类型',
                 help=f'让两个分支都返回 {self.show_type(a)}，'
                      f'或者给函数标注一个显式的联合类型')
        return a

    # ------------------------------------------------------------ 类型串
    def parse_type(self, text, node, type_env=None):
        if not text:
            return ANY

        def hook(name, args):
            env = type_env if type_env is not None else self.type_env
            if not args and name in env:
                return env[name]
            if not args and name in self.aliases:
                return self.aliases[name]
            if not args and name in self.classes:
                return Nominal(name)
            return None

        try:
            return parse_type_string(text, hook)
        except TypeSyntaxError as exc:
            self.err('CN0415', node, f'无法解析类型标注 `{text}`：{exc}',
                     help='类型写成 `Int`、`List[Str]`、`Result[Int, Str]`、'
                          '`(Int, Str) -> Bool` 这样的形式')
            return ANY

    # ------------------------------------------------------------ 收集声明
    def run(self):
        self.collect()
        self.check_declarations()
        self.report_empty_collections()
        return self.diags

    def collect(self):
        stmts = self.program.stmts

        for stmt in stmts:
            if isinstance(stmt, N.Import):
                for name in stmt.names:
                    if name not in BUILTIN_NAMES:
                        self.module_scope.define(name, ANY, False)

        alias_stmts = [s for s in stmts if isinstance(s, N.TypeAlias)]
        for _ in range(2):
            for stmt in alias_stmts:
                self.aliases[stmt.name] = self.parse_type(stmt.type_, stmt)

        for stmt in stmts:
            if isinstance(stmt, N.ClassDecl):
                self.collect_class(stmt)

        for stmt in stmts:
            if isinstance(stmt, N.FunDecl):
                self.declare_fun(stmt)

    def declare_fun(self, decl, owner=None):
        sig = self.make_sig(decl, owner=owner, kind='fun')
        if owner is None:
            if sig.name in self.funcs:
                prev = self.funcs[sig.name]
                self.err('CN0306', decl,
                         f'函数 `{sig.name}` 重复定义',
                         note=f'上一次定义在 {prev.line} 行',
                         help='改名，或删掉其中一个定义')
            self.funcs[sig.name] = sig
        return sig

    def make_sig(self, decl, owner=None, kind='fun'):
        type_params = list(getattr(decl, 'type_params', []) or [])
        type_env = {name: Var(name) for name, _bound in type_params}
        params = []
        for p in decl.params:
            if p.type_:
                ty = self.parse_type(p.type_, decl, type_env)
            else:
                ty = Var(p.name or 'p')
            params.append(Param(p.name, ty, p.default is not None))
        explicit = decl.ret
        if explicit:
            ret = self.parse_type(explicit, decl, type_env)
        elif kind == 'init':
            ret = Nominal(owner) if owner else UNIT
        elif kind == 'handler':
            ret = UNIT
        elif kind == 'fun' and decl.name == 'main' and owner is None:
            # 设计文档 §2.6：main 的隐式返回类型是 Result[Unit, Error]
            ret = result_of(UNIT, ERROR)
        else:
            ret = Var('ret')
        return FuncSig(decl.name, params, ret, kind, owner, type_params, decl, decl.line)

    def collect_class(self, decl):
        info = ClassInfo(decl.name, decl.kind, decl.trait, decl)
        if decl.name in self.classes:
            self.err('CN0306', decl, f'类型 `{decl.name}` 重复定义')
        self.classes[decl.name] = info

        for f in decl.fields:
            if f.type_:
                ty = self.parse_type(f.type_, f)
            elif f.default is not None:
                ty = self.synth(f.default, Scope(self.module_scope))
            else:
                ty = Var(f.name)
            info.fields[f.name] = FieldInfo(f.name, ty, f.mutable, f.public,
                                            f.default is not None, f)
            info.field_order.append(f.name)

        for m in decl.methods:
            info.methods[m.name] = self.make_sig(m, owner=decl.name, kind='method')
        for h in decl.handlers:
            info.handlers[h.name] = self.make_sig(h, owner=decl.name, kind='handler')
        if decl.init is not None:
            info.init = self.make_sig(decl.init, owner=decl.name, kind='init')

        for name, vparams in decl.variants:
            params = []
            for p in vparams:
                ty = self.parse_type(p.type_, decl) if p.type_ else ANY
                params.append(Param(p.name, ty, p.default is not None))
            if vparams:
                sig = FuncSig(name, params, Nominal(decl.name), 'variant', decl.name,
                              (), decl, decl.line)
                info.variants[name] = sig
                self.variant_map[name] = (decl.name, sig)
            else:
                info.variants[name] = None
                self.variant_map[name] = (decl.name, None)

    # ------------------------------------------------------------ 检查入口
    def check_declarations(self):
        scope = Scope(self.module_scope)
        for stmt in self.program.stmts:
            if isinstance(stmt, N.FunDecl):
                self.check_function(self.funcs[stmt.name], stmt)
            elif isinstance(stmt, N.ClassDecl):
                self.check_class(self.classes[stmt.name], stmt)
            elif isinstance(stmt, (N.TypeAlias, N.Import)):
                continue
            else:
                self.check_stmt(stmt, scope)

    def check_class(self, info, decl):
        prev_class = self.cur_class
        self.cur_class = info
        for m in decl.methods:
            self.check_function(info.methods[m.name], m)
        if decl.init is not None:
            self.check_function(info.init, decl.init)
        for h in decl.handlers:
            self.check_function(info.handlers[h.name], h)
        self.cur_class = prev_class
        self.check_trait_conformance(info, decl)

    def check_trait_conformance(self, info, decl):
        if not info.trait:
            return
        trait = self.classes.get(info.trait)
        if trait is None:
            hit = self.suggest(info.trait, list(self.classes))
            self.err('CN0490', decl, f'未定义的类型 `{info.trait}`',
                     help=(f'你是不是想写 `{hit}`？' if hit else '先声明这个 trait'))
            return
        if trait.kind != 'trait':
            self.err('CN0490', decl,
                     f'`{info.trait}` 是 {trait.kind}，不是 trait，不能 impl',
                     note=f'`{info.trait}` 在 {trait.line} 行声明')
            return
        for name, tsig in trait.methods.items():
            sig = info.methods.get(name)
            if sig is None:
                self.err('CN0470', decl,
                         f'{info.name} 没有实现 trait {info.trait} 要求的方法 `{name}`',
                         note=f'`{info.trait}.{name}` 在 {tsig.line} 行声明',
                         help=f'补上 `fun {name}(...) -> {self.show_type(tsig.ret)}`，'
                              '或者从 trait 里删掉这个方法')
                continue
            if len(sig.params) != len(tsig.params):
                self.err('CN0470', sig.node,
                         f'方法 `{name}` 有 {len(sig.params)} 个参数，'
                         f'但 trait 要求 {len(tsig.params)} 个',
                         note=f'`{info.trait}.{name}` 在 {tsig.line} 行声明')
                continue
            for mine, want in zip(sig.params, tsig.params):
                if not self.assignable(want.ty, mine.ty):
                    self.err('CN0470', sig.node,
                             f'方法 `{name}` 的参数 `{mine.name}` 是 '
                             f'{self.show_type(mine.ty)}，'
                             f'但 trait 要求 {self.show_type(want.ty)}',
                             note='实现 trait 时参数类型必须一致')
            if not self.assignable(sig.ret, tsig.ret):
                self.err('CN0470', sig.node,
                         f'方法 `{name}` 返回 {self.show_type(sig.ret)}，'
                         f'但 trait 要求 {self.show_type(tsig.ret)}',
                         note=f'`{info.trait}.{name}` 在 {tsig.line} 行声明了返回类型')

    def check_function(self, sig, decl):
        prev = (self.cur_func, self.cur_class, self.type_env,
                self.in_init, self.loop_depth)
        self.cur_func = sig
        self.type_env = {name: Var(name) for name, _b in sig.type_params}
        self.in_init = sig.kind == 'init'
        self.loop_depth = 0

        scope = Scope(self.module_scope)
        if sig.owner:
            self.cur_class = self.classes.get(sig.owner, self.cur_class)
            scope.define('self', Nominal(sig.owner), False)
        for p in sig.params:
            scope.define(p.name, p.ty, True)

        if decl is not None and decl.body is not None:
            if getattr(decl, 'expr_body', False) and len(decl.body.stmts) == 1 \
                    and isinstance(decl.body.stmts[0], N.ExprStmt):
                # 单表达式函数：`fun f() -> Int => x` 的表达式体就是返回值
                self.check_expr(decl.body.stmts[0].expr, sig.ret, scope,
                                what='返回值')
            else:
                self.check_block(decl.body, scope, new_scope=False)

        if not sig.type_params:
            rv = self.resolve(sig.ret)
            shared = False
            if isinstance(rv, Var):
                for p in sig.params:
                    pt = self.resolve(p.ty)
                    if isinstance(pt, Var) and pt.uid == rv.uid:
                        shared = True
                        break
            if isinstance(rv, Var) and not shared:
                # 没有标注返回类型、body 里也没有 return：返回 Unit
                self.unify(sig.ret, UNIT)

        self.cur_func, self.cur_class, self.type_env, self.in_init, self.loop_depth = prev

    def check_block(self, block, scope, new_scope=True):
        inner = Scope(scope) if new_scope else scope
        for stmt in block.stmts:
            self.check_stmt(stmt, inner)
        return inner

    def check_block_value(self, block, expected, scope, what='分支'):
        """把块当成表达式，用期望类型检查它的值。"""
        inner = Scope(scope)
        for stmt in block.stmts:
            if isinstance(stmt, N.ExprStmt) and stmt is block.stmts[-1]:
                self.check_expr(stmt.expr, expected, inner)
            else:
                self.check_stmt(stmt, inner)
        if not block.stmts:
            if not self.assignable(UNIT, expected):
                self.err('CN0417', block,
                         f'{what}是空的，类型为 Unit，但这里期望 {self.show_type(expected)}')
        elif isinstance(block.stmts[-1], N.Return):
            pass
        elif not isinstance(block.stmts[-1], N.ExprStmt):
            if not self.assignable(UNIT, expected):
                self.err('CN0417', block.stmts[-1],
                         f'{what}的类型是 Unit，但这里期望 {self.show_type(expected)}')

    def block_value_type(self, block, scope):
        inner = Scope(scope)
        last = UNIT
        for stmt in block.stmts:
            if isinstance(stmt, N.ExprStmt):
                last = self.synth(stmt.expr, inner)
            else:
                self.check_stmt(stmt, inner)
        if block.stmts and isinstance(block.stmts[-1], N.Return):
            return NEVER
        return last

    # ------------------------------------------------------------ 语句
    def check_stmt(self, stmt, scope):
        if isinstance(stmt, N.Let):
            self.check_let(stmt, scope)
        elif isinstance(stmt, N.Assign):
            self.check_assign(stmt, scope)
        elif isinstance(stmt, N.Return):
            self.check_return(stmt, scope)
        elif isinstance(stmt, N.ExprStmt):
            self.synth(stmt.expr, scope)
        elif isinstance(stmt, N.For):
            ity = self.synth(stmt.iterable, scope)
            elem = self.element_type(ity, stmt.iterable)
            inner = Scope(scope)
            inner.define(stmt.name, elem, False)
            self.loop_depth += 1
            self.check_block(stmt.body, inner, new_scope=False)
            self.loop_depth -= 1
        elif isinstance(stmt, N.While):
            self.check_expr(stmt.cond, BOOL, scope)
            self.loop_depth += 1
            self.check_block(stmt.body, scope)
            self.loop_depth -= 1
        elif isinstance(stmt, (N.Break, N.Continue)):
            if self.loop_depth == 0:
                word = 'break' if isinstance(stmt, N.Break) else 'continue'
                self.err('CN0480', stmt, f'`{word}` 只能出现在循环体内')
        elif isinstance(stmt, N.FunDecl):
            sig = self.make_sig(stmt, owner=self.cur_class.name if self.cur_class else None)
            scope.define(sig.name, sig.func_type(), False)
            self.check_function(sig, stmt)
        elif isinstance(stmt, (N.ClassDecl, N.TypeAlias, N.Import)):
            pass

    def check_let(self, stmt, scope):
        declared = self.parse_type(stmt.type_, stmt) if stmt.type_ else None
        if declared is not None:
            if stmt.value is not None:
                self.check_expr(stmt.value, declared, scope)
            ty = declared
        elif stmt.value is not None:
            ty = self.synth(stmt.value, scope)
        else:
            ty = Var(stmt.name)
            self.err('CN0421', stmt, f'无法推断 `{stmt.name}` 的类型',
                     help=f'写成 `let {stmt.name}: Int = ...` 显式标注类型')
        scope.define(stmt.name, ty, stmt.mutable, stmt)

    def check_return(self, stmt, scope):
        if self.cur_func is None:
            self.err('CN0481', stmt, '`return` 不在函数体内')
            return
        ret = self.cur_func.ret
        if stmt.value is None:
            if not self.assignable(UNIT, ret):
                self.err('CN0481', stmt,
                         f'`return` 缺少返回值：{self.cur_func.name} 声明返回 '
                         f'{self.show_type(ret)}',
                         help=f'写成 `return <{self.show_type(ret)} 表达式>`')
            return
        if isinstance(self.resolve(ret), Var):
            ty = self.synth(stmt.value, scope)
            if not self.assignable(ty, ret):
                self.err('CN0417', stmt.value,
                         f'返回类型不一致：期望 {self.show_type(ret)}，'
                         f'实际为 {self.show_type(ty)}')
            return
        self.check_expr(stmt.value, ret, scope, what='返回值')

    def check_assign(self, stmt, scope):
        target = stmt.target
        if isinstance(target, N.Name):
            b = scope.lookup(target.id)
            if b is None:
                # 与解释器语义保持一致：首次赋值即声明一个不可变绑定
                ty = self.synth(stmt.value, scope)
                scope.define(target.id, ty, False, target)
                return
            vty = self.synth(stmt.value, scope)
            if stmt.op != '=':
                vty = self.binary_type(stmt.op[:-1], b.ty, vty, stmt)
            if not b.mutable:
                where = f'（在 {b.node.line} 行用 `let` 声明）' if b.node is not None else ''
                self.err('CN0301', target,
                         f'不可变绑定 `{target.id}` 不能重新赋值',
                         label=f'`{target.id}` 是不可变的',
                         note=f'`let` 绑定在初始化后不可再赋值{where}',
                         help=f'如果确实要修改，把声明改成 `var {target.id} = ...`')
                return
            if not self.assignable(vty, b.ty):
                self.err('CN0417', stmt.value,
                         f'类型不匹配：`{target.id}` 是 {self.show_type(b.ty)}，'
                         f'实际赋值为 {self.show_type(vty)}',
                         label=f'这里得到 `{self.show_type(vty)}`',
                         help=self.mismatch_help(vty, b.ty))
            return

        if isinstance(target, N.Attr):
            obj_ty = self.synth(target.obj, scope)
            info = self.class_info(obj_ty)
            if info is None:
                self.err('CN0490', target,
                         f'{self.show_type(obj_ty)} 没有字段 `{target.name}`')
                return
            field = info.fields.get(target.name)
            if field is None:
                self.err('CN0310', target,
                         f'{info.name} 没有字段 `{target.name}`',
                         help=self.member_help(info, target.name))
                return
            readonly_ok = (self.in_init and isinstance(target.obj, N.Name)
                           and target.obj.id == 'self')
            if not field.mutable and not readonly_ok:
                self.err('CN0302', target,
                         f'字段 `{target.name}` 是不可变的',
                         label=f'`{target.name}` 没有用 `var` 声明',
                         note=f'{info.name} 在 {info.line} 行声明了这个字段，'
                              '只有 `var` 字段才能在方法里修改',
                         help=f'把字段声明改成 `var {target.name}: ...`，'
                              '或者在 `init` 里一次赋值')
                return
            vty = self.synth(stmt.value, scope)
            if stmt.op != '=':
                vty = self.binary_type(stmt.op[:-1], field.ty, vty, stmt)
            if not self.assignable(vty, field.ty):
                self.err('CN0417', stmt.value,
                         f'类型不匹配：字段 `{target.name}` 是 '
                         f'{self.show_type(field.ty)}，实际赋值为 {self.show_type(vty)}',
                         help=self.mismatch_help(vty, field.ty))
            return

        if isinstance(target, N.Index):
            obj_ty = self.resolve(self.synth(target.obj, scope))
            vty = self.synth(stmt.value, scope)
            idx_ty = self.synth(target.index, scope)
            if isinstance(obj_ty, App) and obj_ty.name == 'Map':
                self.check_expr(target.index, obj_ty.args[0], scope)
                if not self.assignable(vty, obj_ty.args[1]):
                    self.err('CN0417', stmt.value,
                             f'类型不匹配：Map 的值类型是 '
                             f'{self.show_type(obj_ty.args[1])}，'
                             f'实际为 {self.show_type(vty)}')
            elif isinstance(obj_ty, App) and obj_ty.name == 'List':
                self.check_expr(target.index, INT, scope)
                if not self.assignable(vty, obj_ty.args[0]):
                    self.err('CN0417', stmt.value,
                             f'类型不匹配：List 的元素类型是 '
                             f'{self.show_type(obj_ty.args[0])}，'
                             f'实际为 {self.show_type(vty)}')
            else:
                self.err('CN0431', target,
                         f'{self.show_type(obj_ty)} 不支持下标赋值')
            return

        self.err('CN0431', target, '不支持的赋值目标',
                 help='只能给变量、字段或下标赋值')

    # ------------------------------------------------------------ 双向检查
    def check_expr(self, expr, expected, scope, what='表达式'):
        exp = self.resolve(expected)

        if isinstance(expr, N.Lambda) and isinstance(exp, Func):
            return self.check_lambda(expr, exp, scope)

        if isinstance(expr, N.ListLit) and isinstance(exp, App) and len(exp.args) == 1:
            for item in expr.items:
                self.check_expr(item, exp.args[0], scope)
            return exp

        if isinstance(expr, N.MapLit) and isinstance(exp, App) and exp.name == 'Map':
            for key, value in expr.pairs:
                self.check_expr(key, exp.args[0], scope)
                self.check_expr(value, exp.args[1], scope)
            return exp

        if isinstance(expr, N.TupleLit) and isinstance(exp, App) and exp.name == 'Tuple' \
                and len(exp.args) == len(expr.items):
            for item, want in zip(expr.items, exp.args):
                self.check_expr(item, want, scope)
            return exp

        if isinstance(expr, N.IfExpr) and not isinstance(exp, Var):
            for cond, body in expr.branches:
                self.check_expr(cond, BOOL, scope)
                self.check_block_value(body, exp, scope, what='`if` 分支')
            if expr.orelse is None:
                if not self.assignable(UNIT, exp):
                    self.err('CN0419', expr,
                             f'`if` 表达式没有 `else`，它的类型只能是 Unit，'
                             f'但这里需要 {self.show_type(exp)}',
                             note='没有 `else` 的 `if` 是一个语句，不产生值',
                             help='补上 `else:` 分支，或用 `return` 提前返回')
            else:
                self.check_block_value(expr.orelse, exp, scope, what='`else` 分支')
            return exp

        if isinstance(expr, N.MatchExpr) and not isinstance(exp, Var):
            subject = self.synth(expr.subject, scope)
            self.check_match(expr, subject, scope, expected=exp)
            return exp

        ty = self.synth(expr, scope)
        if not self.assignable(ty, exp):
            self.err('CN0417', expr,
                     f'类型不匹配：期望 {self.show_type(exp)}，'
                     f'实际为 {self.show_type(ty)}',
                     label=f'这里的类型是 `{self.show_type(ty)}`',
                     help=self.mismatch_help(ty, exp))
        return exp

    def check_lambda(self, expr, expected, scope):
        inner = Scope(scope)
        for param, want in zip(expr.params, expected.params):
            if param.type_:
                ty = self.parse_type(param.type_, expr)
            else:
                ty = want
            inner.define(param.name, ty, False)
        body_ty = self.synth(expr.body, inner)
        if not self.assignable(body_ty, expected.ret):
            self.err('CN0417', expr.body,
                     f'匿名函数返回 {self.show_type(body_ty)}，'
                     f'但这里需要 {self.show_type(expected.ret)}',
                     help=self.mismatch_help(body_ty, expected.ret))
        return expected

    def mismatch_help(self, got, want):
        g = self.resolve(got)
        w = self.resolve(want)
        if isinstance(g, Con) and isinstance(w, Con):
            if {g.name, w.name} == {'Int', 'Float'}:
                return f'classnet 不做隐式数值转换，用 `.{("to_float" if w.name == "Float" else "to_int")}()` 显式转换'
        if isinstance(w, Nominal) and w.name in self.classes \
                and self.classes[w.name].kind == 'trait' and isinstance(g, Nominal):
            return f'`{g.name}` 没有 `impl {w.name}`，在类声明里加上 `impl {w.name}`'
        if isinstance(w, App) and w.name == 'Option':
            return f'用 `Some(...)` 包一层，或把类型标注改成 {self.show_type(g)}'
        if isinstance(w, App) and w.name == 'Result':
            return '用 `Ok(...)` / `Err(...)` 构造结果，或在函数内用 `?` 提前返回'
        return f'把这里的表达式改成 {self.show_type(w)}，或者把类型标注放宽为 {self.show_type(g)}'

    # ------------------------------------------------------------ 表达式
    def synth(self, expr, scope):
        if isinstance(expr, N.Literal):
            v = expr.value
            if isinstance(v, bool):
                return BOOL
            if isinstance(v, int):
                return INT
            if isinstance(v, float):
                return FLOAT
            if isinstance(v, str):
                return STR
            return option_of(Var('opt'))

        if isinstance(expr, N.StrInterp):
            for part in expr.parts:
                if isinstance(part, str):
                    continue
                self.synth(part, scope)
            return STR

        if isinstance(expr, N.Name):
            return self.synth_name(expr, scope)

        if isinstance(expr, N.ListLit):
            if not expr.items:
                var = Var('elem')
                self.empty_collections.append((expr, var, '[]'))
                return list_of(var)
            elem = self.synth(expr.items[0], scope)
            for item in expr.items[1:]:
                elem = self.join2(elem, self.synth(item, scope), item, what='列表元素')
            return list_of(elem)

        if isinstance(expr, N.MapLit):
            if not expr.pairs:
                kvar, vvar = Var('k'), Var('v')
                self.empty_collections.append((expr, kvar, '{}'))
                return map_of(kvar, vvar)
            key_ty = self.synth(expr.pairs[0][0], scope)
            val_ty = self.synth(expr.pairs[0][1], scope)
            for key, value in expr.pairs[1:]:
                key_ty = self.join2(key_ty, self.synth(key, scope), key, what='Map 键')
                val_ty = self.join2(val_ty, self.synth(value, scope), value, what='Map 值')
            return map_of(key_ty, val_ty)

        if isinstance(expr, N.TupleLit):
            return tuple_of([self.synth(item, scope) for item in expr.items])

        if isinstance(expr, N.Unary):
            return self.synth_unary(expr, scope)

        if isinstance(expr, N.Binary):
            lty = self.synth(expr.left, scope)
            rty = self.synth(expr.right, scope)
            return self.binary_type(expr.op, lty, rty, expr)

        if isinstance(expr, N.Conditional):
            self.check_expr(expr.cond, BOOL, scope)
            a = self.synth(expr.then, scope)
            b = self.synth(expr.orelse, scope)
            return self.join([a, b], expr, what='三元表达式')

        if isinstance(expr, N.Assign):
            self.check_assign(expr, scope)
            target = expr.target
            if isinstance(target, N.Name):
                found = scope.lookup(target.id)
                return found.ty if found else ANY
            return ANY

        if isinstance(expr, N.Attr):
            return self.synth_attr(expr, scope)

        if isinstance(expr, N.Index):
            obj_ty = self.resolve(self.synth(expr.obj, scope))
            if isinstance(obj_ty, App) and obj_ty.name in ('List', 'Set'):
                self.check_expr(expr.index, INT, scope)
                return obj_ty.args[0]
            if isinstance(obj_ty, App) and obj_ty.name == 'Map':
                self.check_expr(expr.index, obj_ty.args[0], scope)
                return obj_ty.args[1]
            if isinstance(obj_ty, App) and obj_ty.name == 'Tuple':
                if isinstance(expr.index, N.Literal) and isinstance(expr.index.value, int):
                    i = expr.index.value
                    if 0 <= i < len(obj_ty.args):
                        return obj_ty.args[i]
                self.err('CN0431', expr.index, 'Tuple 下标必须是编译期常量')
                return ANY
            if isinstance(obj_ty, Con) and obj_ty.name == 'Str':
                self.check_expr(expr.index, INT, scope)
                return STR
            self.err('CN0431', expr,
                     f'{self.show_type(obj_ty)} 不支持下标访问',
                     help='List 用 `[i]`，Map 用 `[key]`，Option 用 `??` 或 `match`')
            return ANY

        if isinstance(expr, N.Call):
            return self.synth_call(expr, scope)

        if isinstance(expr, N.Lambda):
            params = []
            inner = Scope(scope)
            for p in expr.params:
                ty = self.parse_type(p.type_, expr) if p.type_ else Var(p.name)
                params.append(ty)
                inner.define(p.name, ty, False)
            return Func(params, self.synth(expr.body, inner))

        if isinstance(expr, N.IfExpr):
            types = []
            for cond, body in expr.branches:
                self.check_expr(cond, BOOL, scope)
                types.append(self.block_value_type(body, scope))
            if expr.orelse is None:
                return UNIT
            types.append(self.block_value_type(expr.orelse, scope))
            return self.join(types, expr, what='`if` 分支')

        if isinstance(expr, N.MatchExpr):
            subject = self.synth(expr.subject, scope)
            return self.check_match(expr, subject, scope)

        if isinstance(expr, N.Try):
            return self.synth_try(expr, scope)

        if isinstance(expr, N.Spawn):
            return self.synth_spawn(expr, scope)

        if isinstance(expr, N.MessageOp):
            return self.synth_message(expr, scope)

        if isinstance(expr, N.Await):
            inner = self.resolve(self.synth(expr.expr, scope))
            if isinstance(inner, App) and inner.name == 'Future':
                return result_of(inner.args[0], CALL_ERROR)
            self.err('CN0440', expr,
                     f'`await` 需要一个 Future，实际得到 {self.show_type(inner)}',
                     help='先 `let f = ask actor Msg(...)`，再 `await f`')
            return ANY

        if isinstance(expr, N.Select):
            return self.synth_select(expr, scope)

        return ANY

    def synth_name(self, expr, scope):
        name = expr.id
        binding = scope.lookup(name)
        if binding is not None:
            return binding.ty
        if name in self.funcs:
            return self.instantiate(self.funcs[name].func_type())
        if name in BUILTIN_NAMES:
            return _builtin_value(name)
        if name in self.variant_map:
            parent, sig = self.variant_map[name]
            if sig is None:
                return Nominal(parent)
            self.err('CN0462', expr,
                     f'变体 `{name}` 需要 {len(sig.params)} 个参数',
                     help=f'写成 `{name}({", ".join(p.name for p in sig.params)})`')
            return Nominal(parent)
        if name in self.classes:
            info = self.classes[name]
            if info.kind == 'trait':
                self.err('CN0490', expr, f'`{name}` 是 trait，不能当作值使用',
                         help=f'用实现了 `{name}` 的具体类型')
            return Nominal(name)
        if name in self.aliases:
            return self.aliases[name]
        self.err('CN0300', expr, f'未定义的名称 `{name}`',
                 help=self.undefined_help(name, scope))
        return ANY

    def undefined_help(self, name, scope):
        pool = set(scope.names()) | set(self.funcs) | set(self.classes) \
            | set(self.variant_map) | set(BUILTIN_NAMES)
        hit = self.suggest(name, pool)
        if hit:
            return f'你是不是想写 `{hit}`？'
        return '检查拼写，或者先用 `let` / `fun` 声明它'

    def synth_unary(self, expr, scope):
        ty = self.resolve(self.synth(expr.operand, scope))
        if expr.op == 'not':
            if not self.assignable(ty, BOOL):
                self.err('CN0417', expr.operand,
                         f'`not` 需要 Bool，实际得到 {self.show_type(ty)}',
                         note='classnet 没有真值判断，条件必须是 Bool')
            return BOOL
        if isinstance(ty, Con) and ty.name in ('Int', 'Float'):
            return ty
        self.err('CN0430', expr,
                 f'`{expr.op}` 不能用于 {self.show_type(ty)}')
        return ANY

    def binary_type(self, op, lty, rty, node):
        l = self.resolve(lty)
        r = self.resolve(rty)

        # 已经有别的错误（未定义名称等）时不要连锁报错
        if self._unknown(l) or self._unknown(r):
            return ANY

        if op in ('and', 'or'):
            self.check_operand(l, BOOL, node)
            self.check_operand(r, BOOL, node)
            return BOOL

        if op in ('==', '!='):
            if not (self.assignable(l, r) or self.assignable(r, l)):
                self.err('CN0430', node,
                         f'`{op}` 两边的类型不同：'
                         f'{self.show_type(l)} 与 {self.show_type(r)}',
                         help='classnet 不做隐式数值转换，先把两边转成同一种类型')
            return BOOL

        if op in ('<', '<=', '>', '>='):
            if isinstance(l, Con) and isinstance(r, Con) and l.name == r.name \
                    and l.name in ('Int', 'Float', 'Str'):
                return BOOL
            self.err('CN0430', node,
                     f'`{op}` 只能比较两个 Int、两个 Float 或两个 Str，'
                     f'实际是 {self.show_type(l)} 与 {self.show_type(r)}')
            return BOOL

        if op == 'is':
            return BOOL

        if op in ('..', '..<', '..='):
            self.check_operand(l, INT, node)
            self.check_operand(r, INT, node)
            return range_of(INT)

        if op == '??':
            if isinstance(l, App) and l.name == 'Option':
                inner = l.args[0]
                if not self.assignable(r, inner):
                    self.err('CN0417', node,
                             f'`??` 的右侧应该是 {self.show_type(inner)}，'
                             f'实际为 {self.show_type(r)}',
                             help='`??` 左边是 Option[T]，右边必须也是 T')
                return inner
            self.err('CN0430', node,
                     f'`??` 左边必须是 Option，实际是 {self.show_type(l)}',
                     help='用 `match` 或 `.unwrap_or(...)` 处理 Result；'
                          '`??` 只用于 Option')
            return ANY

        # 数值与字符串的算术
        if op in ('+', '-', '*', '/', '%', '**'):
            if isinstance(l, Con) and isinstance(r, Con):
                if l.name == r.name and l.name in ('Int', 'Float'):
                    return l
                if op == '**' and l.name == 'Float' and r.name == 'Int':
                    # 指数写成整数字面量是常见写法：`self.x ** 2`
                    return FLOAT
                if l.name == 'Str' and r.name == 'Str' and op == '+':
                    return STR
                if l.name == 'Bool' and r.name == 'Bool':
                    pass
            if isinstance(l, App) and isinstance(r, App) \
                    and l.name == r.name == 'List' and op == '+':
                return list_of(self.join2(l.args[0], r.args[0], node, what='列表元素'))
            self.err('CN0430', node,
                     f'`{op}` 不能用于 {self.show_type(l)} 与 {self.show_type(r)}',
                     note='classnet 不做隐式数值转换，`Int` 与 `Float` 必须显式转换',
                     help='用 `.to_float()` 或 `.to_int()` 把两边转成同一种类型')
            return ANY

        return ANY

    def _unknown(self, ty):
        return isinstance(ty, Var) or (isinstance(ty, Con) and ty.name in ('Any', 'Error'))

    def check_operand(self, ty, want, node):
        if self._unknown(ty):
            return
        if not self.assignable(ty, want):
            self.err('CN0417', node,
                     f'这里需要 {self.show_type(want)}，实际得到 {self.show_type(ty)}',
                     help=self.mismatch_help(ty, want))

    def element_type(self, ty, node):
        t = self.resolve(ty)
        if isinstance(t, App) and t.name in ('List', 'Set', 'Range'):
            return t.args[0]
        if isinstance(t, App) and t.name == 'Map':
            return tuple_of(t.args)
        if isinstance(t, Con) and t.name == 'Str':
            return STR
        self.err('CN0471', node,
                 f'{self.show_type(t)} 不能用于 `for` 循环',
                 help='可以遍历 List、Map、Set、Range 和 Str')
        return ANY

    def synth_attr(self, expr, scope):
        obj_ty = self.synth(expr.obj, scope)
        if expr.optional:
            inner = self.resolve(obj_ty)
            if isinstance(inner, App) and inner.name == 'Option':
                return option_of(self.attr_type(inner.args[0], expr))
            return option_of(self.attr_type(obj_ty, expr))
        return self.attr_type(obj_ty, expr)

    def attr_type(self, obj_ty, expr):
        ty = self.resolve(obj_ty)
        name = expr.name

        if isinstance(ty, Nominal):
            info = self.classes.get(ty.name)
            if info is None:
                if ty.name == 'CallError' and name == 'message':
                    return STR
                return ANY
            field = info.fields.get(name)
            if field is not None:
                return field.ty
            sig = self.method_sig(info, name)
            if sig is not None:
                return self.instantiate(sig.func_type())
            self.err('CN0310', expr,
                     f'{info.name} 没有成员 `{name}`',
                     help=self.member_help(info, name))
            return ANY

        if isinstance(ty, App):
            fn = builtin_method(ty, name)
            if fn is not None:
                return fn
            self.err('CN0310', expr,
                     f'{self.show_type(ty)} 没有方法 `{name}`',
                     help=self.method_help(ty, name))
            return ANY

        if isinstance(ty, Con):
            fn = primitive_method(ty, name)
            if fn is not None:
                return fn
            self.err('CN0310', expr,
                     f'{self.show_type(ty)} 没有方法 `{name}`',
                     help=self.method_help(ty, name))
            return ANY

        if isinstance(ty, Var):
            return ANY

        self.err('CN0310', expr, f'{self.show_type(ty)} 没有成员 `{name}`')
        return ANY

    def method_sig(self, info, name):
        sig = info.methods.get(name)
        if sig is not None:
            return sig
        if info.trait:
            trait = self.classes.get(info.trait)
            if trait is not None:
                return trait.methods.get(name)
        return None

    def member_help(self, info, name):
        pool = list(info.fields) + list(info.methods)
        if info.trait and info.trait in self.classes:
            pool += list(self.classes[info.trait].methods)
        hit = self.suggest(name, pool)
        if hit:
            return f'你是不是想写 `{hit}`？'
        return f'{info.name} 的成员有：{", ".join(pool) or "（无）"}'

    def method_help(self, ty, name):
        if isinstance(ty, App) and ty.name == 'List':
            pool = ['len', 'push', 'pop', 'first', 'last', 'map', 'filter',
                    'sum', 'join', 'contains', 'sort', 'reverse', 'slice']
        elif isinstance(ty, App) and ty.name == 'Map':
            pool = ['len', 'get', 'keys', 'values', 'contains', 'is_empty']
        elif isinstance(ty, App) and ty.name == 'Option':
            pool = ['is_some', 'is_none', 'unwrap_or', 'map']
        elif isinstance(ty, App) and ty.name == 'Result':
            pool = ['is_ok', 'is_err', 'unwrap_or', 'map']
        elif isinstance(ty, Con) and ty.name == 'Str':
            pool = ['len', 'chars', 'upper', 'lower', 'trim', 'split', 'contains',
                    'starts_with', 'ends_with', 'replace', 'to_int', 'to_float']
        elif isinstance(ty, Con) and ty.name in ('Int', 'Float'):
            pool = ['to_float', 'to_int', 'to_str', 'abs', 'sqrt', 'round',
                    'min', 'max']
        else:
            pool = []
        hit = self.suggest(name, pool)
        if hit:
            return f'你是不是想写 `{hit}`？'
        if pool:
            return f'可用的方法有：{", ".join(pool)}'
        return '这个类型没有方法'

    # ------------------------------------------------------------ 调用
    def synth_call(self, expr, scope):
        callee = expr.callee
        if isinstance(callee, N.Name):
            name = callee.id
            if name == '__comprehension__':
                return self.check_comprehension(expr, scope)
            if name in self.variant_map:
                parent, sig = self.variant_map[name]
                if sig is None:
                    self.err('CN0418', expr,
                             f'变体 `{name}` 不接受参数',
                             help=f'直接写 `{name}`，不要写成 `{name}()`')
                    return Nominal(parent)
                self.check_args(sig.params, expr.args, expr, scope,
                                called=f'变体 {name}')
                return Nominal(parent)
            if name in self.classes:
                return self.call_ctor(self.classes[name], expr, scope)
            b = scope.lookup(name)
            if b is None and name in self.funcs:
                sig = self.funcs[name]
                inst = self.instantiate(sig.func_type())
                merged = [Param(p.name, t, p.has_default)
                          for p, t in zip(sig.params, inst.params)]
                self.check_args_typed(inst, expr.args, expr, scope,
                                      called=f'函数 {sig.name}', params=merged)
                return inst.ret
        if isinstance(callee, N.Attr):
            # 方法调用单独走一条路，这样"参数名"能出现在诊断里
            obj_ty = self.synth(callee.obj, scope)
            fn_ty, named, label = self.attr_callee(obj_ty, callee)
            return self.call_value(fn_ty, expr, scope, named=named, called=label)
        return self.call_value(self.synth(callee, scope), expr, scope)

    def attr_callee(self, obj_ty, attr):
        ty = self.resolve(obj_ty)
        if isinstance(ty, Nominal) and ty.name in self.classes:
            info = self.classes[ty.name]
            sig = self.method_sig(info, attr.name)
            if sig is not None:
                inst = self.instantiate(sig.func_type())
                named = [Param(p.name, t, p.has_default)
                         for p, t in zip(sig.params, inst.params)]
                return inst, named, f'方法 {info.name}.{attr.name}'
        return self.attr_type(obj_ty, attr), None, f'方法 {attr.name}'

    def call_ctor(self, info, expr, scope):
        if info.kind == 'trait':
            self.err('CN0490', expr, f'`{info.name}` 是 trait，不能被实例化',
                     help=f'用实现了 `{info.name}` 的 class')
            return Nominal(info.name)
        if info.kind == 'sealed':
            self.err('CN0490', expr,
                     f'`{info.name}` 是 sealed 类型，要用它的 case 构造',
                     note='sealed 类型只有声明里列出的那几个变体',
                     help='例如 ' + (f'`{list(info.variants)[0]}(...)`'
                                    if info.variants else '`case ...`'))
            return Nominal(info.name)
        params = self.ctor_params(info)
        self.check_args(params, expr.args, expr, scope, called=f'构造 {info.name}')
        return Nominal(info.name)

    def ctor_params(self, info):
        if info.init is not None:
            return list(info.init.params)
        params = []
        for name in info.field_order:
            field = info.fields[name]
            params.append(Param(name, field.ty, field.has_default))
        return params

    def check_args(self, params, args, call, scope, called='函数'):
        self.check_args_typed(
            Func([p.ty for p in params], ANY), args, call, scope, called=called,
            params=params)

    def check_args_typed(self, fn, args, call, scope, called='函数', params=None):
        if params is None:
            params = [Param(f'#{i + 1}', t) for i, t in enumerate(fn.params)]
        if fn.variadic and params:
            for arg in args:
                if arg.name is not None:
                    self.err('CN0418', call, f'{called} 不接受命名参数')
                    continue
                self.check_expr(arg.value, params[0].ty, scope)
            return
        used = [False] * len(params)
        next_pos = 0
        for arg in args:
            if arg.name is not None:
                idx = None
                for i, p in enumerate(params):
                    if p.name == arg.name:
                        idx = i
                        break
                if idx is None:
                    pool = [p.name for p in params]
                    hit = self.suggest(arg.name, pool)
                    self.err('CN0418', arg.value,
                             f'{called} 没有名为 `{arg.name}` 的参数',
                             help=(f'你是不是想写 `{hit}:`？' if hit
                                   else f'可用的参数有：{", ".join(pool) or "（无）"}'))
                    continue
                if used[idx]:
                    self.err('CN0418', arg.value,
                             f'参数 `{arg.name}` 被重复传入')
                    continue
                used[idx] = True
                self.check_expr(arg.value, params[idx].ty, scope)
                continue
            while next_pos < len(params) and used[next_pos]:
                next_pos += 1
            if next_pos >= len(params):
                self.err('CN0418', arg.value,
                         f'{called} 的参数过多：最多接受 {len(params)} 个，'
                         f'实际传入 {len(args)} 个',
                         help=self.signature_help(params))
                continue
            used[next_pos] = True
            self.check_expr(arg.value, params[next_pos].ty, scope)
            next_pos += 1
        missing = [p.name for i, p in enumerate(params)
                   if not used[i] and not p.has_default]
        if missing:
            self.err('CN0418', call,
                     f'{called} 缺少参数 {", ".join(f"`{m}`" for m in missing)}',
                     help=self.signature_help(params))

    @staticmethod
    def signature_help(params):
        inner = ', '.join(
            f'{p.name}: {show(p.ty)}' + (' = ...' if p.has_default else '')
            for p in params)
        return f'签名是 ({inner})'

    def call_value(self, fn_ty, expr, scope, named=None, called='函数值'):
        fn = self.resolve(fn_ty)
        if isinstance(fn, Func):
            inst = self.instantiate(fn)
            params = None
            if named is not None and len(named) == len(inst.params):
                params = [Param(p.name, t, p.has_default)
                          for p, t in zip(named, inst.params)]
            self.check_args_typed(inst, expr.args, expr, scope, called=called,
                                  params=params)
            return inst.ret
        if isinstance(fn, Con) and fn.name in ('Any', 'Error'):
            for arg in expr.args:
                self.synth(arg.value, scope)
            return ANY
        self.err('CN0432', expr,
                 f'{self.show_type(fn)} 不能被调用',
                 help='只有函数和类型构造器可以加括号调用')
        return ANY

    def instantiate(self, fn):
        if not isinstance(fn, Func) or not fn.typevars:
            return fn
        mapping = {}

        def go(ty):
            ty = self.resolve(ty)
            if isinstance(ty, Var):
                if ty.hint in fn.typevars:
                    if ty.uid not in mapping:
                        mapping[ty.uid] = Var(ty.hint)
                    return mapping[ty.uid]
                return ty
            if isinstance(ty, App):
                return App(ty.name, [go(a) for a in ty.args])
            if isinstance(ty, Nominal) and ty.args:
                return Nominal(ty.name, [go(a) for a in ty.args])
            if isinstance(ty, Func):
                return Func([go(p) for p in ty.params], go(ty.ret),
                            ty.variadic, ty.typevars)
            if isinstance(ty, Union):
                return Union([go(m) for m in ty.members])
            return ty

        return Func([go(p) for p in fn.params], go(fn.ret), fn.variadic)

    # ------------------------------------------------------------ 推导式
    def check_comprehension(self, call, scope):
        if len(call.args) < 4:
            return list_of(ANY)
        first, name_node, iterable, guard = [a.value for a in call.args[:4]]
        ity = self.synth(iterable, scope)
        elem = self.element_type(ity, iterable)
        inner = Scope(scope)
        if isinstance(name_node, N.Name):
            inner.define(name_node.id, elem, False)
        if guard is not None:
            self.check_expr(guard, BOOL, inner)
        return list_of(self.synth(first, inner))

    # ------------------------------------------------------------ 模式匹配
    def check_match(self, expr, subject, scope, expected=None):
        subj = self.resolve(subject)
        covered = set()
        wildcard = False
        results = []
        for case in expr.cases:
            inner = Scope(scope)
            self.check_pattern(case.pattern, subj, inner, expr)
            if case.guard is not None:
                self.check_expr(case.guard, BOOL, inner)
            elif isinstance(case.pattern, (N.PWildcard, N.PBind)):
                wildcard = True
            elif isinstance(case.pattern, N.PType):
                covered.add(case.pattern.name)
            elif isinstance(case.pattern, N.PLiteral) \
                    and isinstance(case.pattern.value, bool):
                covered.add('true' if case.pattern.value else 'false')
            if expected is not None:
                self.check_block_value(case.body, expected, inner, what='`case` 分支')
                results.append(expected)
            else:
                results.append(self.block_value_type(case.body, inner))
        if not wildcard:
            self.report_non_exhaustive(subj, covered, expr)
        return self.join(results, expr, what='`match` 分支')

    def check_pattern(self, pat, subj, scope, ctx):
        if isinstance(pat, N.PWildcard):
            return
        if isinstance(pat, N.PBind):
            scope.define(pat.name, subj, False)
            return
        if isinstance(pat, N.PLiteral):
            lit = pat.value
            if isinstance(lit, bool):
                got = BOOL
            elif isinstance(lit, int):
                got = INT
            elif isinstance(lit, float):
                got = FLOAT
            elif isinstance(lit, str):
                got = STR
            else:
                got = option_of(Var('opt'))
            if not (self.assignable(got, subj) or self.assignable(subj, got)):
                self.err('CN0460', pat,
                         f'模式 `{lit}` 的类型 {self.show_type(got)} '
                         f'与匹配对象 {self.show_type(subj)} 不一致')
            return
        if not isinstance(pat, N.PType):
            return

        name = pat.name
        if isinstance(subj, Nominal) and subj.name in self.classes:
            info = self.classes[subj.name]
            if info.kind == 'sealed':
                if name not in info.variants:
                    hit = self.suggest(name, list(info.variants))
                    self.err('CN0460', pat,
                             f'{info.name} 没有变体 `{name}`',
                             help=(f'你是不是想写 `{hit}`？' if hit
                                   else f'可用的变体有：{", ".join(info.variants)}'))
                    return
                sig = info.variants[name]
                if sig is None:
                    if pat.subs:
                        self.err('CN0461', pat,
                                 f'变体 `{name}` 没有字段，不能解构')
                    return
                self.bind_pattern_args(pat, sig.params, sig.name, scope)
                return
            if info.kind in ('class', 'data', 'actor'):
                params = self.ctor_params(info)
                self.bind_pattern_args(pat, params, name, scope)
                return
        if isinstance(subj, App) and subj.name == 'Option':
            if name == 'Some':
                self.bind_pattern_args(pat, [Param('value', subj.args[0])], name, scope)
            elif name == 'None':
                if pat.subs:
                    self.err('CN0461', pat, '`None` 没有字段')
            else:
                self.err('CN0460', pat,
                         f'Option 的模式只有 `Some(...)` 和 `None`，'
                         f'实际写了 `{name}`')
            return
        if isinstance(subj, App) and subj.name == 'Result':
            if name == 'Ok':
                self.bind_pattern_args(pat, [Param('value', subj.args[0])], name, scope)
            elif name == 'Err':
                self.bind_pattern_args(pat, [Param('error', subj.args[1])], name, scope)
            else:
                self.err('CN0460', pat,
                         f'Result 的模式只有 `Ok(...)` 和 `Err(...)`，'
                         f'实际写了 `{name}`')
            return
        if name not in self.classes and name not in ('Some', 'None', 'Ok', 'Err'):
            self.err('CN0460', pat, f'模式里出现了未知类型 `{name}`',
                     help='模式只能写已知的类型名、变体名或字面量')
            return
        if not self.assignable(Nominal(name), subj) and not isinstance(subj, Var):
            self.err('CN0460', pat,
                     f'模式 `{name}` 与匹配对象 {self.show_type(subj)} 不兼容')

    def bind_pattern_args(self, pat, params, what, scope):
        if len(pat.subs) != len(params):
            self.err('CN0461', pat,
                     f'`{what}` 需要 {len(params)} 个字段，实际匹配了 '
                     f'{len(pat.subs)} 个',
                     help='字段依次是 ' + ', '.join(p.name for p in params))
            return
        for sub, param in zip(pat.subs, params):
            self.check_sub_pattern(sub, param.ty, scope)

    def check_sub_pattern(self, pat, ty, scope):
        if isinstance(pat, N.PBind):
            scope.define(pat.name, ty, False)
        elif isinstance(pat, N.PWildcard):
            return
        elif isinstance(pat, N.PType):
            self.check_pattern(pat, ty, scope, None)

    def report_non_exhaustive(self, subj, covered, expr):
        info = None
        missing = []
        if isinstance(subj, Nominal) and subj.name in self.classes:
            info = self.classes[subj.name]
            if info.kind == 'sealed':
                missing = [v for v in info.variants if v not in covered]
        if not missing and isinstance(subj, App):
            if subj.name == 'Option':
                missing = [v for v in ('Some', 'None') if v not in covered]
            elif subj.name == 'Result':
                missing = [v for v in ('Ok', 'Err') if v not in covered]
        if not missing and isinstance(subj, Con) and subj.name == 'Bool':
            missing = [v for v in ('true', 'false') if v not in covered]
        if not missing:
            return
        label = '缺少 ' + '、'.join(f'`case {m}`' for m in missing)
        if info is not None:
            note = (f'`{info.name}` 在 {info.line} 行声明为 sealed，'
                    f'共有 {len(info.variants)} 个变体')
        else:
            note = f'`{self.show_type(subj)}` 的全部可能取值都要处理'
        self.err('CN0455', expr,
                 f'非穷尽匹配：缺少 {"、".join(missing)}',
                 label=label, note=note,
                 help='补上缺失的分支，或者加一个 `case _:` 兜底')

    # ------------------------------------------------------------ Result / Option
    def synth_try(self, expr, scope):
        ty = self.resolve(self.synth(expr.expr, scope))
        if isinstance(ty, App) and ty.name == 'Result':
            self.require_try(ty.args[1], expr, 'Result')
            return ty.args[0]
        if isinstance(ty, App) and ty.name == 'Option':
            self.require_try(option_of(ty.args[0]), expr, 'Option')
            return ty.args[0]
        self.err('CN0452', expr,
                 f'`?` 只能用于 Result 或 Option，实际是 {self.show_type(ty)}',
                 help='`?` 的语义是「出错就提前返回」，所以操作数必须是结果类型')
        return ANY

    def require_try(self, err_ty, node, kind):
        if self.cur_func is None:
            self.err('CN0451', node, '`?` 只能出现在函数体内')
            return
        ret = self.resolve(self.cur_func.ret)
        if isinstance(ret, App) and ret.name == kind:
            want = ret.args[1] if kind == 'Result' else ret.args[0]
            if kind == 'Result' and not self.assignable(err_ty, want):
                self.err('CN0417', node,
                         f'`?` 传播的错误类型是 {self.show_type(err_ty)}，'
                         f'但 {self.cur_func.name} 返回的错误类型是 '
                         f'{self.show_type(want)}',
                         note='错误类型必须能被函数的错误类型接收',
                         help='把错误类型加进联合类型，'
                              '或者用 `match` 就地处理这个错误')
            return
        if isinstance(ret, Var):
            self.err('CN0451', node,
                     f'`?` 需要 {self.cur_func.name} 有明确的返回类型',
                     help=f'加上 `-> Result[{self.show_type(self.resolve(err_ty))}]` 之类的标注')
            return
        self.err('CN0451', node,
                 f'`?` 只能用在返回 {kind} 的函数里，'
                 f'但 {self.cur_func.name} 返回 {self.show_type(ret)}',
                 help=f'把 {self.cur_func.name} 的返回类型改成 {kind}[...]，'
                      '或者用 `match` 就地处理')

    # ------------------------------------------------------------ 并发原语
    def synth_spawn(self, expr, scope):
        info = self.classes.get(expr.target)
        if info is None:
            hit = self.suggest(expr.target, list(self.classes))
            self.err('CN0490', expr, f'未定义的类型 `{expr.target}`',
                     help=(f'你是不是想写 `{hit}`？' if hit
                           else '先声明这个 actor'))
            return ANY
        if info.kind != 'actor':
            self.err('CN0490', expr,
                     f'`{expr.target}` 是 {info.kind}，不是 actor',
                     help='`spawn` 只能创建 actor')
            return Nominal(info.name)
        self.check_args(self.ctor_params(info), expr.args, expr, scope,
                        called=f'启动 {info.name}')
        return Nominal(info.name)

    def synth_message(self, expr, scope):
        ref_ty = self.resolve(self.synth(expr.ref, scope))
        info = None
        if isinstance(ref_ty, Nominal):
            info = self.classes.get(ref_ty.name)
        if info is None or info.kind != 'actor':
            self.err('CN0490', expr,
                     f'只能向 actor 发送消息，实际是 {self.show_type(ref_ty)}',
                     help='先用 `let ref = spawn MyActor(...)` 拿到 actor 引用')
            for arg in expr.args:
                self.synth(arg.value, scope)
            return UNIT if expr.kind == 'send' else future_of(ANY)

        sig = info.handlers.get(expr.message)
        if sig is None:
            hit = self.suggest(expr.message, list(info.handlers))
            self.err('CN0441', expr,
                     f'actor `{info.name}` 没有消息 `{expr.message}`',
                     help=(f'你是不是想发 `{hit}(...)`？' if hit
                           else '可用的消息有：'
                                + (', '.join(info.handlers) or '（无）')))
            return UNIT if expr.kind == 'send' else future_of(ANY)

        self.check_args(sig.params, expr.args, expr, scope,
                        called=f'{info.name}.{sig.name}')

        if expr.kind == 'send':
            if not self.assignable(UNIT, sig.ret):
                self.err('CN0442', expr,
                         f'`send` 只能发给返回 Unit 的处理器，'
                         f'而 {sig.name} 返回 {self.show_type(sig.ret)}',
                         note='`send` 是单向投递，不等待回复，因此不能取回返回值',
                         help=f'如果确实需要返回值，改用 `ask {expr.ref.id if isinstance(expr.ref, N.Name) else "ref"} {sig.name}(...)`')
            return UNIT

        if self.assignable(UNIT, sig.ret):
            self.err('CN0443', expr,
                     f'`ask` 只能用于有返回值的处理器，而 {sig.name} 返回 Unit',
                     note='`ask` 会等待回复，处理器必须有返回值',
                     help='如果不需要回复，改用 `send`')
            return future_of(ANY)
        return future_of(sig.ret)

    def synth_select(self, expr, scope):
        if not expr.clauses:
            self.err('CN0445', expr, '`select` 至少需要一个 `case await ...` 分支')
        for clause in expr.clauses:
            ty = self.resolve(self.synth(clause.future, scope))
            inner = Scope(scope)
            if isinstance(ty, App) and ty.name == 'Future':
                bound = result_of(ty.args[0], CALL_ERROR)
            else:
                self.err('CN0440', clause.future,
                         f'`select` 的 case 需要 Future，'
                         f'实际得到 {self.show_type(ty)}')
                bound = ANY
            if clause.name:
                inner.define(clause.name, bound, False)
            self.check_block(clause.body, inner)
        if expr.timeout is not None and expr.timeout_body is not None:
            self.check_expr(expr.timeout, INT, scope, what='超时时间')
            self.check_block(expr.timeout_body, scope)
        elif expr.timeout is not None:
            self.err('CN0445', expr.timeout, '`after` 必须带一个分支体')
        return UNIT

    # ------------------------------------------------------------ 收尾
    def class_info(self, ty):
        t = self.resolve(ty)
        if isinstance(t, Nominal):
            return self.classes.get(t.name)
        return None

    def report_empty_collections(self):
        reported = set()
        for node, var, text in self.empty_collections:
            if not isinstance(self.resolve(var), Var):
                continue
            if id(node) in reported:
                continue
            reported.add(id(node))
            self.err('CN0421', node,
                     f'无法推断 `{text}` 的元素类型',
                     note='空集合本身不带元素类型信息',
                     help='写成 `let empty: List[Str] = []` 显式标注类型')


