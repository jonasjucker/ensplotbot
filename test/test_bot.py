import asyncio
import datetime
import os
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from telegram import Update, User
from telegram.ext import ConversationHandler, ExtBot

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from bot import PlotBot, PLOTS, MAPS
from constants import MAP_ONE_TIME, MAP_SUBSCRIBE, MAP_UNSUBSCRIBE
from ecmwf_maps import EcmwfMaps, MapVideo
from location import PlotSet

STATIONS = yaml.safe_load("""
- name: Zürich
  region: Zurich
  country: Switzerland
  lat: 47.3667
  lon: 8.55

- name: Basel
  region: Basilea
  country: Switzerland
  lat: 47.5584
  lon: 7.57327

- name: Bern
  region: Canton Berne
  country: Switzerland
  lat: 47.5056
  lon: 8.72413

- name: St. Gallen
  region: Eastern Switzerland
  country: Switzerland
  lat: 47.42
  lon: 9.37

- name: Chamonix
  region: France
  country: France
  lat: 45.9238
  lon: 6.86933
""")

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
        'key': 'tp_5mm',
        'label': 'P(>5 mm)',
        'product': 'medium-ens-tp',
    }],
}

REGIONS = [('central_europe', 'Central Europe'), ('europe', 'Europe')]
RUN = datetime.datetime(2026, 12, 6, 0)
ME = User(1, 'bot', True, username='EnsPlotBot')


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "test_config.yml"
    path.write_text(
        yaml.dump({
            "bot": {
                "token": '9999999999:BBBBBBBRBBBBBBBBBBBBBBBBBBBBBBBBBBB',
                "admin_ids": [123456789],
            }
        }))
    return str(path)


class FakeEcmwf:
    """Meteograms that are ready for some stations."""

    def __init__(self, tmp_path):
        self._tmp_path = tmp_path
        self.ready = {}
        self.broadcasted = {}
        self.refreshed = []

    def make_ready(self, station, base_time=RUN):
        paths = []
        for i in range(3):
            path = self._tmp_path / f'{station}_{i}.png'
            path.write_bytes(b'png')
            paths.append(str(path))
        self.ready[station] = PlotSet(base_time, tuple(paths))

    def latest_plots(self, station):
        return self.ready.get(station)

    def pending_broadcast(self, station):
        plot_set = self.ready.get(station)
        if plot_set and plot_set.base_time != self.broadcasted.get(station):
            return plot_set
        return None

    def mark_broadcasted(self, station, base_time):
        self.broadcasted[station] = base_time

    def refresh(self, priority=(), should_stop=None):
        self.refreshed.append(list(priority))


def make_maps(tmp_path, key, name, ready=True):
    maps = EcmwfMaps(
        {
            **MAP_CONFIG, 'key': key,
            'name': name,
            'projection': f'opencharts_{key}'
        },
        data_dir=str(tmp_path / key))
    if ready:
        path = tmp_path / f'{key}.mp4'
        path.write_bytes(b'fake video')
        maps._ready = MapVideo(RUN, str(path), 1920, 1152, 16)
    return maps


@pytest.fixture
def ecmwf(tmp_path):
    return FakeEcmwf(tmp_path)


@pytest.fixture
def map_sets(tmp_path):
    return [make_maps(tmp_path, key, name) for key, name in REGIONS]


@pytest.fixture
def db():
    db = MagicMock()
    db.subscriptions = {}  # station -> user ids
    db.map_subscriptions = {key: [] for key, _ in REGIONS}
    db.get_subscriptions_by_user.side_effect = lambda user: sorted(
        s for s, users in db.subscriptions.items() if user in users)
    db.get_subscriptions_by_station.side_effect = (
        lambda station: db.subscriptions.get(station, []))
    db.stations_with_subscribers.side_effect = lambda: sorted(
        s for s, users in db.subscriptions.items() if users)
    db.get_map_subscribers.side_effect = (
        lambda key: db.map_subscriptions[key])
    return db


@pytest.fixture
def bot(config_file, db, ecmwf):
    return PlotBot(config_file, STATIONS, db=db, ecmwf=ecmwf)


@pytest.fixture
def map_bot(config_file, db, ecmwf, map_sets):
    return PlotBot(config_file, STATIONS, db=db, ecmwf=ecmwf, maps=map_sets)


@pytest.fixture
def telegram():
    """Records everything the bot sends, without network."""
    sent = MagicMock()
    sent.send_message = AsyncMock()
    sent.send_photo = AsyncMock()
    sent.send_video = AsyncMock(return_value=None)
    with patch.object(ExtBot, 'send_message', sent.send_message), \
            patch.object(ExtBot, 'send_photo', sent.send_photo), \
            patch.object(ExtBot, 'send_video', sent.send_video), \
            patch.object(ExtBot, 'get_me', AsyncMock(return_value=ME)):
        yield sent


