"""classnet v0.3 —— 栈式字节码指令集。

每条指令的栈效果用括号里的形式标注，箭头左边是栈在指令执行前的顶几项，
右边是指令执行后的顶几项（栈从右往左读，最右边是顶）。

本文件同时充当「指令字典 + 反汇编器」。
"""

# ------------------------------------------------------------ 常量/栈
# CONST_INT n  ( → n)
# CONST_FLT n  ( → n)
# CONST_STR s  ( → s)
# CONST_NONE   ( → NONE)
# CONST_UNIT   ( → UNIT)
# CONST_TRUE   ( → True)
# CONST_FALSE  ( → False)
# DUP          (x → x x)
# POP          (x → )
# SWAP         (a b → b a)
# LOCAL_SET i  (x → )  写第 i 个局部槽（槽已有 cell 时写 cell，否则建 cell）
# LOCAL_REBIND i (x → ) 给第 i 个局部槽换一个新 cell（循环变量逐轮独立绑定）
# LOCAL_GET i  ( → v)  读第 i 个局部槽
# LOCAL_MUT i  ( → 看不变)  标记第 i 个槽可变（运行时只存值）
# GLOBAL_SET n (x → )  全局按名存
# GLOBAL_GET n ( → v)  全局按名取
# CLOSURE_SET i (x → ) 闭包槽写入
# CLOSURE_GET i ( → v) 闭包槽读取
CONST_INT = 'CONST_INT'
CONST_FLT = 'CONST_FLT'
CONST_STR = 'CONST_STR'
CONST_NONE = 'CONST_NONE'
CONST_UNIT = 'CONST_UNIT'
CONST_TRUE = 'CONST_TRUE'
CONST_FALSE = 'CONST_FALSE'
DUP = 'DUP'
DUP2 = 'DUP2'
POP = 'POP'
SWAP = 'SWAP'
LOCAL_SET = 'LOCAL_SET'
LOCAL_REBIND = 'LOCAL_REBIND'
LOCAL_GET = 'LOCAL_GET'
GLOBAL_SET = 'GLOBAL_SET'
GLOBAL_GET = 'GLOBAL_GET'
CLOSURE_SET = 'CLOSURE_SET'
CLOSURE_GET = 'CLOSURE_GET'

# ------------------------------------------------------------ 算术
# ADD_I    (a b → a+b)  整数
# SUB_I    (a b → a-b)
# MUL_I    (a b → a*b)
# DIV_I    (a b → a/b)   整数除法，除零 panic
# MOD_I    (a b → a%b)
# NEG_I    (a → -a)
# ADD_F / SUB_F / MUL_F / DIV_F / NEG_F  浮点
# POW_F    (base exp → base**exp)  exp 可以是 Int 或 Float
ADD_I = 'ADD_I'
SUB_I = 'SUB_I'
MUL_I = 'MUL_I'
DIV_I = 'DIV_I'
MOD_I = 'MOD_I'
NEG_I = 'NEG_I'
ADD_F = 'ADD_F'
SUB_F = 'SUB_F'
MUL_F = 'MUL_F'
DIV_F = 'DIV_F'
NEG_F = 'NEG_F'
POW_F = 'POW_F'
# BINOP op  (a b → a op b)  运行时分派的双目运算（复合赋值等场景）
BINOP = 'BINOP'

# ------------------------------------------------------------ 逻辑/比较
# BOOL_NOT (a → not a)   a 必须是 bool，无真值判断
# BOOL_AND (a b → a and b) 短路：先求值 a，True 才求值 b
# BOOL_OR  (a b → a or b)  短路
# EQ       (a b → a == b)
# NE       (a b → a != b)
# LT / LE / GT / GE  (a b → Bool)  a,b 都是 Int / Float / Str
BOOL_NOT = 'BOOL_NOT'
BOOL_AND = 'BOOL_AND'
BOOL_OR = 'BOOL_OR'
EQ = 'EQ'
NE = 'NE'
LT = 'LT'
LE = 'LE'
GT = 'GT'
GE = 'GE'

