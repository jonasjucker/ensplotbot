import asyncio
import re
import threading
import time
from pathlib import Path

import yaml
from telegram import (ReplyKeyboardMarkup, Update, ReplyKeyboardRemove,
                      BotCommand)
from telegram.ext import (CommandHandler, MessageHandler, Application, filters,
                          ConversationHandler, CallbackContext, ContextTypes,
                          TypeHandler)

from logger_config import logger

from constants import (TIMEOUT_IN_SEC, STATION_SELECT_ONE_TIME,
                       STATION_SELECT_SUBSCRIBE, ONE_TIME, SUBSCRIBE,
                       UNSUBSCRIBE, MAP_ONE_TIME, MAP_SUBSCRIBE,
                       MAP_UNSUBSCRIBE, COUNTRY_SELECT_ONE_TIME,
                       COUNTRY_SELECT_SUBSCRIBE, VALID_SUMMARY_INTERVALS,
                       BOT_DEFAULT_USER_ID, PREFETCH_INTERVAL,
                       DELIVER_INTERVAL, PLOTS_REQUEST_TIMEOUT,
                       MAPS_REQUEST_TIMEOUT)

PLOTS, MAPS = 'plots', 'maps'


def _exact_match(names):
    return filters.Regex("^(" + "|".join(re.escape(n) for n in names) + ")$")