def texts(sent):
    return [c.kwargs.get('text') for c in sent.send_message.call_args_list]


class Chat:
    """Sends messages through the bot's real handlers."""

    def __init__(self, bot, user_id=42):
        self._bot = bot
        self._user_id = user_id
        self._update_id = 0

    def update(self, text):
        self._update_id += 1
        entities = [{
            'type': 'bot_command',
            'offset': 0,
            'length': len(text.split()[0])
        }] if text.startswith('/') else []
        return Update.de_json(
            {
                'update_id': self._update_id,
                'message': {
                    'message_id': self._update_id,
                    'date': int(time.time()),
                    'chat': {
                        'id': self._user_id,
                        'type': 'private'
                    },
                    'from': {
                        'id': self._user_id,
                        'is_bot': False,
                        'first_name': 'Test'
                    },
                    'text': text,
                    'entities': entities,
                }
            }, self._bot.app.bot)

    def send(self, *messages):

        async def run():
            if not self._bot.app._initialized:
                await self._bot.app.initialize()
                self._bot.app.bot._bot_user = ME
            for text in messages:
                await self._bot.app.process_update(self.update(text))
            # let a started background download finish
            if self._bot._worker_task:
                await self._bot._worker_task

        asyncio.run(run())


# ---- general ----


def test_available_locations(bot):
    assert bot._available_locations() == [
        '_Available locations_', '', '*France*', '- Chamonix', '',
        '*Switzerland*', '_Basilea_', '- Basel', '_Canton Berne_', '- Bern',
        '_Eastern Switzerland_', '- St. Gallen', '_Zurich_', '- Zürich'
    ]


def test_jobs_scheduled(bot):
    names = [job.name for job in bot.app.job_queue.jobs()]
    assert sorted(names) == ['deliver', 'prefetch']


def test_help_without_maps(bot):
    text = bot._help_text()
    assert '/plots' in text and '/subscribe' in text
    assert '/maps' not in text


def test_help_with_maps(map_bot):
    text = map_bot._help_text()
    assert 'Central Europe or Europe' in text
    assert '/subscribe\\_maps' in text
    # short: about as long as before the map videos
    assert len(text.splitlines()) <= 20


def test_help_lists_map_regions(map_bot, tmp_path):
    assert 'for Central Europe or Europe ' in map_bot._help_text()
    map_bot._map_sets['Eastern Asia'] = make_maps(tmp_path, 'eastern_asia',
                                                  'Eastern Asia')
    assert ('for Central Europe, Europe or Eastern Asia '
            in map_bot._help_text())


def test_menu_commands_without_maps(bot):
    commands = [c for c, _ in bot._menu_commands()]
    assert commands == [
        'plots', 'subscribe', 'unsubscribe', 'locations', 'help', 'cancel'
    ]


def test_menu_commands_with_maps(map_bot):
    commands = [c for c, _ in map_bot._menu_commands()]
    assert {'maps', 'subscribe_maps', 'unsubscribe_maps'} <= set(commands)
    assert 'stats' not in commands and 'start' not in commands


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


def test_unknown_command_shows_help(bot, telegram):
    Chat(bot).send('/foo')
    assert texts(telegram)[-1].startswith('Hi! I am OpenEns')


# ---- conversations ----


def test_one_time_request(bot, ecmwf, telegram):
    ecmwf.make_ready('Bern')
    Chat(bot).send('/plots', 'Switzerland', 'Canton Berne', 'Bern')
    assert 'Bern' in texts(telegram)
    assert telegram.send_photo.call_count == 3


def test_station_name_with_regex_characters(bot, ecmwf, telegram):
    ecmwf.make_ready('St. Gallen')
    Chat(bot).send('/plots', 'Switzerland', 'Eastern Switzerland',
                   'St. Gallen')
    assert telegram.send_photo.call_count == 3


def test_new_command_restarts_conversation(bot, db, ecmwf, telegram):
    ecmwf.make_ready('Bern')
    # /subscribe is left half way, /plots must win
    Chat(bot).send('/subscribe', '/plots', 'Switzerland', 'Canton Berne',
                   'Bern')
    db.add_subscription.assert_not_called()
    assert telegram.send_photo.call_count == 3


def test_cancel_ends_conversation(bot, db, telegram):
    Chat(bot).send('/subscribe', 'Switzerland', 'Canton Berne', '/cancel',
                   'Bern')
    db.add_subscription.assert_not_called()
    assert 'Bye! I hope we can talk again some day.' in texts(telegram)
    assert texts(telegram)[-1].startswith('This selection has expired')


