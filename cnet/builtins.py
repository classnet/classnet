"""classnet v0.1 —— 全局函数与方法分派。"""

from .errors import RuntimeErr, TypeErr
from .values import (NONE, UNIT, Err, NativeFunction, NoneOpt, Ok, RangeVal,
                     Some, format_value)


# ---------------------------------------------------------------- 全局函数
def _bi_print(interp, args, kwargs):
    print(' '.join(format_value(a) for a in args))
    return UNIT


def _bi_len(interp, args, kwargs):
    if not args:
        raise TypeErr('len 需要一个参数')
    value = args[0]
    if isinstance(value, (list, str, dict)):
        return len(value)
    if isinstance(value, RangeVal):
        return len(value)
    raise TypeErr(f'len 不支持 {type(value).__name__}')


def _bi_panic(interp, args, kwargs):
    message = format_value(args[0]) if args else 'panic'
    raise RuntimeErr(f'panic: {message}')


def _bi_ok(interp, args, kwargs):
    return Ok(args[0] if args else UNIT)


def _bi_err(interp, args, kwargs):
    return Err(args[0] if args else UNIT)


def _bi_some(interp, args, kwargs):
    return Some(args[0] if args else UNIT)


def _bi_abs(interp, args, kwargs):
    value = args[0]
    if isinstance(value, (int, float)):
        return abs(value)
    raise TypeErr('abs 需要数值参数')


def install_globals(interp):
    g = interp.globals
    g.define('print', NativeFunction('print', _bi_print), False)
    g.define('len', NativeFunction('len', _bi_len), False)
    g.define('panic', NativeFunction('panic', _bi_panic), False)
    g.define('abs', NativeFunction('abs', _bi_abs), False)
    g.define('Ok', NativeFunction('Ok', _bi_ok), False)
    g.define('Err', NativeFunction('Err', _bi_err), False)
    g.define('Some', NativeFunction('Some', _bi_some), False)
    g.define('None', NONE, False)


