import pytest
import sys
import os
import yaml

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from bot import PlotBot


@pytest.fixture(scope="module")
def bot(station_config):
    config_file = "test_config.yml"
    config = {
        "bot": {
            "token": '9999999999:BBBBBBBRBBBBBBBBBBBBBBBBBBBBBBBBBBB',
            "admin_ids": [123456789, 987654321],
        }
    }
    # Write the config to a file
    with open(config_file, "w") as f:
        yaml.dump(config, f)

    yield PlotBot(config_file, station_config)

    # Clear the test config file after the test
    os.remove(config_file)


@pytest.fixture(scope="module")
def station_config():
    stations = """
- name: Zürich
  region: Zurich
  lat: 47.3667
  lon: 8.55

- name: Basel
  region: Basilea
  lat: 47.5584
  lon: 7.57327

- name: Bern
  region: Canton Berne
  lat: 47.5056
  lon: 8.72413
    """
    return yaml.safe_load(stations)


def test_available_locations(bot):
    assert bot._available_locations() == [
        '_Available locations_', '', '*Basilea*', '- Basel', '',
        '*Canton Berne*', '- Bern', '', '*Zurich*', '- Zürich'
    ]


# ---- map videos ----

import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.ext import ExtBot

from ecmwf_maps import EcmwfMaps, MapVideo, MapVideoSet

MAP_CONFIG = {
    'key': 'central_europe',
    'name': 'Central Europe',
    'projection': 'opencharts_central_europe',
    'step_interval': 6,
    'last_step': 240,
    'products': [{
        'key': 't500',
        'label': '500 hPa temperature',
        'product': 'medium-t-z',
    }, {
        'key': 'snowfall',
        'label': 'Snowfall',
        'product': 'medium-snowfall',
        'first_step': 6,
    }],
}


@pytest.fixture
def maps(tmp_path):
    maps = EcmwfMaps(MAP_CONFIG, data_dir=str(tmp_path))
    videos = []
    for key in ['t500', 'snowfall']:
        path = tmp_path / f'{key}.mp4'
        path.write_bytes(b'fake video')
        videos.append(MapVideo(key, key, str(path), 1200, 1080, 10))
    maps._ready = MapVideoSet(datetime.datetime(2026, 12, 6, 0),
                              tuple(videos))
    return maps


@pytest.fixture
def map_bot(station_config, maps, tmp_path):
    config_file = tmp_path / "test_config.yml"
    config_file.write_text(
        yaml.dump({
            "bot": {
                "token": '9999999999:BBBBBBBRBBBBBBBBBBBBBBBBBBBBBBBBBBB',
                "admin_ids": [123456789],
            }
        }))
    db = MagicMock()
    db.get_map_subscribers.return_value = []
    return PlotBot(str(config_file), station_config, db=db, maps=maps)


def make_update(user_id=42):
    update = MagicMock()
    update.message.from_user.id = user_id
    update.message.from_user.first_name = 'Test'
    update.message.chat_id = user_id
    update.message.reply_text = AsyncMock()
    update.message.reply_markdown = AsyncMock()
    return update


def sent_message(file_id):
    message = MagicMock()
    message.video.file_id = file_id
    return message


def test_map_jobs_scheduled(map_bot):
    names = [job.name for job in map_bot.app.job_queue.jobs()]
    assert 'refresh maps' in names
    assert 'broadcast maps' in names


def test_no_map_jobs_without_maps(bot):
    names = [job.name for job in bot.app.job_queue.jobs()]
    assert 'refresh maps' not in names


def test_subscribe_maps(map_bot):
    update = make_update()
    asyncio.run(map_bot._subscribe_maps(update, None))
    map_bot._db.add_map_subscription.assert_called_once_with(
        'central_europe', 42)
    assert 'maps_subscription_42' in [
        job.name for job in map_bot.app.job_queue.jobs()
    ]


def test_subscribe_maps_twice(map_bot):
    map_bot._db.get_map_subscribers.return_value = [42]
    update = make_update()
    asyncio.run(map_bot._subscribe_maps(update, None))
    map_bot._db.add_map_subscription.assert_not_called()
    assert 'already subscribed' in update.message.reply_text.call_args[0][0]


def test_unsubscribe_maps(map_bot):
    map_bot._db.get_map_subscribers.return_value = [42]
    asyncio.run(map_bot._unsubscribe_maps(make_update(), None))
    map_bot._db.remove_map_subscription.assert_called_once_with(
        'central_europe', 42)


def test_unsubscribe_maps_not_subscribed(map_bot):
    update = make_update()
    asyncio.run(map_bot._unsubscribe_maps(update, None))
    map_bot._db.remove_map_subscription.assert_not_called()
    assert 'not subscribed' in update.message.reply_text.call_args[0][0]


def test_request_maps_schedules_job(map_bot):
    asyncio.run(map_bot._request_maps(make_update(7), None))
    assert 'maps_one_time_7' in [
        job.name for job in map_bot.app.job_queue.jobs()
    ]


def test_send_map_videos_uploads_once_then_reuses_file_id(map_bot, maps):
    video_set = maps.latest_videos()
    send = AsyncMock(return_value=[sent_message('id1'), sent_message('id2')])
    with patch.object(ExtBot, 'send_media_group', send):
        asyncio.run(map_bot._send_map_videos(video_set, 1))
        first = send.call_args.kwargs['media']
        assert first[0].media.input_file_content == b'fake video'

        asyncio.run(map_bot._send_map_videos(video_set, 2))
        second = send.call_args.kwargs['media']
        assert [m.media for m in second] == ['id1', 'id2']
        assert 'Central Europe' in second[0].caption


def test_broadcast_maps_sends_once_to_each_subscriber(map_bot, maps):
    map_bot._db.get_map_subscribers.return_value = [1, 2]
    send = AsyncMock(return_value=[])
    with patch.object(ExtBot, 'send_media_group', send):
        asyncio.run(map_bot._broadcast_maps(None))
        assert [c.kwargs['chat_id'] for c in send.call_args_list] == [1, 2]
        asyncio.run(map_bot._broadcast_maps(None))
        assert send.call_count == 2


def test_broadcast_maps_nothing_pending(map_bot, maps):
    maps.mark_broadcasted(maps.latest_videos().base_time)
    send = AsyncMock()
    with patch.object(ExtBot, 'send_media_group', send):
        asyncio.run(map_bot._broadcast_maps(None))
    send.assert_not_called()


def test_send_map_videos_error_is_logged(map_bot, maps):
    send = AsyncMock(side_effect=Exception('blocked by user'))
    with patch.object(ExtBot, 'send_media_group', send):
        # must not raise, otherwise the broadcast stops for everyone
        asyncio.run(map_bot._send_map_videos(maps.latest_videos(), 1))
