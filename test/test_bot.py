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

from telegram.ext import ConversationHandler, ExtBot

from constants import MAP_ONE_TIME, MAP_SUBSCRIBE, MAP_UNSUBSCRIBE
from ecmwf_maps import EcmwfMaps, MapVideo, MapVideoSet

MAP_CONFIG = {
    'step_interval':
    6,
    'last_step':
    240,
    'products': [{
        'key': 't850',
        'label': '850 hPa temperature',
        'product': 'medium-t-z',
    }, {
        'key': 'snowfall',
        'label': 'Snowfall',
        'product': 'medium-snowfall',
        'first_step': 6,
    }],
}

REGIONS = [('central_europe', 'Central Europe'), ('europe', 'Europe')]


def make_maps(tmp_path, key, name, ready=True):
    maps = EcmwfMaps(
        {
            **MAP_CONFIG, 'key': key,
            'name': name,
            'projection': f'opencharts_{key}'
        },
        data_dir=str(tmp_path / key))
    if ready:
        videos = []
        for product in ['t850', 'snowfall']:
            path = tmp_path / f'{key}_{product}.mp4'
            path.write_bytes(b'fake video')
            videos.append(MapVideo(product, product, str(path), 1200, 1080,
                                   16))
        maps._ready = MapVideoSet(datetime.datetime(2026, 12, 6, 0),
                                  tuple(videos))
    return maps


@pytest.fixture
def map_sets(tmp_path):
    return [make_maps(tmp_path, key, name) for key, name in REGIONS]


@pytest.fixture
def subscribers():
    # map_set key -> list of user ids
    return {key: [] for key, _ in REGIONS}


@pytest.fixture
def map_bot(station_config, map_sets, subscribers, tmp_path):
    config_file = tmp_path / "test_config.yml"
    config_file.write_text(
        yaml.dump({
            "bot": {
                "token": '9999999999:BBBBBBBRBBBBBBBBBBBBBBBBBBBBBBBBBBB',
                "admin_ids": [123456789],
            }
        }))
    db = MagicMock()
    db.get_map_subscribers.side_effect = lambda key: subscribers[key]
    return PlotBot(str(config_file), station_config, db=db, maps=map_sets)


def make_update(text, user_id=42):
    update = MagicMock()
    update.message.text = text
    update.message.from_user.id = user_id
    update.message.from_user.first_name = 'Test'
    update.message.chat_id = user_id
    update.message.reply_text = AsyncMock()
    update.message.reply_markdown = AsyncMock()
    return update


def keyboard_names(update):
    markup = update.message.reply_text.call_args.kwargs['reply_markup']
    return [row[0].text for row in markup.keyboard]


def job_names(bot):
    return [job.name for job in bot.app.job_queue.jobs()]


def sent_message(file_id):
    message = MagicMock()
    message.video.file_id = file_id
    return message


def test_map_jobs_scheduled(map_bot):
    assert 'refresh maps' in job_names(map_bot)
    assert 'broadcast maps' in job_names(map_bot)


def test_no_map_jobs_without_maps(bot):
    assert 'refresh maps' not in job_names(bot)


def test_help_lists_map_regions(map_bot):
    update = make_update('/help')
    asyncio.run(map_bot._help(update, None))
    text = update.message.reply_markdown.call_args[0][0]
    assert 'Central Europe or Europe' in text
    assert '/subscribe\\_maps' in text


def test_choose_map_region_for_one_time_request(map_bot):
    update = make_update('/maps')
    state = asyncio.run(map_bot._choose_map_region(update, None))
    assert state == MAP_ONE_TIME
    assert keyboard_names(update) == ['Central Europe', 'Europe']


def test_choose_map_region_subscribe_hides_subscribed(map_bot, subscribers):
    subscribers['europe'] = [42]
    update = make_update('/subscribe_maps')
    state = asyncio.run(map_bot._choose_map_region(update, None))
    assert state == MAP_SUBSCRIBE
    assert keyboard_names(update) == ['Central Europe']


def test_choose_map_region_subscribe_all_subscribed(map_bot, subscribers):
    subscribers['europe'] = [42]
    subscribers['central_europe'] = [42]
    update = make_update('/subscribe_maps')
    state = asyncio.run(map_bot._choose_map_region(update, None))
    assert state == ConversationHandler.END


def test_choose_map_region_unsubscribe_only_subscribed(map_bot, subscribers):
    subscribers['europe'] = [42]
    update = make_update('/unsubscribe_maps')
    state = asyncio.run(map_bot._choose_map_region(update, None))
    assert state == MAP_UNSUBSCRIBE
    assert keyboard_names(update) == ['Europe']


def test_choose_map_region_unsubscribe_nothing(map_bot):
    update = make_update('/unsubscribe_maps')
    state = asyncio.run(map_bot._choose_map_region(update, None))
    assert state == ConversationHandler.END


def test_subscribe_maps(map_bot):
    state = asyncio.run(map_bot._subscribe_maps(make_update('Europe'), None))
    assert state == ConversationHandler.END
    map_bot._db.add_map_subscription.assert_called_once_with('europe', 42)
    assert 'maps_subscription_europe_42' in job_names(map_bot)


