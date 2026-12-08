"""classnet v0.1 —— 错误与控制流信号。"""


class CnetError(Exception):
    """所有 classnet 运行时错误的基类。"""

    code = 'CN9000'

    def __init__(self, message, line=0, filename='<source>'):
        super().__init__(message)
        self.message = message
        self.line = line
        self.filename = filename

    def render(self):
        tail = f' (at {self.filename}:{self.line})' if self.line else f' (at {self.filename})'
        return f'error[{self.code}]: {self.message}{tail}'


class RuntimeErr(CnetError):
    code = 'CN9001'


class NameErr(CnetError):
    code = 'CN0300'


class ImmutableErr(CnetError):
    code = 'CN0301'


class TypeErr(CnetError):
    code = 'CN0400'


class ImmutableFieldErr(CnetError):
    code = 'CN0302'


# ---------------------------------------------------------------- 控制流
class ReturnSignal(Exception):
    def __init__(self, value):
        self.value = value


class BreakSignal(Exception):
    pass


class ContinueSignal(Exception):
    pass


class PropagateSignal(Exception):
    """`?` 运算符的提前返回。携带要作为函数返回值的内容。"""

    def __init__(self, value):
        self.value = value


class CallError(Exception):
    """远程/本地调用的失败原因，作为 Result 的错误值；也可直接 raise。"""

    def __init__(self, message):
        self.message = message
        super().__init__(message)

    def __cnet_repr__(self):
        return f'CallError({self.message})'
