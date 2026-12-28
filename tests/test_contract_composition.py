"""核对公开请求中的上游连线和组合端点，避免两处声明漂移。"""

import re
from pathlib import Path

from suliu.calculation_api import Evaluate
from suliu.computation.relational import Join


def test_documented_join_uses_the_bound_external_roles():
    doc = (Path(__file__).parents[1] / "docs/computation.md").read_text(encoding="utf8")
    (sample,) = (
        block
        for block in re.findall(r"```json\n(.*?)\n```", doc, re.DOTALL)
        if '"includes"' in block and '"combinations"' in block
    )
    call = Evaluate.model_validate_json(sample).evaluation
    (edge,) = call.definition.includes
    (wire,) = edge.inputs
    (join,) = (node for node in call.definition.nodes if isinstance(node, Join))
    (use,) = call.combinations
    term = use.combination
    assert join.left == edge.slot
    assert join.mapping == term.mapping and term.conversions
    assert (join.how, join.identity) == (term.how, term.identity)
    assert term.inputs[0].keys == tuple(pair.left for pair in join.on)
    assert term.inputs[1].keys == tuple(pair.right for pair in join.on)
    bindings = {item.source: item for item in call.inputs}
    assert bindings.keys() == {wire.source, join.right}
    for ref, end in zip((wire.source, join.right), term.inputs, strict=True):
        assert (end.role, end.ordinal) == (ref.role, ref.ordinal)
        assert (end.domain, end.target) == (bindings[ref].domain, bindings[ref].target)
