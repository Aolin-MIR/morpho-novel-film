"""Regression coverage for holding a word, lifting it and slight wrist rebound."""
import importlib.util
from pathlib import Path

import pytest

module_spec = importlib.util.spec_from_file_location(
    "render_live_metalepsis", Path(__file__).resolve().parents[1] / "scripts/render_live_metalepsis.py"
)
renderer = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(renderer)


def tracked_take():
    polygon = [[.4, .7], [.5, .7], [.5, .8], [.4, .8]]
    return {
        "caption": "她不肯作证", "remove": "不", "show": .5, "grab": 1.5,
        "release": 4.5, "boundary": .75, "matte_opacity": .8,
        "performance": {**dict.fromkeys(("identity", "gesture", "scale", "following_action"), "observed"),
                        **dict.fromkeys(("same_performer", "arm_connected", "perspective_consistent"), True)},
        "tracking": [
            {"at": t, "tip": [.45, y], "mask": polygon}
            for t, y in ((.5, .6), (1.5, .8), (2.5, .8), (3, .77), (3.5, .78), (4.5, .65))
        ]
    }


def test_word_waits_for_separation_and_stays_out_after_wrist_rebound():
    spec = tracked_take()
    _, _, touch = renderer.validate(spec, 5)
    def progress(t):
        tip, _ = renderer.positions(spec["tracking"], t)
        return renderer.extraction_progress(spec, t, touch[1], tip[1], 864, 52)
    assert progress(2.49) == 0
    assert 0 < progress(3) < 1
    assert progress(3) == pytest.approx(progress(3.5))
    assert progress(4.25) == progress(5) == 1


@pytest.mark.parametrize(("index", "offset"), [(0, .1), (-1, -.1)])
def test_unsupported_contact_tracking_interval_is_rejected(index, offset):
    spec = tracked_take()
    spec["tracking"][index]["at"] += offset
    with pytest.raises(ValueError, match="覆盖"):
        renderer.validate(spec, 5)
