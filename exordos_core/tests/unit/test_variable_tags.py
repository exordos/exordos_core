#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

import uuid

import pytest

from exordos_core.vs.dm import models


@pytest.mark.parametrize("tags", [[], ["env:prod", "platform"]])
def test_variable_tags_round_trip(tags):
    variable = models.Variable.restore_from_simple_view(
        project_id=str(uuid.uuid4()),
        setter={"kind": "selector", "selector_strategy": "latest"},
        tags=tags,
    )

    data = variable.dump_to_simple_view()
    restored = models.Variable.restore_from_simple_view(**data)
    assert data["tags"] == tags
    assert restored.tags == tags
    restored.tags = ["updated"]
    assert restored.dump_to_simple_view()["tags"] == ["updated"]


def test_variable_tags_default_to_empty():
    variable = models.Variable.restore_from_simple_view(
        project_id=str(uuid.uuid4()),
        setter={"kind": "selector", "selector_strategy": "latest"},
    )
    assert variable.tags == []
