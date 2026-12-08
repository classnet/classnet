#!/usr/bin/env python3
"""classnet 回归测试。

    python tests/run_tests.py

会做五件事：
  1. 跑 examples/ 下所有 .cn，与 tests/expected/*.out 逐行比对（运行时行为）；
  2. 用 `run --vm` 再跑一遍 examples/，断言字节码 VM 输出与解释器逐字一致；
  3. 跑一组运行时错误用例，断言错误码出现；
  4. 对 examples/ 跑 `cn check`，断言 0 个类型错误（检查器不能误报）；
  5. 跑一组类型错误用例，断言错误码出现（检查器不能静默放过）。
"""

import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
CN = ROOT / 'cn.py'
EXAMPLES = sorted((ROOT / 'examples').glob('*.cn'))
EXPECTED = ROOT / 'tests' / 'expected'

ENV = dict(os.environ)
ENV['PYTHONIOENCODING'] = 'utf-8'


def run_file(path, mode='run', extra=()):
    return subprocess.run([sys.executable, str(CN), mode, *extra, str(path)],
                          cwd=str(ROOT), capture_output=True, text=True,
                          encoding='utf-8', errors='replace', env=ENV)


def run_source(source, tmpdir, name, mode='run', extra=()):
    path = tmpdir / f'{name}.cn'
    path.write_text(source, encoding='utf-8')
    return run_file(path, mode, extra)


ERROR_CASES = [
    ('不可变重新赋值', """
fun main():
    let x = 1
    x = 2
""", 'CN0301'),
    ('未定义名称', """
fun main():
    print(y)
""", 'CN0300'),
    ('类型不匹配', """
fun main():
    let s = "a" + 1
""", 'CN0400'),
    ('除以零', """
fun main():
    print(1 / 0)
""", 'CN9001'),
    ('非穷尽匹配', """
sealed class T:
    case A
    case B

fun f(t: T) -> Int:
    return match t:
        case A:
            1

fun main():
    print(f(B))
""", '非穷尽匹配'),
    ('未知消息', """
actor Echo:
    on Ping() -> Int:
        return 1

fun main():
    let e = spawn Echo()
    print((await ask e Pong())?)
""", '没有消息'),
    ('不可变字段赋值', """
class P:
    x: Int
    init(x: Int):
        self.x = x

fun main():
    let p = P(1)
    p.x = 2
""", 'CN0302'),
    ('缩进不是 4 的倍数', """
fun main():
   print(1)
""", '4 个空格'),
    ('Tab 缩进', 'fun main():\n\tprint(1)\n', 'Tab'),
]


