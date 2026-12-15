import datetime
from dataclasses import dataclass


@dataclass(frozen=True)
class PlotSet:
    """All meteograms of one station for one run."""
    base_time: datetime.datetime
    paths: tuple


class APILocation():

    def __init__(self, name, lat, lon, region, country=None, api_name=None):
        self.name = name
        self.api_name = name if api_name is None else api_name
        self.lat = lat
        self.lon = lon
        self.region = region
        self.country = country
        # newest run with all meteograms on disk
        self.ready = None
        # newest run sent to subscribers, None until the first set is ready
        self.broadcasted_base_time = None
        # time.monotonic() before which no new attempt is made
        self.retry_after = 0.0
