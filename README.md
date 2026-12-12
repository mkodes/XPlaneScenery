# X-Plane Scenery Builder

A simple map-based tool that turns satellite imagery into photo-real scenery for X-Plane 11 and 12,
in the spirit of Ortho4XP. Pick squares on a world map, press **Build scenery**, and the
program downloads elevation, water and imagery data and writes ready-to-fly scenery packs
straight into X-Plane's `Custom Scenery` folder.

![X-Plane Scenery Builder](docs/screenshot.png)

## Quick start (Windows)

1. Install **Python 3.10 or newer** from <https://www.python.org/downloads/> and tick
   *"Add python.exe to PATH"* during setup.
2. Double-click **`run.bat`**. The first start creates a private Python environment in the
   `.venv` folder next to it and installs the required packages there (a few minutes, once).
   Nothing is installed into your main Python, and deleting the project folder removes everything.
3. In the app:
   1. **Choose your area**: click squares on the map (each is 1° × 1°, about 100 × 110 km).
      Hold **Shift and drag** to select a whole area. Use the search box to jump to a city or
      airport, and switch to **Satellite** to preview the imagery.
   2. **Imagery**: pick a source and a detail level (16 is a good default).
   3. **Terrain**: mesh detail and whether to cut in sea, lakes and rivers.
   4. **Folder**: your X-Plane `Custom Scenery` folder. It is found automatically when X-Plane
      is installed.
4. Press **Build scenery**, then start X-Plane.

On macOS or Linux run `./run.sh` instead. It uses a `.venv` folder the same way (Python with Tk
support is needed, e.g. `brew install python-tk` or `sudo apt install python3-venv python3-tk`).

Tiles you have already built show up in **green** on the map. Right-click a tile to open its folder.

## What gets built

For each 1° × 1° tile, for example `+43+005` (Marseille):

```
Custom Scenery/
  zOrtho_+43+005/
    Earth nav data/+40+000/+43+005.dsf   terrain mesh (elevation, water, texture coordinates)
    terrain/*.ter                        one terrain definition per texture
    textures/*.dds                       4096 x 4096 DXT1 photo textures with mipmaps
    build_info.json                      settings used, imagery attribution
  yOrtho_Overlays/                       (optional) X-Plane's own roads, buildings and forests
  scenery_packs.ini                      new packs are added in the right order (a .bak copy is kept)
```

How it works:

* **Elevation**: 1 arc-second (~30 m) DEM from the AWS Open Data *Terrain Tiles* (SRTM and other sources).
* **Water**: sea, lakes, reservoirs and rivers from OpenStreetMap (Overpass API). The terrain mesh is
  cut exactly along the shorelines, so X-Plane draws real water there. The coastline is checked
  against the elevation data (which includes the sea floor): small breaks in the OpenStreetMap
  coastline are bridged, and where OpenStreetMap and the elevation data clearly disagree, the
  elevation data wins. If the OpenStreetMap servers are too busy, the sea is taken from the
  elevation data instead. The log tells you in both cases; rebuild the tile later to get the
  precise coastline.
* **Mesh**: a grid that follows every texture boundary and every shoreline. There are no cracks:
  shared vertices are stored bit-identically.
* **Textures**: 16 × 16 map tiles are stitched into each 4096 px texture and compressed to DDS.
  Missing tiles are filled from lower zoom levels.
* **Keep X-Plane's buildings, roads and forests**: an orthophoto tile replaces X-Plane's default
  scenery for that square, including its autogen. With this option the objects, roads and forests
  from X-Plane's global scenery are copied into the `yOrtho_Overlays` pack (like Ortho4XP's overlay
  step). It needs the X-Plane folder, because the data comes from your own installation. Raster
  layers (X-Plane 12 bathymetry, seasons, sound) are copied into the mesh too.

## Options

