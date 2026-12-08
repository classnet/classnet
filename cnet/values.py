"""classnet v0.1 —— 运行时值类型与打印格式化。"""


class UnitType:
    def __repr__(self):
        return 'unit'


UNIT = UnitType()


class NoneOpt:
    """Option 的 None。刻意不用 Python 的 None，避免与宿主语言的空值混淆。"""

    def __repr__(self):
        return 'None'

    def __bool__(self):
        return False


NONE = NoneOpt()


class Ok:
    __slots__ = ('v',)

    def __init__(self, v):
        self.v = v


class Err:
    __slots__ = ('e',)

    def __init__(self, e):
        self.e = e


class Some:
    __slots__ = ('v',)

    def __init__(self, v):
        self.v = v


class RangeVal:
    __slots__ = ('start', 'end', 'inclusive')

    def __init__(self, start, end, inclusive=False):
        self.start = start
        self.end = end
        self.inclusive = inclusive

    def __iter__(self):
        stop = self.end + 1 if self.inclusive else self.end
        return iter(range(self.start, stop))

    def __len__(self):
        stop = self.end + 1 if self.inclusive else self.end
        return max(0, stop - self.start)


class Function:
    __slots__ = ('name', 'params', 'body', 'closure', 'expr_body')

    def __init__(self, name, params, body, closure, expr_body=False):
        self.name = name
        self.params = params
        self.body = body
        self.closure = closure
        self.expr_body = expr_body

    def __repr__(self):
        return f'<fun {self.name}>'


class BoundMethod:
    __slots__ = ('fn', 'obj')

    def __init__(self, fn, obj):
        self.fn = fn
        self.obj = obj


class NativeFunction:
    __slots__ = ('name', 'fn')

    def __init__(self, name, fn=None):
        self.name = name
        self.fn = fn


class ClassDef:
    __slots__ = ('name', 'kind', 'fields', 'methods', 'init', 'handlers',
                 'trait', 'parent', 'closure')

    def __init__(self, name, kind='class', fields=None, methods=None,
                 init=None, handlers=None, trait=None, parent=None, closure=None):
        self.name = name
        self.kind = kind
        self.fields = fields or []
        self.methods = methods or {}
        self.init = init
        self.handlers = handlers or {}
        self.trait = trait
        self.parent = parent
        self.closure = closure

    def all_fields(self):
        return list(self.fields)

    def __repr__(self):
        return f'<{self.kind} {self.name}>'


class Instance:
    __slots__ = ('cls', 'fields', 'frozen')

    def __init__(self, cls):
        self.cls = cls
        self.fields = {}
        self.frozen = True

    def __repr__(self):
        return f'<{self.cls.name}>'


# ---------------------------------------------------------------- 格式化
def format_value(v):
    if v is UNIT:
        return '()'
    if v is NONE:
        return 'None'
    if v is True:
        return 'true'
    if v is False:
        return 'false'
    if isinstance(v, float):
        if v == int(v) and abs(v) < 1e16:
            return f'{v:.1f}'
        return repr(v)
    if isinstance(v, (int, str)):
        return str(v)
    if isinstance(v, RangeVal):
        return f'{v.start}..{"=" if v.inclusive else "<"}{v.end}'
    if isinstance(v, list):
        return '[' + ', '.join(format_value(x) for x in v) + ']'
    if isinstance(v, dict):
        return '{' + ', '.join(f'{format_value(k)}: {format_value(x)}' for k, x in v.items()) + '}'
    if isinstance(v, Ok):
        return f'Ok({format_value(v.v)})'
    if isinstance(v, Err):
        return f'Err({format_value(v.e)})'
    if isinstance(v, Some):
        return f'Some({format_value(v.v)})'
    if isinstance(v, Instance):
        if v.cls.kind in ('data', 'variant'):
            body = ', '.join(f'{k}={format_value(x)}' for k, x in v.fields.items())
            return f'{v.cls.name}({body})'
        return f'<{v.cls.name}>'
    if isinstance(v, Function):
        return v.__repr__()
    if isinstance(v, ClassDef):
        return f'<{v.kind} {v.name}>'
    if isinstance(v, BoundMethod):
        return f'<method {v.fn.name}>'
    if isinstance(v, NativeFunction):
        return f'<native {v.name}>'
    if hasattr(v, '__cnet_repr__'):
        return v.__cnet_repr__()
    return str(v)
