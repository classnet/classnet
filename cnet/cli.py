"""classnet v0.3 —— 命令行入口。

用法:
    python cn.py run          examples/01_hello.cn
    python cn.py run --vm     examples/01_hello.cn
    python cn.py bytecode     examples/01_hello.cn
    python cn.py check        examples/01_hello.cn
    python cn.py tokens       examples/01_hello.cn
    python cn.py ast          examples/01_hello.cn
"""

import glob
import os
import sys
import time

from .checker import Checker
from .codegen import Codegen
from .errors import CnetError
from .interpreter import Interpreter
from .lexer import LexError, Lexer
from .opcodes import disassemble
from .parser import ParseError, parse_source
from .vm import VM


BANNER = 'classnet 0.3.0 — 字节码 VM（MVP，6 示例逐字一致）'


def read_file(path):
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()


def cmd_run(path, use_vm=False):
    source = read_file(path)
    try:
        program = parse_source(source, path)
    except LexError as e:
        print(e.render())
        return 1
    except ParseError as e:
        print(e.render())
        return 1
    interp = Interpreter(path)
    # 先让 interpreter 注册所有顶层声明（FunDecl / ClassDecl / Import 等），
    # VM 自己的 globals 是 codegen 的产物，但 interp.globals 被 VM 用来
    # FALLBACK_INTERP 重算时找名字。
    try:
        for stmt in program.stmts:
            interp.exec_stmt(stmt, interp.globals)
    except (RuntimeError, CnetError):
        pass  # 注册阶段的错误（比如 main 函数里的问题）忽略——真正执行时会再抛
    if use_vm:
        mod = Codegen(program, path).run()
        vm = VM(mod, interp=interp, filename=path)
        return vm.run()
    return interp.run(program)


def cmd_bytecode(path):
    source = read_file(path)
    try:
        program = parse_source(source, path)
    except (LexError, ParseError) as e:
        print(e.render())
        return 1
    mod = Codegen(program, path).run()
    any_code = False
    for name, code in mod.functions.items():
        if code.instructions:
            print(disassemble(code.instructions, {}, f'fun {name}'))
            print()
            any_code = True
    for cname, cinfo in mod.classes.items():
        for mname, mcode in cinfo.methods.items():
            if mcode.instructions:
                print(disassemble(mcode.instructions, {}, f'{cname}.{mname}'))
                print()
                any_code = True
        if cinfo.init is not None and cinfo.init.instructions:
            print(disassemble(cinfo.init.instructions, {}, f'{cname}.<init>'))
            print()
            any_code = True
        for hname, hcode in cinfo.handlers.items():
            if hcode.instructions:
                print(disassemble(hcode.instructions, {}, f'{cname}!{hname}'))
                print()
                any_code = True
    if not any_code:
        print('（没有函数/方法体）')
    return 0


def cmd_check(path):
    if os.path.isdir(path):
        files = sorted(glob.glob(os.path.join(path, '*.cn')))
        if not files:
            print(f'目录里没有 .cn 文件: {path}')
            return 2
    else:
        files = [path]

    started = time.perf_counter()
    total = 0
    for name in files:
        source = read_file(name)
        try:
            program = parse_source(source, name)
        except (LexError, ParseError) as e:
            print(e.render())
            print()
            total += 1
            continue
        diags = Checker(program, name, source).run()
        if not diags:
            if len(files) > 1:
                print(f'通过  {name}')
            continue
        total += len(diags)
        lines = source.split('\n')
        for diag in diags:
            print(diag.render(lines))
            print()
    elapsed = (time.perf_counter() - started) * 1000
    if total == 0:
        print(f'类型检查通过：{len(files)} 个文件，0 个错误（耗时 {elapsed:.0f} ms）')
        return 0
    print(f'编译中止：{total} 个错误，0 个警告（耗时 {elapsed:.0f} ms）')
    return 1


def cmd_tokens(path):
    source = read_file(path)
    try:
        for tok in Lexer(source, path).tokenize():
            print(tok)
    except LexError as e:
        print(e.render())
        return 1
    return 0


def cmd_ast(path):
    source = read_file(path)
    try:
        program = parse_source(source, path)
    except (LexError, ParseError) as e:
        print(e.render())
        return 1
    for stmt in program.stmts:
        print(type(stmt).__name__, '  ', repr(stmt)[:160])
    return 0


USAGE = """classnet v0.3

用法:
  cn run          <file.cn>    解析并执行（默认解释器）
  cn run --vm     <file.cn>    用字节码 VM 执行（遇到 actor/select/lambda/match 会回退解释器）
  cn bytecode     <file.cn>    打印编译后的字节码清单
  cn check        <path>       类型检查（文件或目录）
  cn tokens       <file.cn>    打印词法单元
  cn ast          <file.cn>    打印顶层 AST
  cn version                   版本信息
"""


def _init_console():
    """统一输出编码。

    冻结成 exe 后 stdout 会退回系统区域编码（中文 Windows 上是 cp936），
    同一段中文在解释器里是 UTF-8、在 exe 里是 GBK，两边对不上。
    这里显式改成 UTF-8，并把控制台代码页切到 65001 让终端按 UTF-8 渲染。
    """
    if sys.platform == 'win32':
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass


def main(argv):
    _init_console()
    if not argv or argv[0] in ('-h', '--help', 'help'):
        print(USAGE)
        return 0
    cmd = argv[0]
    if cmd in ('version', '--version', '-v'):
        print(BANNER)
        return 0
    if len(argv) < 2 and cmd != 'bytecode':
        print(USAGE)
        return 2
    # 解析 run --vm
    use_vm = False
    rest = argv[1:]
    if cmd == 'run' and rest and rest[0] == '--vm':
        use_vm = True
        rest = rest[1:]
        if not rest:
            print(USAGE); return 2
    path = rest[0] if rest else ''
    if cmd == 'run':
        try:
            return cmd_run(path, use_vm=use_vm)
        except FileNotFoundError:
            print(f'找不到文件: {path}')
            return 2
        except CnetError as e:
            print(e.render())
            return 1
    if cmd == 'bytecode':
        try:
            return cmd_bytecode(path)
        except FileNotFoundError:
            print(f'找不到文件: {path}')
            return 2
    if cmd == 'check':
        try:
            return cmd_check(path)
        except FileNotFoundError:
            print(f'找不到文件: {path}')
            return 2
    if cmd == 'tokens':
        return cmd_tokens(path)
    if cmd == 'ast':
        return cmd_ast(path)
    print(f'未知命令: {cmd}')
    print(USAGE)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
