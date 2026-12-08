"""classnet v0.3 —— AST → 栈式字节码生成器。

两遍：
  1. collect_declarations()  把所有顶层 / 类里的声明先登记，
     算出每个函数 / 方法 / init 的签名、局部槽位布局、闭包捕获
  2. emit_body()            逐条 AST 节点产生指令

codegen 信任 v0.2 类型检查器的结论，不自己做类型/可变性检查。
运行期语义由 VM 负责，这里只决定「栈上放什么、往哪个槽存什么、跳不跳转」。
"""

from . import nodes as N
from . import opcodes as O


# ------------------------------------------------------------ 数据结构
class Code:
    """一个函数 / 方法 / init / handler / 顶层块。"""

    __slots__ = ('name', 'params', 'n_locals', 'n_closure', 'instructions',
                 'source_map', 'owner_class', 'is_init', 'is_handler',
                 'closure_captures', 'node', 'local_names', 'defaults',
                 'captures')

    def __init__(self, name, params=(), n_locals=0, n_closure=0,
                 owner_class=None, is_init=False, is_handler=False):
        self.name = name
        self.params = list(params)          # list of name
        self.n_locals = n_locals
        self.n_closure = n_closure
        self.instructions = []              # list of (op, *args)
        self.source_map = []                # 与 instructions 等长的行号
        self.owner_class = owner_class
        self.is_init = is_init
        self.is_handler = is_handler
        self.closure_captures = []          # [(up_name, idx), ...] 入 Code 对象时固定
        self.node = None                    # AST FunDecl / InitDecl / HandlerDecl / Block
        self.local_names = {}               # name → slot（含 params）
        self.defaults = []                  # list of AST expr or None（位置对应 params）
        self.captures = {}                  # name → 自己帧里的槽（lambda 的自由变量）

    def emit(self, op, *args, line=0):
        self.instructions.append((op,) + args)
        self.source_map.append(line)

    def patch(self, idx, op, *args):
        """回填前向跳转的目标偏移。"""
        self.instructions[idx] = (op,) + args


class Module:
    """一个 .cn 文件的编译产物。"""

    __slots__ = ('functions', 'classes', 'entry', 'constants')

    def __init__(self):
        self.functions = {}       # name → Code (顶层函数)
        self.classes = {}       # name → ClassInfo
        self.entry = None       # 入口 Code（main）
        self.constants = {}     # name → ('fn'|'cls', ...) 引用


class ClassInfo:
    __slots__ = ('name', 'kind', 'trait', 'fields', 'field_order',
                 'methods', 'init', 'handlers', 'variants')

    def __init__(self, name, kind, trait=None):
        self.name = name
        self.kind = kind
        self.trait = trait
        self.fields = []              # [(name, has_default)]
        self.field_order = []
        self.methods = {}             # name → Code
        self.init = None              # Code 或 None
        self.handlers = {}            # name → Code
        self.variants = {}            # name → (kind, params)


# ------------------------------------------------------------ Codegen
def _expr_produces_value(node):
    """静态判断一个表达式是否会真的在栈上留下一个值。
    if / match 的分支里如果有 return / break / continue，就不会产生值。"""
    if isinstance(node, N.IfExpr):
        if node.orelse is None:
            return False
        return all(_block_produces_value(b) for _, b in node.branches) \
            and _block_produces_value(node.orelse)
    if isinstance(node, N.MatchExpr):
        return all(_block_produces_value(c.body) for c in node.cases)
    return True


def _block_produces_value(block):
    if block is None or not block.stmts:
        return False
    return _stmt_produces_value(block.stmts[-1])


def _stmt_produces_value(stmt):
    if isinstance(stmt, (N.Return, N.Break, N.Continue)):
        return False
    if isinstance(stmt, N.ExprStmt):
        return _expr_produces_value(stmt.expr)
    return False