def test_unsubscribe_maps(map_bot):
    asyncio.run(map_bot._unsubscribe_maps(make_update('Central Europe'), None))
    map_bot._db.remove_map_subscription.assert_called_once_with(
        'central_europe', 42)


def test_request_maps_schedules_job(map_bot):
    asyncio.run(map_bot._request_maps(make_update('Europe', 7), None))
    assert 'maps_one_time_europe_7' in job_names(map_bot)


def test_request_maps_not_ready_yet(map_bot, tmp_path):
    map_bot._map_sets['Europe'] = make_maps(tmp_path,
                                            'europe',
                                            'Europe',
                                            ready=False)
    update = make_update('Europe')
    asyncio.run(map_bot._request_maps(update, None))
    assert 'still being prepared' in update.message.reply_text.call_args[0][0]


def test_send_map_videos_uploads_once_then_reuses_file_id(map_bot, map_sets):
    maps = map_sets[1]
    video_set = maps.latest_videos()
    send = AsyncMock(return_value=[sent_message('id1'), sent_message('id2')])
    with patch.object(ExtBot, 'send_media_group', send):
        asyncio.run(map_bot._send_map_videos(maps, video_set, 1))
        first = send.call_args.kwargs['media']
        assert first[0].media.input_file_content == b'fake video'

        asyncio.run(map_bot._send_map_videos(maps, video_set, 2))
        second = send.call_args.kwargs['media']
        assert [m.media for m in second] == ['id1', 'id2']
        assert 'Europe · run' in second[0].caption
    # the other region still uploads its own files
    assert map_sets[0].file_id(map_sets[0].latest_videos().videos[0].path) \
        is None


def test_broadcast_maps_sends_each_region_to_its_subscribers(
        map_bot, subscribers):
    subscribers['central_europe'] = [1, 2]
    subscribers['europe'] = [2]
    send = AsyncMock(return_value=[])
    with patch.object(ExtBot, 'send_media_group', send):
        asyncio.run(map_bot._broadcast_maps(None))
        assert [c.kwargs['chat_id'] for c in send.call_args_list] == [1, 2, 2]
        # nothing is sent twice
        asyncio.run(map_bot._broadcast_maps(None))
        assert send.call_count == 3


def test_broadcast_maps_nothing_pending(map_bot, map_sets, subscribers):
    subscribers['europe'] = [1]
    for maps in map_sets:
        maps.mark_broadcasted(maps.latest_videos().base_time)
    send = AsyncMock()
    with patch.object(ExtBot, 'send_media_group', send):
        asyncio.run(map_bot._broadcast_maps(None))
    send.assert_not_called()


def test_refresh_all_maps_one_after_the_other(map_bot, map_sets):
    order = []
    for maps in map_sets:
        maps.refresh = lambda name=maps.name: order.append(name)
    map_bot._refresh_all_maps()
    assert order == ['Central Europe', 'Europe']


def test_send_map_videos_error_is_logged(map_bot, map_sets):
    send = AsyncMock(side_effect=Exception('blocked by user'))
    with patch.object(ExtBot, 'send_media_group', send):
        # must not raise, otherwise the broadcast stops for everyone
        maps = map_sets[0]
        asyncio.run(map_bot._send_map_videos(maps, maps.latest_videos(), 1))


def test_menu_commands_without_maps(bot):
    commands = [c for c, _ in bot._menu_commands()]
    assert commands == [
        'plots', 'subscribe', 'unsubscribe', 'locations', 'help', 'cancel'
    ]


def test_menu_commands_with_maps(map_bot):
    commands = [c for c, _ in map_bot._menu_commands()]
    assert {'maps', 'subscribe_maps', 'unsubscribe_maps'} <= set(commands)
    assert 'stats' not in commands
    assert 'start' not in commands


def test_menu_command_descriptions_fit_telegram_limits(map_bot):
    for command, description in map_bot._menu_commands():
        assert 1 <= len(command) <= 32 and command.islower()
        assert 3 <= len(description) <= 256


def test_register_commands(map_bot):
    send = AsyncMock(return_value=True)
    with patch.object(ExtBot, 'set_my_commands', send):
        asyncio.run(map_bot._register_commands(map_bot.app))
    registered = [c.command for c in send.call_args[0][0]]
    assert registered == [c for c, _ in map_bot._menu_commands()]


def test_register_commands_failure_does_not_raise(map_bot):
    send = AsyncMock(side_effect=Exception('network down'))
    with patch.object(ExtBot, 'set_my_commands', send):
        asyncio.run(map_bot._register_commands(map_bot.app))


@pytest.mark.parametrize('text', [
    '/plots', '/maps', '/subscribe_maps', '/unsubscribe_maps', '/start',
    '/stats', '/cancel'
])
def test_command_filter_knows_all_commands(map_bot, text):
    assert map_bot._filter_all_commands.pattern.match(text)


def test_command_filter_rejects_unknown(map_bot):
    assert not map_bot._filter_all_commands.pattern.match('/unknown')
