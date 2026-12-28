import pytest
import yaml
import sys
import os

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from location import APILocation


@pytest.fixture
def station_config():
    with open('stations.yaml', 'r') as file:
        station_config = yaml.safe_load(file)
    return station_config


def test_station_config_has_valid_entries(station_config):
    for station in station_config:
        assert 'name' in station and isinstance(
            station['name'], str), f'{station["name"]} is not a string'
        if 'api_name' in station:
            assert 'api_name' in station and isinstance(
                station['api_name'],
                str), f'{station["api_name"]} is not a string'
        assert 'lat' in station and isinstance(
            station['lat'], float), f'{station["lat"]} is not a float'
        assert 'lon' in station and isinstance(
            station['lon'], float), f'{station["lon"]} is not a float'
        assert 'region' in station and isinstance(
            station['region'], str), f'{station["region"]} is not a string'
        assert 'country' in station and isinstance(
            station['country'], str), f'{station["name"]} has no country'


def test_station_config_has_valid_region(station_config):
    regions = [
        'Grisons', 'Glarus', 'Zurich', 'Basilea', 'Ticino', "Romandie",
        "Central Switzerland", "Valais", "Canton Berne", "Eastern Switzerland",
        "Aargau/Solothurn", "Auvergne-Rhône-Alpes",
        "Provence-Alpes-Côte d'Azur", "Nouvelle-Aquitaine", "Hokkaido",
        "Chubu", "Patagonia", "Aysén"
    ]
    for station in station_config:
        assert station[
            'region'] in regions, f"{station['region']} is not a valid region"


def test_san_carlos_de_bariloche_station(station_config):
    station = next(s for s in station_config
                   if s['name'] == 'San Carlos de Bariloche')
    assert station == {
        'name': 'San Carlos de Bariloche',
        'api_name': 'San+Carlos+de+Bariloche',
        'region': 'Patagonia',
        'country': 'Argentina',
        'lat': -41.1456,
        'lon': -71.3082,
    }


def test_coyhaique_station(station_config):
    station = next(s for s in station_config if s['name'] == 'Coyhaique')
    assert station == {
        'name': 'Coyhaique',
        'region': 'Aysén',
        'country': 'Chile',
        'lat': -45.5752,
        'lon': -72.0662,
    }


def test_station_config_has_valid_country(station_config):
    for station in station_config:
        assert station['country'] in [
            'Switzerland', 'France', 'Japan', 'Argentina', 'Chile'
        ], f"{station['country']} is not a valid country"


def test_each_region_is_in_one_country(station_config):
    country_of_region = {}
    for station in station_config:
        country = country_of_region.setdefault(station['region'],
                                               station['country'])
        assert country == station['country'], (
            f"{station['region']} is in {country} and {station['country']}")


def test_country_does_not_clash_with_station_name(station_config):
    names = {station['name'] for station in station_config}
    countries = {station['country'] for station in station_config}
    assert not names & countries


def test_station_config_has_no_conflict_with_name_and_region(station_config):
    names = {station['name'] for station in station_config}
    for station in station_config:
        assert station[
            'region'] not in names, f"{station['region']} is already a station name"


def test_init_location():
    location = APILocation(name="TestStation",
                           lat=47.0,
                           lon=8.0,
                           region="Zurich")
    assert location.name == "TestStation"
    assert location.api_name == "TestStation"
    assert location.lat == 47.0
    assert location.lon == 8.0
    assert location.region == "Zurich"
    # nothing downloaded or sent yet
    assert location.ready is None
    assert location.broadcasted_base_time is None
    assert location.retry_after == 0.0


def test_init_location_with_api_name():
    location = APILocation(name="Genève",
                           api_name="Gen%C3%A8ve",
                           lat=46.2,
                           lon=6.1,
                           region="Romandie")
    assert location.name == "Genève"
    assert location.api_name == "Gen%C3%A8ve"


def test_map_regions_do_not_clash_with_stations(station_config):
    # the keyboards tell stations, regions and map regions apart by name
    with open('maps.yaml', 'r') as file:
        map_names = {r['name'] for r in yaml.safe_load(file)['regions']}
    names = {s['name'] for s in station_config}
    regions = {s['region'] for s in station_config}
    countries = {s['country'] for s in station_config}
    assert not map_names & names
    assert not map_names & regions
    assert not map_names & countries
