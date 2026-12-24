from datetime import datetime, timedelta

import nonebot
import pytest

nonebot.init()

from nonebot_plugin_essence_message.dataset import (  # noqa: E402
    QueryValidationError,
    build_query_from_args,
)


def _get_value(command: str, last_time):
    values = {f"{command}.last.last_time": last_time}
    return lambda key: values.get(key)


@pytest.mark.parametrize("command", ["random", "search"])
def test_too_large_relative_time_is_validation_error(command):
    with pytest.raises(QueryValidationError, match="相对时长过大"):
        build_query_from_args(_get_value(command, "800000d"), command, ())


@pytest.mark.parametrize("value", ["999999999999d", "999999999999w"])
def test_duration_beyond_timedelta_range_is_validation_error(value):
    with pytest.raises(QueryValidationError, match="相对时长过大"):
        build_query_from_args(_get_value("random", value), "random", ())


def test_valid_relative_time_is_accepted():
    before = datetime.now() - timedelta(days=7)
    query = build_query_from_args(_get_value("random", "7d"), "random", ())
    after = datetime.now() - timedelta(days=7)
    assert int(before.timestamp()) <= query.from_time <= int(after.timestamp())
