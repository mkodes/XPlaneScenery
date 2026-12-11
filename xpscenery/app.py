"""Graphical interface: pick tiles on a world map and build X-Plane orthophoto scenery."""

from __future__ import annotations

import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk
import requests
import tkintermapview
from tkintermapview.utility_functions import decimal_to_osm

from . import __version__, config
from .builder import MESH_DETAIL, BuildSettings, TileBuilder, estimate, pack_name
from .geo import ground_resolution, tile_name
from .imagery import load_providers
from .xplane import find_xplane_installs, xplane_root_from_custom_scenery

USER_AGENT = f"XPSceneryBuilder/{__version__}"
OSM_TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
SAT_TILES = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
SAT_LABELS = ("https://server.arcgisonline.com/ArcGIS/rest/services/Reference/"
              "World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}")
MAX_TILE_LAT = 84          # Web-Mercator imagery stops at ~85 degrees

ACCENT = "#3b8ed0"
SELECT_FILL = "#2f7fd0"
BUILT_COLOR = "#36b37e"
HOVER_COLOR = "#ffffff"
GRID_COLOR = "#7a8794"


# ---------------------------------------------------------------------------------------------
# Map widget with a 1x1 degree tile grid and selection
# ---------------------------------------------------------------------------------------------

class TileMap(tkintermapview.TkinterMapView):
    def __init__(self, master, on_toggle, on_area, on_hover, **kw):
        self._layer_gen = 0
        super().__init__(master, **kw)
        self.selected: set[tuple[int, int]] = set()
        self.built: set[tuple[int, int]] = set()
        self.hover: tuple[int, int] | None = None
        self.on_toggle = on_toggle
        self.on_area = on_area
        self.on_hover = on_hover
        self._anchor = None
        self.add_left_click_map_command(self._clicked)
        c = self.canvas
        c.bind("<Shift-Button-1>", self._sel_start)
        c.bind("<Shift-B1-Motion>", self._sel_move)
        c.bind("<Shift-ButtonRelease-1>", self._sel_end)
        c.bind("<ButtonRelease-1>", self._release_any, add="+")
        c.bind("<Motion>", self._motion, add="+")
        c.bind("<Leave>", lambda e: self._set_hover(None), add="+")

    # --- base layer switching ---------------------------------------------------------------
    def set_layer(self, server: str, overlay: str | None):
        self._layer_gen += 1
        self.overlay_tile_server = overlay
        self.set_tile_server(server, max_zoom=19)

    def request_image(self, zoom, x, y, db_cursor=None):
        gen = self._layer_gen
        img = super().request_image(zoom, x, y, db_cursor)
        if gen != self._layer_gen:          # finished downloading after a layer switch: drop it
            self.tile_image_cache.pop(f"{zoom}{x}{y}", None)
            return self.empty_tile_image
        return img

    # --- redraw hooks ---------------------------------------------------------------------
    def draw_move(self, called_after_zoom: bool = False):
        super().draw_move(called_after_zoom)
        self.redraw_overlay()

    def draw_initial_array(self):
        super().draw_initial_array()
        self.redraw_overlay()

    # --- coordinate helpers ----------------------------------------------------------------
    def to_canvas(self, lat: float, lon: float) -> tuple[float, float]:
        z = round(self.zoom)
        tx, ty = decimal_to_osm(max(-85.0, min(85.0, lat)), lon, z)
        w = self.lower_right_tile_pos[0] - self.upper_left_tile_pos[0]
        h = self.lower_right_tile_pos[1] - self.upper_left_tile_pos[1]
        if w == 0 or h == 0:
            return 0.0, 0.0
        return ((tx - self.upper_left_tile_pos[0]) / w * self.width,
                (ty - self.upper_left_tile_pos[1]) / h * self.height)

    def tile_at(self, x: float, y: float) -> tuple[int, int] | None:
        lat, lon = self.convert_canvas_coords_to_decimal_coords(x, y)
        t = (math.floor(lat), math.floor(lon))
        return t if -MAX_TILE_LAT - 1 <= t[0] <= MAX_TILE_LAT and -180 <= t[1] < 180 else None

    # --- overlay drawing -------------------------------------------------------------------
    def redraw_overlay(self):
        c = self.canvas
        if not hasattr(self, "selected") or self.width < 2:
            return
        c.delete("ovl")
        lat_top, lon_left = self.convert_canvas_coords_to_decimal_coords(0, 0)
        lat_bot, lon_right = self.convert_canvas_coords_to_decimal_coords(self.width, self.height)
        lon0, lon1 = max(-180, math.floor(lon_left)), min(180, math.ceil(lon_right))
        lat0, lat1 = max(-MAX_TILE_LAT - 1, math.floor(lat_bot)), min(MAX_TILE_LAT + 1, math.ceil(lat_top))
        x0, _ = self.to_canvas(0, lon0)
        x1, _ = self.to_canvas(0, lon0 + 1)
        cell_px = abs(x1 - x0)

        def rect(t, **kw):
            lat, lon = t
            ax, ay = self.to_canvas(lat + 1, lon)
            bx, by = self.to_canvas(lat, lon + 1)
            return c.create_rectangle(ax, ay, bx, by, tags=("ovl",), **kw)

        # grid lines when they are far enough apart to be useful
        if cell_px >= 6:
            _, ytop = self.to_canvas(lat1, 0)
            _, ybot = self.to_canvas(lat0, 0)
            for lon in range(lon0, lon1 + 1):
                x, _ = self.to_canvas(0, lon)
                c.create_line(x, ytop, x, ybot, fill=GRID_COLOR, width=1, tags=("ovl",))
            xl, _ = self.to_canvas(0, lon0)
            xr, _ = self.to_canvas(0, lon1)
            for lat in range(lat0, lat1 + 1):
                _, y = self.to_canvas(lat, 0)
                c.create_line(xl, y, xr, y, fill=GRID_COLOR, width=1, tags=("ovl",))

        # lighter shading when zoomed in, so the map underneath stays readable
        light = cell_px > 350
        for t in self.built:
            if lat0 - 1 <= t[0] <= lat1 and lon0 - 1 <= t[1] <= lon1 and t not in self.selected:
                if light:
                    rect(t, outline=BUILT_COLOR, width=3)
                else:
                    rect(t, outline=BUILT_COLOR, width=2, fill=BUILT_COLOR, stipple="gray25")
        for t in self.selected:
            rect(t, outline=ACCENT, width=3 if light else 2, fill=SELECT_FILL,
                 stipple="gray12" if light else "gray50")
        if self.hover is not None:
            rect(self.hover, outline=HOVER_COLOR, width=2)

        if cell_px >= 70:
            show = set(self.selected) | set(self.built) | ({self.hover} if self.hover else set())
            for t in show:
                ax, ay = self.to_canvas(t[0] + 1, t[1])
                c.create_text(ax + 6, ay + 5, text=tile_name(*t), anchor="nw", fill="white",
                              font=("Segoe UI", 10, "bold"), tags=("ovl",))
        if self._anchor and getattr(self, "_drag_now", None):
            (sx, sy), (ex, ey) = self._anchor, self._drag_now
            c.create_rectangle(sx, sy, ex, ey, outline="white", dash=(4, 3), width=2, tags=("ovl",))
        self.manage_z_order()

    def manage_z_order(self):
        # called by the map after every tile image it draws: keep the grid above the map tiles
        self.canvas.tag_raise("ovl")
        super().manage_z_order()

    # --- mouse handling ---------------------------------------------------------------------
    def _clicked(self, coords):
        lat, lon = coords
        t = (math.floor(lat), math.floor(lon))
        if -MAX_TILE_LAT - 1 <= t[0] <= MAX_TILE_LAT and -180 <= t[1] < 180:
            self.on_toggle(t)

    def _sel_start(self, e):
        self._anchor = (e.x, e.y)
        self._drag_now = (e.x, e.y)
        # neutralise the map's own pan/click state
        self.mouse_click_position = None
        self.move_velocity = (0, 0)
        self.last_mouse_down_position = (e.x, e.y)
        self.last_mouse_down_time = time.time()

    def _sel_move(self, e):
        if self._anchor:
            self._drag_now = (e.x, e.y)
            self.last_mouse_down_position = (e.x, e.y)
            self.redraw_overlay()

    def _sel_end(self, e):
        if not self._anchor:
            return
        (sx, sy), self._anchor = self._anchor, None
        self._drag_now = None
        if abs(e.x - sx) < 4 and abs(e.y - sy) < 4:
            t = self.tile_at(e.x, e.y)
            if t:
                self.on_toggle(t)
        else:
            a = self.convert_canvas_coords_to_decimal_coords(min(sx, e.x), min(sy, e.y))
            b = self.convert_canvas_coords_to_decimal_coords(max(sx, e.x), max(sy, e.y))
            lat_lo = max(-MAX_TILE_LAT - 1, math.floor(b[0]))
            lat_hi = min(MAX_TILE_LAT, math.floor(a[0]))
            lon_lo = max(-180, math.floor(a[1]))
            lon_hi = min(179, math.floor(b[1]))
            tiles = [(la, lo) for la in range(lat_lo, lat_hi + 1) for lo in range(lon_lo, lon_hi + 1)]
            self.on_area(tiles)
        self.redraw_overlay()

    def _release_any(self, e):
        if self._anchor:      # shift was let go before the mouse button
            self._sel_end(e)

    def _motion(self, e):
        self._set_hover(self.tile_at(e.x, e.y))

    def _set_hover(self, t):
        if t != self.hover:
            self.hover = t
            self.on_hover(t)
            self.redraw_overlay()


