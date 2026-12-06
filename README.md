# [EnsPlotBot](https://t.me/EnsPlotBot)

I am a Telegram bot that provides ECMWF meteograms for various locations in Switzerland. Users can subscribe to daily forecasts or request one-time forecasts for specific locations.

<img src="pics/Bern_classical_10d.png" width="300">  <img src="pics/Bern_classical_15d.png" width="300"> <img src="pics/Bern_classical_plume.png" width="300">

## Features

- Subscribe to daily ECMWF meteograms for specific locations.
- Request one-time ECMWF meteograms for specific locations.
- View available locations
- Unsubscribe from daily forecasts
- Forecast map videos for Central Europe (500 hPa temperature, snowfall, precipitation), on request with `/maps` or twice a day with `/subscribe_maps`

## Map videos

For every 00 and 12 UTC run the bot downloads the map products listed in [maps.yaml](maps.yaml) from the [Opencharts API](https://charts.ecmwf.int/opencharts-api/v1/swagger-ui/?package=opencharts), one frame every 6 hours up to +240h, and turns each product into an MP4. The videos are sent to subscribers as soon as the last step of every product is available.

- The API allows about 12 requests per minute and answers `429 Too many requests` above that. Map requests are therefore sent one at a time, at least 6 s apart, and paused for 2 minutes after a `429`. Building a full set takes about 15 minutes.
- Frames are kept in `maps/` until their video is encoded. If a download fails, only the missing frames are fetched on the next attempt, also after a restart.
- Downloading and encoding run in a background thread, so the bot keeps answering in the meantime.

To add a product, add an entry to `products` in [maps.yaml](maps.yaml). Its name and parameters are listed in the API's [schema](https://charts.ecmwf.int/opencharts-api/v1/swagger-ui/?package=opencharts&product=medium-mslp-wind850) for each product.

## Running the Bot

To run the bot, follow these steps:

1. Ensure you have Python installed on your system.
2. Install the required dependencies:
    ```sh
    pip install -r requirements.txt
    ```
3. Create a config file __config.yml__ for secrets like database access and bot token, see [config_example.yml](config_example.yml) as reference.
4. Run the bot:
    ```sh
    python main.py --log_level 10
    ```

## Adding a new location

To add a new location to the bot, follow these steps:

1. Open the [stations.yaml](stations.yaml) file in the repository.
2. Add a new entry for the station with the following format, e.g. for Geneva:
    ```yaml
    - name: Geneva
      api_name: Gen%C3%A8ve # needed for names with special character like é or è
      region: Romandie
      lat: 46.2022
      lon: 6.14569
    ```
3. Obtain the `api_name`, `lat`, and `lon` values from the [Opencharts website](https://charts.ecmwf.int/products/opencharts_meteogram?base_time=202503211200&epsgram=classical_10d&lat=51.4333&lon=-1.0&station_name=Reading):
    - Find your location on the map.

      <img src="pics/select_location.png" alt="Select Location" width="150"> 
    - Click on "Export plot" on the right side.

      <img src="pics/export_plot.png" alt="Export Plot" width="100">
    - Choose `< > script`

      <img src="pics/choose_link.png" alt="Export for script" width="100">
    - This will generate a link where the correct coordinates (`lat`, `lon`) and the `api_name` are visible.
    
      <img src="pics/url.png" alt="Generate link" width="400">
    - Copy these three values and add them to the `stations.yaml` file.

## Testing
```sh
pytest -v test/*
```

## Contributing

Contributions are welcome! Please open an issue or submit a pull request on GitHub.
