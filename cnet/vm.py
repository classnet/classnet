"""classnet v0.3 —— 栈式字节码 VM。

设计取舍：
  * 栈元素是 Python 值——避免自造 Value 类型，v0.3 的重点是跑通指令集，
    不是追性能；数值计算、方法分派、容器构造都委托给 CPython。
  * 没有 GC——Python 引用计数够用。
  * 跳转是「相对偏移 + 每个 frame 自己的 pc + off」。指令按顺序 emit，
    每条占一个逻辑位置（0,1,2,…），跳转偏移就是指令索引的差值。
  * actor / select / 推导式 / lambda 复杂路径走 FALLBACK_INTERP：遇到就
    raise InterpreterFallback，上层把 AST 片段整块交给 Interpreter 重算，
    结果压栈继续。这是 v0.3 的折中，不影响主线。
  * 内建方法表（print/len/.len()/.upper() 等）在原生方法分派里处理，
    不生成独立 opcode。
"""

import inspect

from . import opcodes as O
from . import builtins as B
from .errors import CallError, ImmutableErr, ImmutableFieldErr, NameErr, RuntimeErr, TypeErr
from .values import (BoundMethod, ClassDef, Err, Function, Instance, NativeFunction,
                     NONE, NoneOpt, Ok, RangeVal, Some, UNIT, format_value)


class VMError(Exception):
    pass


class InterpreterFallback(Exception):
    """codegen 遇到尚未直译的复杂节点时 emit 一条 FALLBACK_INTERP 指令，
    VM 捕获这个异常后把当前函数整块交给解释器重算。"""

    def __init__(self, node):
        self.node = node


class VMClosure:
    """VM 里构造的 lambda。捕获的是外层帧局部槽里的 cell，
    因此外层变量之后被重新赋值，闭包读到的是新值；循环变量每轮换新
    cell，闭包各自绑定当轮的值。"""

    __slots__ = ('code', 'caps')

    def __init__(self, code, caps):
        self.code = code
        self.caps = caps            # [(inner_slot, cell), ...]

    def __cnet_repr__(self):
        return '<lambda>'


class Frame:
    def __init__(self, code, args, closure=None):
        self.pc = 0
        self.code = code
        self.closure = closure or {}
        # 每个局部槽存一个 cell（单元素列表）。闭包捕获的是 cell 本身，
        # 因此外层变量之后被重新赋值，闭包读到的是新值；循环变量每轮换新
        # cell，闭包就各自绑定到当轮的值。
        self.locals = [None] * max(code.n_locals, len(code.params))
        for i, val in enumerate(args):
            self.locals[i] = [val]


