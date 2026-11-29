"""SageMaker channel names are folder names under the job's work directory."""

import pytest

from oblako.engines.sagemaker.executor import check_channel_names


@pytest.mark.parametrize("name", ["train", "validation", "my.channel-1_a", "x" * 64])
def test_sagemaker_channel_names_are_accepted(name: str) -> None:
    """Names in SageMaker's pattern pass."""
    check_channel_names([{"ChannelName": name}])


@pytest.mark.parametrize(
    "name", ["", "..", ".", "../../etc", "/tmp/x", "a/b", "x" * 65]
)
def test_names_that_escape_or_break_the_pattern_are_refused(name: str) -> None:
    """An absolute path, a separator or a dot folder could write outside the job."""
    with pytest.raises(ValueError, match="channelName"):
        check_channel_names([{"ChannelName": name}])