# ---------------------------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------------------------

class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title(f"X-Plane Scenery Builder {__version__}")
        self.geometry("1320x840")
        self.minsize(1040, 660)
        self.settings = config.load_settings()
        self.providers = load_providers(config.PROVIDERS_PATH)
        self.events: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.cancel_event = threading.Event()
        self.log_file = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0)
        self.grid_rowconfigure(0, weight=1)
        self._build_map()
        self._build_sidebar()
        self._init_output_folder()
        self._refresh_built()
        self._update_summary()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_events)

    # ---------------------------------------------------------------- map
    def _build_map(self):
        frame = ctk.CTkFrame(self, corner_radius=0)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.grid_rowconfigure(0, weight=1)
        frame.grid_columnconfigure(0, weight=1)
        self.map = TileMap(frame, on_toggle=self._toggle_tile, on_area=self._add_area, on_hover=self._hovered,
                           corner_radius=0, user_agent=USER_AGENT)
        self.map.grid(row=0, column=0, sticky="nsew")
        self.map.add_right_click_menu_command("Select / deselect this tile", self._ctx_toggle, pass_coords=True)
        self.map.add_right_click_menu_command("Open this tile's scenery folder", self._ctx_open, pass_coords=True)

        top = ctk.CTkFrame(frame, fg_color=("gray92", "#1f2329"), corner_radius=10)
        top.place(relx=0.5, y=14, anchor="n")
        self.search_entry = ctk.CTkEntry(top, width=300, placeholder_text="Search a place, airport or 'lat, lon'")
        self.search_entry.grid(row=0, column=0, padx=(10, 4), pady=8)
        self.search_entry.bind("<Return>", lambda e: self._search())
        ctk.CTkButton(top, text="Go", width=46, command=self._search).grid(row=0, column=1, padx=4, pady=8)
        self.layer = ctk.CTkSegmentedButton(top, values=["Map", "Satellite"], command=self._set_layer)
        self.layer.grid(row=0, column=2, padx=(8, 10), pady=8)

        self.hint = ctk.CTkLabel(frame, text="", fg_color=("gray92", "#1f2329"), corner_radius=8,
                                 font=ctk.CTkFont(size=13))
        self.hint.place(relx=0.5, rely=1.0, y=-14, anchor="s")
        self._hovered(None)

        s = self.settings
        self.layer.set("Satellite" if s.get("satellite") else "Map")
        self._set_layer(self.layer.get())
        self.map.set_zoom(int(s.get("map_zoom", 6)))
        self.map.set_position(float(s.get("map_lat", 46.5)), float(s.get("map_lon", 7.5)))

    def _set_layer(self, value):
        if value == "Satellite":
            self.map.set_layer(SAT_TILES, SAT_LABELS)
        else:
            self.map.set_layer(OSM_TILES, None)

    def _hovered(self, t):
        base = "Click a square to select it   ·   Shift + drag to select an area   ·   Drag to move   ·   Scroll to zoom"
        if t is None:
            self.hint.configure(text="  " + base + "  ")
            return
        state = "selected" if t in self.map.selected else ("already built" if t in self.map.built else "")
        self.hint.configure(text=f"  Tile {tile_name(*t)}  (lat {t[0]}° to {t[0] + 1}°, lon {t[1]}° to {t[1] + 1}°)"
                                 f"{'  ·  ' + state if state else ''}  ")

    # ---------------------------------------------------------------- sidebar
    def _build_sidebar(self):
        outer = ctk.CTkFrame(self, width=390, corner_radius=0, fg_color=("gray95", "#16191d"))
        outer.grid(row=0, column=1, sticky="nsew")
        outer.grid_rowconfigure(0, weight=1)
        outer.grid_columnconfigure(0, weight=1)
        side = ctk.CTkScrollableFrame(outer, width=370, corner_radius=0, fg_color="transparent")
        side.grid(row=0, column=0, sticky="nsew")
        side.grid_columnconfigure(0, weight=1)
        self.side = side
        r = 0
        ctk.CTkLabel(side, text="X-Plane Scenery Builder", font=ctk.CTkFont(size=22, weight="bold"),
                     anchor="w").grid(row=r, column=0, sticky="ew", padx=16, pady=(16, 0)); r += 1
        ctk.CTkLabel(side, text="Photo-real scenery from satellite imagery", anchor="w",
                     text_color=("gray40", "gray60")).grid(row=r, column=0, sticky="ew", padx=16, pady=(0, 10)); r += 1

        # 1. Area
        card = self._card(side, r, "1   Choose your area"); r += 1
        self.sel_label = ctk.CTkLabel(card, text="", anchor="w", font=ctk.CTkFont(size=14, weight="bold"))
        self.sel_label.grid(row=1, column=0, sticky="w", padx=12)
        ctk.CTkButton(card, text="Clear", width=70, height=26, fg_color="transparent", border_width=1,
                      command=self._clear_selection).grid(row=1, column=1, sticky="e", padx=12)
        self.sel_list = ctk.CTkLabel(card, text="", anchor="w", justify="left", wraplength=320,
                                     text_color=("gray30", "gray70"))
        self.sel_list.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12, pady=(2, 10))

        # 2. Imagery
        card = self._card(side, r, "2   Imagery"); r += 1
        names = [p.name for p in self.providers]
        cur = next((p for p in self.providers if p.key == self.settings.get("provider")), self.providers[0])
        self.provider_var = tk.StringVar(value=cur.name)
        ctk.CTkOptionMenu(card, values=names, variable=self.provider_var, command=lambda _: self._provider_changed(),
                          dynamic_resizing=False).grid(row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 4))
        self.provider_info = ctk.CTkLabel(card, text="", anchor="w", justify="left", wraplength=320,
                                          font=ctk.CTkFont(size=11), text_color=("gray35", "gray65"))
        self.provider_info.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12)
        ctk.CTkLabel(card, text="Detail", anchor="w").grid(row=3, column=0, sticky="w", padx=12, pady=(8, 0))
        self.zoom_seg = ctk.CTkSegmentedButton(card, values=["15", "16", "17", "18"],
                                               command=lambda _: self._update_summary())
        self.zoom_seg.grid(row=4, column=0, columnspan=2, sticky="ew", padx=12)
        self.zoom_info = ctk.CTkLabel(card, text="", anchor="w", font=ctk.CTkFont(size=11),
                                      text_color=("gray35", "gray65"))
        self.zoom_info.grid(row=5, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 10))
        self.zoom_seg.set(str(self.settings.get("zoom", 16)))

        # 3. Terrain
        card = self._card(side, r, "3   Terrain"); r += 1
        ctk.CTkLabel(card, text="Mesh detail", anchor="w").grid(row=1, column=0, sticky="w", padx=12)
        self.mesh_seg = ctk.CTkSegmentedButton(card, values=list(MESH_DETAIL), command=lambda _: self._update_summary())
        self.mesh_seg.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12)
        self.mesh_seg.set(self.settings.get("mesh", "Normal"))
        self.water_var = tk.BooleanVar(value=self.settings.get("water", True))
        ctk.CTkCheckBox(card, text="Sea, lakes and rivers (OpenStreetMap)", variable=self.water_var
                        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 4))
        self.overlay_var = tk.BooleanVar(value=self.settings.get("overlays", True))
        self.overlay_cb = ctk.CTkCheckBox(card, text="Keep X-Plane's buildings, roads and forests",
                                          variable=self.overlay_var)
        self.overlay_cb.grid(row=4, column=0, columnspan=2, sticky="w", padx=12, pady=(4, 12))

        # 4. Output
        card = self._card(side, r, "4   X-Plane 'Custom Scenery' folder"); r += 1
        self.out_var = tk.StringVar(value=self.settings.get("custom_scenery", ""))
        out_entry = ctk.CTkEntry(card, textvariable=self.out_var)
        out_entry.grid(row=1, column=0, sticky="ew", padx=(12, 4))
        out_entry.bind("<FocusOut>", lambda e: self._output_changed())
        ctk.CTkButton(card, text="Browse", width=70, command=self._browse).grid(row=1, column=1, padx=(0, 12))
        self.out_info = ctk.CTkLabel(card, text="", anchor="w", justify="left", wraplength=320,
                                     font=ctk.CTkFont(size=11))
        self.out_info.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12)
        self.register_var = tk.BooleanVar(value=self.settings.get("register_packs", True))
        ctk.CTkCheckBox(card, text="Add to scenery_packs.ini automatically", variable=self.register_var
                        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=12, pady=(6, 12))

        ctk.CTkLabel(side, text="Elevation: AWS Terrain Tiles (SRTM and others) · Water: © OpenStreetMap contributors",
                     font=ctk.CTkFont(size=10), text_color=("gray45", "gray55"), wraplength=340, justify="left"
                     ).grid(row=r, column=0, sticky="ew", padx=16, pady=(4, 14)); r += 1

        # Build panel (always visible)
        bf = ctk.CTkFrame(outer, corner_radius=0, fg_color=("gray90", "#1d2126"))
        bf.grid(row=1, column=0, sticky="ew")
        bf.grid_columnconfigure(0, weight=1)
        self.estimate_label = ctk.CTkLabel(bf, text="", anchor="w", justify="left", wraplength=350,
                                           text_color=("gray30", "gray70"))
        self.estimate_label.grid(row=0, column=0, sticky="ew", padx=16, pady=(10, 6))
        self.build_btn = ctk.CTkButton(bf, text="Build scenery", height=44, font=ctk.CTkFont(size=16, weight="bold"),
                                       command=self._start_build)
        self.build_btn.grid(row=1, column=0, sticky="ew", padx=16)
        self.cancel_btn = ctk.CTkButton(bf, text="Cancel", height=44, fg_color="#b54848", hover_color="#963838",
                                        font=ctk.CTkFont(size=16, weight="bold"), command=self._cancel_build)
        self.progress = ctk.CTkProgressBar(bf)
        self.progress.set(0)
        self.progress.grid(row=2, column=0, sticky="ew", padx=16, pady=(10, 2))
        st = ctk.CTkFrame(bf, fg_color="transparent")
        st.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 8))
        st.grid_columnconfigure(0, weight=1)
        self.status = ctk.CTkLabel(st, text="Ready", anchor="w", justify="left", wraplength=280,
                                   font=ctk.CTkFont(size=12))
        self.status.grid(row=0, column=0, sticky="ew")
        self.log_toggle = ctk.CTkButton(st, text="Show log", width=74, height=24, fg_color="transparent",
                                        border_width=1, command=self._toggle_log)
        self.log_toggle.grid(row=0, column=1, sticky="ne", padx=(6, 0))
        self.log_box = ctk.CTkTextbox(bf, height=200, font=ctk.CTkFont(family="Consolas", size=11), wrap="word")
        self.log_box.configure(state="disabled")
        self._provider_changed()

    def _toggle_log(self, show=None):
        visible = self.log_box.winfo_ismapped()
        show = (not visible) if show is None else show
        if show and not visible:
            self.log_box.grid(row=4, column=0, sticky="ew", padx=16, pady=(0, 12))
            self.log_toggle.configure(text="Hide log")
        elif not show and visible:
            self.log_box.grid_remove()
            self.log_toggle.configure(text="Show log")

    def _card(self, parent, row, title):
        card = ctk.CTkFrame(parent, corner_radius=12)
        card.grid(row=row, column=0, sticky="ew", padx=12, pady=6)
        card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(card, text=title, anchor="w", font=ctk.CTkFont(size=15, weight="bold")
                     ).grid(row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=(10, 6))
        return card

    # ---------------------------------------------------------------- selection
    def _toggle_tile(self, t):
        if self._busy():
            return
        if t in self.map.selected:
            self.map.selected.discard(t)
        else:
            self.map.selected.add(t)
        self.map.redraw_overlay()
        self._hovered(self.map.hover)
        self._update_summary()

    def _add_area(self, tiles):
        if self._busy():
            return
        if len(tiles) > 400:
            messagebox.showwarning("Too many tiles", f"That area has {len(tiles)} tiles. Please select at most 400 "
                                                     "at a time (each tile is roughly 100 x 110 km).")
            return
        self.map.selected.update(tiles)
        self.map.redraw_overlay()
        self._update_summary()

    def _clear_selection(self):
        if self._busy():
            return
        self.map.selected.clear()
        self.map.redraw_overlay()
        self._update_summary()

    def _ctx_toggle(self, coords):
        self._toggle_tile((math.floor(coords[0]), math.floor(coords[1])))

    def _ctx_open(self, coords):
        t = (math.floor(coords[0]), math.floor(coords[1]))
        path = os.path.join(self.out_var.get(), pack_name(*t))
        if os.path.isdir(path):
            _open_folder(path)
        else:
            messagebox.showinfo("Not built yet", f"Tile {tile_name(*t)} has not been built in this folder yet.")

    # ---------------------------------------------------------------- options
    def _provider(self):
        return next(p for p in self.providers if p.name == self.provider_var.get())

    def _provider_changed(self):
        p = self._provider()
        info = p.description
        if p.attribution:
            info += f"\n© {p.attribution}"
        self.provider_info.configure(text=info)
        allowed = [str(z) for z in (15, 16, 17, 18) if z <= p.max_zoom]
        if not allowed:
            allowed = [str(p.max_zoom)]
        self.zoom_seg.configure(values=allowed)
        if self.zoom_seg.get() not in allowed:
            self.zoom_seg.set(allowed[-1] if int(self.zoom_seg.get() or 16) > int(allowed[-1]) else allowed[0])
        self._update_summary()

    def _zoom(self) -> int:
        try:
            return int(self.zoom_seg.get())
        except (TypeError, ValueError):
            return 16

    def _update_summary(self):
        tiles = sorted(self.map.selected)
        n = len(tiles)
        self.sel_label.configure(text="No tiles selected" if n == 0 else f"{n} tile{'s' if n != 1 else ''} selected")
        names = ", ".join(tile_name(*t) for t in tiles[:30]) + (" …" if n > 30 else "")
        self.sel_list.configure(text=names if n else "Each tile covers 1° × 1° (about 100 km × 110 km).")
        z = self._zoom()
        lat_ref = tiles[0][0] + 0.5 if tiles else self.map.get_position()[0]
        self.zoom_info.configure(text=f"About {ground_resolution(lat_ref, z):.1f} m per pixel at this latitude"
                                      + {15: " · fast, small", 16: " · recommended", 17: " · sharp, 4× size",
                                         18: " · very sharp, 16× size"}.get(z, ""))
        if n:
            e = estimate(tiles, z)
            gb = e["disk_gb"]
            self.estimate_label.configure(
                text=f"Up to {e['textures']:,} textures · up to {gb:,.1f} GB on disk · "
                     f"{e['image_tiles']:,} image downloads (fewer over water)")
        else:
            self.estimate_label.configure(text="Select tiles on the map to get started.")

    def _init_output_folder(self):
        if not self.out_var.get():
            installs = find_xplane_installs()
            if installs:
                self.out_var.set(os.path.join(installs[0], "Custom Scenery"))
        self._output_changed()

    def _browse(self):
        d = filedialog.askdirectory(title="Choose X-Plane's 'Custom Scenery' folder",
                                    initialdir=self.out_var.get() or os.path.expanduser("~"))
        if d:
            self.out_var.set(os.path.normpath(d))
            self._output_changed()

    def _output_changed(self):
        path = self.out_var.get().strip()
        root = xplane_root_from_custom_scenery(path) if path else None
        has_global = bool(root and os.path.isdir(os.path.join(root, "Global Scenery")))
        if not path:
            txt, color = "Choose the 'Custom Scenery' folder inside your X-Plane folder.", "#e0a040"
        elif not os.path.isdir(path):
            txt, color = "This folder does not exist yet - it will be created.", "#e0a040"
        elif root:
            txt, color = f"✓ X-Plane found: {root}", BUILT_COLOR
        else:
            txt, color = ("This does not look like X-Plane's Custom Scenery folder. Scenery will still be "
                          "created here, but you'll need to copy it into X-Plane yourself."), "#e0a040"
        self.out_info.configure(text=txt, text_color=color)
        if has_global:
            self.overlay_cb.configure(state="normal", text="Keep X-Plane's buildings, roads and forests")
            self.overlay_var.set(self.settings.get("overlays", True))
        else:
            self.overlay_var.set(False)
            self.overlay_cb.configure(state="disabled",
                                      text="Keep X-Plane's buildings, roads and forests\n(needs the X-Plane folder below)")
        self._refresh_built()

    def _refresh_built(self):
        built = set()
        path = self.out_var.get().strip()
        if path and os.path.isdir(path):
            for name in os.listdir(path):
                m = re.fullmatch(r"zOrtho_([+-]\d\d)([+-]\d\d\d)", name)
                if m and os.path.isdir(os.path.join(path, name, "Earth nav data")):
                    built.add((int(m.group(1)), int(m.group(2))))
        self.map.built = built
        self.map.redraw_overlay()

    # ---------------------------------------------------------------- search
    def _search(self):
        text = self.search_entry.get().strip()
        if not text:
            return
        m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*[,; ]\s*(-?\d+(?:\.\d+)?)\s*", text)
        if m:
            self.map.set_zoom(9)
            self.map.set_position(float(m.group(1)), float(m.group(2)))
            return
        self.status.configure(text=f"Searching for '{text}' ...")

        def work():
            try:
                r = requests.get("https://nominatim.openstreetmap.org/search",
                                 params={"q": text, "format": "json", "limit": 1},
                                 headers={"User-Agent": USER_AGENT}, timeout=20)
                r.raise_for_status()
                res = r.json()
                self.events.put(("search", res[0] if res else None, text))
            except Exception as exc:
                self.events.put(("search_error", str(exc), text))
        threading.Thread(target=work, daemon=True).start()

    def _show_search(self, res, text):
        if not res:
            self.status.configure(text=f"Nothing found for '{text}'.")
            return
        lat, lon = float(res["lat"]), float(res["lon"])
        s, n, w, e = (float(v) for v in res.get("boundingbox", [lat, lat, lon, lon]))
        if (n - s) > 0.5 or (e - w) > 0.5:
            self.map.fit_bounding_box((n, w), (s, e))
        else:
            self.map.set_zoom(10)
            self.map.set_position(lat, lon)
        self.status.configure(text=res.get("display_name", text)[:120])

    # ---------------------------------------------------------------- build
    def _busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _start_build(self):
        tiles = sorted(self.map.selected)
        if not tiles:
            messagebox.showinfo("Nothing selected", "Click one or more squares on the map first.")
            return
        out = self.out_var.get().strip()
        if not out:
            messagebox.showinfo("Output folder", "Please choose X-Plane's 'Custom Scenery' folder first.")
            return
        provider = self._provider()
        zoom = min(self._zoom(), provider.max_zoom)
        e = estimate(tiles, zoom)
        existing = [t for t in tiles if t in self.map.built]
        msg = (f"Build {len(tiles)} tile{'s' if len(tiles) != 1 else ''} with {provider.name} at detail {zoom}?\n\n"
               f"This needs up to {e['disk_gb']:,.1f} GB of disk space and downloads up to "
               f"{e['image_tiles']:,} images, which can take a while.")
        if existing:
            msg += (f"\n\n{len(existing)} of these tiles already exist and will be rebuilt "
                    "(finished textures are reused).")
        msg += f"\n\nPlease respect the terms of use of {provider.name}."
        if not messagebox.askyesno("Build scenery", msg):
            return
        try:
            os.makedirs(out, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Output folder", f"Cannot create {out}:\n{exc}")
            return
        settings = BuildSettings(
            custom_scenery=out, provider=provider, zoom=zoom,
            mesh_spacing_m=MESH_DETAIL[self.mesh_seg.get() or "Normal"],
            water=self.water_var.get(),
            overlays=self.overlay_var.get() and self.overlay_cb.cget("state") == "normal",
            register_packs=self.register_var.get(),
            threads=int(self.settings.get("threads", 16)), cache_dir=config.CACHE_DIR)
        self._save_settings()
        self.cancel_event = threading.Event()
        self._clear_log()
        try:
            os.makedirs(config.DATA_DIR, exist_ok=True)
            self.log_file = open(config.LOG_PATH, "w", encoding="utf-8")
        except OSError:
            self.log_file = None
        self._set_running(True)
        builder = TileBuilder(settings,
                              log=lambda m: self.events.put(("log", m)),
                              progress=lambda f, m: self.events.put(("progress", f, m)),
                              cancel=self.cancel_event)

        def run():
            try:
                res = builder.build_tiles(tiles)
            except Exception as exc:
                res = {"built": [], "failed": [str(exc)], "cancelled": False}
            self.events.put(("done", res))
        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def _cancel_build(self):
        if self._busy():
            self.cancel_event.set()
            self.cancel_btn.configure(state="disabled", text="Stopping ...")
            self.status.configure(text="Stopping after the current downloads ...")

    def _set_running(self, running: bool):
        if running:
            self.build_btn.grid_remove()
            self.cancel_btn.configure(state="normal", text="Cancel")
            self.cancel_btn.grid(row=1, column=0, sticky="ew", padx=16)
        else:
            self.cancel_btn.grid_remove()
            self.build_btn.grid(row=1, column=0, sticky="ew", padx=16)

    def _poll_events(self):
        try:
            for _ in range(200):
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "log":
                    self._log(ev[1])
                elif kind == "progress":
                    self.progress.set(max(0.0, min(1.0, ev[1])))
                    self.status.configure(text=ev[2])
                elif kind == "done":
                    self._finished(ev[1])
                elif kind == "search":
                    self._show_search(ev[1], ev[2])
                elif kind == "search_error":
                    self.status.configure(text=f"Search failed: {ev[1]}")
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

    def _finished(self, res):
        self._set_running(False)
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        self._refresh_built()
        built, failed = res.get("built", []), res.get("failed", [])
        if res.get("cancelled"):
            self.progress.set(0)
            self.status.configure(text="Cancelled. Finished textures are kept, so building again resumes quickly.")
            return
        if failed and not built:
            self.status.configure(text="Build failed - see the log.")
            self._toggle_log(True)
            messagebox.showerror("Build failed", "The scenery could not be built:\n\n" + "\n".join(failed[:10]) +
                                 "\n\nDetails are in the log.")
            return
        self.progress.set(1)
        self.map.selected -= {t for t in self.map.selected if tile_name(*t) in built}
        self.map.redraw_overlay()
        self._update_summary()
        text = f"Done! Built {len(built)} tile{'s' if len(built) != 1 else ''}."
        if failed:
            text += f" Failed: {', '.join(failed)} (see log)."
        self.status.configure(text=text)
        if messagebox.askyesno("Scenery ready", text + "\n\nStart (or restart) X-Plane to see it.\n\n"
                                                       "Open the scenery folder now?"):
            _open_folder(self.out_var.get())

    def _log(self, msg: str):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        lines = int(self.log_box.index("end-1c").split(".")[0])
        if lines > 2000:
            self.log_box.delete("1.0", f"{lines - 2000}.0")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")
        if self.log_file:
            try:
                self.log_file.write(msg + "\n")
                self.log_file.flush()
            except OSError:
                pass

    def _clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    # ---------------------------------------------------------------- persistence
    def _save_settings(self):
        lat, lon = self.map.get_position()
        self.settings.update({
            "custom_scenery": self.out_var.get().strip(),
            "provider": self._provider().key,
            "zoom": self._zoom(),
            "mesh": self.mesh_seg.get() or "Normal",
            "water": bool(self.water_var.get()),
            "overlays": (bool(self.overlay_var.get()) if self.overlay_cb.cget("state") == "normal"
                         else self.settings.get("overlays", True)),
            "register_packs": bool(self.register_var.get()),
            "map_lat": lat, "map_lon": lon, "map_zoom": round(self.map.zoom),
            "satellite": self.layer.get() == "Satellite",
        })
        config.save_settings(self.settings)

    def _on_close(self):
        if self._busy():
            if not messagebox.askyesno("Build in progress", "A build is running. Stop it and quit?"):
                return
            self.cancel_event.set()
            self.worker.join(timeout=5)
        self._save_settings()
        self.destroy()


def _open_folder(path: str):
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except OSError:
        pass


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