class VM:
    def __init__(self, module, interp=None, filename='<source>'):
        self.module = module
        self.interp = interp        # Interpreter 实例（用于 fallback）
        self.filename = filename
        self.stack = []
        self.frames = []            # 调用栈
        # 全局名字：顶层函数 Code 对象、类 ClassInfo、内建函数引用
        self.globals = {}
        self._build_globals()

    # ---------------------------------------------------------- 入口
    def run(self):
        entry = self.module.entry
        if entry is None:
            print('(没有 main)')
            return 0
        # MVP 妥协：如果 main 函数里有任何 FALLBACK_INTERP，直接让解释器跑
        # 避免 VM 已经执行的 print 和解释器重跑的 print 重复
        if any(op == O.FALLBACK_INTERP for op, *_ in entry.instructions):
            return self._run_via_interp()
        try:
            self._call_code(entry, [], closure={})
        except RuntimeErr as e:
            print(e.render()); return 1
        except NameErr as e:
            print(e.render()); return 1
        except TypeErr as e:
            print(e.render()); return 1
        except (ImmutableErr, ImmutableFieldErr) as e:
            print(e.render()); return 1
        except VMError as e:
            print(f'error[CN0900]: VM 错误: {e}'); return 1
        except CallError as e:
            print(f'error[CN9002]: 调用错误: {e.message}'); return 1
        except InterpreterFallback:
            # 不该到这里——main 已经被预扫描过没有 FALLBACK_INTERP
            return self._run_via_interp()
        except _ReturnSignal:
            # main 函数正常 return，忽略
            pass
        except SystemExit:
            raise
        return 0

    def _run_via_interp(self):
        """Fallback 后让解释器跑 main（顶层声明已注册）。"""
        from .parser import ParseError, LexError, parse_source
        path = self.filename
        try:
            with open(path, 'r', encoding='utf-8') as f:
                src = f.read()
            prog = parse_source(src, path)
        except (LexError, ParseError) as e:
            print(e.render()); return 1
        return self.interp.run(prog)

    def _build_globals(self):
        for name, code in self.module.functions.items():
            self.globals[name] = code
        for name, cinfo in self.module.classes.items():
            self.globals[name] = cinfo
        # 把 interpreter 里的 ClassDef 也导入（instantiate 需要）
        if self.interp is not None:
            try:
                from .values import ClassDef as _ClassDef
                env = self.interp.globals
                for name in list(env.vars.keys()):
                    b = env.vars[name]
                    v = b.value if hasattr(b, 'value') else b
                    if isinstance(v, _ClassDef):
                        self.globals[f'__classdef__{name}'] = v
            except Exception:
                pass
        self._natives = {
            'Ok': lambda v: Ok(v),
            'Err': lambda v: Err(v),
            'Some': lambda v: Some(v),
            'None': lambda: NONE,
            'CallError': None,
        }

    # ---------------------------------------------------------- 主循环
    def _call_code(self, code, args, closure=None):
        frame = Frame(code, args, closure)
        self.frames.append(frame)
        self._exec_frame(frame)
        self.frames.pop()
        return None  # _exec_frame 会把 return 值 push 到栈

    def _exec_frame(self, frame):
        code = frame.code
        stack = self.stack
        while frame.pc < len(code.instructions):
            op, *args = code.instructions[frame.pc]
            line = code.source_map[frame.pc] if frame.pc < len(code.source_map) else 0
            handler = DISPATCH.get(op)
            if handler is None:
                raise VMError(f'未知指令 {op}')
            try:
                handler(self, frame, op, args, line)
            except InterpreterFallback:
                # 把整个函数体交给解释器重算——简单起见
                self._fallback_to_interpreter(frame, line)
                return

    # ---------------------------------------------------------- fallback
    def _fallback_to_interpreter(self, frame, line):
        """把整个当前函数 / 顶层交给解释器重算，拿返回值，push 回 VM 栈。"""
        from .interpreter import Env
        from .errors import PropagateSignal, ReturnSignal
        if self.interp is None:
            raise VMError('无法回退到解释器（未注入 Interpreter）')
        code = frame.code
        decl = code.node
        if decl is None:
            raise VMError(f'FALLBACK_INTERP：找不到函数 AST')

        # 构造局部 env（以 globals 为 parent），把 locals 按名字绑定进去
        env = Env(self.interp.globals, self.filename)
        for name, idx in code.local_names.items():
            cell = frame.locals[idx] if idx < len(frame.locals) else None
            val = cell[0] if cell is not None else NONE
            env.define(name, val, mutable=False)

        # 执行整个函数体
        try:
            self.interp.exec_block(decl.body, env)
            # exec_block 返回最后一条语句的结果（expr body 的最后一个 ExprStmt）
            # 但 interpreter.run 不会用这个值，会看 ReturnSignal
            ret = UNIT
        except ReturnSignal as rs:
            ret = rs.value
        except PropagateSignal as ps:
            ret = ps.value
        # 其他 RuntimeErr/NameErr/TypeErr 等让它们原样上浮

        # push 返回值并让 InterpreterFallback 继续冒泡到顶层（vm.run() 捕获后重跑）
        self.stack.append(ret)
        raise InterpreterFallback(decl)

    def _name_to_slot(self, code):
        return dict(code.local_names)


# =============================================================== 指令分派表
DISPATCH = {}


def handler(op):
    def deco(fn):
        DISPATCH[op] = fn
        return fn
    return deco


# ------------------------------------------------------------ 常量/栈
@handler(O.CONST_INT)
def _(_vm, _f, _op, args, _line): _vm.stack.append(args[0]); _f.pc += 1


@handler(O.CONST_FLT)
def _(_vm, _f, _op, args, _line): _vm.stack.append(args[0]); _f.pc += 1


@handler(O.CONST_STR)
def _(_vm, _f, _op, args, _line): _vm.stack.append(args[0]); _f.pc += 1


@handler(O.CONST_NONE)
def _(_vm, _f, _op, args, _line): _vm.stack.append(NONE); _f.pc += 1


@handler(O.CONST_UNIT)
def _(_vm, _f, _op, args, _line): _vm.stack.append(UNIT); _f.pc += 1


@handler(O.LIST_APPEND)
def _(_vm, _f, _op, _a, _line):
    v = _vm.stack.pop(); lst = _vm.stack.pop()
    if not isinstance(lst, list):
        raise TypeErr('LIST_APPEND 的目标不是 List', _line, _vm.filename)
    lst.append(v)
    _vm.stack.append(lst)
    _f.pc += 1


@handler(O.CONST_TRUE)
def _(_vm, _f, _op, args, _line): _vm.stack.append(True); _f.pc += 1


@handler(O.CONST_FALSE)
def _(_vm, _f, _op, args, _line): _vm.stack.append(False); _f.pc += 1


@handler(O.DUP)
def _(_vm, _f, _op, args, _line): _vm.stack.append(_vm.stack[-1]); _f.pc += 1


