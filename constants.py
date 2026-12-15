OPENCHARTS_API_URL = 'https://charts.ecmwf.int/opencharts-api/v1/'
OPENCHARTS_TIMEOUT = 60  # [s]
TIME_FORMAT = '%Y-%m-%dT%H:%M:%SZ'

D10_PLUME = 'classical_plume'
D10_EPS = 'classical_10d'
D15_EPS = 'classical_15d'

ALL_EPSGRAM = [D10_PLUME, D10_EPS, D15_EPS]
TIMEOUT_IN_SEC = 60
STATION_SELECT_ONE_TIME, STATION_SELECT_SUBSCRIBE, ONE_TIME, SUBSCRIBE, UNSUBSCRIBE = range(
    5)
MAP_ONE_TIME, MAP_SUBSCRIBE, MAP_UNSUBSCRIBE = range(5, 8)
COUNTRY_SELECT_ONE_TIME, COUNTRY_SELECT_SUBSCRIBE = range(8, 10)
VALID_SUMMARY_INTERVALS = ['24 HOURS', '7 DAYS', '30 DAYS', '1 YEAR']

BOT_DEFAULT_USER_ID = 999

# background download of meteograms and map videos
PREFETCH_INTERVAL = 60  # [s]
# sending requested plots and broadcasts
DELIVER_INTERVAL = 15  # [s]
# how long a request waits for its plots or videos before giving up
PLOTS_REQUEST_TIMEOUT = 1800  # [s]
MAPS_REQUEST_TIMEOUT = 3600  # [s], building all regions can take a while