def test_cancel_without_conversation(bot, telegram):
    Chat(bot).send('/cancel')
    assert texts(telegram) == ['Bye! I hope we can talk again some day.']


def test_unexpected_answer_keeps_conversation(bot, db, telegram):
    Chat(bot).send('/subscribe', 'Switzerland', 'Canton Berne', 'Paris',
                   'Bern')
    assert 'Please choose one of the buttons, or type /cancel.' in texts(
        telegram)
    db.add_subscription.assert_called_once_with('Bern', 42)


def test_conversations_of_users_are_separate(bot, db, telegram):
    Chat(bot, user_id=1).send('/subscribe', 'Switzerland', 'Canton Berne')
    Chat(bot, user_id=2).send('/plots')
    Chat(bot, user_id=1).send('Bern')
    db.add_subscription.assert_called_once_with('Bern', 1)


def test_subscribe_hides_subscribed_stations(bot, db, telegram):
    db.subscriptions = {'Bern': [42]}
    Chat(bot).send('/subscribe', 'Switzerland', 'Canton Berne')
    assert texts(telegram)[-1] == 'Sorry, no more stations for you here'


def test_country_keyboard_then_regions(bot, telegram):
    Chat(bot).send('/plots')
    assert texts(telegram)[-1] == 'Choose a country'
    Chat(bot).send('Switzerland')
    assert texts(telegram)[-1] == 'Choose a region'


def test_country_with_one_region_skips_region(bot, ecmwf, telegram):
    ecmwf.make_ready('Chamonix')
    Chat(bot).send('/plots', 'France')
    assert texts(telegram)[-1] == 'Choose a station'
    Chat(bot).send('Chamonix')
    assert telegram.send_photo.call_count == 3


def test_subscribe_country_with_one_region(bot, db, telegram):
    Chat(bot).send('/subscribe', 'France', 'Chamonix')
    db.add_subscription.assert_called_once_with('Chamonix', 42)


def test_region_is_not_accepted_as_country(bot, telegram):
    Chat(bot).send('/plots', 'Canton Berne')
    assert texts(telegram)[-1] == (
        'Please choose one of the buttons, or type /cancel.')


def test_unsubscribe(bot, db, telegram):
    db.subscriptions = {'Bern': [42]}
    Chat(bot).send('/unsubscribe', 'Bern')
    db.remove_subscription.assert_called_once_with('Bern', 42)


def test_unsubscribe_without_subscriptions(bot, db, telegram):
    Chat(bot).send('/unsubscribe', 'Bern')
    db.remove_subscription.assert_not_called()


def test_conversation_timeout_removes_keyboard(bot, telegram):
    update = Chat(bot).update('Bern')
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    asyncio.run(bot._conversation_timeout(update, context))
    assert context.bot.send_message.call_args.kwargs['text'].startswith(
        'Time is up')


# ---- requests and delivery ----


def test_request_is_sent_when_ready(bot, ecmwf, telegram):
    Chat(bot).send('/plots', 'Switzerland', 'Canton Berne', 'Bern')
    assert telegram.send_photo.call_count == 0
    assert (42, PLOTS, 'Bern') in bot._pending

    ecmwf.make_ready('Bern')
    asyncio.run(bot._deliver())
    assert telegram.send_photo.call_count == 3
    assert bot._pending == {}


def test_request_for_missing_plots_starts_worker_with_priority(
        bot, db, ecmwf, telegram):
    db.subscriptions = {'Basel': [7]}
    Chat(bot).send('/plots', 'Switzerland', 'Canton Berne', 'Bern')
    assert ecmwf.refreshed[0] == ['Bern', 'Basel']


def test_request_twice_is_sent_once(bot, ecmwf, telegram):
    Chat(bot).send('/plots', 'Switzerland', 'Canton Berne', 'Bern', '/plots',
                   'Switzerland', 'Canton Berne', 'Bern')
    ecmwf.make_ready('Bern')
    asyncio.run(bot._deliver())
    assert telegram.send_photo.call_count == 3


def test_request_expires_with_message(bot, telegram):
    Chat(bot).send('/plots', 'Switzerland', 'Canton Berne', 'Bern')
    bot._pending[(42, PLOTS, 'Bern')] = time.monotonic() - 1
    asyncio.run(bot._deliver())
    assert bot._pending == {}
    assert 'not available right now' in texts(telegram)[-1]