@handler(O.DUP2)
def _(_vm, _f, _op, args, _line):
    s = _vm.stack
    s.append(s[-2])
    s.append(s[-2])
    _f.pc += 1


@handler(O.POP)
def _(_vm, _f, _op, args, _line): _vm.stack.pop(); _f.pc += 1


@handler(O.SWAP)
def _(_vm, _f, _op, args, _line):
    s = _vm.stack
    s[-2], s[-1] = s[-1], s[-2]
    _f.pc += 1


@handler(O.LOCAL_GET)
def _(_vm, _f, _op, args, _line):
    idx = args[0]
    if idx >= len(_f.locals):
        _f.locals.extend([None] * (idx - len(_f.locals) + 1))
    cell = _f.locals[idx]
    _vm.stack.append(cell[0] if cell is not None else None)
    _f.pc += 1


@handler(O.LOCAL_SET)
def _(_vm, _f, _op, args, _line):
    idx = args[0]
    v = _vm.stack.pop()
    if idx >= len(_f.locals):
        _f.locals.extend([None] * (idx - len(_f.locals) + 1))
    cell = _f.locals[idx]
    if cell is None:
        _f.locals[idx] = [v]
    else:
        cell[0] = v
    _f.pc += 1


@handler(O.LOCAL_REBIND)
def _(_vm, _f, _op, args, _line):
    """给槽换一个新 cell：之前捕获旧 cell 的闭包保留旧值。"""
    idx = args[0]
    v = _vm.stack.pop()
    if idx >= len(_f.locals):
        _f.locals.extend([None] * (idx - len(_f.locals) + 1))
    _f.locals[idx] = [v]
    _f.pc += 1


@handler(O.GLOBAL_GET)
def _(_vm, _f, _op, args, line):
    name = args[0]
    v = _vm.globals.get(name)
    if v is None and _vm.interp is not None:
        # 顶层常量 / 无参变体单例等在解释器 globals 里
        try:
            b = _vm.interp.globals.find(name)
            if b is not None:
                v = b.value
        except Exception:
            pass
    if v is None and name in ('print', 'len', 'abs', 'panic'):
        v = NativeFunction(name)
    if v is None:
        raise NameErr(f'VM 里找不到名称 `{name}`', line, _vm.filename)
    _vm.stack.append(v)
    _f.pc += 1


@handler(O.GLOBAL_SET)
def _(_vm, _f, _op, args, _line):
    _vm.globals[args[0]] = _vm.stack.pop(); _f.pc += 1


@handler(O.CLOSURE_GET)
def _(_vm, _f, _op, args, _line):
    _vm.stack.append(_f.closure.get(args[0], NONE)); _f.pc += 1


@handler(O.CLOSURE_SET)
def _(_vm, _f, _op, args, _line):
    _f.closure[args[0]] = _vm.stack.pop(); _f.pc += 1


# ------------------------------------------------------------ 算术
def _bin_i(_vm, _op):
    b = _vm.stack.pop(); a = _vm.stack.pop()
    _vm.stack.append(_op(a, b))


def _bin_f(_vm, _op):
    b = _vm.stack.pop(); a = _vm.stack.pop()
    _vm.stack.append(_op(float(a), float(b)))


@handler(O.ADD_I)
def _(_vm, _f, _op, _a, _l): _bin_i(_vm, lambda a, b: a + b); _f.pc += 1


@handler(O.BINOP)
def _(_vm, _f, _op, args, line):
    op = args[0]
    b = _vm.stack.pop(); a = _vm.stack.pop()
    if _vm.interp is None:
        raise RuntimeErr(f'BINOP {op} 需要解释器做类型分派', line, _vm.filename)
    _vm.stack.append(_vm.interp.binary_op(op, a, b, line))
    _f.pc += 1


@handler(O.SUB_I)
def _(_vm, _f, _op, _a, _l): _bin_i(_vm, lambda a, b: a - b); _f.pc += 1


@handler(O.MUL_I)
def _(_vm, _f, _op, _a, _l): _bin_i(_vm, lambda a, b: a * b); _f.pc += 1