# ------------------------------------------------------------ 跳转
# JUMP off          ( → )         无条件跳。off 是相对偏移量（字节）
# JUMP_IF_FALSE off (a → )        a 为 False 时跳
# JUMP_IF_TRUE  off (a → )        a 为 True 时跳
# CALL name         (args... → ret) 按名调用内建/用户函数；命名参数会在调用前重排
# RETURN            (a → )        返回 a，栈回到调用者
# RETURN_UNIT       ( → )         返回 Unit
# CALL_METHOD name n (obj args… → ret)  调用 obj 的方法，n 是参数个数
# INVOKE_CLOSURE    (fn args… → ret)  fn 在栈顶（Closure 对象），n 是参数个数
JUMP = 'JUMP'
JUMP_IF_FALSE = 'JUMP_IF_FALSE'
JUMP_IF_TRUE = 'JUMP_IF_TRUE'
CALL = 'CALL'
CALL_METHOD = 'CALL_METHOD'
INVOKE_CLOSURE = 'INVOKE_CLOSURE'
RETURN = 'RETURN'
RETURN_UNIT = 'RETURN_UNIT'

# ------------------------------------------------------------ 容器
# MAKE_LIST n          (a1… an → [a1,…,an])
# MAKE_MAP   n         (k1 v1… kn vn → {k1:v1,…})
# MAKE_RANGE           (start end → RangeVal(start, end))
# MAKE_TUPLE n         (a1… an → (a1,…,an))
# GET_INDEX            (obj key → obj[key])
# SET_INDEX            (obj key val → )
# LIST_APPEND          (lst val → lst)  推导式用：往列表末尾追加
# GET_LEN              (obj → len(obj))
# ITER_NEW             (obj → Iterator)
# ITER_NEXT            (iter → Option[item])
MAKE_LIST = 'MAKE_LIST'
MAKE_MAP = 'MAKE_MAP'
MAKE_RANGE = 'MAKE_RANGE'
MAKE_TUPLE = 'MAKE_TUPLE'
GET_INDEX = 'GET_INDEX'
SET_INDEX = 'SET_INDEX'
LIST_APPEND = 'LIST_APPEND'
GET_LEN = 'GET_LEN'
ITER_NEW = 'ITER_NEW'
ITER_NEXT = 'ITER_NEXT'

# ------------------------------------------------------------ 对象/匹配
# NEW_CLASS cls offs  (args… → Instance)  offs 是按字段名→位置的 dict
# GET_FIELD  name     (obj → obj.name)
# SET_FIELD  name     (obj val → )  给字段赋值
# IS_VARIANT name     (val → Bool)  检查 sealed 变体 / Ok / Err / Some / None
# VARIANT_UNWRAP      (val → inner)  把 Ok(v)/Some(v) 解包
# UNWRAP_KIND name    (val → inner)  按名字解包：Ok→.v  Err→.e  Some→.v（match 用）
# RESULT_OK  val      ( → Ok(val))
# RESULT_ERR val      ( → Err(val))
# OPTION_SOME val     ( → Some(val))
# OPTION_NONE         ( → NONE)
# RANGE_CONTAINS      (range val → Bool)
NEW_CLASS = 'NEW_CLASS'
GET_FIELD = 'GET_FIELD'
SET_FIELD = 'SET_FIELD'
IS_VARIANT = 'IS_VARIANT'
VARIANT_UNWRAP = 'VARIANT_UNWRAP'
UNWRAP_KIND = 'UNWRAP_KIND'
WRAP_OK = 'WRAP_OK'
WRAP_ERR = 'WRAP_ERR'
WRAP_SOME = 'WRAP_SOME'
WRAP_NONE = 'WRAP_NONE'