# (名称, 源码, 期望出现的错误码)
TYPE_ERROR_CASES = [
    ('标注与值不符', """
fun main():
    let x: Float = "hi"
""", 'CN0417'),
    ('不可变绑定重新赋值', """
fun main():
    let n = 1
    n = 2
""", 'CN0301'),
    ('不可变字段赋值', """
class P:
    x: Int

    init(x: Int):
        self.x = x

    fun bump():
        self.x = 2
""", 'CN0302'),
    ('sealed 非穷尽', """
sealed class Shape:
    case Circle(r: Float)
    case Point

fun area(s: Shape) -> Float:
    return match s:
        case Circle(r):
            3.0
""", 'CN0455'),
    ('Option 非穷尽', """
fun f(o: Option[Int]) -> Int:
    return match o:
        case Some(v):
            v
""", 'CN0455'),
    ('Result 非穷尽', """
fun f(r: Result[Int, Str]) -> Int:
    return match r:
        case Ok(v):
            v
""", 'CN0455'),
    ('? 用在非 Result 函数', """
fun safe() -> Result[Int, Str]:
    return Ok(1)

fun f() -> Int:
    let v = safe()?
    return v
""", 'CN0451'),
    ('? 操作数不是结果类型', """
fun f() -> Result[Int, Str]:
    let v = 1?
    return Ok(v)
""", 'CN0452'),
    ('send 发给有返回值的处理器', """
actor Echo:
    on Ping() -> Int:
        return 1

fun main():
    let e = spawn Echo()
    send e Ping()
""", 'CN0442'),
    ('ask 发给 Unit 处理器', """
actor Echo:
    on Ping():
        print("hi")

fun main():
    let e = spawn Echo()
    let f = ask e Ping()
    print(f)
""", 'CN0443'),
    ('未知消息', """
actor Echo:
    on Ping() -> Int:
        return 1

fun main():
    let e = spawn Echo()
    print((await ask e Pong())?)
""", 'CN0441'),
    ('spawn 非 actor', """
class Plain:
    x: Int

    init(x: Int):
        self.x = x

fun main():
    let p = spawn Plain(1)
    print(p)
""", 'CN0490'),
    ('参数个数不对', """
fun add(a: Int, b: Int) -> Int:
    return a + b

fun main():
    print(add(1))
""", 'CN0418'),
    ('未定义名称', """
fun main():
    print(missing)
""", 'CN0300'),
    ('Int 与 Float 混算', """
fun main():
    let pi = 3.14
    let bad = pi + 1
    print(bad)
""", 'CN0430'),
    ('空集合无法推断', """
fun main():
    let empty = []
    print(empty)
""", 'CN0421'),
    ('trait 方法未实现', """
trait Shape:
    fun area() -> Float

class Box impl Shape:
    side: Float

    init(side: Float):
        self.side = side
""", 'CN0470'),
    ('trait 方法返回类型不符', """
trait Shape:
    fun area() -> Float

class Box impl Shape:
    side: Float

    init(side: Float):
        self.side = side

    fun area() -> Int:
        return 1
""", 'CN0470'),
    ('类型标注语法错误', """
fun main():
    let xs: List[Int, Str] = []
    print(xs)
""", 'CN0415'),
    ('成员不存在', """
class P:
    x: Int

    init(x: Int):
        self.x = x

fun main():
    let p = P(1)
    print(p.size)
""", 'CN0310'),
]


# lambda 捕获专项：解释器与字节码 VM 必须给出完全相同的输出
CAPTURE_CASES = [
    ('逃逸闭包', """
fun make(n: Int) -> (Int) -> Int:
    return x => x + n

fun main():
    let f = make(5)
    print(f(1))
"""),
    ('引用捕获（外层后改）', """
fun main():
    var base = 10
    let g = x => x + base
    print(g(1))
    base = 40
    print(g(1))
"""),
    ('三层嵌套', """
fun main():
    let three = a => (b => (c => a + b + c))
    let t = three(1)(2)
    print(t(3))
"""),
    ('参数遮蔽外层变量', """
fun main():
    let n = 100
    let f = n => n * 2
    print(f(3))
"""),
    ('闭包存入列表', """
fun make(n: Int) -> (Int) -> Int:
    return x => x + n

fun main():
    let fns = [make(10), make(20)]
    print(fns[0](1))
    print(fns[1](1))
"""),
    ('闭包作为参数', """
fun make(n: Int) -> (Int) -> Int:
    return x => x + n

fun apply(f: (Int) -> Int, v: Int) -> Int:
    return f(v)

fun main():
    print(apply(make(3), 4))
"""),
    ('同一工厂的闭包互不干扰', """
fun make(n: Int) -> (Int) -> Int:
    return x => x + n

fun main():
    let a = make(1)
    let b = make(2)
    print(a(0))
    print(b(0))
"""),
    ('循环内创建闭包（逐轮独立）', """
fun main():
    var fs = []
    for i in 0..<3:
        fs = fs + [x => x + i]
    print(fs[0](0))
    print(fs[1](0))
    print(fs[2](0))
"""),
]