# ---------------------------------------------------------------- 方法分派
def call_method(interp, obj, name, args, kwargs, line=0):
    def need(n, what):
        if len(args) != n:
            raise TypeErr(f'`{name}` 需要 {n} 个参数，实际 {len(args)} 个（{what}）', line)

    # ---- 列表 ----
    if isinstance(obj, list):
        if name == 'len':
            return len(obj)
        if name == 'is_empty':
            return len(obj) == 0
        if name == 'push':
            need(1, 'push 一个元素')
            obj.append(args[0])
            return UNIT
        if name == 'pop':
            if not obj:
                raise RuntimeErr('pop 空列表', line)
            return obj.pop()
        if name == 'first':
            return Some(obj[0]) if obj else NONE
        if name == 'last':
            return Some(obj[-1]) if obj else NONE
        if name == 'map':
            need(1, 'map 一个函数')
            return [interp.call_value(args[0], [x], {}, line) for x in obj]
        if name == 'filter':
            need(1, 'filter 一个谓词')
            return [x for x in obj if interp.call_value(args[0], [x], {}, line)]
        if name == 'sum':
            total = 0
            for x in obj:
                if isinstance(x, bool) or not isinstance(x, (int, float)):
                    raise TypeErr('sum 只支持数值列表', line)
                total += x
            return total
        if name == 'join':
            need(1, 'join 一个分隔符')
            return args[0].join(format_value(x) for x in obj)
        if name == 'collect':
            return list(obj)
        if name == 'contains':
            need(1, 'contains 一个元素')
            return args[0] in obj
        if name == 'sort':
            return sorted(obj)
        if name == 'reverse':
            return list(reversed(obj))
        if name == 'slice':
            need(2, 'slice(start, end)')
            return obj[args[0]:args[1]]
        raise TypeErr(f'List 没有方法 `{name}`', line)

    # ---- 字符串 ----
    if isinstance(obj, str):
        if name == 'len':
            return len(obj)
        if name == 'chars':
            return list(obj)
        if name == 'upper':
            return obj.upper()
        if name == 'lower':
            return obj.lower()
        if name == 'trim':
            return obj.strip()
        if name == 'split':
            need(1, 'split 一个分隔符')
            return obj.split(args[0])
        if name == 'contains':
            need(1, 'contains 一个子串')
            return args[0] in obj
        if name == 'starts_with':
            need(1, 'starts_with 一个前缀')
            return obj.startswith(args[0])
        if name == 'ends_with':
            need(1, 'ends_with 一个后缀')
            return obj.endswith(args[0])
        if name == 'replace':
            need(2, 'replace(old, new)')
            return obj.replace(args[0], args[1])
        if name == 'to_int':
            try:
                return Ok(int(obj))
            except ValueError:
                return Err(f'无法把 {obj!r} 解析为 Int')
        if name == 'to_float':
            try:
                return Ok(float(obj))
            except ValueError:
                return Err(f'无法把 {obj!r} 解析为 Float')
        raise TypeErr(f'Str 没有方法 `{name}`', line)

    # ---- 数值 ----
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if name == 'to_float':
            return float(obj)
        if name == 'to_int':
            return int(obj)
        if name == 'to_str':
            return format_value(obj)
        if name == 'abs':
            return abs(obj)
        if name == 'sqrt':
            if obj < 0:
                raise RuntimeErr('对负数开平方', line)
            return obj ** 0.5
        if name == 'round':
            return round(obj)
        if name == 'seconds':
            return float(obj)
        if name == 'milliseconds':
            return float(obj) / 1000.0
        if name == 'min':
            need(1, 'min 另一个数')
            return min(obj, args[0])
        if name == 'max':
            need(1, 'max 另一个数')
            return max(obj, args[0])
        raise TypeErr(f'数值没有方法 `{name}`', line)

    # ---- Map ----
    if isinstance(obj, dict):
        if name == 'len':
            return len(obj)
        if name == 'is_empty':
            return len(obj) == 0
        if name == 'get':
            need(1, 'get 一个键')
            return Some(obj[args[0]]) if args[0] in obj else NONE
        if name == 'keys':
            return list(obj.keys())
        if name == 'values':
            return list(obj.values())
        if name == 'contains':
            need(1, 'contains 一个键')
            return args[0] in obj
        raise TypeErr(f'Map 没有方法 `{name}`', line)

    # ---- 区间 ----
    if isinstance(obj, RangeVal):
        if name == 'len':
            return len(obj)
        if name == 'contains':
            need(1, 'contains 一个值')
            return args[0] in list(obj)
        raise TypeErr(f'Range 没有方法 `{name}`', line)

    # ---- Result ----
    if isinstance(obj, (Ok, Err)):
        if name == 'is_ok':
            return isinstance(obj, Ok)
        if name == 'is_err':
            return isinstance(obj, Err)
        if name == 'unwrap_or':
            need(1, 'unwrap_or 一个默认值')
            return obj.v if isinstance(obj, Ok) else args[0]
        if name == 'map':
            need(1, 'map 一个函数')
            return Ok(interp.call_value(args[0], [obj.v], {}, line)) if isinstance(obj, Ok) else obj
        raise TypeErr(f'Result 没有方法 `{name}`', line)

    # ---- Option ----
    if isinstance(obj, (Some, NoneOpt)):
        if name == 'is_some':
            return isinstance(obj, Some)
        if name == 'is_none':
            return isinstance(obj, NoneOpt)
        if name == 'unwrap_or':
            need(1, 'unwrap_or 一个默认值')
            return obj.v if isinstance(obj, Some) else args[0]
        if name == 'map':
            need(1, 'map 一个函数')
            return Some(interp.call_value(args[0], [obj.v], {}, line)) if isinstance(obj, Some) else NONE
        raise TypeErr(f'Option 没有方法 `{name}`', line)

    raise TypeErr(f'类型 {type(obj).__name__} 没有方法 `{name}`', line)
