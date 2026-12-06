import asyncio
from pathlib import Path

import yaml
from telegram import (ReplyKeyboardMarkup, Update, ReplyKeyboardRemove,
                      InputMediaVideo, BotCommand)
from telegram.ext import (CommandHandler, MessageHandler, Application, filters,
                          ConversationHandler, CallbackContext, ContextTypes)

from logger_config import logger

from constants import (TIMEOUT_IN_SEC, STATION_SELECT_ONE_TIME,
                       STATION_SELECT_SUBSCRIBE, ONE_TIME, SUBSCRIBE,
                       UNSUBSCRIBE, VALID_SUMMARY_INTERVALS,
                       BOT_JOBQUEUE_DELAY, BOT_DEFAULT_USER_ID,
                       BOT_MAX_RESCHEDULE_TIME, MAPS_REFRESH_INTERVAL,
                       MAPS_MAX_RESCHEDULE_TIME, MAP_ONE_TIME, MAP_SUBSCRIBE,
                       MAP_UNSUBSCRIBE)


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
        self._maps_refresh_task = None
        self._station_names = sorted(
            [station["name"] for station in station_config])
        self._region_of_stations = {
            station["name"]: station["region"]
            for station in station_config
        }
        self._station_regions = sorted(
            {station["region"]
             for station in station_config})
        # filter for stations
        self._filter_stations = filters.Regex("^(" +
                                              "|".join(self._station_names) +
                                              ")$")
        # filter for regions
        self._filter_regions = filters.Regex("^(" +
                                             "|".join(self._station_regions) +
                                             ")$")
        # filter for map regions
        self._filter_map_regions = filters.Regex(
            "^(" + "|".join(self._map_sets) + ")$") if self._map_sets else None
        # filter for all commands of bot, including the ones not in the menu
        all_commands = [c for c, _ in self._menu_commands()
                        ] + ['start', 'stats']
        self._filter_all_commands = filters.Regex(
            "^(" + "|".join(f"/{c}" for c in all_commands) + ")$")

        # filter for meaningful messages that are explicitly handled by the bot
        # inverse of all filters above
        self._filter_meaningful_messages = ~self._filter_all_commands & ~self._filter_regions & ~self._filter_stations
        if self._map_sets:
            self._filter_meaningful_messages &= ~self._filter_map_regions

        self.app.add_handler(CommandHandler('start', self._help))
        self.app.add_handler(CommandHandler('help', self._help))
        self.app.add_handler(CommandHandler('cancel', self._cancel))
        self.app.add_handler(CommandHandler('stats', self._stats))
        self.app.add_handler(
            CommandHandler('locations', self._overview_locations))

        # add help handler for all other messages
        self.app.add_handler(
            MessageHandler(self._filter_meaningful_messages, self._help))

        subscription_handler = ConversationHandler(
            entry_points=[
                CommandHandler('subscribe', self._choose_all_region)
            ],
            states={
                STATION_SELECT_SUBSCRIBE:
                [MessageHandler(self._filter_regions, self._choose_station)],
                SUBSCRIBE: [
                    MessageHandler(self._filter_stations,
                                   self._subscribe_for_station)
                ],
            },
            fallbacks=[CommandHandler('cancel', self._cancel)],
            conversation_timeout=TIMEOUT_IN_SEC,
        )

        one_time_forecast_handler = ConversationHandler(
            entry_points=[CommandHandler('plots', self._choose_all_region)],
            states={
                STATION_SELECT_ONE_TIME: [
                    MessageHandler(self._filter_regions,
                                   self._choose_all_station)
                ],
                ONE_TIME: [
                    MessageHandler(self._filter_stations,
                                   self._request_one_time_forecast_for_station)
                ],
            },
            fallbacks=[CommandHandler('cancel', self._cancel)],
            conversation_timeout=TIMEOUT_IN_SEC,
        )

        unsubscription_handler = ConversationHandler(
            entry_points=[CommandHandler('unsubscribe', self._revoke_station)],
            states={
                UNSUBSCRIBE: [
                    MessageHandler(self._filter_stations,
                                   self._unsubscribe_for_station)
                ],
            },
            fallbacks=[CommandHandler('cancel', self._cancel)],
            conversation_timeout=TIMEOUT_IN_SEC,
        )

        self.app.add_handler(subscription_handler)
        self.app.add_handler(unsubscription_handler)
        self.app.add_handler(one_time_forecast_handler)
        if self._map_sets:
            self.app.add_handler(
                ConversationHandler(
                    entry_points=[
                        CommandHandler(command, self._choose_map_region)
                        for command in
                        ['maps', 'subscribe_maps', 'unsubscribe_maps']
                    ],
                    states={
                        MAP_ONE_TIME: [
                            MessageHandler(self._filter_map_regions,
                                           self._request_maps)
                        ],
                        MAP_SUBSCRIBE: [
                            MessageHandler(self._filter_map_regions,
                                           self._subscribe_maps)
                        ],
                        MAP_UNSUBSCRIBE: [
                            MessageHandler(self._filter_map_regions,
                                           self._unsubscribe_maps)
                        ],
                    },
                    fallbacks=[CommandHandler('cancel', self._cancel)],
                    conversation_timeout=TIMEOUT_IN_SEC,
                ))
        self.app.add_error_handler(self._error)

        # schedule jobs
        self.app.job_queue.run_once(
            self._override_basetime,
            when=0,
            name='override basetime',
        )
        self.app.job_queue.run_repeating(
            self._update_basetime,
            first=120,
            interval=60,
            name='update basetime',
        )
        self.app.job_queue.run_repeating(
            self._cache_plots,
            interval=30,
            name='cache plots',
        )
        self.app.job_queue.run_repeating(
            self._broadcast,
            interval=30,
            name='broadcast',
        )
        if self._map_sets:
            self.app.job_queue.run_repeating(
                self._refresh_maps,
                first=5,
                interval=MAPS_REFRESH_INTERVAL,
                name='refresh maps',
            )
            self.app.job_queue.run_repeating(
                self._broadcast_maps,
                interval=30,
                name='broadcast maps',
            )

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
                ('maps', 'Get forecast map videos for a region'),
                ('subscribe_maps',
                 'Get forecast map videos for a region twice a day'),
                ('unsubscribe_maps', 'Stop the map videos for a region'),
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

    async def _override_basetime(self, context: CallbackContext):
        self._ecmwf.override_base_time_from_init()

    async def _update_basetime(self, context: CallbackContext):
        self._ecmwf.upgrade_basetime_global()
        self._ecmwf.upgrade_basetime_stations()

    async def _process_request(self, context: CallbackContext):
        job = context.job
        user_id, station_name = job.data

        plots = self._ecmwf.download_plots([station_name
                                            ]).get(station_name, None)

        # plots are available
        if plots and len(plots) > 0:
            await self._send_plots_to_user(plots, station_name, user_id)
            job.schedule_removal()
        else:
            logger.info(
                f"Plots not available for {station_name}, rescheduling job.")

    def start(self):
        logger.info('Starting bot')
        self.app.run_polling(allowed_updates=Update.ALL_TYPES)

    async def _error(self, update: Update, context: CallbackContext):

        if update:
            user_id = update.message.chat_id
        else:
            user_id = BOT_DEFAULT_USER_ID
        logger.error(f"Exception while handling an update: {context.error}")
        self._db.log_activity(
            activity_type="bot-error",
            user_id=user_id,
            station="unknown",
        )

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
        for location in self._station_regions:
            text.append(f'')
            text.append(f'*{location}*')
            text.extend([
                f'- {n}' for n in self._get_station_names_for_region(location)
            ])
        return text

    async def _help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):

        greetings = f"Hi! I am OpenEns. I supply you with ECWMF meteograms for places in Switzerland. \
                    \nTwice a day a new set of meteograms is available, usually at *8:00* for the *00 UTC* run and at *20:00* for the *12 UTC* run. \
                    \nYou can subscribe for a location or request a forecast only once. \
                    \n\n*Commands* \
                    \n- To get a list of available locations type /locations. \
                    \n- To subscribe type /subscribe. \
                    \n- To request a forecast type /plots. \
                    \n- To unsubscribe type /unsubscribe. \
                    \n- To get forecast map videos for {' or '.join(self._map_sets)} (850 hPa temperature, snowfall, precipitation) type /maps. \
                    \n- To subscribe for the map videos type /subscribe\\_maps, to unsubscribe type /unsubscribe\\_maps. \
                    \n- To get this message type /help. \
                    \n- To cancel any operation type /cancel. \
                    \n\nAll available commands are also shown in the menu at the bottom of the chat. \
                    \n\nIf you have any questions, feedback, or if the bot missed a place you want forecasts for, please open an issue on GitHub: \
                    \nhttps://github.com/jonasjucker/ensplotbot \
                    \n\n*Have fun!*"

        await update.message.reply_markdown(greetings)

    async def _choose_station(self, update: Update,
                              context: CallbackContext) -> int:
        region = update.message.text
        station_of_region = self._get_station_names_for_region(region)

        user_id = update.message.chat_id

        # Get the stations that the user has already subscribed to
        subscribed_stations = self._db.get_subscriptions_by_user(user_id)

        # Only include stations that the user has not already subscribed to
        not_subscribed_for_all_stations = await self._send_station_keyboard(
            update, [
                name for name in station_of_region
                if name not in subscribed_stations
            ])

        return SUBSCRIBE if not_subscribed_for_all_stations else ConversationHandler.END

    async def _choose_all_region(self, update: Update,
                                 context: CallbackContext) -> int:

        entry_point = update.message.text

        await self._send_region_keyboard(
            update, [name for name in self._station_regions])

        # check that entry point is valid
        if entry_point == '/subscribe':
            return STATION_SELECT_SUBSCRIBE
        elif entry_point == '/plots':
            return STATION_SELECT_ONE_TIME
        else:
            raise ValueError(f'Invalid entry point: {entry_point}')

    def _get_station_names_for_region(self, region) -> list[str]:
        return sorted([
            name for name in sorted(self._station_names)
            if self._region_of_stations[name] == region
        ])

    async def _choose_all_station(self, update: Update,
                                  context: CallbackContext) -> int:
        region = update.message.text

        await self._send_station_keyboard(
            update, self._get_station_names_for_region(region))

        return ONE_TIME

    async def _revoke_station(self, update: Update,
                              context: CallbackContext) -> int:
        user_id = update.message.chat_id

        # Get the stations that the user has already subscribed to
        subscribed_stations = self._db.get_subscriptions_by_user(user_id)

        # Only include stations that the user has already subscribed to
        subscription_present = await self._send_station_keyboard(
            update,
            sorted([
                name for name in self._station_names
                if name in subscribed_stations
            ]))

        return UNSUBSCRIBE if subscription_present else ConversationHandler.END

    async def _send_region_keyboard(self, update: Update,
                                    region_names: list[str]):
        return await self._send_keyboard(update, region_names, 'region')

    async def _send_keyboard(self, update: Update, names: list[str],
                             type: str):
        reply_keyboard = [[name] for name in names]

        if reply_keyboard:
            reply_text = f'Choose a {type}'
            await update.message.reply_text(
                reply_text,
                reply_markup=ReplyKeyboardMarkup(reply_keyboard,
                                                 one_time_keyboard=True),
            )
            return True
        else:
            await update.message.reply_text(
                f"Sorry, no more {type}s for you here",
                reply_markup=ReplyKeyboardRemove())
            return False

    async def _send_station_keyboard(self, update: Update,
                                     station_names: list[str]):
        return await self._send_keyboard(update, station_names, 'station')

    async def _unsubscribe_for_station(self, update: Update,
                                       context: CallbackContext) -> int:
        user = update.message.from_user
        msg_text = update.message.text
        self._db.remove_subscription(msg_text, user.id)

        reply_text = f'Unubscribed for Station {msg_text}'
        await update.message.reply_text(
            reply_text,
            reply_markup=ReplyKeyboardRemove(),
        )
        logger.info(f' {user.first_name} unsubscribed for Station {msg_text}')

        self._db.log_activity(
            activity_type="unsubscription",
            user_id=user.id,
            station=msg_text,
        )

        return ConversationHandler.END

    async def _subscribe_for_station(self, update: Update,
                                     context: CallbackContext) -> int:
        user = update.message.from_user
        msg_text = update.message.text
        reply_text = f"You sucessfully subscribed for {msg_text}. You will receive your first plots in a minute or two..."
        await update.message.reply_text(
            reply_text,
            reply_markup=ReplyKeyboardRemove(),
        )
        self._db.add_subscription(msg_text, user.id)

        self._schedule_job(self._process_request,
                           f"subscription_{msg_text}_{user.id}",
                           data=(user.id, msg_text))
        logger.info(f' {user.first_name} subscribed for Station {msg_text}')

        self._db.log_activity(
            activity_type="subscription",
            user_id=user.id,
            station=msg_text,
        )

        return ConversationHandler.END

    def _schedule_job(self,
                      callback,
                      job_name,
                      data,
                      first=BOT_JOBQUEUE_DELAY,
                      last=BOT_MAX_RESCHEDULE_TIME):
        # repeat every minute until the callback removes the job or `last`
        self.app.job_queue.run_repeating(callback,
                                         first=first,
                                         interval=60,
                                         last=last,
                                         name=job_name,
                                         data=data)
        logger.debug(f"Scheduled job {job_name} with data {data}")

    async def _request_one_time_forecast_for_station(
            self, update: Update, context: CallbackContext) -> int:
        user = update.message.from_user
        msg_text = update.message.text
        reply_text = f"You sucessfully requested a forecast for {msg_text}. You will receive your first plots in a minute or two..."
        await update.message.reply_text(
            reply_text,
            reply_markup=ReplyKeyboardRemove(),
        )

        self._schedule_job(self._process_request,
                           f"one_time_forecast_{msg_text}_{user.id}",
                           data=(user.id, msg_text))
        logger.info(
            f' {user.first_name} requested forecast for Station {msg_text}')

        self._db.log_activity(
            activity_type="one-time-request",
            user_id=user.id,
            station=msg_text,
        )

        return ConversationHandler.END

    async def _cancel(self, update: Update, context: CallbackContext) -> int:
        user = update.message.from_user
        logger.info("User %s canceled the conversation.", user.first_name)
        await update.message.reply_text(
            'Bye! I hope we can talk again some day.',
            reply_markup=ReplyKeyboardRemove())

        return ConversationHandler.END

    async def _cache_plots(self, context: CallbackContext):
        self._ecmwf.cache_plots()

    async def _send_plots_to_user(self, plots, station_name, user_id):
        logger.debug(f'Send plots of {station_name} to user: {user_id}')

        try:
            await self.app.bot.send_message(chat_id=user_id, text=station_name)
            for plot in plots:
                logger.debug(f'Plot: {plot}')
                await self.app.bot.send_photo(chat_id=user_id,
                                              photo=open(plot, 'rb'))
        except Exception as e:
            logger.error(f'Error sending plots to user {user_id}: {e}')

    async def _broadcast(self, context: CallbackContext):
        latest_plots = self._ecmwf.download_latest_plots(
            self._db.stations_with_subscribers())
        if latest_plots:
            for station_name, plots in latest_plots.items():
                if len(plots) == 0:
                    continue
                else:
                    for user_id in self._db.get_subscriptions_by_station(
                            station_name):
                        await self._send_plots_to_user(plots, station_name,
                                                       user_id)
                    logger.info(f'Broadcasted {station_name}')

    # ---- map videos ----

    async def _refresh_maps(self, context: CallbackContext):
        # downloading and encoding takes minutes: run it in a background
        # thread so the bot keeps answering, and never twice at once
        if self._maps_refresh_task and not self._maps_refresh_task.done():
            return
        self._maps_refresh_task = asyncio.create_task(
            asyncio.to_thread(self._refresh_all_maps))

    def _refresh_all_maps(self):
        # one region after the other: they share the API's rate limit
        for maps in self._map_sets.values():
            maps.refresh()

    async def _broadcast_maps(self, context: CallbackContext):
        for maps in self._map_sets.values():
            video_set = maps.pending_broadcast()
            if video_set is None:
                continue
            # mark first, so a slow broadcast is not started a second time
            maps.mark_broadcasted(video_set.base_time)
            for user_id in self._db.get_map_subscribers(maps.key):
                await self._send_map_videos(maps, video_set, user_id)
            logger.info(f'Broadcasted {maps.name} maps of '
                        f'{video_set.base_time}')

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
        await self._send_maps_when_ready(
            update, maps, f"maps_one_time_{maps.key}_{user.id}")
        self._log_map_activity(maps, user, "one-time-request")
        return ConversationHandler.END

    async def _subscribe_maps(self, update: Update,
                              context: CallbackContext) -> int:
        user = update.message.from_user
        maps = self._map_sets[update.message.text]
        self._db.add_map_subscription(maps.key, user.id)
        await update.message.reply_text(
            f"You sucessfully subscribed for the {maps.name} maps. "
            "You will get new videos twice a day.")
        await self._send_maps_when_ready(
            update, maps, f"maps_subscription_{maps.key}_{user.id}")
        self._log_map_activity(maps, user, "subscription")
        return ConversationHandler.END

    async def _unsubscribe_maps(self, update: Update,
                                context: CallbackContext) -> int:
        user = update.message.from_user
        maps = self._map_sets[update.message.text]
        self._db.remove_map_subscription(maps.key, user.id)
        await update.message.reply_text(
            f"Unsubscribed from the {maps.name} maps.",
            reply_markup=ReplyKeyboardRemove())
        self._log_map_activity(maps, user, "unsubscription")
        return ConversationHandler.END

    def _log_map_activity(self, maps, user, activity_type):
        logger.info(
            f' {user.first_name}: {activity_type} for {maps.name} maps')
        self._db.log_activity(
            activity_type=activity_type,
            user_id=user.id,
            station=f"maps:{maps.key}",
        )

    async def _send_maps_when_ready(self, update: Update, maps, job_name):
        if maps.latest_videos() is not None:
            text = "Your map videos are on the way..."
        else:
            text = ("The map videos are still being prepared. "
                    "You will get them as soon as they are ready.")
        await update.message.reply_text(text,
                                        reply_markup=ReplyKeyboardRemove())
        self._schedule_job(self._process_map_request,
                           job_name,
                           data=(update.message.from_user.id, maps.name),
                           first=1,
                           last=MAPS_MAX_RESCHEDULE_TIME)

    async def _process_map_request(self, context: CallbackContext):
        user_id, name = context.job.data
        maps = self._map_sets[name]
        video_set = maps.latest_videos()
        if video_set is None:
            logger.info(f"{name} maps not available yet, rescheduling job.")
            return
        await self._send_map_videos(maps, video_set, user_id)
        context.job.schedule_removal()

    async def _send_map_videos(self, maps, video_set, user_id):
        logger.debug(f'Send {maps.name} maps of {video_set.base_time} '
                     f'to user: {user_id}')
        media = []
        for video in video_set.videos:
            file_id = maps.file_id(video.path)
            media.append(
                InputMediaVideo(
                    media=file_id
                    if file_id else Path(video.path).read_bytes(),
                    filename=None if file_id else Path(video.path).name,
                    caption=video_set.caption(video, maps.name),
                    width=video.width,
                    height=video.height,
                    duration=video.duration,
                    supports_streaming=True,
                ))
        try:
            messages = await self.app.bot.send_media_group(chat_id=user_id,
                                                           media=media)
            # reuse the uploaded files for the next users
            for video, message in zip(video_set.videos, messages):
                if message.video:
                    maps.remember_file_id(video.path, message.video.file_id)
        except Exception as e:
            logger.error(f'Error sending maps to user {user_id}: {e}')
