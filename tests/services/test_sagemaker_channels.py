"""SageMaker channel names are folder names under the job's work directory."""

from pathlib import Path

import pytest

from oblako.engines.sagemaker.executor import SageMakerExecutor, check_channel_names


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


def test_duplicate_channel_names_are_refused() -> None:
    """Two inputs with one name would download into the same folder."""
    with pytest.raises(ValueError, match="unique"):
        check_channel_names([{"ChannelName": "train"}, {"ChannelName": "train"}])


def test_download_refuses_an_escaping_name_before_touching_disk(tmp_path: Path) -> None:
    """The downloader itself checks names, before it creates a folder or calls S3."""
    channel = {
        "ChannelName": "../escaped",
        "DataSource": {"S3DataSource": {"S3Uri": "s3://bucket/prefix"}},
    }
    work = tmp_path / "job"
    work.mkdir()
    with pytest.raises(ValueError, match="channelName"):
        executor = object.__new__(SageMakerExecutor)  # no state: nothing is started
        executor._download_channels(None, [channel], str(work))
    assert list(tmp_path.iterdir()) == [work]
    assert list(work.iterdir()) == []