def test_broadcast_new_run_once(bot, db, ecmwf, telegram):
    db.subscriptions = {'Bern': [1, 2], 'Basel': [3]}
    ecmwf.make_ready('Bern')
    asyncio.run(bot._deliver())
    asyncio.run(bot._deliver())
    assert telegram.send_photo.call_count == 6
    assert [c.kwargs['chat_id']
            for c in telegram.send_message.call_args_list] == [1, 2]


def test_send_plots_error_is_logged(bot, ecmwf, telegram):
    ecmwf.make_ready('Bern')
    telegram.send_photo.side_effect = Exception('blocked by user')
    asyncio.run(bot._send_plots_to_user(ecmwf.latest_plots('Bern'), 'Bern', 1))


def test_prefetch_runs_meteograms_then_maps(map_bot, ecmwf, map_sets):
    order = []
    ecmwf.refresh = lambda priority, should_stop: order.append('plots')
    for maps in map_sets:
        maps.refresh = lambda should_stop, n=maps.name: order.append(n)
    map_bot._prefetch([])
    assert order == ['plots', 'Central Europe', 'Europe']


def test_prefetch_skips_maps_when_meteograms_wanted(map_bot, ecmwf, map_sets):
    order = []
    for maps in map_sets:
        maps.refresh = lambda should_stop, n=maps.name: order.append(n)
    map_bot._meteograms_wanted.set()
    map_bot._prefetch([])
    assert order == []


# ---- map videos ----


def test_choose_map_region_for_one_time_request(map_bot, telegram):
    Chat(map_bot).send('/maps')
    markup = telegram.send_message.call_args.kwargs['reply_markup']
    assert [row[0].text
            for row in markup.keyboard] == ['Central Europe', 'Europe']


def test_maps_one_time_request(map_bot, telegram):
    Chat(map_bot).send('/maps', 'Europe')
    kwargs = telegram.send_video.call_args.kwargs
    assert kwargs['video'] == b'fake video'
    assert kwargs['filename'] == 'europe.mp4'
    assert kwargs['caption'].startswith('Europe · run')


def test_subscribe_maps_hides_subscribed(map_bot, db, telegram):
    db.map_subscriptions['europe'] = [42]
    Chat(map_bot).send('/subscribe_maps')
    markup = telegram.send_message.call_args.kwargs['reply_markup']
    assert [row[0].text for row in markup.keyboard] == ['Central Europe']


def test_subscribe_maps(map_bot, db, telegram):
    Chat(map_bot).send('/subscribe_maps', 'Europe')
    db.add_map_subscription.assert_called_once_with('europe', 42)
    assert telegram.send_video.call_count == 1


def test_subscribe_maps_all_subscribed(map_bot, db, telegram):
    db.map_subscriptions = {'europe': [42], 'central_europe': [42]}
    Chat(map_bot).send('/subscribe_maps', 'Europe')
    db.add_map_subscription.assert_not_called()


def test_unsubscribe_maps(map_bot, db, telegram):
    db.map_subscriptions['central_europe'] = [42]
    Chat(map_bot).send('/unsubscribe_maps', 'Central Europe')
    db.remove_map_subscription.assert_called_once_with('central_europe', 42)


def test_maps_request_waits_when_not_ready(map_bot, tmp_path, telegram):
    map_bot._map_sets['Europe'] = make_maps(tmp_path,
                                            'europe',
                                            'Europe',
                                            ready=False)
    Chat(map_bot).send('/maps', 'Europe')
    assert 'still being prepared' in texts(telegram)[-1]
    assert (42, MAPS, 'Europe') in map_bot._pending


def test_map_video_uploaded_once_then_file_id(map_bot, map_sets, telegram):
    message = MagicMock()
    message.video.file_id = 'id'
    telegram.send_video.return_value = message
    maps = map_sets[1]
    asyncio.run(map_bot._send_map_video(maps, maps.latest_video(), 1))
    asyncio.run(map_bot._send_map_video(maps, maps.latest_video(), 2))
    first, second = telegram.send_video.call_args_list
    assert first.kwargs['video'] == b'fake video'
    assert (second.kwargs['video'], second.kwargs['filename']) == ('id', None)


def test_broadcast_maps_to_each_region_once(map_bot, db, telegram):
    db.map_subscriptions = {'central_europe': [1, 2], 'europe': [2]}
    asyncio.run(map_bot._deliver())
    asyncio.run(map_bot._deliver())
    assert [c.kwargs['chat_id']
            for c in telegram.send_video.call_args_list] == [1, 2, 2]


def test_send_map_videos_error_is_logged(map_bot, map_sets, telegram):
    telegram.send_video.side_effect = Exception('blocked by user')
    maps = map_sets[0]
    asyncio.run(map_bot._send_map_video(maps, maps.latest_video(), 1))