| Option | Meaning |
|---|---|
| Imagery source | **Esri World Imagery** (worldwide, high resolution), **IGN aerial photos** (France and its overseas departments such as Réunion, 20 cm, open licence; Esri fills areas outside France), **USGS** (USA only, public domain, up to detail 16), **Sentinel-2 cloudless** (worldwide 10 m, non-commercial licence, up to detail 15). |
| Detail | Imagery zoom level. 15 ≈ 4.8 m/px, **16 ≈ 2.4 m/px** (recommended), 17 ≈ 1.2 m/px, 18 ≈ 0.6 m/px at the equator. Each step needs 4× the downloads and disk space. |
| Mesh detail | Terrain grid spacing: Coarse 400 m, Normal 200 m, Fine 100 m. |
| Sea, lakes and rivers | Cut water from OpenStreetMap into the mesh. Without it, the sea is shown as photo at sea level. |

Typical size at detail 16: 1–2.5 GB per tile, 10–30 minutes per tile depending on your
connection (the imagery download is most of the time). If you cancel, finished textures are kept,
so the next build resumes quickly.

## Command line

```
run.bat build +43+005 +43+006 --zoom 16 --provider esri --mesh Normal
run.bat build --help
```

(`./run.sh build ...` on macOS / Linux, or `.venv\Scripts\python -m xpscenery build ...` directly.)

## More imagery sources

`data/providers.json` is created on first start. Add any XYZ tile server you are allowed to use
(`{z}`, `{x}`, `{y}` and `{quadkey}` placeholders are supported):

```json
{"providers": [
  {"key": "myserver", "name": "My imagery", "url": "https://example.org/tiles/{z}/{x}/{y}.jpg",
   "code": "MYS", "max_zoom": 18, "attribution": "...", "description": "..."}
]}
```

## Please respect the data licences

* Imagery belongs to its provider. Check each provider's terms of use before you download
  imagery in bulk. Scenery made with Sentinel-2 cloudless is for non-commercial use only.
  IGN imagery is under the Licence Ouverte / Etalab 2.0: credit "Source: IGN, BD ORTHO" if you
  share scenery made with it.
* Google Maps / Google Earth imagery is not offered: Google's terms forbid bulk downloading,
  storing tiles for offline use and building terrain models from their imagery.
* Water data © OpenStreetMap contributors, ODbL.
* Elevation: AWS Terrain Tiles (Mapzen), with data from SRTM, GMTED, ETOPO1 and others; see
  <https://github.com/tilezen/joerd/blob/master/docs/attribution.md>.
* Downloaded elevation and water data is cached in `data/cache` and can be deleted at any time.

## Troubleshooting

* **"OpenStreetMap servers are busy"**: the public Overpass servers are sometimes overloaded. The
  tile is still built, using the elevation data for the sea. Rebuild it later for exact coastlines.
* **Scenery does not show in X-Plane**: check `Custom Scenery/scenery_packs.ini`. `zOrtho_` packs
  must be *below* airports and overlay packs, and `yOrtho_Overlays` must be above the `zOrtho_` packs.
* **Land shown as sea, or sea shown as land**: usually a broken coastline in OpenStreetMap. The
  log then shows a WARNING and the tile's OpenStreetMap download is discarded, so rebuilding the
  tile later fetches it again. To force it, delete `data/cache/osm/water_<tile>.json.gz`.
* **Patchy imagery** (colour jumps, clouds, blurry areas): Esri's imagery is a mosaic of many
  sources and its quality varies by region. Try another imagery source, e.g. IGN for France
  and its overseas departments.
* **Bumpy runways**: the DSF is marked so that X-Plane flattens the terrain under airports.
  Choosing a coarser mesh also helps.
* A log of the last build is saved in `data/last_build.log`.
* **Package problems**: delete the `.venv` folder and start `run.bat` again to reinstall them.

## Known limitations

* The mesh is a regular grid rather than Ortho4XP's adaptive mesh, so very flat or sea areas use
  more triangles than strictly necessary.
* Shorelines are a hard edge between photo and X-Plane water. There are no blended
  "sea overlay" masks as in Ortho4XP.
* Imagery stops at about ±85° latitude (Web-Mercator).