class PlotBot:

    def __init__(self,
                 config_file,
                 station_config,
                 db=None,
                 ecmwf=None,
                 maps=None):

        self._config = yaml.safe_load(open(config_file))
        self._admin_ids = self._config['bot'].get('admin_ids', [])
        self.app = Application.builder().token(
            self._config['bot']['token']).post_init(
                self._register_commands).build()
        self._db = db
        self._ecmwf = ecmwf
        # one EcmwfMaps per map region, by name
        self._map_sets = {m.name: m for m in (maps or [])}

        self._station_names = sorted(
            [station["name"] for station in station_config])
        self._region_of_stations = {
            station["name"]: station["region"]
            for station in station_config
        }
        self._station_regions = sorted(
            {station["region"]
             for station in station_config})
        # country -> its regions
        self._regions_of_country = {}
        for station in station_config:
            regions = self._regions_of_country.setdefault(
                station["country"], set())
            regions.add(station["region"])
        self._regions_of_country = {
            country: sorted(regions)
            for country, regions in sorted(self._regions_of_country.items())
        }

        # requests waiting for plots or videos:
        # (user_id, PLOTS or MAPS, station or map region) -> deadline
        self._pending = {}
        # background download of meteograms and map videos
        self._worker_task = None
        # set when someone waits for meteograms: interrupts the map videos
        self._meteograms_wanted = threading.Event()

        self._add_handlers()

        self.app.job_queue.run_repeating(self._start_worker,
                                         first=1,
                                         interval=PREFETCH_INTERVAL,
                                         name='prefetch')
        self.app.job_queue.run_repeating(self._deliver,
                                         first=DELIVER_INTERVAL,
                                         interval=DELIVER_INTERVAL,
                                         name='deliver')

    def _add_handlers(self):
        stations = _exact_match(self._station_names)
        regions = _exact_match(self._station_regions)
        countries = _exact_match(self._regions_of_country)
        selections = [
            self._station_names, self._station_regions,
            list(self._regions_of_country)
        ]

        entry_points = [
            CommandHandler('plots', self._choose_country_for_plots),
            CommandHandler('subscribe', self._choose_country_for_subscription),
            CommandHandler('unsubscribe', self._revoke_station),
        ]
        states = {
            COUNTRY_SELECT_ONE_TIME:
            [MessageHandler(countries, self._choose_region_for_plots)],
            COUNTRY_SELECT_SUBSCRIBE:
            [MessageHandler(countries, self._choose_region_for_subscription)],
            STATION_SELECT_ONE_TIME:
            [MessageHandler(regions, self._choose_all_station)],
            ONE_TIME: [
                MessageHandler(stations,
                               self._request_one_time_forecast_for_station)
            ],
            STATION_SELECT_SUBSCRIBE:
            [MessageHandler(regions, self._choose_station)],
            SUBSCRIBE: [MessageHandler(stations, self._subscribe_for_station)],
            UNSUBSCRIBE:
            [MessageHandler(stations, self._unsubscribe_for_station)],
            ConversationHandler.TIMEOUT:
            [TypeHandler(Update, self._conversation_timeout)],
        }

        if self._map_sets:
            map_regions = _exact_match(self._map_sets)
            selections.append(list(self._map_sets))
            entry_points += [
                CommandHandler(command, self._choose_map_region)
                for command in ['maps', 'subscribe_maps', 'unsubscribe_maps']
            ]
            states[MAP_ONE_TIME] = [
                MessageHandler(map_regions, self._request_maps)
            ]
            states[MAP_SUBSCRIBE] = [
                MessageHandler(map_regions, self._subscribe_maps)
            ]
            states[MAP_UNSUBSCRIBE] = [
                MessageHandler(map_regions, self._unsubscribe_maps)
            ]

        # One conversation for all keyboards: a new command restarts it
        # (allow_reentry), /cancel ends it and so does the timeout. So no
        # old keyboard can catch the answer meant for a new one.
        self.app.add_handler(
            ConversationHandler(
                entry_points=entry_points,
                states=states,
                fallbacks=[
                    CommandHandler('cancel', self._cancel),
                    MessageHandler(filters.TEXT & ~filters.COMMAND,
                                   self._unexpected_choice),
                ],
                allow_reentry=True,
                conversation_timeout=TIMEOUT_IN_SEC,
            ))

        self.app.add_handler(CommandHandler('start', self._help))
        self.app.add_handler(CommandHandler('help', self._help))
        self.app.add_handler(CommandHandler('cancel', self._cancel))
        self.app.add_handler(CommandHandler('stats', self._stats))
        self.app.add_handler(
            CommandHandler('locations', self._overview_locations))

        # outside of a conversation: a button of an expired keyboard,
        # or anything else
        self._filter_expired_choice = _exact_match(
            [name for names in selections for name in names])
        self.app.add_handler(
            MessageHandler(self._filter_expired_choice, self._expired_choice))
        self.app.add_handler(MessageHandler(filters.ALL, self._help))
        self.app.add_error_handler(self._error)

    def _menu_commands(self) -> list[tuple[str, str]]:
        # commands shown in the Telegram menu (/start and /stats are not)
        commands = [
            ('plots', 'Get the meteograms for a location'),
            ('subscribe', 'Get the meteograms for a location twice a day'),
            ('unsubscribe', 'Stop the meteograms for a location'),
            ('locations', 'List all available locations'),
        ]
        if self._map_sets:
            commands += [
                ('maps', 'Get a forecast map video for a region'),
                ('subscribe_maps',
                 'Get a forecast map video for a region twice a day'),
                ('unsubscribe_maps', 'Stop the map video for a region'),
            ]
        commands += [
            ('help', 'Show what I can do'),
            ('cancel', 'Cancel the current operation'),
        ]
        return commands

    async def _register_commands(self, application: Application):
        try:
            await application.bot.set_my_commands(
                [BotCommand(c, d) for c, d in self._menu_commands()])
            logger.info('Bot commands registered')
        except Exception as e:
            # the bot works without the menu, don't stop the start-up
            logger.warning(f'Could not register bot commands: {e}')

    def start(self):
        logger.info('Starting bot')
        self.app.run_polling(allowed_updates=Update.ALL_TYPES)

    async def _error(self, update: object, context: CallbackContext):
        logger.error("Exception while handling an update",
                     exc_info=context.error)
        user_id = BOT_DEFAULT_USER_ID
        if isinstance(update, Update) and update.effective_chat:
            user_id = update.effective_chat.id
        self._db.log_activity(
            activity_type="bot-error",
            user_id=user_id,
            station="unknown",
        )

    # ---- background download ----

    async def _start_worker(self, context: CallbackContext = None):
        # downloading takes minutes: run it in a background thread so the
        # bot keeps answering, and never twice at once
        if self._worker_task and not self._worker_task.done():
            return
        waiting = [n for _, kind, n in self._pending if kind == PLOTS]
        priority = waiting + [
            s for s in self._db.stations_with_subscribers() if s not in waiting
        ]
        self._meteograms_wanted.clear()
        self._worker_task = asyncio.create_task(
            asyncio.to_thread(self._prefetch, priority))

    def _prefetch(self, priority):
        # meteograms first, then the map videos, one region after the other:
        # they all share the API's rate limit
        self._ecmwf.refresh(priority,
                            should_stop=self._meteograms_wanted.is_set)
        for maps in self._map_sets.values():
            if self._meteograms_wanted.is_set():
                break
            maps.refresh(should_stop=self._meteograms_wanted.is_set)

    # ---- delivery ----

    def _latest(self, kind, name):
        if kind == PLOTS:
            return self._ecmwf.latest_plots(name)
        return self._map_sets[name].latest_video()

    async def _add_request(self, user_id, kind, name):
        timeout = PLOTS_REQUEST_TIMEOUT if kind == PLOTS else MAPS_REQUEST_TIMEOUT
        self._pending[(user_id, kind, name)] = time.monotonic() + timeout
        if self._latest(kind, name) is None and kind == PLOTS:
            # pause the map videos and fetch this station first
            self._meteograms_wanted.set()
            await self._start_worker()
        await self._deliver_requests()

    async def _deliver(self, context: CallbackContext = None):
        await self._deliver_requests()
        await self._broadcast_plots()
        await self._broadcast_maps()
        if (self._meteograms_wanted.is_set() and self._worker_task
                and self._worker_task.done()):
            await self._start_worker()

    async def _deliver_requests(self):
        for key, deadline in list(self._pending.items()):
            user_id, kind, name = key
            item = self._latest(kind, name)
            if item is not None:
                del self._pending[key]
                await self._send(kind, name, item, user_id)
            elif time.monotonic() > deadline:
                del self._pending[key]
                logger.info(f'{kind} for {name} not available in time '
                            f'for user {user_id}')
                await self._send_text(
                    user_id, f"Sorry, the {kind} for {name} are not "
                    "available right now. Please try again later.")

    async def _send(self, kind, name, item, user_id):
        if kind == PLOTS:
            await self._send_plots_to_user(item, name, user_id)
        else:
            await self._send_map_video(self._map_sets[name], item, user_id)

    async def _send_text(self, user_id, text):
        try:
            await self.app.bot.send_message(chat_id=user_id, text=text)
        except Exception as e:
            logger.error(f'Error sending message to user {user_id}: {e}')

    async def _broadcast_plots(self):
        for station_name in self._station_names:
            plot_set = self._ecmwf.pending_broadcast(station_name)
            if plot_set is None:
                continue
            # mark first, so a slow broadcast is not started a second time
            self._ecmwf.mark_broadcasted(station_name, plot_set.base_time)
            for user_id in self._db.get_subscriptions_by_station(station_name):
                await self._send_plots_to_user(plot_set, station_name, user_id)
            logger.info(f'Broadcasted {station_name}')

    async def _broadcast_maps(self):
        for maps in self._map_sets.values():
            video = maps.pending_broadcast()
            if video is None:
                continue
            # mark first, so a slow broadcast is not started a second time
            maps.mark_broadcasted(video.base_time)
            for user_id in self._db.get_map_subscribers(maps.key):
                await self._send_map_video(maps, video, user_id)
            logger.info(f'Broadcasted {maps.name} maps of {video.base_time}')

    async def _send_plots_to_user(self, plot_set, station_name, user_id):
        logger.debug(f'Send plots of {station_name} to user: {user_id}')
        try:
            await self.app.bot.send_message(chat_id=user_id, text=station_name)
            for plot in plot_set.paths:
                await self.app.bot.send_photo(chat_id=user_id,
                                              photo=Path(plot).read_bytes())
        except Exception as e:
            logger.error(f'Error sending plots to user {user_id}: {e}')

    async def _send_map_video(self, maps, video, user_id):
        logger.debug(f'Send {maps.name} maps of {video.base_time} '
                     f'to user: {user_id}')
        file_id = maps.file_id(video)
        try:
            message = await self.app.bot.send_video(
                chat_id=user_id,
                video=file_id or Path(video.path).read_bytes(),
                filename=None if file_id else video.filename,
                caption=maps.caption(video),
                width=video.width,
                height=video.height,
                duration=video.duration,
                supports_streaming=True,
            )
            # reuse the uploaded file for the next users
            if message and message.video:
                maps.remember_file_id(video, message.video.file_id)
        except Exception as e:
            logger.error(f'Error sending maps to user {user_id}: {e}')

    async def _reply_on_the_way(self, update: Update, kind, name):
        if self._latest(kind, name) is not None:
            text = f"Your {kind} for {name} are on the way..."
        else:
            text = (f"The {kind} for {name} are still being prepared. "
                    "You will get them as soon as they are ready.")
        await update.message.reply_text(text,
                                        reply_markup=ReplyKeyboardRemove())

    # ---- general commands ----

    async def _stats(self, update: Update, context: CallbackContext):
        user_id = update.message.chat_id
        if user_id not in self._admin_ids:
            await update.message.reply_text(
                "You are not authorized to view stats.")
            return

        activity_summary_text = []

        # Query activity summary for each interval
        activity_summary_text.append('*Activity*')
        for interval in VALID_SUMMARY_INTERVALS:
            activity_summary = self._db.get_activity_summary(interval)
            activity_summary_text.append(f"_{interval.lower()}_")
            for activity in activity_summary:
                activity_summary_text.append(f"- {activity}")
            activity_summary_text.append('')

        # Query subscription summary
        activity_summary_text.append('*Subscriptions*')
        subscription_summary = self._db.get_subscription_summary()
        for station in subscription_summary:
            activity_summary_text.append(f"- {station}")

        # Query unique subscribers
        unique_subscribers = self._db.count_unique_subscribers()
        activity_summary_text.append('')
        activity_summary_text.append(
            f"_Unique subscribers: {unique_subscribers}_")
        activity_summary_text.append('')

        if self._map_sets:
            activity_summary_text.append('*Map subscriptions*')
            for maps in self._map_sets.values():
                map_subscribers = self._db.get_map_subscribers(maps.key)
                activity_summary_text.append(
                    f"- {maps.name}: {len(map_subscribers)}")
            activity_summary_text.append('')

        activity_summary_text = "\n".join(activity_summary_text)
        await update.message.reply_markdown(activity_summary_text)

    async def _overview_locations(self, update: Update,
                                  context: CallbackContext):
        await update.message.reply_markdown("\n".join(
            self._available_locations()))

    def _available_locations(self):
        text = ["_Available locations_"]
        for country, regions in self._regions_of_country.items():
            text.append('')
            text.append(f'*{country}*')
            for region in regions:
                # a country with one region needs no region heading
                if len(regions) > 1:
                    text.append(f'_{region}_')
                text.extend([
                    f'- {n}'
                    for n in self._get_station_names_for_region(region)
                ])
        return text

    def _help_text(self):
        text = [
            "Hi! I am OpenEns. I supply you with ECMWF meteograms for many places, "
            "mostly in Switzerland.",
            "Twice a day new forecasts are available, usually at *8:00* for the "
            "*00 UTC* run and at *20:00* for the *12 UTC* run.",
            "",
            "*Commands*",
            "- /locations lists all available locations.",
            "- /plots gets the meteograms for a location once.",
            "- /subscribe and /unsubscribe start and stop them twice a day.",
        ]
        if self._map_sets:
            text += [
                f"- /maps gets a map video for {self._map_region_list()} "
                "(850 hPa temperature, precipitation, 300 hPa wind and "
                "the probability of more than 5 mm).",
                "- /subscribe\\_maps and /unsubscribe\\_maps start and stop "
                "them twice a day.",
            ]
        text += [
            "- /cancel stops any operation, /help shows this message.",
            "",
            "All commands are also in the menu at the bottom of the chat.",
            "",
            "Questions, feedback or a place missing? Please open an issue on GitHub:",
            "https://github.com/jonasjucker/ensplotbot",
            "",
            "*Have fun!*",
        ]
        return "\n".join(text)

    def _map_region_list(self):
        names = list(self._map_sets)
        if len(names) < 2:
            return ''.join(names)
        return f"{', '.join(names[:-1])} or {names[-1]}"

    async def _help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.message is None:
            return
        await update.message.reply_markdown(self._help_text())

    # ---- conversation ----

    async def _cancel(self, update: Update, context: CallbackContext) -> int:
        user = update.message.from_user
        logger.info("User %s canceled the conversation.", user.first_name)
        await update.message.reply_text(
            'Bye! I hope we can talk again some day.',
            reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END

    async def _conversation_timeout(self, update: Update,
                                    context: CallbackContext):
        if update.effective_chat:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="Time is up, please start again.",
                reply_markup=ReplyKeyboardRemove())

    async def _unexpected_choice(self, update: Update,
                                 context: CallbackContext):
        # stays in the current state
        await update.message.reply_text(
            "Please choose one of the buttons, or type /cancel.")

    async def _expired_choice(self, update: Update, context: CallbackContext):
        await update.message.reply_text(
            "This selection has expired. Please start again, "
            "e.g. with /plots or /maps.",
            reply_markup=ReplyKeyboardRemove())

    async def _send_keyboard(self, update: Update, names: list[str],
                             type: str):
        reply_keyboard = [[name] for name in names]

        if reply_keyboard:
            await update.message.reply_text(
                f'Choose a {type}',
                reply_markup=ReplyKeyboardMarkup(reply_keyboard,
                                                 one_time_keyboard=True),
            )
            return True
        else:
            await update.message.reply_text(
                f"Sorry, no more {type}s for you here",
                reply_markup=ReplyKeyboardRemove())
            return False

    def _get_station_names_for_region(self, region) -> list[str]:
        return sorted([
            name for name in self._station_names
            if self._region_of_stations[name] == region
        ])

    def _log_activity(self, user, activity_type, station):
        logger.info(f' {user.first_name}: {activity_type} for {station}')
        self._db.log_activity(activity_type=activity_type,
                              user_id=user.id,
                              station=station)

    # ---- meteograms ----

    async def _choose_country_for_plots(self, update: Update,
                                        context: CallbackContext) -> int:
        await self._send_keyboard(update, list(self._regions_of_country),
                                  'country')
        return COUNTRY_SELECT_ONE_TIME

    async def _choose_country_for_subscription(
            self, update: Update, context: CallbackContext) -> int:
        await self._send_keyboard(update, list(self._regions_of_country),
                                  'country')
        return COUNTRY_SELECT_SUBSCRIBE

    async def _choose_region_for_plots(self, update: Update,
                                       context: CallbackContext) -> int:
        regions = self._regions_of_country[update.message.text]
        if len(regions) == 1:
            # nothing to choose: straight to the stations
            return await self._send_stations(update, regions[0])
        await self._send_keyboard(update, regions, 'region')
        return STATION_SELECT_ONE_TIME

    async def _choose_region_for_subscription(self, update: Update,
                                              context: CallbackContext) -> int:
        regions = self._regions_of_country[update.message.text]
        if len(regions) == 1:
            return await self._send_unsubscribed_stations(update, regions[0])
        await self._send_keyboard(update, regions, 'region')
        return STATION_SELECT_SUBSCRIBE

    async def _choose_all_station(self, update: Update,
                                  context: CallbackContext) -> int:
        return await self._send_stations(update, update.message.text)

    async def _choose_station(self, update: Update,
                              context: CallbackContext) -> int:
        return await self._send_unsubscribed_stations(update,
                                                      update.message.text)

    async def _send_stations(self, update: Update, region) -> int:
        await self._send_keyboard(
            update, self._get_station_names_for_region(region), 'station')
        return ONE_TIME

    async def _send_unsubscribed_stations(self, update: Update, region) -> int:
        # only stations the user has not subscribed to yet
        subscribed = self._db.get_subscriptions_by_user(update.message.chat_id)
        names = [
            name for name in self._get_station_names_for_region(region)
            if name not in subscribed
        ]
        keyboard_sent = await self._send_keyboard(update, names, 'station')
        return SUBSCRIBE if keyboard_sent else ConversationHandler.END

    async def _revoke_station(self, update: Update,
                              context: CallbackContext) -> int:
        subscribed = self._db.get_subscriptions_by_user(update.message.chat_id)
        names = [name for name in self._station_names if name in subscribed]
        keyboard_sent = await self._send_keyboard(update, names, 'station')
        return UNSUBSCRIBE if keyboard_sent else ConversationHandler.END

    async def _request_one_time_forecast_for_station(
            self, update: Update, context: CallbackContext) -> int:
        user = update.message.from_user
        station = update.message.text
        await self._reply_on_the_way(update, PLOTS, station)
        self._log_activity(user, "one-time-request", station)
        await self._add_request(user.id, PLOTS, station)
        return ConversationHandler.END

    async def _subscribe_for_station(self, update: Update,
                                     context: CallbackContext) -> int:
        user = update.message.from_user
        station = update.message.text
        self._db.add_subscription(station, user.id)
        await update.message.reply_text(
            f"You sucessfully subscribed for {station}.")
        await self._reply_on_the_way(update, PLOTS, station)
        self._log_activity(user, "subscription", station)
        await self._add_request(user.id, PLOTS, station)
        return ConversationHandler.END

    async def _unsubscribe_for_station(self, update: Update,
                                       context: CallbackContext) -> int:
        user = update.message.from_user
        station = update.message.text
        self._db.remove_subscription(station, user.id)
        await update.message.reply_text(f'Unsubscribed for {station}',
                                        reply_markup=ReplyKeyboardRemove())
        self._log_activity(user, "unsubscription", station)
        return ConversationHandler.END

    # ---- map videos ----

    def _map_regions_of_user(self, user_id):
        return [
            name for name, maps in self._map_sets.items()
            if user_id in self._db.get_map_subscribers(maps.key)
        ]

    async def _choose_map_region(self, update: Update,
                                 context: CallbackContext) -> int:
        command = update.message.text.split('@')[0]
        user_id = update.message.from_user.id
        if command == '/maps':
            names, state = list(self._map_sets), MAP_ONE_TIME
        elif command == '/subscribe_maps':
            subscribed = self._map_regions_of_user(user_id)
            names = [n for n in self._map_sets if n not in subscribed]
            state = MAP_SUBSCRIBE
        elif command == '/unsubscribe_maps':
            names, state = self._map_regions_of_user(user_id), MAP_UNSUBSCRIBE
        else:
            raise ValueError(f'Invalid entry point: {command}')

        keyboard_sent = await self._send_keyboard(update, names, 'map region')
        return state if keyboard_sent else ConversationHandler.END

    async def _request_maps(self, update: Update,
                            context: CallbackContext) -> int:
        user = update.message.from_user
        maps = self._map_sets[update.message.text]
        await self._reply_on_the_way(update, MAPS, maps.name)
        self._log_activity(user, "one-time-request", f"maps:{maps.key}")
        await self._add_request(user.id, MAPS, maps.name)
        return ConversationHandler.END

    async def _subscribe_maps(self, update: Update,
                              context: CallbackContext) -> int:
        user = update.message.from_user
        maps = self._map_sets[update.message.text]
        self._db.add_map_subscription(maps.key, user.id)
        await update.message.reply_text(
            f"You sucessfully subscribed for the {maps.name} maps. "
            "You will get a new video twice a day.")
        await self._reply_on_the_way(update, MAPS, maps.name)
        self._log_activity(user, "subscription", f"maps:{maps.key}")
        await self._add_request(user.id, MAPS, maps.name)
        return ConversationHandler.END

    async def _unsubscribe_maps(self, update: Update,
                                context: CallbackContext) -> int:
        user = update.message.from_user
        maps = self._map_sets[update.message.text]
        self._db.remove_map_subscription(maps.key, user.id)
        await update.message.reply_text(
            f"Unsubscribed from the {maps.name} maps.",
            reply_markup=ReplyKeyboardRemove())
        self._log_activity(user, "unsubscription", f"maps:{maps.key}")
        return ConversationHandler.END
