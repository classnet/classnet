"""classnet v0.1 —— 树遍历解释器核心。"""

from . import nodes as N
from .builtins import call_method, install_globals
from .errors import (BreakSignal, ContinueSignal, ImmutableErr, ImmutableFieldErr,
                     NameErr, PropagateSignal, ReturnSignal, RuntimeErr, TypeErr)
from .runtime import ActorRef, ActorRuntime, Future, deep_copy
from .values import (NONE, UNIT, BoundMethod, ClassDef, Err, Function, Instance,
                     NativeFunction, NoneOpt, Ok, RangeVal, Some, format_value)

MAX_STEPS = 5_000_000


class Binding:
    __slots__ = ('value', 'mutable')

    def __init__(self, value, mutable=True):
        self.value = value
        self.mutable = mutable


class Env:
    __slots__ = ('vars', 'parent', 'filename')

    def __init__(self, parent=None, filename='<source>'):
        self.vars = {}
        self.parent = parent
        self.filename = filename

    def define(self, name, value, mutable=True):
        self.vars[name] = Binding(value, mutable)

    def find(self, name):
        env = self
        while env is not None:
            b = env.vars.get(name)
            if b is not None:
                return b
            env = env.parent
        return None

    def get(self, name, line=0):
        b = self.find(name)
        if b is None:
            raise NameErr(f'未定义的名称 `{name}`', line, self.filename)
        return b.value

    def assign(self, name, value, line=0):
        b = self.find(name)
        if b is None:
            raise NameErr(f'未定义的名称 `{name}`，请先用 let/var 声明', line, self.filename)
        if not b.mutable:
            raise ImmutableErr(f'不可变绑定 `{name}` 不能重新赋值', line, self.filename)
        b.value = value

    def root(self):
        env = self
        while env.parent is not None:
            env = env.parent
        return env


class BoundNative:
    __slots__ = ('obj', 'name')

    def __init__(self, obj, name):
        self.obj = obj
        self.name = name

    def __cnet_repr__(self):
        return f'<method {self.name}>'


def truthy(v):
    if v is UNIT or v is None:
        return False
    if v is NONE:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, (str, list, dict)):
        return len(v) > 0
    return True


def equal(a, b):
    if a is NONE or b is NONE:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, Instance) and isinstance(b, Instance):
        if a.cls is not b.cls:
            return False
        return a.fields == b.fields
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(equal(x, y) for x, y in zip(a, b))
    return a == b


