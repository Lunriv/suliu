"""来源声明逻辑区间。原生游标只比较相接边界，不解释来源的排序规则。"""

import re
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from .changes import Index
from .descriptor import Name, Spec


def _position_name(value):
    if "://" in value or re.search(
        r"(?i)\b(?:password|passwd|pwd|secret|token|api_key|dbname|host|dsn)\s*=", value
    ):
        raise ValueError("connection material is not a position")
    return value


PositionName = Annotated[Name, AfterValidator(_position_name)]
CursorValue = Annotated[PositionName, Field(max_length=256)]
NativeCursor = Annotated[tuple[CursorValue, ...], Field(min_length=1, max_length=8)]
SegmentMode = Literal["cursor", "manifest", "snapshot"]


class Segment(Spec):
    """同一来源绑定、代次、分区从 0 开始按 [start,end) 衔接。须有可信 submissionKey。
    cursor 要求可靠全序并携带原生边界。manifest 采用外部变化清单。snapshot 采用完整快照。
    应送数 expectedCount 独立于区间宽度，未核完整的区间不推进。
    """

    mode: SegmentMode
    generation: PositionName
    partition: PositionName
    start: Index
    end: Index
    before: NativeCursor | None = None
    after: NativeCursor | None = None

    @model_validator(mode="after")
    def boundaries(self) -> Self:
        if self.end <= self.start:
            raise ValueError("empty or inverted interval")
        if self.mode == "cursor":
            if self.after is None or bool(self.before) != (self.start > 0):
                raise ValueError("cursor boundaries required")
            if self.before and (
                len(self.before) != len(self.after) or self.before == self.after
            ):
                raise ValueError("inconsistent cursor boundaries")
        elif self.before or self.after:
            raise ValueError("unexpected cursor")
        return self