def main():
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix='cnet-test-'))

    passed = 0
    failed = 0

    print('== 示例程序 ==')
    for path in EXAMPLES:
        expected_file = EXPECTED / (path.stem + '.out')
        result = run_file(path)
        actual = (result.stdout or '') + (result.stderr or '')
        if not expected_file.exists():
            print(f'  SKIP {path.name}: 缺少期望文件 {expected_file.name}')
            continue
        expected = expected_file.read_text(encoding='utf-8')
        if actual.strip() == expected.strip():
            passed += 1
            print(f'  PASS {path.name}')
        else:
            failed += 1
            print(f'  FAIL {path.name}')
            print('    ---- 期望 ----')
            for line in expected.strip().splitlines():
                print('    | ' + line)
            print('    ---- 实际 ----')
            for line in actual.strip().splitlines():
                print('    | ' + line)

    print('== 字节码 VM（输出须与解释器一致）==')
    for path in EXAMPLES:
        expected_file = EXPECTED / (path.stem + '.out')
        if not expected_file.exists():
            print(f'  SKIP {path.name}: 缺少期望文件 {expected_file.name}')
            continue
        result = run_file(path, extra=['--vm'])
        actual = (result.stdout or '') + (result.stderr or '')
        expected = expected_file.read_text(encoding='utf-8')
        if actual.strip() == expected.strip():
            passed += 1
            print(f'  PASS {path.name}')
        else:
            failed += 1
            print(f'  FAIL {path.name}: VM 输出与解释器不一致')
            print('    ---- 期望 ----')
            for line in expected.strip().splitlines():
                print('    | ' + line)
            print('    ---- 实际 ----')
            for line in actual.strip().splitlines():
                print('    | ' + line)

    print('== lambda 捕获（解释器 vs VM）==')
    for name, source in CAPTURE_CASES:
        interp = run_source(source, tmpdir, 'cap_interp')
        vm = run_source(source, tmpdir, 'cap_vm', extra=['--vm'])
        a = ((interp.stdout or '') + (interp.stderr or '')).strip()
        b = ((vm.stdout or '') + (vm.stderr or '')).strip()
        if interp.returncode == 0 and a == b and a:
            passed += 1
            print(f'  PASS {name}')
        else:
            failed += 1
            print(f'  FAIL {name}')
            print(f'    解释器(rc={interp.returncode}): {a!r}')
            print(f'    VM(rc={vm.returncode}):        {b!r}')

    print('== 错误诊断 ==')
    for name, source, needle in ERROR_CASES:
        result = run_source(source, tmpdir, 'err')
        output = (result.stdout or '') + (result.stderr or '')
        if needle in output and result.returncode != 0:
            passed += 1
            print(f'  PASS {name}')
        else:
            failed += 1
            print(f'  FAIL {name}: 期望包含 {needle!r}，实际输出:')
            for line in output.strip().splitlines()[:4]:
                print('    | ' + line)

    print('== 类型检查（示例不应误报）==')
    for path in EXAMPLES:
        result = run_file(path, 'check')
        output = (result.stdout or '') + (result.stderr or '')
        if result.returncode == 0 and '类型检查通过' in output:
            passed += 1
            print(f'  PASS {path.name}')
        else:
            failed += 1
            print(f'  FAIL {path.name}: 检查器误报')
            for line in output.strip().splitlines()[:6]:
                print('    | ' + line)

    print('== 类型检查（应报错）==')
    for name, source, needle in TYPE_ERROR_CASES:
        result = run_source(source, tmpdir, 'type', mode='check')
        output = (result.stdout or '') + (result.stderr or '')
        if needle in output and result.returncode != 0:
            passed += 1
            print(f'  PASS {name}')
        else:
            failed += 1
            print(f'  FAIL {name}: 期望包含 {needle!r}，实际输出:')
            for line in output.strip().splitlines()[:6]:
                print('    | ' + line)

    print()
    print(f'通过 {passed}，失败 {failed}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
