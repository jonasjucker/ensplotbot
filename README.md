# [EnsPlotBot](https://t.me/EnsPlotBot)

I am a Telegram bot that provides ECMWF ensemble forecasts: meteograms for many locations, mostly in Switzerland (also some in France and Japan), and forecast map videos for Central Europe, Europe and Eastern Asia. Users can get them once or subscribe to get them after every 00 and 12 UTC run, usually around 8:00 and 20:00.

### Meteograms

For each location the bot sends the 10-day and 15-day meteograms and the plume diagram.

<img src="pics/Bern_classical_10d.png" width="300">  <img src="pics/Bern_classical_15d.png" width="300"> <img src="pics/Bern_classical_plume.png" width="300">

### Map videos

For each region the bot sends a video from +6h to +240h in steps of 6 hours. Every frame shows four maps for the same time: 850 hPa temperature, 6-hour precipitation with mean sea level pressure, 300 hPa wind and the ensemble probability of more than 5 mm of precipitation in 6 hours.

<img src="pics/central_europe_maps.png" width="900">

*A frame of the Central Europe video.*

## Commands

| Command | What it does |
| --- | --- |
| `/locations` | List all available locations, grouped by region |
| `/plots` | Get the meteograms for a location once |
| `/subscribe` | Get the meteograms for a location after every run |
| `/unsubscribe` | Stop the meteograms for a location |
| `/maps` | Get the map video for a region once |
| `/subscribe_maps` | Get the map video for a region after every run |
| `/unsubscribe_maps` | Stop the map video for a region |
| `/help` | Show what the bot can do |
| `/cancel` | Cancel the current operation |
| `/stats` | Activity and subscription summary (admins only) |

All commands except `/stats` are in the menu at the bottom of the chat.

## Downloads

Meteograms and map videos are downloaded in a background thread, so the bot keeps answering. Meteograms come first: stations someone is waiting for, then subscribed stations, then all others. Map videos are built after that and paused whenever someone waits for a meteogram.

Every plot is stored on disk as soon as it is downloaded (meteograms in `plots/`, map frames in `maps/`). If a download fails, only the missing plots are fetched on the next attempt, also after a restart. A station or map region keeps serving its previous complete run until the new one is complete.

## Map videos

For every 00 and 12 UTC run the bot downloads the map products listed in [maps.yaml](maps.yaml) from the [Opencharts API](https://charts.ecmwf.int/opencharts-api/v1/swagger-ui/?package=opencharts), one frame every 6 hours from +6h up to +240h. Each frame of the video shows all products at the same step in a 2x2 grid (`layout` in maps.yaml), so they play in sync. The maps are cropped to map and legend, and a header shows lead time, valid time and run. The video is sent to subscribers as soon as the last step of every product is available.

Each region in [maps.yaml](maps.yaml) gets one video, and users subscribe per region. To add a region, add an entry to `regions` with one of the API's `projection` values; to add a product, add an entry to `products` and its key to `layout`. Its name and parameters are listed in the API's [schema](https://charts.ecmwf.int/opencharts-api/v1/swagger-ui/?package=opencharts&product=medium-mslp-wind850) for each product.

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
      country: Switzerland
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
