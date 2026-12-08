"""classnet v0.1 —— actor 运行时：邮箱、Future、消息投递。

语义与设计文档 §5 对齐：
  * 每个 actor 一个线程、一个邮箱，状态只被自己的线程修改。
  * 消息在投递时深拷贝（引用类型 ActorRef / Future / 函数不拷贝）。
  * 邮箱有界，写满时阻塞发送方（背压）。
"""

import queue
import threading

from .errors import CallError, PropagateSignal
from .values import Err, Instance, Ok, Some


class Future:
    __slots__ = ('_event', '_value', '_error')

    def __init__(self):
        self._event = threading.Event()
        self._value = None
        self._error = None

    def set_result(self, value):
        self._value = value
        self._event.set()

    def set_error(self, err):
        self._error = err
        self._event.set()

    def done(self):
        return self._event.is_set()

    def wait(self, timeout=None):
        if not self._event.wait(timeout):
            return Err(CallError('等待回复超时'))
        if self._error is not None:
            return Err(CallError(self._error))
        return self._value

    def __cnet_repr__(self):
        return f'<future {"done" if self.done() else "pending"}>'


class ActorRuntime:
    def __init__(self, cls, interp, init_args, init_kwargs, filename='<source>'):
        self.cls = cls
        self.interp = interp
        self.instance = Instance(cls)
        self.queue = queue.Queue(maxsize=1024)
        self.alive = True
        self.failure = None
        self.init_args = init_args
        self.init_kwargs = init_kwargs
        self.filename = filename
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    # ------------------------------------------------------------------
    def _initialize(self):
        for f in self.cls.fields:
            if f.default is not None:
                self.instance.fields[f.name] = self.interp.eval(f.default, self.cls.closure)
        if self.cls.init is not None:
            self.instance.frozen = False
            self.interp.call_function(self.cls.init, self.init_args,
                                      self.init_kwargs, self.instance)
            self.instance.frozen = True
        else:
            for i, f in enumerate(self.cls.fields):
                if i < len(self.init_args):
                    self.instance.fields[f.name] = self.init_args[i]
                elif f.name in self.init_kwargs:
                    self.instance.fields[f.name] = self.init_kwargs.pop(f.name)
                elif f.default is None:
                    raise RuntimeError(f'actor {self.cls.name} 缺少字段 {f.name}')

    def _loop(self):
        try:
            self._initialize()
        except Exception as e:  # noqa: BLE001 - 构造失败要显式记录下来
            self.failure = e
            self.alive = False
            return

        while True:
            msg = self.queue.get()
            if msg is None:
                return
            name, args, kwargs, fut = msg
            handler = self.cls.handlers.get(name)
            try:
                ret = self.interp.call_function(handler, args, kwargs, self.instance)
                if fut is not None:
                    fut.set_result(ret if isinstance(ret, (Ok, Err)) else Ok(ret))
            except PropagateSignal as p:
                if fut is not None:
                    fut.set_result(p.value)
            except Exception as e:  # noqa: BLE001 - 处理器崩溃不应拖垮进程
                if fut is not None:
                    fut.set_result(Err(CallError(str(e))))

    # ------------------------------------------------------------------
    def post(self, name, args, kwargs, fut):
        if not self.alive:
            if fut is not None:
                fut.set_result(Err(CallError(f'actor 已停止: {self.failure}')))
            return
        self.queue.put((name, args, kwargs, fut))


class ActorRef:
    __slots__ = ('runtime',)

    def __init__(self, runtime):
        self.runtime = runtime

    def __cnet_repr__(self):
        return f'<ref {self.runtime.cls.name}>'


# ---------------------------------------------------------------- 消息拷贝
def deep_copy(v):
    if isinstance(v, (int, float, bool, str)) or v is None:
        return v
    if isinstance(v, list):
        return [deep_copy(x) for x in v]
    if isinstance(v, dict):
        return {k: deep_copy(x) for k, x in v.items()}
    if isinstance(v, Instance):
        copy = Instance(v.cls)
        copy.fields = {k: deep_copy(x) for k, x in v.fields.items()}
        return copy
    if isinstance(v, Ok):
        return Ok(deep_copy(v.v))
    if isinstance(v, Err):
        return Err(deep_copy(v.e))
    if isinstance(v, Some):
        return Some(deep_copy(v.v))
    return v