class Codegen:
    def __init__(self, program, filename='<source>'):
        self.program = program
        self.filename = filename
        self.module = Module()

        # 当前正在发射的 Code
        self.code = None
        # 每个作用域里 "name → local slot 或 closure index"
        # 局部：int >= 0 表示 local slot；int < 0 表示 closure (-1 - idx)
        self.scope = {}
        self.scope_stack = []
        # 上一个函数 scope 栈根，用来区分"闭包捕获"还是"新的局部"
        self.scope_base = {}
        # for / while / match 循环的跳转处理链
        self.loop_stack = []
        self.match_stack = []
        # break / continue 回填：先放个占位，稍后 patch
        self.defer_patch = []           # [(instr_index, op, ...)]
        self.next_label = 0
        # lambda 的 Code 壳：AST id → Code（同一个 lambda 节点只生成一次）
        self.lambda_codes = {}
        # 当前类（方法/init/handler 发射时用）
        self.cur_class = None
        # 全局：builtins + 顶层函数/类/变体
        self.global_names = set(('print', 'len', 'abs', 'panic', 'Ok',
                                  'Err', 'Some', 'None'))

    # ========================================================= 主入口
    def run(self):
        self.collect_declarations()
        self.emit_decls()
        return self.module

    # ---------------------------------------------------------- 第一遍
    def collect_declarations(self):
        for stmt in self.program.stmts:
            if isinstance(stmt, N.ClassDecl):
                info = self.collect_class(stmt)
                self.module.classes[stmt.name] = info
            elif isinstance(stmt, N.FunDecl):
                self.module.functions[stmt.name] = self.make_code(
                    stmt, owner=None)
                self.global_names.add(stmt.name)
            elif isinstance(stmt, N.TypeAlias):
                pass
            elif isinstance(stmt, N.Import):
                for name in stmt.names:
                    self.global_names.add(name)

    def collect_class(self, decl):
        info = ClassInfo(decl.name, decl.kind, decl.trait)
        for f in decl.fields:
            info.fields.append((f.name, f.default is not None))
            info.field_order.append(f.name)
        for name, vparams in decl.variants:
            info.variants[name] = (decl.kind, [p.name for p in vparams])
        for m in decl.methods:
            info.methods[m.name] = self.make_code(m, owner=decl.name, is_method=True)
        for h in decl.handlers:
            info.handlers[h.name] = self.make_code(h, owner=decl.name, is_handler=True)
        if decl.init is not None:
            info.init = self.make_code(decl.init, owner=decl.name, is_init=True)
        return info

    def make_code(self, decl, owner=None, is_method=False, is_init=False,
                  is_handler=False):
        """扫一遍函数节点，算出局部槽位数，返回空壳 Code。"""
        # 自顶向下分配：参数先占槽
        params = [p.name for p in decl.params]
        defaults = [p.default for p in decl.params]
        if is_method or is_init:
            # self 固定占槽 0
            params = ['self'] + params
            defaults = [None] + defaults
        code = Code(decl.name, params, n_locals=len(params),
                    owner_class=owner, is_init=is_init, is_handler=is_handler)
        code.node = decl
        code.defaults = defaults
        for i, p in enumerate(params):
            code.local_names[p] = i
        # 扫函数体，看声明了多少局部变量
        max_slot = len(params)

        def walk(node):
            nonlocal max_slot
            if node is None:
                return
            if isinstance(node, N.Let):
                max_slot = max(max_slot, len(params))
                # let 自己要一个槽
                if node.type_ is not None or node.value is not None:
                    max_slot = max(max_slot, len(params) + 1)
            elif isinstance(node, N.Assign):
                tgt = node.target
                if isinstance(tgt, N.Name) and tgt.id not in code.params:
                    # 这里不完美——我们需要知道它是不是声明还是重赋值
                    # 检查器已经决定了，codegen 这里只按"第一次出现就占槽"处理
                    max_slot = max(max_slot, len(params) + 1)
            elif isinstance(node, N.For):
                # for 变量一个槽，再加迭代器、迭代状态（多槽）
                max_slot = max(max_slot, len(params) + 3)
            elif isinstance(node, N.FunDecl):
                # 嵌套函数，单独算，不占当前函数槽
                sub = self.make_code(node, owner=owner)
                self.module.functions[f'{owner or ""}.{node.name}#{id(node)}'] = sub
            for ch in self._children(node):
                walk(ch)

        if decl.body is not None:
            walk(decl.body)
        code.n_locals = max_slot
        # 闭包槽暂时空着（嵌套 lambda 时再补）
        return code

    def _children(self, node):
        if isinstance(node, (N.Block,)):
            return list(node.stmts)
        if isinstance(node, N.Literal):
            return []
        if isinstance(node, N.Name):
            return []
        if isinstance(node, N.Let):
            return [node.value] if node.value else []
        if isinstance(node, N.Assign):
            return [node.target, node.value]
        if isinstance(node, N.Return):
            return [node.value] if node.value else []
        if isinstance(node, N.ExprStmt):
            return [node.expr]
        if isinstance(node, N.For):
            return [node.iterable, node.body]
        if isinstance(node, N.While):
            return [node.cond, node.body]
        if isinstance(node, N.IfExpr):
            out = []
            for c, b in node.branches:
                out.append(c); out.append(b)
            if node.orelse:
                out.append(node.orelse)
            return out
        if isinstance(node, N.MatchExpr):
            out = [node.subject]
            for c in node.cases:
                if c.guard: out.append(c.guard)
                out.append(c.body)
            return out
        if isinstance(node, N.Binary):
            return [node.left, node.right]
        if isinstance(node, N.Unary):
            return [node.operand]
        if isinstance(node, N.Conditional):
            return [node.cond, node.then, node.orelse]
        if isinstance(node, N.Attr):
            return [node.obj]
        if isinstance(node, N.Index):
            return [node.obj, node.index]
        if isinstance(node, N.Call):
            out = [node.callee]
            for a in node.args: out.append(a.value)
            return out
        if isinstance(node, N.ListLit):
            return list(node.items)
        if isinstance(node, N.MapLit):
            return [e for kv in node.pairs for e in kv]
        if isinstance(node, N.TupleLit):
            return list(node.items)
        if isinstance(node, N.Lambda):
            return [node.body]
        if isinstance(node, N.Try):
            return [node.expr]
        if isinstance(node, N.StrInterp):
            return [p for p in node.parts if not isinstance(p, str)]
        if isinstance(node, N.Spawn):
            return list(node.args)
        if isinstance(node, N.MessageOp):
            return [node.ref] + [a.value for a in node.args]
        if isinstance(node, N.Await):
            return [node.expr]
        if isinstance(node, N.Select):
            out = [c.future for c in node.clauses]
            if node.timeout is not None:
                out.append(node.timeout)
                if node.timeout_body is not None:
                    out.append(node.timeout_body)
            return out
        return []

    # ---------------------------------------------------------- 第二遍
    def emit_decls(self):
        for name, code in self.module.functions.items():
            if name.startswith('.'):
                continue
            self.emit_function(code)
        for name, info in self.module.classes.items():
            for mname, mcode in info.methods.items():
                self.emit_function(mcode, class_info=info)
            if info.init is not None:
                self.emit_function(info.init, class_info=info)
            for hname, hcode in info.handlers.items():
                self.emit_function(hcode, class_info=info)
        # main
        main_code = self.module.functions.get('main')
        if main_code is not None:
            self.module.entry = main_code
        # lambda：发射期间还可能发现嵌套 lambda，所以循环到没有新的为止
        done = set()
        while True:
            pending = [(k, c) for k, c in self.lambda_codes.items()
                       if k not in done]
            if not pending:
                break
            for k, sub in pending:
                done.add(k)
                self.emit_function(sub)

    def emit_function(self, code, class_info=None):
        old_code = self.code
        old_scope = self.scope
        old_scope_base = self.scope_base
        self.code = code
        self.scope = {}
        # 参数放槽 0..n_params-1（VM Frame 构造时会把 args 塞进去）
        for i, name in enumerate(code.params):
            self.scope[name] = i
        # lambda 捕获的自由变量：槽位由 VM 在调用时从外层帧填进来
        for name, slot in code.captures.items():
            self.scope[name] = slot
        # 默认参数值已经在 make_code 里存到 code.defaults，VM CALL handler 里补填

        # 把 self 声明为不可变
        if class_info is not None and code.owner_class:
            self.scope_base = dict(self.scope)
        else:
            self.scope_base = {}
        # 函数体
        if isinstance(code.node, N.Lambda):
            self.emit_expr(code.node.body)
            code.emit(O.RETURN, line=getattr(code.node, 'line', 0))
        elif code.node is not None and hasattr(code.node, 'body') and code.node.body is not None:
            # expr body：parser 把 => expr 变成 Block([ExprStmt(expr)])，expr_body=True
            if getattr(code.node, 'expr_body', False):
                block = code.node.body
                if len(block.stmts) == 1 and isinstance(block.stmts[0], N.ExprStmt):
                    self.emit_expr(block.stmts[0].expr)
                    code.emit(O.RETURN, line=getattr(block.stmts[0], 'line', 0))
                else:
                    self.emit_block(block)
            else:
                self.emit_block(code.node.body)
        # 兜底 RETURN_UNIT（防止函数末尾少 return）
        last = code.instructions[-1] if code.instructions else None
        if last and last[0] in (O.RETURN, O.RETURN_UNIT):
            pass
        else:
            code.emit(O.RETURN_UNIT, line=getattr(code.node, 'line', 0))
        self.code = old_code
        self.scope = old_scope
        self.scope_base = old_scope_base

    def emit_block(self, block, keep_result=False):
        if block is None:
            return
        stmts = block.stmts
        for i, stmt in enumerate(stmts):
            is_last = (i == len(stmts) - 1)
            if keep_result and is_last and isinstance(stmt, N.ExprStmt) \
                    and _expr_produces_value(stmt.expr):
                # 只 emit 表达式，不 POP
                self.emit_expr(stmt.expr)
            else:
                self.emit_stmt(stmt)

    # ---------------------------------------------------------- 语句
    def emit_stmt(self, node):
        line = getattr(node, 'line', 0)
        if isinstance(node, N.Let):
            # 如果已经有同名槽（比如闭包外层、或之前声明过），复用；否则新分配
            if node.value is not None:
                self.emit_expr(node.value)
            else:
                self.code.emit(O.CONST_NONE, line=line)
            if node.name in self.scope:
                self.code.emit(O.LOCAL_SET, self.scope[node.name], line=line)
            else:
                idx = self._alloc_local(node.name)
                self.code.emit(O.LOCAL_SET, idx, line=line)
        elif isinstance(node, N.Assign):
            self.emit_assign(node)
        elif isinstance(node, N.Return):
            if node.value is None:
                self.code.emit(O.RETURN_UNIT, line=line)
            else:
                self.emit_expr(node.value)
                self.code.emit(O.RETURN, line=line)
        elif isinstance(node, N.ExprStmt):
            leaves = _expr_produces_value(node.expr)
            self.emit_expr(node.expr)
            if leaves:
                self.code.emit(O.POP, line=line)
        elif isinstance(node, N.For):
            self.emit_for(node)
        elif isinstance(node, N.While):
            self.emit_while(node)
        elif isinstance(node, N.Break):
            self.emit_break(line)
        elif isinstance(node, N.Continue):
            self.emit_continue(line)
        elif isinstance(node, N.FunDecl):
            # 嵌套函数 codegen 完了（第一遍），这里只需要声明闭包槽
            # 为了简单，把它当成闭包常量推入当前 scope
            self._alloc_local(node.name)
            pass
        elif isinstance(node, (N.ClassDecl, N.TypeAlias, N.Import)):
            pass

    def emit_assign(self, node):
        line = getattr(node, 'line', 0)
        target = node.target
        op = node.op[:-1] if node.op != '=' else None

        if op is not None and isinstance(target, N.Attr):
            # obj.f += v  →  obj DUP GET_FIELD f, v, BINOP, SET_FIELD f
            self.emit_expr(target.obj)
            self.code.emit(O.DUP, line=line)
            self.code.emit(O.GET_FIELD, target.name, line=line)
            self.emit_expr(node.value)
            self.code.emit(O.BINOP, op, line=line)
            self.code.emit(O.SET_FIELD, target.name, line=line)
            return
        if op is not None and isinstance(target, N.Index):
            # obj[k] += v → obj k DUP2 GET_INDEX, v, BINOP, SET_INDEX
            self.emit_expr(target.obj)
            self.emit_expr(target.index)
            self.code.emit(O.DUP2, line=line)
            self.code.emit(O.GET_INDEX, line=line)
            self.emit_expr(node.value)
            self.code.emit(O.BINOP, op, line=line)
            self.code.emit(O.SET_INDEX, line=line)
            return

        self.emit_expr(node.value)
        if op is not None:
            # a += b：先算 b（已在栈上），再算 a，交换后算 a op b
            self.emit_expr(target)
            self.code.emit(O.SWAP, line=line)
            self.code.emit(O.BINOP, op, line=line)
        if isinstance(target, N.Name):
            name = target.id
            if name in self.scope:
                self.code.emit(O.LOCAL_SET, self.scope[name], line=line)
            else:
                idx = self._alloc_local(name)
                self.code.emit(O.LOCAL_SET, idx, line=line)
        elif isinstance(target, N.Attr):
            self.emit_expr(target.obj)
            self.code.emit(O.SET_FIELD, target.name, line=line)
        elif isinstance(target, N.Index):
            self.emit_expr(target.obj)
            self.emit_expr(target.index)
            self.code.emit(O.SET_INDEX, line=line)
        else:
            self.code.emit(O.POP, line=line)

    def emit_for(self, node):
        line = getattr(node, 'line', 0)
        iter_slot = self._alloc_local(f'$iter_{line}')
        item_slot = self._alloc_local(node.name)
        self.emit_expr(node.iterable)
        self.code.emit(O.ITER_NEW, line=line)
        self.code.emit(O.LOCAL_SET, iter_slot, line=line)
        start_idx = len(self.code.instructions)
        self.code.emit(O.LOCAL_GET, iter_slot, line=line)
        self.code.emit(O.ITER_NEXT, line=line)
        # Some(x)/NONE 在栈上；需要先 DUP 一份，JUMP_IF_FALSE pop 一份，
        # VARIANT_UNWRAP 处理另一份
        self.code.emit(O.DUP, line=line)
        jfalse_idx = len(self.code.instructions)
        self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
        self.code.emit(O.VARIANT_UNWRAP, line=line)
        # 每轮给循环变量换新 cell：本轮创建的闭包绑定本轮的值
        self.code.emit(O.LOCAL_REBIND, item_slot, line=line)
        self.loop_stack.append({'break': [], 'continue': []})
        self.emit_block(node.body)
        frame = self.loop_stack.pop()
        for ci in frame['continue']:
            self.code.patch(ci, O.JUMP, start_idx - ci)
        back_idx = len(self.code.instructions)
        self.code.emit(O.JUMP, 0, line=line)
        end_idx = len(self.code.instructions)
        self.code.patch(jfalse_idx, O.JUMP_IF_FALSE, end_idx - jfalse_idx)
        self.code.patch(back_idx, O.JUMP, start_idx - back_idx)
        for bi in frame['break']:
            self.code.patch(bi, O.JUMP, end_idx - bi)

    def emit_while(self, node):
        line = getattr(node, 'line', 0)
        start_idx = len(self.code.instructions)
        self.emit_expr(node.cond)
        jfalse_idx = len(self.code.instructions)
        self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
        self.loop_stack.append({'break': [], 'continue': []})
        self.emit_block(node.body)
        frame = self.loop_stack.pop()
        for ci in frame['continue']:
            self.code.patch(ci, O.JUMP, start_idx - ci)
        back_idx = len(self.code.instructions)
        self.code.emit(O.JUMP, 0, line=line)
        end_idx = len(self.code.instructions)
        self.code.patch(jfalse_idx, O.JUMP_IF_FALSE, end_idx - jfalse_idx)
        self.code.patch(back_idx, O.JUMP, start_idx - back_idx)
        for bi in frame['break']:
            self.code.patch(bi, O.JUMP, end_idx - bi)

    def emit_break(self, line):
        if not self.loop_stack:
            self.code.emit(O.UNREACHABLE, line=line)
            return
        stack = self.loop_stack[-1]
        j_idx = len(self.code.instructions)
        self.code.emit(O.BREAK, 0, line=line)
        stack['break'].append(j_idx)

    def emit_continue(self, line):
        if not self.loop_stack:
            self.code.emit(O.UNREACHABLE, line=line)
            return
        stack = self.loop_stack[-1]
        j_idx = len(self.code.instructions)
        self.code.emit(O.CONTINUE, 0, line=line)
        stack['continue'].append(j_idx)

    # ---------------------------------------------------------- 表达式
    def emit_expr(self, node):
        line = getattr(node, 'line', 0)
        if isinstance(node, N.Literal):
            v = node.value
            if v is True:
                self.code.emit(O.CONST_TRUE, line=line)
            elif v is False:
                self.code.emit(O.CONST_FALSE, line=line)
            elif isinstance(v, int):
                self.code.emit(O.CONST_INT, v, line=line)
            elif isinstance(v, float):
                self.code.emit(O.CONST_FLT, v, line=line)
            elif isinstance(v, str):
                self.code.emit(O.CONST_STR, v, line=line)
            elif v is None:
                self.code.emit(O.CONST_NONE, line=line)
        elif isinstance(node, N.StrInterp):
            self.emit_str_interp(node, line)
        elif isinstance(node, N.Name):
            self.emit_name(node, line)
        elif isinstance(node, N.ListLit):
            for it in node.items: self.emit_expr(it)
            self.code.emit(O.MAKE_LIST, len(node.items), line=line)
        elif isinstance(node, N.MapLit):
            for k, v in node.pairs:
                self.emit_expr(k); self.emit_expr(v)
            self.code.emit(O.MAKE_MAP, len(node.pairs), line=line)
        elif isinstance(node, N.TupleLit):
            for it in node.items: self.emit_expr(it)
            self.code.emit(O.MAKE_TUPLE, len(node.items), line=line)
        elif isinstance(node, N.Unary):
            self.emit_unary(node)
        elif isinstance(node, N.Binary):
            self.emit_binary(node)
        elif isinstance(node, N.Conditional):
            self.emit_ternary(node)
        elif isinstance(node, N.Assign):
            self.emit_assign(node)
            self.emit_expr(node.target)
        elif isinstance(node, N.Attr):
            self.emit_attr(node)
        elif isinstance(node, N.Index):
            self.emit_expr(node.obj)
            self.emit_expr(node.index)
            self.code.emit(O.GET_INDEX, line=line)
        elif isinstance(node, N.Call):
            self.emit_call(node)
        elif isinstance(node, N.Lambda):
            self.emit_lambda(node)
        elif isinstance(node, N.IfExpr):
            self.emit_if_expr(node)
        elif isinstance(node, N.MatchExpr):
            self.emit_match(node)
        elif isinstance(node, N.Try):
            self.emit_try(node)
        elif isinstance(node, N.Spawn):
            self.emit_spawn(node, line)
        elif isinstance(node, N.MessageOp):
            self.emit_message_op(node, line)
        elif isinstance(node, N.Await):
            self.emit_expr(node.expr)
            self.code.emit(O.AWAIT, line=line)
        elif isinstance(node, N.Select):
            self.emit_select(node, line)
        else:
            self.code.emit(O.CONST_NONE, line=line)

    # ---------------------------------------------------------- 并发原语
    def emit_spawn(self, node, line):
        for a in node.args:
            self.emit_expr(a.value)
        self.code.emit(O.SPAWN, node.target, len(node.args), line=line)

    def emit_message_op(self, node, line):
        self.emit_expr(node.ref)
        for a in node.args:
            self.emit_expr(a.value)
        op = O.SEND if node.kind == 'send' else O.ASK
        self.code.emit(op, node.message, len(node.args), line=line)

    def emit_select(self, node, line):
        """select：把所有 future 收进列表，轮询谁先完成，再分派到对应 case 体。"""
        slot_futures = self._alloc_local(f'$sel_{line}')
        slot_idx = self._alloc_local(f'$selidx_{line}')

        n = len(node.clauses)
        for clause in node.clauses:
            self.emit_expr(clause.future)
        self.code.emit(O.MAKE_LIST, n, line=line)
        self.code.emit(O.LOCAL_SET, slot_futures, line=line)

        if node.timeout is not None:
            self.emit_expr(node.timeout)
        else:
            self.code.emit(O.CONST_NONE, line=line)
        self.code.emit(O.LOCAL_GET, slot_futures, line=line)
        # 栈：deadline futures；换个顺序让 SELECT_POLL 读 (futures deadline)
        self.code.emit(O.SWAP, line=line)
        self.code.emit(O.SELECT_POLL, line=line)
        self.code.emit(O.LOCAL_SET, slot_idx, line=line)

        end_jumps = []
        for k, clause in enumerate(node.clauses):
            self.code.emit(O.LOCAL_GET, slot_idx, line=line)
            self.code.emit(O.CONST_INT, k, line=line)
            self.code.emit(O.EQ, line=line)
            self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
            jf = len(self.code.instructions) - 1

            if clause.name:
                saved = self.scope
                self.scope = dict(saved)
                name_slot = self._alloc_local(clause.name)
                self.code.emit(O.LOCAL_GET, slot_futures, line=line)
                self.code.emit(O.CONST_INT, k, line=line)
                self.code.emit(O.GET_INDEX, line=line)
                self.code.emit(O.AWAIT, line=line)
                self.code.emit(O.LOCAL_REBIND, name_slot, line=line)
            body_produces = _block_produces_value(clause.body)
            self.emit_block(clause.body, keep_result=body_produces)
            if body_produces:
                end_jumps.append(len(self.code.instructions))
                self.code.emit(O.JUMP, 0, line=line)
            next_case = len(self.code.instructions)
            self.code.patch(jf, O.JUMP_IF_FALSE, next_case - jf)
            if clause.name:
                self.scope = saved

        # 超时 / 所有 case 都没命中
        if node.timeout_body is not None:
            produces = _block_produces_value(node.timeout_body)
            self.emit_block(node.timeout_body, keep_result=produces)
            if produces:
                end_jumps.append(len(self.code.instructions))
                self.code.emit(O.JUMP, 0, line=line)
        else:
            self.code.emit(O.CONST_UNIT, line=line)
        end = len(self.code.instructions)
        for j in end_jumps:
            self.code.patch(j, O.JUMP, end - j)

    def emit_comprehension(self, node, line):
        """[expr for v in iterable if guard] → MAKE_LIST + 循环 + LIST_APPEND"""
        expr, var, iterable, guard = [a.value for a in node.args]
        slot_list = self._alloc_local(f'$comp_{line}')
        slot_iter = self._alloc_local(f'$compit_{line}')

        self.code.emit(O.MAKE_LIST, 0, line=line)
        self.code.emit(O.LOCAL_SET, slot_list, line=line)
        self.emit_expr(iterable)
        self.code.emit(O.ITER_NEW, line=line)
        self.code.emit(O.LOCAL_SET, slot_iter, line=line)

        saved_scope = self.scope
        self.scope = dict(saved_scope)
        slot_var = self._alloc_local(var.id)

        start = len(self.code.instructions)
        self.code.emit(O.LOCAL_GET, slot_iter, line=line)
        self.code.emit(O.ITER_NEXT, line=line)
        self.code.emit(O.DUP, line=line)
        jnext = len(self.code.instructions)
        self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
        self.code.emit(O.VARIANT_UNWRAP, line=line)
        self.code.emit(O.LOCAL_REBIND, slot_var, line=line)
        skip_jumps = []
        if guard is not None:
            self.emit_expr(guard)
            skip_jumps.append(len(self.code.instructions))
            self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
        self.code.emit(O.LOCAL_GET, slot_list, line=line)
        self.emit_expr(expr)
        self.code.emit(O.LIST_APPEND, line=line)
        self.code.emit(O.POP, line=line)   # LIST_APPEND 留下列表，丢掉
        back = len(self.code.instructions)
        self.code.emit(O.JUMP, 0, line=line)
        end = len(self.code.instructions)
        # DUP 留在栈上的那份 NONE 要丢掉，否则表达式结果会被它顶乱
        self.code.emit(O.POP, line=line)
        for j in skip_jumps:
            self.code.patch(j, O.JUMP_IF_FALSE, back - j)
        self.code.patch(jnext, O.JUMP_IF_FALSE, end - jnext)
        self.code.patch(back, O.JUMP, start - back)
        self.code.emit(O.LOCAL_GET, slot_list, line=line)
        self.scope = saved_scope

    def emit_fallback(self, node, line):
        """碰到 actor/select/推导式等复杂语义时，整个节点交给解释器重算，
        结果压栈继续。这是 v0.3 的妥协点。"""
        self.code.emit(O.FALLBACK_INTERP, line=line)

    def emit_str_interp(self, node, line):
        parts = node.parts
        items = []
        n_expr = 0
        for p in parts:
            if isinstance(p, str):
                self.code.emit(O.CONST_STR, p, line=line)
            else:
                self.emit_expr(p)
                n_expr += 1
        self.code.emit(O.STR_INTERP, len(parts), line=line)

    def emit_name(self, node, line):
        name = node.id
        if name in self.scope:
            idx = self.scope[name]
            if idx < 0:
                self.code.emit(O.CLOSURE_GET, -1 - idx, line=line)
            else:
                self.code.emit(O.LOCAL_GET, idx, line=line)
            return
        # 变体（Circle / Rect / Point 等）：无参变体是单例值，有参的是构造器，
        # 都在解释器的 globals 里，这里按全局名取
        if self._is_variant(name):
            self.code.emit(O.GLOBAL_GET, name, line=line)
            return
        # 内建（print/len/Ok/Err/Some/None）
        if name in ('print', 'len', 'abs', 'panic'):
            self.code.emit(O.BUILTIN, name, line=line)
            return
        if name in ('Ok', 'Err', 'Some', 'None'):
            self.code.emit(O.NATIVE_NAME, name, line=line)
            return
        # 全局函数 / 类
        if name in self.module.functions:
            self.code.emit(O.GLOBAL_GET, name, line=line)
            return
        if name in self.module.classes:
            self.code.emit(O.GLOBAL_GET, name, line=line)
            return
        # 兜底：让 VM 抛 NameErr
        self.code.emit(O.GLOBAL_GET, name, line=line)

    def _is_variant(self, name):
        for cinfo in self.module.classes.values():
            if name in cinfo.variants:
                return True
        return False

    def emit_unary(self, node):
        self.emit_expr(node.operand)
        if node.op == '-':
            self.code.emit(O.NEG_I, line=node.line)
        elif node.op == 'not':
            self.code.emit(O.BOOL_NOT, line=node.line)

    def emit_binary(self, node):
        op = node.op
        line = node.line
        self.emit_expr(node.left)
        if op == 'and':
            jfalse = len(self.code.instructions)
            self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
            self.code.emit(O.POP, line=line)
            self.emit_expr(node.right)
            after = len(self.code.instructions)
            self.code.patch(jfalse, O.JUMP_IF_FALSE, after - jfalse)
            return
        if op == 'or':
            jtrue = len(self.code.instructions)
            self.code.emit(O.JUMP_IF_TRUE, 0, line=line)
            self.code.emit(O.POP, line=line)
            self.emit_expr(node.right)
            after = len(self.code.instructions)
            self.code.patch(jtrue, O.JUMP_IF_TRUE, after - jtrue)
            return
        self.emit_expr(node.right)
        table = {
            '+': O.ADD_I, '-': O.SUB_I, '*': O.MUL_I, '/': O.DIV_I, '%': O.MOD_I,
            '**': O.POW_F,
            '==': O.EQ, '!=': O.NE,
            '<': O.LT, '<=': O.LE, '>': O.GT, '>=': O.GE,
            '??': O.DEFAULT_FROM_OPTION,
        }
        inst = table.get(op)
        if inst is not None:
            self.code.emit(inst, line=line)
            return
        if op in ('..', '..<', '..='):
            self.code.emit(O.MAKE_RANGE, op == '..=', line=line)
            return
        # 比较（is）、逻辑（and/or 已处理）
        self.code.emit(O.EQ, line=line)  # fallback

    # ---------------------------------------------------------- 控制流 / 模式
    def emit_ternary(self, node):
        """return a if cond else b"""
        line = node.line
        self.emit_expr(node.cond)
        jfalse = len(self.code.instructions)
        self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
        self.emit_expr(node.then)
        jend = len(self.code.instructions)
        self.code.emit(O.JUMP, 0, line=line)
        orelse_start = len(self.code.instructions)
        self.emit_expr(node.orelse)
        end = len(self.code.instructions)
        self.code.patch(jfalse, O.JUMP_IF_FALSE, orelse_start - jfalse)
        self.code.patch(jend, O.JUMP, end - jend)

    def emit_if_expr(self, node):
        """if c1: b1 elif c2: b2 else: b3"""
        line = node.line
        false_jumps = []   # JUMP_IF_FALSE 的指令下标
        cond_starts = []   # 每个分支（含 elif）条件的起点
        end_jumps = []     # 分支末尾跳向整体结束点的 JUMP 下标
        for cond, body in node.branches:
            cond_starts.append(len(self.code.instructions))
            self.emit_expr(cond)
            false_jumps.append(len(self.code.instructions))
            self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
            produces = _block_produces_value(body)
            self.emit_block(body, keep_result=produces)
            if produces:
                end_jumps.append(len(self.code.instructions))
                self.code.emit(O.JUMP, 0, line=line)
        orelse_start = len(self.code.instructions)
        if node.orelse is not None:
            produces = _block_produces_value(node.orelse)
            self.emit_block(node.orelse, keep_result=produces)
        end = len(self.code.instructions)
        for k, fj in enumerate(false_jumps):
            if k + 1 < len(cond_starts):
                target = cond_starts[k + 1]
            else:
                target = orelse_start
            self.code.patch(fj, O.JUMP_IF_FALSE, target - fj)
        for j in end_jumps:
            self.code.patch(j, O.JUMP, end - j)

    def emit_attr(self, node):
        line = node.line
        self.emit_expr(node.obj)
        # 可选链 obj?.name：在 VM 里处理 None
        self.code.emit(O.GET_FIELD, node.name, line=line)

    def emit_call(self, node):
        line = node.line
        callee = node.callee
        # __comprehension__ 推导式 —— 纯字节码：建列表 + 循环追加
        if isinstance(callee, N.Name) and callee.id == '__comprehension__':
            self.emit_comprehension(node, line)
            return
        # actor 构造 / 变体构造 / 普通构造
        if isinstance(callee, N.Name):
            name = callee.id
            # actor 构造 → spawn 还是普通构造？spawn 会在 spawn 节点
            if name in self.module.classes:
                self.code.emit(O.NATIVE_NAME, f'__NEW_{name}__', line=line)
            elif self._is_variant(name):
                self.code.emit(O.NATIVE_NAME, f'__VARIANT_{name}__', line=line)
            elif name in ('Ok', 'Err', 'Some', 'None'):
                self.code.emit(O.NATIVE_NAME, name, line=line)
            else:
                self.emit_name(callee, line)
        elif isinstance(callee, N.Attr):
            # 方法调用
            self.emit_expr(callee.obj)
            for arg in node.args:
                self.emit_expr(arg.value)
            self.code.emit(O.CALL_METHOD, callee.name, len(node.args), line=line)
            return
        else:
            self.emit_expr(callee)
        # 把参数压栈
        for arg in node.args:
            self.emit_expr(arg.value)
        # CALL 指令
        self.code.emit(O.CALL, len(node.args), line=line)

    # ---------------------------------------------------------- lambda
    def _lambda_code(self, node):
        """为 lambda 表达式生成一个独立的 Code 壳（按 AST 节点缓存）。"""
        key = id(node)
        code = self.lambda_codes.get(key)
        if code is not None:
            return code
        params = [p.name for p in node.params]
        code = Code('<lambda>', params, n_locals=len(params))
        self.lambda_codes[key] = code         # 先登记，防止递归 lambda 死循环
        code.node = node
        code.defaults = [p.default for p in node.params]
        for i, p in enumerate(params):
            code.local_names[p] = i
        # 自由变量：函数体里出现、但不是参数的名字，一律当捕获处理
        # （真正是全局函数/常量的名字也会被捕获，但外层 scope 里存在的才会进 caps）
        seen = []
        self._collect_names(node.body, seen)
        slot = len(params)
        for name in sorted(set(seen)):
            if name in params:
                continue
            code.captures[name] = slot
            code.local_names[name] = slot
            slot += 1
        code.n_locals = slot
        return code

    def _collect_names(self, node, out):
        if node is None:
            return
        if isinstance(node, N.Name):
            out.append(node.id)
            return
        for ch in self._children(node):
            self._collect_names(ch, out)

    def emit_lambda(self, node):
        line = getattr(node, 'line', 0)
        code = self._lambda_code(node)
        caps = []
        for name, inner in code.captures.items():
            if name in self.scope:
                caps.append((inner, self.scope[name]))
        caps.sort()
        self.code.emit(O.LAMBDA, code, caps, line=line)

    def emit_try(self, node):
        """expr? ：让 try 的结果要么是解包后的值，要么被 PROPAGATE 出去。"""
        line = node.line
        self.emit_expr(node.expr)
        # 如果是 Ok/Some → 解包；如果是 Err/NONE → PROPAGATE
        # VM 负责检查类型
        self.code.emit(O.PROPAGATE_UNWRAP, line=line)

    def emit_match(self, node):
        """match subject:
             case P if g: body
             ...
           纯字节码实现：逐个 case 做「模式测试 + guard」，失败跳到下一个 case。
           所有 case 都不匹配时 PANIC（类型检查器已保证穷尽）。"""
        line = getattr(node, 'line', 0)
        subject_slot = self._alloc_local(f'$match_{line}')
        self.emit_expr(node.subject)
        self.code.emit(O.LOCAL_SET, subject_slot, line=line)

        end_jumps = []
        for case in node.cases:
            saved_scope = dict(self.scope)
            fail_jumps = []
            self.emit_pattern(case.pattern, subject_slot, line, fail_jumps)
            if case.guard is not None:
                self.emit_expr(case.guard)
                jf = len(self.code.instructions)
                self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
                fail_jumps.append(jf)
            produces = _block_produces_value(case.body)
            self.emit_block(case.body, keep_result=produces)
            if produces:
                end_jumps.append(len(self.code.instructions))
                self.code.emit(O.JUMP, 0, line=line)
            # 本 case 的失败出口 = 下一条指令（下一个 case 的起点）
            next_case = len(self.code.instructions)
            for f in fail_jumps:
                self.code.patch(f, O.JUMP_IF_FALSE, next_case - f)
            self.scope = saved_scope

        # 走到这里说明没有任何 case 匹配
        self.code.emit(O.CONST_STR, '非穷尽匹配：没有匹配的 case', line=line)
        self.code.emit(O.PANIC, line=line)
        end = len(self.code.instructions)
        for j in end_jumps:
            self.code.patch(j, O.JUMP, end - j)

    def emit_pattern(self, pattern, slot, line, fail_jumps):
        """生成「匹配失败跳到 fail_jumps」的代码；成功则落空继续，且完成绑定。
        栈在成功/失败路径上都必须保持净空（不留下任何值）。"""
        if isinstance(pattern, N.PWildcard):
            return
        if isinstance(pattern, N.PBind):
            self.code.emit(O.LOCAL_GET, slot, line=line)
            if pattern.name in self.scope:
                self.code.emit(O.LOCAL_REBIND, self.scope[pattern.name], line=line)
            else:
                idx = self._alloc_local(pattern.name)
                self.code.emit(O.LOCAL_REBIND, idx, line=line)
            return
        if isinstance(pattern, N.PLiteral):
            self.code.emit(O.LOCAL_GET, slot, line=line)
            self._emit_literal_check(pattern.value, line)
            jf = len(self.code.instructions)
            self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
            fail_jumps.append(jf)
            return
        if isinstance(pattern, N.PType):
            name = pattern.name
            subs = pattern.subs or []
            self.code.emit(O.LOCAL_GET, slot, line=line)
            self.code.emit(O.IS_VARIANT, name, line=line)
            jf = len(self.code.instructions)
            self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
            fail_jumps.append(jf)
            if not subs:
                return
            if name in ('Ok', 'Err', 'Some'):
                inner = self._alloc_local(f'$pat_{line}_{name}')
                self.code.emit(O.LOCAL_GET, slot, line=line)
                self.code.emit(O.UNWRAP_KIND, name, line=line)
                self.code.emit(O.LOCAL_SET, inner, line=line)
                self.emit_pattern(subs[0], inner, line, fail_jumps)
                return
            # 类 / sealed 变体：按声明顺序取字段
            field_names = self._pattern_field_names(name)
            for i, sub in enumerate(subs):
                if i >= len(field_names):
                    # 静态拿不到字段名，直接判失败（理论上类型检查器会拦住）
                    self.code.emit(O.CONST_FALSE, line=line)
                    jf = len(self.code.instructions)
                    self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
                    fail_jumps.append(jf)
                    return
                islot = self._alloc_local(f'$pat_{line}_{i}')
                self.code.emit(O.LOCAL_GET, slot, line=line)
                self.code.emit(O.GET_FIELD, field_names[i], line=line)
                self.code.emit(O.LOCAL_SET, islot, line=line)
                self.emit_pattern(sub, islot, line, fail_jumps)
            return
        # 未知模式：判失败
        self.code.emit(O.CONST_FALSE, line=line)
        jf = len(self.code.instructions)
        self.code.emit(O.JUMP_IF_FALSE, 0, line=line)
        fail_jumps.append(jf)

    def _pattern_field_names(self, type_name):
        """类 / 变体类型的字段名（按声明顺序）。"""
        cinfo = self.module.classes.get(type_name)
        if cinfo is not None:
            return [n for n, _ in cinfo.fields]
        for info in self.module.classes.values():
            if type_name in info.variants:
                return list(info.variants[type_name][1])
        return []

    def _emit_literal_check(self, value, line):
        if value is True:
            self.code.emit(O.CONST_TRUE, line=line)
        elif value is False:
            self.code.emit(O.CONST_FALSE, line=line)
        elif isinstance(value, int):
            self.code.emit(O.CONST_INT, value, line=line)
        elif isinstance(value, float):
            self.code.emit(O.CONST_FLT, value, line=line)
        elif isinstance(value, str):
            self.code.emit(O.CONST_STR, value, line=line)
        elif value is None:
            self.code.emit(O.CONST_NONE, line=line)
        else:
            self.code.emit(O.CONST_NONE, line=line)
        self.code.emit(O.EQ, line=line)

    # ---------------------------------------------------------- 工具
    def _alloc_local(self, name=None):
        idx = max(self.code.n_locals, len(self.code.params))
        self.code.n_locals = idx + 1
        if name is not None and name not in self.scope:
            self.scope[name] = idx
            self.code.local_names[name] = idx
        return idx