# ------------------------------------------------------------ 其他
# BUILTIN name        (args… → ret) 内建方法表（print/len/abs 等）
# METHOD_STATIC name  (obj args… → ret)  trait 静态分派的方法
# STR_INTERP n        (s1 expr1 s2 expr2 … → 拼接 Str)
# DEFAULT_FROM_OPTION (opt default → val)  opt 是 Some(v) 则 v，否则 default
# PROPAGATE           (val → )  把 val 作为错误传播直到上层 `?` 或 try
# PROPAGATE_UNWRAP    (val → inner)  如果 val 是 Ok/Some 则解包，否则传播
# BREAK off           ( → )  break：栈穿透 loop，off 是循环结束点
# CONTINUE off        ( → )
# LAMBDA n_params upvalues  ( → Closure)  在栈上构造闭包对象
# NATIVE_NAME name    ( → Native)  内建函数引用（print/len/abs/panic 等）
# PANIC               (msg → )  终止运行
# UNREACHABLE         ( → )
BUILTIN = 'BUILTIN'
STR_INTERP = 'STR_INTERP'
DEFAULT_FROM_OPTION = 'DEFAULT_FROM_OPTION'
PROPAGATE = 'PROPAGATE'
PROPAGATE_UNWRAP = 'PROPAGATE_UNWRAP'
BREAK = 'BREAK'
CONTINUE = 'CONTINUE'
LAMBDA = 'LAMBDA'
NATIVE_NAME = 'NATIVE_NAME'
PANIC = 'PANIC'
UNREACHABLE = 'UNREACHABLE'
MARK_DEFAULT = 'MARK_DEFAULT'     # 给命名参数/默认参数占位（codegen 内部用）

# ------------------------------------------------------------ 并发（v0.3 先绕回解释器）
# FALLBACK_INTERP  ( → )  遇到就 raise，VM 捕获后把该语句/表达式
#                        整个交给解释器重算，结果压栈继续
FALLBACK_INTERP = 'FALLBACK_INTERP'


# ------------------------------------------------------------ 并发
# SPAWN name n     (args… → ActorRef)   用类 `name` 起一个 actor
# SEND  name n     (ref args… → UNIT)   单向发消息
# ASK   name n     (ref args… → Future) 请求-应答，返回 future
# AWAIT            (val → v)            future 取值（Ok/Err 原样返回）
# SELECT_POLL      (futures deadline → idx)  阻塞直到某个 future 完成或超时；
#                                        idx 是就绪的 clause 下标，超时/无则 -1
SPAWN = 'SPAWN'
SEND = 'SEND'
ASK = 'ASK'
AWAIT = 'AWAIT'
SELECT_POLL = 'SELECT_POLL'


# ------------------------------------------------------------ 反汇编
def disassemble(code, pool, title=''):
    """打印可读的字节码清单。"""
    out = []
    if title:
        out.append(f'; {title}')
    for i, (op, *args) in enumerate(code):
        args_s = _fmt_args(op, args, pool)
        out.append(f'{i * 4:04d}  {op:<22} {args_s}')
    return '\n'.join(out)


def code_name(code):
    return getattr(code, 'name', '?') or '?'


def _fmt_args(op, args, pool):
    if op == CONST_INT:
        return str(args[0])
    if op == CONST_FLT:
        return str(args[0])
    if op == CONST_STR:
        return repr(args[0])
    if op in (LOCAL_GET, LOCAL_SET, LOCAL_REBIND, CLOSURE_GET, CLOSURE_SET):
        return f'#{args[0]}'
    if op in (GLOBAL_GET, GLOBAL_SET, BUILTIN, NATIVE_NAME, GET_FIELD, SET_FIELD,
              IS_VARIANT, UNWRAP_KIND):
        return args[0]
    if op in (NEW_CLASS,):
        return f'{args[0]}  fields={args[1]}'
    if op in (MAKE_LIST, MAKE_MAP, MAKE_TUPLE, STR_INTERP, CALL_METHOD,
              INVOKE_CLOSURE):
        return str(args[0])
    if op == LAMBDA:
        code = args[0]
        caps = args[1] if len(args) > 1 else []
        return f'{code_name(code)} params={len(code.params)} caps={[c[0] for c in caps]}'
    if op in (SPAWN, SEND, ASK):
        return f'{args[0]} n={args[1]}'
    if op == BINOP:
        return args[0]
    if op == MAKE_RANGE:
        return 'inclusive' if (args and args[0]) else 'exclusive'
    if op in (JUMP, JUMP_IF_FALSE, JUMP_IF_TRUE, BREAK, CONTINUE):
        target = args[0]
        return f'→ {target * 4:04d}'
    if op == MARK_DEFAULT:
        return f'arg_name={args[0]}'
    return ' '.join(str(a) for a in args)
