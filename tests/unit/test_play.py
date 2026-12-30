"""Reading the first result out of a search page."""

from __future__ import annotations

import pytest

from suar.errors import ToolFailure
from suar.features.play import first_video


def test_the_first_video_and_its_title_are_read() -> None:
    page = (
        'x"videoRenderer":{"videoId":"abcDEF12_-3","thumbnail":{},'
        '"title":{"runs":[{"text":"Tu \\"Chahiye\\""}]}}'
        '"videoRenderer":{"videoId":"zzzzzzzzzzz"'
    )
    assert first_video(page) == ("abcDEF12_-3", 'Tu "Chahiye"')


def test_a_page_without_a_video_is_a_failure() -> None:
    with pytest.raises(ToolFailure):
        first_video('<html>consent</html>"videoId":"short"')
