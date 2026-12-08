"""classnet v0.1 —— AST 节点定义。

每个节点都带 line，用于运行时错误定位。这里刻意不使用继承，
避免 dataclass 默认值与父类字段的位置冲突。
"""

from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------- 程序与块
@dataclass
class Block:
    stmts: list
    line: int = 0


# ---------------------------------------------------------------- 表达式
@dataclass
class Literal:
    value: Any
    line: int = 0


@dataclass
class StrInterp:
    parts: list          # list[str | Node]
    line: int = 0


@dataclass
class Name:
    id: str
    line: int = 0


@dataclass
class ListLit:
    items: list
    line: int = 0


@dataclass
class MapLit:
    pairs: list          # list[(Node, Node)]
    line: int = 0


@dataclass
class TupleLit:
    items: list
    line: int = 0


@dataclass
class Unary:
    op: str
    operand: Any
    line: int = 0


@dataclass
class Binary:
    op: str
    left: Any
    right: Any
    line: int = 0


@dataclass
class Conditional:
    cond: Any
    then: Any
    orelse: Any
    line: int = 0


@dataclass
class Assign:
    target: Any
    op: str
    value: Any
    line: int = 0


@dataclass
class Attr:
    obj: Any
    name: str
    optional: bool = False
    line: int = 0


@dataclass
class Index:
    obj: Any
    index: Any
    line: int = 0


@dataclass
class Arg:
    name: Optional[str]
    value: Any


@dataclass
class Call:
    callee: Any
    args: list
    line: int = 0


@dataclass
class Lambda:
    params: list
    body: Any
    line: int = 0


@dataclass
class IfExpr:
    branches: list       # list[(cond, Block)]
    orelse: Optional[Block]
    line: int = 0


@dataclass
class MatchCase:
    pattern: Any
    guard: Any
    body: Block


@dataclass
class MatchExpr:
    subject: Any
    cases: list
    line: int = 0


@dataclass
class Try:
    expr: Any
    line: int = 0


@dataclass
class Spawn:
    target: str
    args: list
    line: int = 0


@dataclass
class MessageOp:
    kind: str            # 'ask' | 'send'
    ref: Any
    message: str
    args: list
    line: int = 0


@dataclass
class Await:
    expr: Any
    line: int = 0


@dataclass
class SelectClause:
    name: Optional[str]
    future: Any
    body: Block


@dataclass
class Select:
    clauses: list
    timeout: Any
    timeout_body: Optional[Block]
    line: int = 0


# ---------------------------------------------------------------- 模式
@dataclass
class PWildcard:
    line: int = 0


@dataclass
class PBind:
    name: str
    line: int = 0


@dataclass
class PType:
    name: str
    subs: list
    line: int = 0


@dataclass
class PLiteral:
    value: Any
    line: int = 0


# ---------------------------------------------------------------- 声明
@dataclass
class Param:
    name: str
    type_: Any = None
    default: Any = None


@dataclass
class Field:
    name: str
    type_: Any = None
    default: Any = None
    mutable: bool = False
    public: bool = False
    line: int = 0


@dataclass
class Handler:
    name: str
    params: list
    ret: Any
    body: Block
    line: int = 0


@dataclass
class FunDecl:
    name: str
    params: list
    ret: Any
    body: Optional[Block]
    expr_body: bool = False
    line: int = 0
    type_params: list = field(default_factory=list)


@dataclass
class ClassDecl:
    name: str
    kind: str            # class | data | sealed | actor
    trait: Optional[str]
    fields: list
    methods: list
    init: Optional[FunDecl]
    variants: list       # list[(name, [Param])]
    handlers: list
    line: int = 0


@dataclass
class Let:
    name: str
    mutable: bool
    type_: Any
    value: Any
    line: int = 0


@dataclass
class Return:
    value: Any
    line: int = 0


@dataclass
class Break:
    line: int = 0


@dataclass
class Continue:
    line: int = 0


@dataclass
class For:
    name: str
    iterable: Any
    body: Block
    line: int = 0


@dataclass
class While:
    cond: Any
    body: Block
    line: int = 0


@dataclass
class ExprStmt:
    expr: Any
    line: int = 0


@dataclass
class Import:
    module: str
    names: list
    line: int = 0


@dataclass
class TypeAlias:
    name: str
    type_: Any = None
    line: int = 0