@handler(O.DIV_I)
def _(_vm, _f, _op, _a, line):
    b = _vm.stack.pop(); a = _vm.stack.pop()
    if b == 0:
        raise RuntimeErr('整数除以零', line, _vm.filename)
    _vm.stack.append(a // b); _f.pc += 1


@handler(O.MOD_I)
def _(_vm, _f, _op, _a, _l): _bin_i(_vm, lambda a, b: a % b); _f.pc += 1


@handler(O.NEG_I)
def _(_vm, _f, _op, _a, _l): _vm.stack.append(-_vm.stack.pop()); _f.pc += 1


@handler(O.ADD_F)
def _(_vm, _f, _op, _a, _l): _bin_f(_vm, lambda a, b: a + b); _f.pc += 1


@handler(O.SUB_F)
def _(_vm, _f, _op, _a, _l): _bin_f(_vm, lambda a, b: a - b); _f.pc += 1


@handler(O.MUL_F)
def _(_vm, _f, _op, _a, _l): _bin_f(_vm, lambda a, b: a * b); _f.pc += 1


@handler(O.DIV_F)
def _(_vm, _f, _op, _a, _l): _bin_f(_vm, lambda a, b: a / b); _f.pc += 1


@handler(O.NEG_F)
def _(_vm, _f, _op, _a, _l): _vm.stack.append(-float(_vm.stack.pop())); _f.pc += 1


@handler(O.POW_F)
def _(_vm, _f, _op, _a, _l):
    b = _vm.stack.pop(); a = _vm.stack.pop()
    _vm.stack.append(a ** b); _f.pc += 1


# ------------------------------------------------------------ 逻辑/比较
@handler(O.BOOL_NOT)
def _(_vm, _f, _op, _a, _l): _vm.stack.append(not _vm.stack.pop()); _f.pc += 1


@handler(O.BOOL_AND)
def _(_vm, _f, _op, _a, _l):
    b = _vm.stack.pop(); a = _vm.stack.pop()
    _vm.stack.append(a and b); _f.pc += 1


@handler(O.BOOL_OR)
def _(_vm, _f, _op, _a, _l):
    b = _vm.stack.pop(); a = _vm.stack.pop()
    _vm.stack.append(a or b); _f.pc += 1


def _cmp(_vm, _op):
    b = _vm.stack.pop(); a = _vm.stack.pop()
    _vm.stack.append(_op(a, b))


@handler(O.EQ)
def _(_vm, _f, _op, _a, _l): _cmp(_vm, lambda a, b: a == b); _f.pc += 1


@handler(O.NE)
def _(_vm, _f, _op, _a, _l): _cmp(_vm, lambda a, b: a != b); _f.pc += 1


@handler(O.LT)
def _(_vm, _f, _op, _a, _l): _cmp(_vm, lambda a, b: a < b); _f.pc += 1


@handler(O.LE)
def _(_vm, _f, _op, _a, _l): _cmp(_vm, lambda a, b: a <= b); _f.pc += 1


@handler(O.GT)
def _(_vm, _f, _op, _a, _l): _cmp(_vm, lambda a, b: a > b); _f.pc += 1


@handler(O.GE)
def _(_vm, _f, _op, _a, _l): _cmp(_vm, lambda a, b: a >= b); _f.pc += 1


# ------------------------------------------------------------ 跳转
@handler(O.JUMP)
def _(_vm, _f, _op, args, _line): _f.pc += args[0]


@handler(O.JUMP_IF_FALSE)
def _(_vm, _f, _op, args, _line):
    cond = _vm.stack.pop()
    if not cond:
        _f.pc += args[0]
    else:
        _f.pc += 1


@handler(O.JUMP_IF_TRUE)
def _(_vm, _f, _op, args, _line):
    cond = _vm.stack.pop()
    if cond:
        _f.pc += args[0]
    else:
        _f.pc += 1


@handler(O.RETURN)
def _(_vm, _f, _op, _a, _l):
    val = _vm.stack.pop()
    raise _ReturnSignal(val)


@handler(O.RETURN_UNIT)
def _(_vm, _f, _op, _a, _l):
    raise _ReturnSignal(UNIT)


class _ReturnSignal(Exception):
    def __init__(self, value):
        self.value = value


# ------------------------------------------------------------ 容器
@handler(O.MAKE_LIST)
def _(_vm, _f, _op, args, _l):
    n = args[0]
    items = []
    for _ in range(n):
        items.append(_vm.stack.pop())
    _vm.stack.append(list(reversed(items))); _f.pc += 1


@handler(O.MAKE_MAP)
def _(_vm, _f, _op, args, _l):
    n = args[0]
    out = {}
    for _ in range(n):
        v = _vm.stack.pop(); k = _vm.stack.pop()
        out[k] = v
    _vm.stack.append(out); _f.pc += 1


@handler(O.MAKE_RANGE)
def _(_vm, _f, _op, args, _l):
    inclusive = bool(args[0]) if args else False
    end = _vm.stack.pop(); start = _vm.stack.pop()
    _vm.stack.append(RangeVal(start, end, inclusive)); _f.pc += 1


@handler(O.MAKE_TUPLE)
def _(_vm, _f, _op, args, _l):
    n = args[0]
    items = []
    for _ in range(n):
        items.append(_vm.stack.pop())
    _vm.stack.append(tuple(reversed(items))); _f.pc += 1


@handler(O.GET_INDEX)
def _(_vm, _f, _op, _a, line):
    key = _vm.stack.pop(); obj = _vm.stack.pop()
    _vm.stack.append(obj[key]); _f.pc += 1


@handler(O.SET_INDEX)
def _(_vm, _f, _op, _a, line):
    val = _vm.stack.pop(); key = _vm.stack.pop(); obj = _vm.stack.pop()
    obj[key] = val
    _f.pc += 1


@handler(O.GET_LEN)
def _(_vm, _f, _op, _a, _l):
    _vm.stack.append(len(_vm.stack.pop())); _f.pc += 1


@handler(O.ITER_NEW)
def _(_vm, _f, _op, _a, _l):
    obj = _vm.stack.pop()
    if isinstance(obj, RangeVal):
        stop = obj.end + 1 if obj.inclusive else obj.end
        it = iter(range(obj.start, stop))
    elif isinstance(obj, str):
        it = iter([obj[i:i + 1] for i in range(len(obj))])
    else:
        it = iter(obj)
    _vm.stack.append(it); _f.pc += 1


@handler(O.ITER_NEXT)
def _(_vm, _f, _op, _a, _l):
    it = _vm.stack.pop()
    try:
        v = next(it)
        _vm.stack.append(Some(v))
    except StopIteration:
        _vm.stack.append(NONE)
    _f.pc += 1


# ------------------------------------------------------------ 对象
@handler(O.GET_FIELD)
def _(_vm, _f, _op, args, line):
    name = args[0]
    obj = _vm.stack.pop()
    if isinstance(obj, Instance):
        if name in obj.fields:
            _vm.stack.append(obj.fields[name]); _f.pc += 1; return
        # 方法
        m = obj.cls.methods.get(name)
        if m is not None:
            _vm.stack.append(m); _f.pc += 1; return
        raise RuntimeErr(f'{obj.cls.name} 没有字段/方法 `{name}`', line, _vm.filename)
    if isinstance(obj, (Ok, Err, Some)):
        _vm.stack.append(obj.v); _f.pc += 1; return
    if obj is NONE:
        raise TypeErr('对 None 取成员是非法的', line, _vm.filename)
    # 原生值：交给 interp 的 BoundNative
    from .interpreter import BoundNative
    _vm.stack.append(BoundNative(obj, name)); _f.pc += 1


@handler(O.SET_FIELD)
def _(_vm, _f, _op, args, line):
    name = args[0]
    val = _vm.stack.pop(); obj = _vm.stack.pop()
    if isinstance(obj, Instance):
        obj.fields[name] = val; _f.pc += 1; return
    raise TypeErr(f'不能对 {type(obj).__name__} 设字段', line, _vm.filename)


@handler(O.IS_VARIANT)
def _(_vm, _f, _op, args, _l):
    name = args[0]; v = _vm.stack.pop()
    if name == 'Ok':
        _vm.stack.append(isinstance(v, Ok)); _f.pc += 1; return
    if name == 'Err':
        _vm.stack.append(isinstance(v, Err)); _f.pc += 1; return
    if name == 'Some':
        _vm.stack.append(isinstance(v, Some)); _f.pc += 1; return
    if name == 'None':
        _vm.stack.append(v is NONE); _f.pc += 1; return
    # sealed / data class：看 Instance.cls.name 或变体 tag
    if isinstance(v, Instance):
        _vm.stack.append(v.cls.name == name); _f.pc += 1; return
    _vm.stack.append(False); _f.pc += 1


@handler(O.UNWRAP_KIND)
def _(_vm, _f, _op, args, line):
    kind = args[0]
    v = _vm.stack.pop()
    if kind == 'Ok' and isinstance(v, Ok):
        _vm.stack.append(v.v)
    elif kind == 'Err' and isinstance(v, Err):
        _vm.stack.append(v.e)
    elif kind == 'Some' and isinstance(v, Some):
        _vm.stack.append(v.v)
    else:
        raise TypeErr(f'UNWRAP_KIND {kind} 收到 {type(v).__name__}', line, _vm.filename)
    _f.pc += 1


@handler(O.VARIANT_UNWRAP)
def _(_vm, _f, _op, _a, line):
    v = _vm.stack.pop()
    if isinstance(v, (Ok, Err, Some)):
        _vm.stack.append(v.v)
    elif v is NONE:
        _vm.stack.append(NONE)
    elif isinstance(v, Instance):
        # sealed 无参变体
        _vm.stack.append(v)
    else:
        raise TypeErr(f'VARIANT_UNWRAP 收到 {type(v).__name__}', line, _vm.filename)
    _f.pc += 1


# ------------------------------------------------------------ 字符串插值 / 默认值 / 传播
@handler(O.STR_INTERP)
def _(_vm, _f, _op, args, _l):
    n = args[0]
    items = []
    for _ in range(n):
        items.append(_vm.stack.pop())
    items.reverse()
    out = []
    for it in items:
        if isinstance(it, str):
            out.append(it)
        else:
            out.append(format_value(it))
    _vm.stack.append(''.join(out)); _f.pc += 1


@handler(O.DEFAULT_FROM_OPTION)
def _(_vm, _f, _op, _a, _l):
    default = _vm.stack.pop(); opt = _vm.stack.pop()
    if isinstance(opt, Some):
        _vm.stack.append(opt.v)
    elif opt is NONE:
        _vm.stack.append(default)
    else:
        _vm.stack.append(default)
    _f.pc += 1


@handler(O.PROPAGATE_UNWRAP)
def _(_vm, _f, _op, _a, line):
    v = _vm.stack.pop()
    if isinstance(v, Ok):
        _vm.stack.append(v.v); _f.pc += 1; return
    if isinstance(v, Some):
        _vm.stack.append(v.v); _f.pc += 1; return
    # Err / NONE：传播——raise 让上层调用者处理
    raise _PropagateSignal(v)


class _PropagateSignal(Exception):
    def __init__(self, value):
        self.value = value


# ------------------------------------------------------------ 并发（绕路）+ 其他
@handler(O.BREAK)
def _(_vm, _f, _op, args, line):
    raise _BreakSignal()


class _BreakSignal(Exception):
    pass


@handler(O.CONTINUE)
def _(_vm, _f, _op, args, line):
    raise _ContinueSignal()


class _ContinueSignal(Exception):
    pass


@handler(O.PANIC)
def _(_vm, _f, _op, _a, line):
    raise RuntimeErr(f'panic: {_vm.stack.pop()}', line, _vm.filename)


@handler(O.UNREACHABLE)
def _(_vm, _f, _op, _a, line):
    raise RuntimeErr('执行到了不该到的位置', line, _vm.filename)


@handler(O.FALLBACK_INTERP)
def _(_vm, _f, _op, _a, _l):
    raise InterpreterFallback(None)


# ------------------------------------------------------------ lambda / 并发
@handler(O.LAMBDA)
def _(_vm, _f, _op, args, _line):
    code = args[0]
    caps = []
    for inner_slot, outer_slot in (args[1] if len(args) > 1 else []):
        cell = _f.locals[outer_slot] if outer_slot < len(_f.locals) else None
        if cell is None:
            # 变量在闭包创建之后才赋值：先占一个空 cell，后续赋值写进同一个 cell
            cell = [None]
            if outer_slot >= len(_f.locals):
                _f.locals.extend([None] * (outer_slot - len(_f.locals) + 1))
            _f.locals[outer_slot] = cell
        caps.append((inner_slot, cell))
    _vm.stack.append(VMClosure(code, caps))
    _f.pc += 1


@handler(O.SPAWN)
def _(_vm, _f, _op, args, line):
    name, n = args[0], args[1]
    vals = []
    for _i in range(n):
        vals.append(_vm.stack.pop())
    vals.reverse()
    from .runtime import ActorRef, ActorRuntime, deep_copy
    cls = _vm.globals.get(f'__classdef__{name}')
    if cls is None and _vm.interp is not None:
        b = _vm.interp.globals.find(name)
        cls = b.value if b is not None else None
    if cls is None or getattr(cls, 'kind', None) != 'actor':
        raise TypeErr(f'`{name}` 不是 actor，无法 spawn', line, _vm.filename)
    if _vm.interp is None:
        raise RuntimeErr('无法 spawn（BM 没有绑定解释器）', line, _vm.filename)
    vals = [deep_copy(v) for v in vals]
    runtime = ActorRuntime(cls, _vm.interp.fork(), vals, {}, _vm.filename)
    _vm.stack.append(ActorRef(runtime))
    _f.pc += 1


def _message_op(_vm, _f, args, line, is_ask):
    message, n = args[0], args[1]
    vals = []
    for _i in range(n):
        vals.append(_vm.stack.pop())
    vals.reverse()
    ref = _vm.stack.pop()
    from .runtime import ActorRef, Future, deep_copy
    if not isinstance(ref, ActorRef):
        raise TypeErr('send/ask 的目标必须是 actor 引用', line, _vm.filename)
    cls = ref.runtime.cls
    if message not in cls.handlers:
        available = ', '.join(cls.handlers) or '(无)'
        raise RuntimeErr(f'actor `{cls.name}` 没有消息 `{message}`，'
                         f'可用消息: {available}', line, _vm.filename)
    vals = [deep_copy(v) for v in vals]
    if is_ask:
        fut = Future()
        ref.runtime.post(message, vals, {}, fut)
        _vm.stack.append(fut)
    else:
        ref.runtime.post(message, vals, {}, None)
        _vm.stack.append(UNIT)
    _f.pc += 1


@handler(O.SEND)
def _(_vm, _f, _op, args, line):
    _message_op(_vm, _f, args, line, False)


@handler(O.ASK)
def _(_vm, _f, _op, args, line):
    _message_op(_vm, _f, args, line, True)


@handler(O.AWAIT)
def _(_vm, _f, _op, _a, line):
    v = _vm.stack.pop()
    from .runtime import Future
    if isinstance(v, Future):
        _vm.stack.append(v.wait())
    elif isinstance(v, (Ok, Err)):
        _vm.stack.append(v)
    else:
        raise TypeErr('`await` 只作用于 ask 返回的 future', line, _vm.filename)
    _f.pc += 1


@handler(O.SELECT_POLL)
def _(_vm, _f, _op, _a, line):
    deadline_spec = _vm.stack.pop()
    futures = _vm.stack.pop()
    from .runtime import Future
    if not isinstance(futures, list):
        raise TypeErr('select 内部错误：futures 不是列表', line, _vm.filename)
    for fut in futures:
        if not isinstance(fut, Future):
            raise TypeErr('select 的 case 必须等待一个 future', line, _vm.filename)
    import time
    timeout = None if deadline_spec is NONE else float(deadline_spec)
    deadline = None if timeout is None else time.time() + timeout
    while True:
        for i, fut in enumerate(futures):
            if fut.done():
                _vm.stack.append(i)
                _f.pc += 1
                return
        if deadline is not None and time.time() >= deadline:
            _vm.stack.append(-1)
            _f.pc += 1
            return
        time.sleep(0.001)


# ------------------------------------------------------------ 调用
@handler(O.CALL)
def _(_vm, _f, _op, args, line):
    n = args[0]
    arg_values = []
    for _ in range(n):
        arg_values.append(_vm.stack.pop())
    arg_values.reverse()
    callee = _vm.stack.pop()
    _vm._invoke(callee, arg_values, line)
    _f.pc += 1


@handler(O.INVOKE_CLOSURE)
def _(_vm, _f, _op, args, line):
    n = args[0]
    arg_values = []
    for _ in range(n):
        arg_values.append(_vm.stack.pop())
    arg_values.reverse()
    fn = _vm.stack.pop()
    _vm._invoke(fn, arg_values, line)
    _f.pc += 1


@handler(O.BUILTIN)
def _(_vm, _f, _op, args, _line):
    name = args[0]
    _vm.stack.append(NativeFunction(name))
    _f.pc += 1


@handler(O.NATIVE_NAME)
def _(_vm, _f, _op, args, _line):
    name = args[0]
    # __NEW_{Class}__ → 查 interpreter.globals 里的真正 ClassDef
    if name.startswith('__NEW_') and name.endswith('__'):
        cls_name = name[6:-2]
        cls_def = _vm.globals.get(f'__classdef__{cls_name}')
        if cls_def is None:
            # 可能是 variant —— 让 interpreter 处理
            cls_def = _vm.globals.get(f'__classdef__{cls_name}')
        if cls_def is not None:
            _vm.stack.append(cls_def)
        else:
            _vm.stack.append(None)
        _f.pc += 1
        return
    # __VARIANT_{name}__ → variant 构造
    if name.startswith('__VARIANT_') and name.endswith('__'):
        vname = name[10:-2]
        vdef = _vm.globals.get(f'__classdef__{vname}')
        if vdef is not None:
            _vm.stack.append(vdef)
        else:
            _vm.stack.append(None)
        _f.pc += 1
        return
    fn = _vm._natives.get(name)
    if fn is not None:
        _vm.stack.append(fn)
    else:
        _vm.stack.append(None)
    _f.pc += 1


@handler(O.CALL_METHOD)
def _(_vm, _f, _op, args, line):
    name = args[0]
    n = args[1]
    arg_values = []
    for _ in range(n):
        arg_values.append(_vm.stack.pop())
    arg_values.reverse()
    obj = _vm.stack.pop()
    from .interpreter import BoundNative
    if isinstance(obj, Instance):
        method = obj.cls.methods.get(name)
        if method is None:
            raise RuntimeErr(f'{obj.cls.name} 没有方法 `{name}`', line, _vm.filename)
        _vm._invoke(method, [obj] + arg_values, line)
        _f.pc += 1
        return
    if isinstance(obj, ClassDef):
        raise RuntimeErr(f'`{obj.name}` 不能当作值来调用', line, _vm.filename)
    bound = BoundNative(obj, name)
    _vm._invoke(bound, arg_values, line)
    _f.pc += 1


def _invoke(self, callee, args, line):
    """把 callee 统一调起来。"""
    if callee is None:
        raise RuntimeErr('调用了 None', line, self.filename)

    # 内建 NativeFunction：print/len/abs/panic
    if isinstance(callee, NativeFunction):
        out = self._call_native(callee.name, args, line)
        self.stack.append(out)
        return

    # BoundNative：原生值的方法（Str.upper / List.push 等）
    from .builtins import call_method
    from .interpreter import BoundNative
    if isinstance(callee, BoundNative):
        out = call_method(self.interp, callee.obj, callee.name, args, {}, line)
        self.stack.append(out)
        return

    # Ok/Err/Some 构造器（我们用 NATIVE_NAME 取到的 lambda）
    if callable(callee) and callee in self._natives.values():
        if callee == self._natives['None']:
            self.stack.append(callee())
        else:
            self.stack.append(callee(*args))
        return

    # 函数 Code 对象（顶层函数 / 方法 / init）
    from .codegen import Code
    if isinstance(callee, Code):
        # 补默认参数
        args = list(args)
        while len(args) < len(callee.params):
            idx = len(args)
            default = callee.defaults[idx] if idx < len(callee.defaults) else None
            if default is None:
                args.append(NONE)
            else:
                from .interpreter import Env
                env = Env(self.interp.globals if self.interp else None, self.filename)
                args.append(self.interp.eval(default, env) if self.interp else NONE)
        ret = self._run_frame(callee, args)
        self.stack.append(ret)
        return

    # VM 里构造的 lambda
    if isinstance(callee, VMClosure):
        prefill = {}
        for inner_slot, cell in callee.caps:
            prefill[inner_slot] = cell
        args = list(args)
        code = callee.code
        while len(args) < len(code.params):
            idx = len(args)
            default = code.defaults[idx] if idx < len(code.defaults) else None
            if default is not None and self.interp is not None:
                from .interpreter import Env
                env = Env(self.interp.globals, self.filename)
                args.append(self.interp.eval(default, env))
            else:
                args.append(NONE)
        ret = self._run_frame(code, args, prefill=prefill)
        self.stack.append(ret)
        return

    # ClassDef —— 类构造 / variant 构造，用 interpreter.instantiate
    from .values import ClassDef as _ClassDef
    if isinstance(callee, _ClassDef):
        if self.interp is None:
            raise CallError(f'无法构造 {callee.name}（无 interpreter）')
        try:
            from .interpreter import PropagateSignal
            ret = self.interp.instantiate(callee, args, {}, line)
        except PropagateSignal:
            raise
        self.stack.append(ret)
        return

    # interpreter Function —— 类方法 / init / handler，用 interpreter.call_function
    from .values import Function as _InterpFunction
    if isinstance(callee, _InterpFunction):
        if self.interp is None:
            raise CallError(f'无法调用 {callee.name}（无 interpreter）')
        try:
            from .interpreter import PropagateSignal
            # 如果 args[0] 是 Instance → 方法调用，第一个参数是 self，call_function 单独接收 self_obj
            if args and isinstance(args[0], Instance):
                ret = self.interp.call_function(callee, args[1:], {}, self_obj=args[0])
            else:
                ret = self.interp.call_function(callee, args, {})
        except PropagateSignal:
            raise
        self.stack.append(ret)
        return

    raise CallError(f'无法调用 {callee!r}')


# 把上面 _invoke 挂到 VM 上
def _run_frame(self, code, args, prefill=None):
    """同步调用一个 Code，拿到返回值。prefill 是闭包捕获的初始槽位。"""
    frame = Frame(code, args, {})
    if prefill:
        for slot, value in prefill.items():
            if slot >= len(frame.locals):
                frame.locals.extend([None] * (slot - len(frame.locals) + 1))
            frame.locals[slot] = value
    self.frames.append(frame)
    try:
        self._exec_frame(frame)
    except _ReturnSignal as rs:
        self.frames.pop()
        return rs.value
    except _BreakSignal:
        self.frames.pop()
        raise VMError('VM 执行到 break 溢出调用栈（循环结构未闭合）')
    except _ContinueSignal:
        self.frames.pop()
        raise VMError('VM 执行到 continue 溢出调用栈（循环结构未闭合）')
    except _PropagateSignal as ps:
        # `?` 语义：把 Err/NONE 作为当前函数的返回值
        self.frames.pop()
        return ps.value
    self.frames.pop()
    return UNIT


def _call_native(self, name, args, line):
    if name == 'print':
        if not args:
            print()
            return UNIT
        print(*[format_value(a) for a in args])
        return UNIT
    if name == 'len':
        return len(args[0])
    if name == 'abs':
        return abs(args[0])
    if name == 'panic':
        raise RuntimeErr(f'panic: {format_value(args[0])}', line, self.filename)
    raise RuntimeErr(f'未知内建 `{name}`', line, self.filename)


VM._invoke = _invoke
VM._run_frame = _run_frame
VM._call_native = _call_native
