"""运行内符号与局部错误位置。"""

from pydantic import Field, StrictInt

from ..model.descriptor import Name, Spec
from .plan import CalculationError


class LogicError(CalculationError):
    def __init__(self, code: str, location: tuple[str | int, ...]):
        super().__init__(code)
        self.code = code
        self.location = location


class InputRef(Spec):
    role: Name
    ordinal: StrictInt = Field(default=0, ge=0, le=2**63 - 1)


class PortRef(Spec):
    node: Name
    port: Name


Source = InputRef | PortRef
