"""classnet v0.1 包入口。"""

from .interpreter import Interpreter
from .parser import parse_source

__all__ = ['Interpreter', 'parse_source']
__version__ = '0.1.0'