class Interpreter:
    def __init__(self, filename='<source>', globals_env=None):
        self.filename = filename
        if globals_env is None:
            self.globals = Env(None, filename)
            install_globals(self)
        else:
            self.globals = globals_env
        self.steps = 0

    def fork(self):
        return Interpreter(self.filename, self.globals)

    # ---------------------------------------------------------------- 驱动
    def run(self, program):
        try:
            for stmt in program.stmts:
                self.exec_stmt(stmt, self.globals)
            main_fn = self.globals.find('main')
            if main_fn is not None and isinstance(main_fn.value, Function):
                try:
                    result = self.call_function(main_fn.value, [], {})
                except PropagateSignal as p:
                    result = p.value
                if isinstance(result, Err):
                    print(format_value(result))
                    return 1
        except (RuntimeErr, NameErr, TypeErr, ImmutableErr, ImmutableFieldErr) as e:
            print(e.render())
            return 1
        return 0

    # ---------------------------------------------------------------- 语句
    def exec_block(self, block, env):
        scope = Env(env, self.filename)
        result = UNIT
        for stmt in block.stmts:
            result = self.exec_stmt(stmt, scope)
        return result

    def exec_stmt(self, node, env):
        method = getattr(self, 'st_' + type(node).__name__, None)
        if method is None:
            raise RuntimeErr(f'无法执行语句 {type(node).__name__}', node.line, self.filename)
        return method(node, env)

    def st_ExprStmt(self, node, env):
        return self.eval(node.expr, env)

    def st_Import(self, node, env):
        return UNIT

    def st_TypeAlias(self, node, env):
        env.define(node.name, f'<type {node.name}>', False)
        return UNIT

    def st_Let(self, node, env):
        value = UNIT if node.value is None else self.eval(node.value, env)
        env.define(node.name, value, node.mutable)
        return UNIT

    def st_FunDecl(self, node, env):
        fn = Function(node.name, node.params, node.body, env, node.expr_body)
        env.define(node.name, fn, False)
        return UNIT

    def st_ClassDecl(self, node, env):
        cls = ClassDef(
            name=node.name,
            kind=node.kind,
            fields=list(node.fields),
            methods={m.name: Function(m.name, m.params, m.body, env, m.expr_body)
                     for m in node.methods},
            init=(Function('init', node.init.params, node.init.body, env, False)
                  if node.init else None),
            handlers={h.name: Function(h.name, h.params, h.body, env, False)
                      for h in node.handlers},
            trait=node.trait,
            closure=env,
        )
        for name, params in node.variants:
            sub = ClassDef(
                name=name,
                kind='variant',
                fields=[N.Field(p.name, p.type_, None, False, True) for p in params],
                parent=cls,
                closure=env,
            )
            sub.init = Function('init', params, None, env, False)
            # 无字段的变体（如 `case Point`）是单例值，可直接当作表达式使用；
            # 有字段的变体是构造器。
            env.define(name, Instance(sub) if not params else sub, False)
        env.define(node.name, cls, False)
        return UNIT

    def st_Return(self, node, env):
        value = UNIT if node.value is None else self.eval(node.value, env)
        raise ReturnSignal(value)

    def st_Break(self, node, env):
        raise BreakSignal()

    def st_Continue(self, node, env):
        raise ContinueSignal()

    def st_For(self, node, env):
        iterable = self.eval(node.iterable, env)
        items = self.iterate(iterable, node.line)
        result = UNIT
        for item in items:
            scope = Env(env, self.filename)
            scope.define(node.name, item, True)
            try:
                result = self.exec_block(node.body, scope)
            except BreakSignal:
                break
            except ContinueSignal:
                continue
        return result

    def st_While(self, node, env):
        result = UNIT
        guard = 0
        while truthy(self.eval(node.cond, env)):
            guard += 1
            if guard > MAX_STEPS:
                raise RuntimeErr('while 循环迭代次数超过上限，疑似死循环', node.line, self.filename)
            try:
                result = self.exec_block(node.body, env)
            except BreakSignal:
                break
            except ContinueSignal:
                continue
        return result

    def iterate(self, value, line):
        if isinstance(value, RangeVal):
            return list(value)
        if isinstance(value, list):
            return list(value)
        if isinstance(value, str):
            return list(value)
        if isinstance(value, dict):
            return list(value.keys())
        raise TypeErr(f'类型 {type(value).__name__} 不可迭代', line, self.filename)

    # ---------------------------------------------------------------- 表达式
    def eval(self, node, env):
        self.steps += 1
        method = getattr(self, 'ev_' + type(node).__name__, None)
        if method is None:
            raise RuntimeErr(f'无法求值的节点 {type(node).__name__}',
                             getattr(node, 'line', 0), self.filename)
        return method(node, env)

    def ev_Literal(self, node, env):
        return NONE if node.value is None else node.value

    def ev_StrInterp(self, node, env):
        out = []
        for part in node.parts:
            if isinstance(part, str):
                out.append(part)
            else:
                out.append(format_value(self.eval(part, env)))
        return ''.join(out)

    def ev_Name(self, node, env):
        return env.get(node.id, node.line)

    def ev_ListLit(self, node, env):
        return [self.eval(item, env) for item in node.items]

    def ev_MapLit(self, node, env):
        result = {}
        for k, v in node.pairs:
            result[self.eval(k, env)] = self.eval(v, env)
        return result

    def ev_TupleLit(self, node, env):
        return [self.eval(item, env) for item in node.items]

    def ev_Unary(self, node, env):
        value = self.eval(node.operand, env)
        if node.op == 'not':
            return not truthy(value)
        if node.op == '-':
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return -value
            raise TypeErr(f'一元 `-` 不支持类型 {type(value).__name__}', node.line, self.filename)
        raise RuntimeErr(f'未知一元运算符 {node.op}', node.line, self.filename)

    def ev_Binary(self, node, env):
        op = node.op
        if op == 'and':
            left = self.eval(node.left, env)
            return self.eval(node.right, env) if truthy(left) else left
        if op == 'or':
            left = self.eval(node.left, env)
            return left if truthy(left) else self.eval(node.right, env)
        if op == '??':
            left = self.eval(node.left, env)
            if left is NONE:
                return self.eval(node.right, env)
            if isinstance(left, Some):
                return left.v
            if isinstance(left, Ok):
                return left.v
            return left

        left = self.eval(node.left, env)
        right = self.eval(node.right, env)
        return self.binary_op(op, left, right, node.line)

    def binary_op(self, op, left, right, line):
        if op in ('..', '..<', '..='):
            if not isinstance(left, int) or not isinstance(right, int):
                raise TypeErr('区间两端必须是 Int', line, self.filename)
            return RangeVal(left, right, op == '..=')

        if op == '==':
            return equal(left, right)
        if op == '!=':
            return not equal(left, right)
        if op == 'is':
            return left is right

        if op in ('<', '<=', '>', '>='):
            if not (isinstance(left, (int, float)) and isinstance(right, (int, float))):
                raise TypeErr(f'比较运算 `{op}` 需要数值类型', line, self.filename)
            return {'<': left < right, '<=': left <= right,
                    '>': left > right, '>=': left >= right}[op]

        if op == '+':
            if isinstance(left, str) and isinstance(right, str):
                return left + right
            if isinstance(left, list) and isinstance(right, list):
                return left + right
            return self.numeric(op, left, right, line)
        if op in ('-', '*', '/', '%', '**'):
            return self.numeric(op, left, right, line)
        raise RuntimeErr(f'未知二元运算符 {op}', line, self.filename)

    def numeric(self, op, left, right, line):
        if isinstance(left, bool) or isinstance(right, bool):
            raise TypeErr(f'布尔值不参与算术运算 `{op}`', line, self.filename)
        if not (isinstance(left, (int, float)) and isinstance(right, (int, float))):
            raise TypeErr(
                f'`{op}` 不支持 {self.type_name(left)} 与 {self.type_name(right)}',
                line, self.filename)
        if op == '+':
            return left + right
        if op == '-':
            return left - right
        if op == '*':
            return left * right
        if op == '/':
            if right == 0:
                raise RuntimeErr('除以零', line, self.filename)
            if isinstance(left, int) and isinstance(right, int):
                q = abs(left) // abs(right)
                return q if (left >= 0) == (right >= 0) else -q
            return left / right
        if op == '%':
            if right == 0:
                raise RuntimeErr('对零取模', line, self.filename)
            return left % right
        if op == '**':
            return left ** right
        raise RuntimeErr(f'未知算术运算符 {op}', line, self.filename)

    @staticmethod
    def type_name(v):
        if isinstance(v, bool):
            return 'Bool'
        if isinstance(v, int):
            return 'Int'
        if isinstance(v, float):
            return 'Float'
        if isinstance(v, str):
            return 'Str'
        if isinstance(v, list):
            return 'List'
        if isinstance(v, dict):
            return 'Map'
        if v is NONE:
            return 'None'
        if v is UNIT:
            return 'Unit'
        return type(v).__name__

    def ev_Conditional(self, node, env):
        return self.eval(node.then if truthy(self.eval(node.cond, env)) else node.orelse, env)

    def ev_IfExpr(self, node, env):
        for cond, body in node.branches:
            if truthy(self.eval(cond, env)):
                return self.exec_block(body, env)
        if node.orelse is not None:
            return self.exec_block(node.orelse, env)
        return UNIT

    def ev_MatchExpr(self, node, env):
        subject = self.eval(node.subject, env)
        for case in node.cases:
            scope = Env(env, self.filename)
            if self.match_pattern(case.pattern, subject, scope):
                if case.guard is not None and not truthy(self.eval(case.guard, scope)):
                    continue
                return self.exec_block(case.body, scope)
        raise RuntimeErr(f'非穷尽匹配：{format_value(subject)} 没有匹配的 case',
                         node.line, self.filename)

    def match_pattern(self, pattern, value, env):
        if isinstance(pattern, N.PWildcard):
            return True
        if isinstance(pattern, N.PBind):
            env.define(pattern.name, value, False)
            return True
        if isinstance(pattern, N.PLiteral):
            return equal(NONE if pattern.value is None else pattern.value, value)
        if isinstance(pattern, N.PType):
            name = pattern.name
            if name == 'Ok':
                if not isinstance(value, Ok):
                    return False
                if pattern.subs:
                    return self.match_pattern(pattern.subs[0], value.v, env)
                return True
            if name == 'Err':
                if not isinstance(value, Err):
                    return False
                if pattern.subs:
                    return self.match_pattern(pattern.subs[0], value.e, env)
                return True
            if name == 'Some':
                if not isinstance(value, Some):
                    return False
                if pattern.subs:
                    return self.match_pattern(pattern.subs[0], value.v, env)
                return True
            if not isinstance(value, Instance):
                return False
            if value.cls.name != name:
                return False
            for sub, f in zip(pattern.subs, value.cls.fields):
                if not self.match_pattern(sub, value.fields.get(f.name, NONE), env):
                    return False
            return True
        raise RuntimeErr('未知模式', getattr(pattern, 'line', 0), self.filename)

    def ev_Try(self, node, env):
        value = self.eval(node.expr, env)
        if isinstance(value, Ok):
            return value.v
        if isinstance(value, Some):
            return value.v
        if isinstance(value, Err):
            raise PropagateSignal(value)
        if value is NONE:
            raise PropagateSignal(NONE)
        if value is UNIT:
            return UNIT
        raise TypeErr('`?` 只能用于 Result 或 Option', node.line, self.filename)

    def ev_Lambda(self, node, env):
        return Function('<lambda>', node.params, N.Block([N.ExprStmt(node.body)]), env)

    def ev_Attr(self, node, env):
        obj = self.eval(node.obj, env)
        if node.optional and obj is NONE:
            return NONE
        if isinstance(obj, Instance):
            if node.name in obj.fields:
                return obj.fields[node.name]
            fn = obj.cls.methods.get(node.name)
            if fn is not None:
                return BoundMethod(fn, obj)
            raise RuntimeErr(f'类型 {obj.cls.name} 没有成员 `{node.name}`',
                             node.line, self.filename)
        if isinstance(obj, (list, str, dict, int, float, bool, RangeVal)):
            return BoundNative(obj, node.name)
        if isinstance(obj, (Ok, Err, Some)):
            return BoundNative(obj, node.name)
        if obj is NONE:
            raise TypeErr('对 None 取成员是非法的，请先用 match 或 ?? 处理',
                          node.line, self.filename)
        raise RuntimeErr(f'类型 {self.type_name(obj)} 没有成员 `{node.name}`',
                         node.line, self.filename)

    def ev_Index(self, node, env):
        obj = self.eval(node.obj, env)
        index = self.eval(node.index, env)
        if isinstance(obj, list) or isinstance(obj, str):
            if not isinstance(index, int):
                raise TypeErr('列表/字符串下标必须是 Int', node.line, self.filename)
            if index < 0 or index >= len(obj):
                raise RuntimeErr(f'下标越界: {index}，长度 {len(obj)}', node.line, self.filename)
            return obj[index]
        if isinstance(obj, dict):
            if index in obj:
                return obj[index]
            raise RuntimeErr(f'Map 中不存在键 {format_value(index)}', node.line, self.filename)
        raise TypeErr(f'类型 {self.type_name(obj)} 不支持下标', node.line, self.filename)

    def ev_Assign(self, node, env):
        target = node.target
        if isinstance(target, N.Name):
            existing = env.find(target.id)
            if existing is None:
                if node.op != '=':
                    raise NameErr(f'未定义的名称 `{target.id}`，请先用 let/var 声明',
                                  node.line, self.filename)
                value = self.eval(node.value, env)
                # 首次赋值即声明，且默认不可变（与设计文档 §2.2 一致：
                # 需要可变必须显式写 `var`）
                env.define(target.id, value, False)
                return value
            if node.op == '=':
                value = self.eval(node.value, env)
            else:
                current = existing.value
                value = self.binary_op(node.op[0], current, self.eval(node.value, env), node.line)
            env.assign(target.id, value, node.line)
            return value
        if isinstance(target, N.Attr):
            obj = self.eval(target.obj, env)
            if not isinstance(obj, Instance):
                raise TypeErr('只能对实例字段赋值', node.line, self.filename)
            field = next((f for f in obj.cls.fields if f.name == target.name), None)
            if field is None:
                raise RuntimeErr(f'类型 {obj.cls.name} 没有字段 `{target.name}`',
                                 node.line, self.filename)
            if not field.mutable and obj.frozen:
                raise ImmutableFieldErr(
                    f'字段 `{target.name}` 不可变，请在声明处写成 `var {target.name}`',
                    node.line, self.filename)
            if node.op == '=':
                value = self.eval(node.value, env)
            else:
                current = obj.fields.get(target.name, NONE)
                value = self.binary_op(node.op[0], current, self.eval(node.value, env), node.line)
            obj.fields[target.name] = value
            return value
        if isinstance(target, N.Index):
            obj = self.eval(target.obj, env)
            index = self.eval(target.index, env)
            value = self.eval(node.value, env)
            if isinstance(obj, list):
                obj[index] = value
                return value
            if isinstance(obj, dict):
                obj[index] = value
                return value
            raise TypeErr('该类型不支持下标赋值', node.line, self.filename)
        raise RuntimeErr('非法的赋值目标', node.line, self.filename)

    # ---------------------------------------------------------------- 调用
    def ev_Call(self, node, env):
        if isinstance(node.callee, N.Name) and node.callee.id == '__comprehension__':
            return self.comprehension(node, env)
        callee = self.eval(node.callee, env)
        args, kwargs = self.eval_args(node.args, env)
        return self.call_value(callee, args, kwargs, node.line)

    def comprehension(self, node, env):
        expr, var, iterable, guard = [a.value for a in node.args]
        result = []
        for item in self.iterate(self.eval(iterable, env), node.line):
            scope = Env(env, self.filename)
            scope.define(var.id, item, False)
            if guard is not None and not truthy(self.eval(guard, scope)):
                continue
            result.append(self.eval(expr, scope))
        return result

    def eval_args(self, args, env):
        positional, named = [], {}
        for arg in args:
            value = self.eval(arg.value, env)
            if arg.name is not None:
                named[arg.name] = value
            else:
                positional.append(value)
        return positional, named

    def call_value(self, callee, args, kwargs=None, line=0):
        kwargs = kwargs or {}
        if isinstance(callee, BoundMethod):
            return self.call_function(callee.fn, args, kwargs, callee.obj)
        if isinstance(callee, Function):
            return self.call_function(callee, args, kwargs)
        if isinstance(callee, NativeFunction):
            return callee.fn(self, args, kwargs)
        if isinstance(callee, BoundNative):
            return call_method(self, callee.obj, callee.name, args, kwargs, line)
        if isinstance(callee, ClassDef):
            return self.instantiate(callee, args, kwargs, line)
        raise TypeError_(f'{self.type_name(callee)} 不可调用', line, self.filename)

    def call_function(self, fn, args, kwargs, self_obj=None):
        if fn.body is None:
            return UNIT
        env = Env(fn.closure, self.filename)
        if self_obj is not None:
            env.define('self', self_obj, False)
        self.bind_params(fn, args, kwargs, env)
        try:
            return self.exec_block(fn.body, env)
        except ReturnSignal as r:
            return r.value
        except PropagateSignal as p:
            return p.value

    def bind_params(self, fn, args, kwargs, env):
        params = fn.params
        if len(args) > len(params):
            raise TypeError_(f'函数 `{fn.name}` 最多接受 {len(params)} 个参数，'
                             f'实际传入 {len(args)} 个')
        kwargs = dict(kwargs)
        for i, p in enumerate(params):
            if i < len(args):
                value = args[i]
            elif p.name in kwargs:
                value = kwargs.pop(p.name)
            elif p.default is not None:
                value = self.eval(p.default, fn.closure)
            else:
                raise TypeError_(f'函数 `{fn.name}` 缺少参数 `{p.name}`')
            env.define(p.name, value, True)
        if kwargs:
            extra = ', '.join(kwargs)
            raise TypeError_(f'函数 `{fn.name}` 收到未知命名参数: {extra}')

    def instantiate(self, cls, args, kwargs, line):
        if cls.kind == 'actor':
            raise TypeErr(f'`{cls.name}` 是 actor，请用 spawn 创建', line, self.filename)
        inst = Instance(cls)
        for field in cls.fields:
            if field.default is not None:
                inst.fields[field.name] = self.eval(field.default, cls.closure)
        if cls.init is not None and cls.init.body is not None:
            inst.frozen = False
            self.call_function(cls.init, args, kwargs, inst)
            inst.frozen = True
            inst.fields = {f.name: inst.fields[f.name]
                           for f in cls.fields if f.name in inst.fields}
            return inst
        kwargs = dict(kwargs)
        for i, field in enumerate(cls.fields):
            if i < len(args):
                inst.fields[field.name] = args[i]
            elif field.name in kwargs:
                inst.fields[field.name] = kwargs.pop(field.name)
            elif field.name not in inst.fields:
                raise TypeError_(
                    f'构造 `{cls.name}` 缺少字段 `{field.name}`', line, self.filename)
        if len(args) > len(cls.fields):
            raise TypeError_(f'`{cls.name}` 只有 {len(cls.fields)} 个字段，'
                             f'实际传入 {len(args)} 个', line, self.filename)
        inst.fields = {f.name: inst.fields[f.name]
                       for f in cls.fields if f.name in inst.fields}
        return inst

    # ---------------------------------------------------------------- 并发
    def ev_Spawn(self, node, env):
        cls = env.get(node.target, node.line)
        if not isinstance(cls, ClassDef) or cls.kind != 'actor':
            raise TypeErr(f'`{node.target}` 不是 actor，无法 spawn', node.line, self.filename)
        args, kwargs = self.eval_args(node.args, env)
        args = [deep_copy(a) for a in args]
        runtime = ActorRuntime(cls, self.fork(), args, kwargs, self.filename)
        return ActorRef(runtime)

    def ev_MessageOp(self, node, env):
        ref = self.eval(node.ref, env)
        if not isinstance(ref, ActorRef):
            raise TypeErr('send/ask 的目标必须是 actor 引用', node.line, self.filename)
        cls = ref.runtime.cls
        if node.message not in cls.handlers:
            available = ', '.join(cls.handlers) or '(无)'
            raise RuntimeErr(f'actor `{cls.name}` 没有消息 `{node.message}`，'
                             f'可用消息: {available}', node.line, self.filename)
        args, kwargs = self.eval_args(node.args, env)
        args = [deep_copy(a) for a in args]
        if node.kind == 'send':
            ref.runtime.post(node.message, args, kwargs, None)
            return UNIT
        fut = Future()
        ref.runtime.post(node.message, args, kwargs, fut)
        return fut

    def ev_Await(self, node, env):
        value = self.eval(node.expr, env)
        if isinstance(value, Future):
            return value.wait()
        if isinstance(value, (Ok, Err)):
            return value
        raise TypeErr('`await` 只作用于 ask 返回的 future', node.line, self.filename)

    def ev_Select(self, node, env):
        pairs = []
        for clause in node.clauses:
            fut = self.eval(clause.future, env)
            if not isinstance(fut, Future):
                raise TypeErr('select 的 case 必须等待一个 future', node.line, self.filename)
            pairs.append((clause, fut))
        timeout = None
        if node.timeout is not None:
            timeout = self.eval(node.timeout, env)
            if not isinstance(timeout, (int, float)):
                raise TypeErr('after 后面必须是秒数', node.line, self.filename)

        import time
        deadline = None if timeout is None else time.time() + float(timeout)
        while True:
            for clause, fut in pairs:
                if fut.done():
                    scope = Env(env, self.filename)
                    if clause.name:
                        scope.define(clause.name, fut.wait(), False)
                    return self.exec_block(clause.body, scope)
            if deadline is not None and time.time() >= deadline:
                if node.timeout_body is not None:
                    return self.exec_block(node.timeout_body, env)
                return UNIT
            time.sleep(0.001)


def TypeError_(message, line=0, filename='<source>'):
    return TypeErr(message, line, filename)
