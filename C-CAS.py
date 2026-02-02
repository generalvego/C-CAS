import threading
import uuid
import time
import socket
import math
import os
import paho.mqtt.client as mqtt

from kivy.config import Config
from kivy.utils import platform

Config.set('graphics', 'resizable', '0')

def set_screen_on():
    if platform == 'android':
        try:
            from jnius import autoclass
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            activity = PythonActivity.mActivity
            WindowManager = autoclass('android.view.WindowManager$LayoutParams')
            from android.runnable import run_on_ui_thread as android_run
            android_run(lambda: activity.getWindow().addFlags(WindowManager.FLAG_KEEP_SCREEN_ON))()
        except: pass

for opt, val in [('device_uuid', str(uuid.uuid4())[:8]), ('last_lat', '0.0'), ('last_lon', '0.0')]:
    if not Config.has_section('userdata'): Config.add_section('userdata')
    if not Config.has_option('userdata', opt): Config.set('userdata', opt, val)
Config.write()

from kivy.app import App
from kivy.core.window import Window
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.label import Label
from kivy.uix.textinput import TextInput
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.togglebutton import ToggleButton
from kivy.uix.scrollview import ScrollView
from kivy.clock import Clock, mainthread
from kivy.graphics import Color, Line, PushMatrix, PopMatrix, Rotate, InstructionGroup, Rectangle
from plyer import compass, accelerometer, tts, gps
from kivy_garden.mapview import MapView

UDP_PORT, MQTT_BROKER, MQTT_PORT = 5005, "broker.hivemq.com", 1883
TIMEOUT_SECONDS, COLLISION_ALT_M, TAU_COLLISION_SEC, TAU_CAUTION_SEC = 10, 200, 45, 90
MAX_RANGE_KM = 150
MAX_CONTACTS = 100 
MAX_UI_TEXT_LINES = 50
UI_FONT_SIZE, COMPASS_LABEL_SIZE = '12sp', '30sp'
OUTLINE_PARAMS = {'outline_width': 1.5, 'outline_color': (0, 0, 0, 1)}

def get_geo_topic(lat, lon):
    return f"sky/traffic/{int(lat)}/{int(lon)}"

def haversine(lat1, lon1, lat2, lon2):
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dphi / 2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2)**2
    return 2 * 6371000 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def dead_reckon(lat, lon, heading, speed_kmh, dt):
    if speed_kmh <= 0: return lat, lon
    R, dist = 6371000, (speed_kmh / 3.6) * dt
    brng, lat1, lon1 = math.radians(heading), math.radians(lat), math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(dist/R) + math.cos(lat1) * math.sin(dist/R) * math.cos(brng))
    lon2 = lon1 + math.atan2(math.sin(brng) * math.sin(dist/R) * math.cos(lat1), math.cos(dist/R) - math.sin(lat1) * math.sin(lat2))
    return math.degrees(lat2), math.degrees(lon2)

class LockedMapView(MapView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.lock_input = True
    def on_touch_down(self, touch):
        if self.lock_input and self.collide_point(*touch.pos): return True
        return super().on_touch_down(touch)
    def on_touch_move(self, touch):
        if self.lock_input and self.collide_point(*touch.pos): return True
        return super().on_touch_move(touch)
    def on_touch_up(self, touch):
        if self.lock_input and self.collide_point(*touch.pos): return True
        return super().on_touch_up(touch)

class StyledBox(BoxLayout):
    def __init__(self, bg_color=(0, 0, 0, 0.4), **kwargs):
        super().__init__(**kwargs)
        with self.canvas.before:
            Color(*bg_color)
            self.rect = Rectangle(size=self.size, pos=self.pos)
        self.bind(size=self._update_rect, pos=self._update_rect)
    def _update_rect(self, *args): self.rect.pos, self.rect.size = self.pos, self.size

class CompassWidget(FloatLayout):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.map_auto_center, self.my_marker_added = True, False
        self.waypoint_active, self.waypoint_coords = False, None
        
        # IMPROVED CACHE PATH LOGIC
        app = App.get_running_app()
        local_bundled_cache = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cache')
        internal_storage_cache = os.path.join(getattr(app, 'user_data_dir', '.'), 'map_cache')
        
        if os.path.exists(local_bundled_cache):
            self.cache_path = local_bundled_cache
        else:
            self.cache_path = internal_storage_cache
            if not os.path.exists(self.cache_path): os.makedirs(self.cache_path)

        init_lat = float(Config.get('userdata', 'last_lat'))
        init_lon = float(Config.get('userdata', 'last_lon'))
        self.map_view = LockedMapView(zoom=2, double_tap_zoom=True, pause_on_action=False, size_hint=(1, 1), cache_dir=self.cache_path, lat=init_lat, lon=init_lon)
        self.add_widget(self.map_view)

        self.pool = []
        for _ in range(MAX_CONTACTS):
            ig = InstructionGroup(); color = Color(0, 0, 1, 0)
            rot = Rotate(angle=0); arrow = Line(points=[], close=True, width=2.5)
            wp_ig = InstructionGroup(); wp_color = Color(0, 1, 0, 0)
            wp_line = Line(points=[], width=1.5, dash_length=8, dash_offset=4); wp_dot = Line(circle=(0,0,6), width=2)
            for instr in [wp_color, wp_line, wp_dot]: wp_ig.add(instr)
            for instr in [color, PushMatrix(), rot, arrow, PopMatrix()]: ig.add(instr)
            self.map_view.canvas.add(wp_ig); self.map_view.canvas.add(ig)
            self.pool.append({'ig': ig, 'color': color, 'rot': rot, 'arrow': arrow, 'wp_ig': wp_ig, 'wp_line': wp_line, 'wp_dot': wp_dot, 'wp_color': wp_color})

        self.my_marker_group = InstructionGroup()
        self.my_marker_color = Color(1, 0, 0, 1)
        self.my_marker_rot = Rotate(angle=0)
        self.my_marker_arrow = Line(points=[], close=True, width=3)
        for instr in [self.my_marker_color, PushMatrix(), self.my_marker_rot, self.my_marker_arrow, PopMatrix()]: self.my_marker_group.add(instr)
        
        self.waypoint_group = InstructionGroup()
        self.wp_color = Color(0, 1, 1, 1)
        self.wp_line = Line(points=[], width=2, dash_length=8, dash_offset=4)
        self.wp_dot = Line(circle=(0, 0, 10), width=2.5)
        for instr in [self.wp_color, self.wp_line, self.wp_dot]: self.waypoint_group.add(instr)
        
        with self.canvas.after:
            Color(1, 0, 0, 1); self.center_dot = Line(circle=(0, 0, 4), width=1.5)
            
        self.label_widgets = {d: Label(text=d, size_hint=(None, None), size=(100, 100), font_size=COMPASS_LABEL_SIZE, bold=True, color=((1,0,0,1) if d=="N" else (1,1,1,1)), **OUTLINE_PARAMS) for d in ["N", "E", "S", "W"]}
        for lbl in self.label_widgets.values(): self.add_widget(lbl)
        self.bind(size=self.update_layout, pos=self.update_layout)

    def update_layout(self, *_):
        radius = (min(self.width, self.height) / 2) - 80
        self.map_view.pos, self.map_view.size = self.pos, self.size
        self.center_dot.circle = (self.center_x, self.center_y, 4)
        for d, offset in [("N", (0, radius)), ("S", (0, -radius)), ("E", (radius, 0)), ("W", (-radius, 0))]:
            self.label_widgets[d].center = (self.center_x + offset[0], self.center_y + offset[1])

    def update_rotation(self, my_heading, contacts, my_id, lat, lon, map_zoom, filter_on, my_key, gps_active):
        self.map_view.lock_input = self.map_auto_center
        if self.map_auto_center: self.map_view.center_on(lat, lon)
        self.map_view.zoom = map_zoom
        mx, my = self.map_view.get_window_xy_from(lat, lon, self.map_view.zoom)
        if not self.my_marker_added: 
            self.map_view.canvas.add(self.my_marker_group)
            self.my_marker_added = True
        self.my_marker_color.rgb = (1, 0, 0) if gps_active else (0, 0, 0)
        self.my_marker_rot.origin, self.my_marker_rot.angle = (mx, my), 180 - my_heading
        self.my_marker_arrow.points = [mx, my-20, mx-12, my+15, mx+12, my+15, mx, my-20]
        
        if self.waypoint_active and self.waypoint_coords:
            if self.waypoint_group not in self.map_view.canvas.children: self.map_view.canvas.add(self.waypoint_group)
            wx, wy = self.map_view.get_window_xy_from(self.waypoint_coords[0], self.waypoint_coords[1], self.map_view.zoom)
            self.wp_line.points, self.wp_dot.circle = [mx, my, wx, wy], (wx, wy, 10)
        else:
            if self.waypoint_group in self.map_view.canvas.children: self.map_view.canvas.remove(self.waypoint_group)

        for item in self.pool: 
            item['color'].a = 0
            item['wp_color'].a = 0

        idx = 0
        for sid, c in contacts.items():
            if sid == my_id or idx >= MAX_CONTACTS: continue
            is_tm = my_key and c.get('key') == my_key
            if filter_on and not is_tm: continue
            
            dt = time.time() - c['last_seen']
            i_lat, i_lon = dead_reckon(c['lat'], c['lon'], c['heading'], c['speed'], dt)
            tx, ty = self.map_view.get_window_xy_from(i_lat, i_lon, self.map_view.zoom)
            
            el = self.pool[idx]
            el['color'].a = 1
            el['rot'].origin, el['rot'].angle = (tx, ty), (180 - c['heading'])
            el['arrow'].points = [tx, ty-20, tx-12, ty+15, tx+12, ty+15, tx, ty-20]
            
            if c['collision']: el['color'].rgb = (1, 0, 0)
            elif c['caution']: el['color'].rgb = (1, 0.8, 0)
            elif is_tm: el['color'].rgb = (0, 1, 0)
            elif not c.get('gps_active', True): el['color'].rgb = (0, 0, 0)
            else: el['color'].rgb = (0, 0.5, 1)
            
            if is_tm and c.get('wp_lat') is not None:
                wx, wy = self.map_view.get_window_xy_from(c['wp_lat'], c['wp_lon'], self.map_view.zoom)
                el['wp_color'].a = 1
                el['wp_line'].points, el['wp_dot'].circle = [tx, ty, wx, wy], (wx, wy, 6)
            idx += 1

class CCAS(App):
    def build(self):
        set_screen_on(); Window.bind(on_keyboard=self.on_key)
        self.device_id = Config.get('userdata', 'device_uuid')
        self.tm = None
        if platform == 'android':
            try:
                from jnius import autoclass
                PA = autoclass('org.kivy.android.PythonActivity')
                self.tm = PA.mActivity.getSystemService(autoclass('android.content.Context').TELEPHONY_SERVICE)
            except: pass
        self.contacts, self.my_alt_m, self.my_lat, self.my_lon = {}, 0.0, float(Config.get('userdata', 'last_lat')), float(Config.get('userdata', 'last_lon'))
        self.my_speed_kmh, self.gps_active, self.gps_speed, self.selected_sim = 0.0, False, 0.0, 1
        self.sim_distances = {1: 0.0, 2: 0.0}
        self.environments = [("CITY", 2.7), ("SUBURB", 2.4), ("OPEN", 2.0)]
        self.env_idx, self.n_value = 0, 2.7
        self.smoothed_heading, self.last_voice_alert = 0.0, 0
        self.zoom_index, self.map_zoom_levels = 0, [19, 18, 16, 14, 12, 10, 8, 6, 4, 3, 2, 0]
        self.mqtt_connected, self.mqtt_client, self.sock, self.last_ip = False, None, None, None
        self.current_topic_base = None

        self.root = FloatLayout(); self.ui = CompassWidget(size_hint=(1, 1)); self.root.add_widget(self.ui)
        top_dash = StyledBox(orientation='vertical', size_hint=(0.98, 0.2), pos_hint={'center_x': 0.5, 'top': 0.99}, padding=5, spacing=5)
        row1 = BoxLayout(size_hint_y=0.25, spacing=5)
        self.id_input = TextInput(text="USER", multiline=False, size_hint_x=0.25, font_size=UI_FONT_SIZE, halign='center')
        self.key_input = TextInput(text="", multiline=False, password=True, size_hint_x=0.25, font_size=UI_FONT_SIZE, halign='center')
        btn_zm = Button(text="Z-", size_hint_x=0.25, font_size=UI_FONT_SIZE, bold=True); btn_zm.bind(on_release=lambda _: self.change_zoom(1))
        btn_zp = Button(text="Z+", size_hint_x=0.25, font_size=UI_FONT_SIZE, bold=True); btn_zp.bind(on_release=lambda _: self.change_zoom(-1))
        for w in [self.id_input, self.key_input, btn_zm, btn_zp]: row1.add_widget(w)
        row2 = BoxLayout(size_hint_y=0.25, spacing=5)
        self.btn_gps = ToggleButton(text="GPS OFF", size_hint_x=0.25, font_size=UI_FONT_SIZE, bold=True); self.btn_gps.bind(on_press=self.toggle_gps)
        self.btn_fltr = ToggleButton(text="FLTR", size_hint_x=0.25, font_size=UI_FONT_SIZE, bold=True)
        self.btn_env = Button(text="CITY", size_hint_x=0.25, font_size=UI_FONT_SIZE, bold=True); self.btn_env.bind(on_release=self.cycle_env)
        self.btn_sim = Button(text="SIM1", size_hint_x=0.25, font_size=UI_FONT_SIZE, bold=True); self.btn_sim.bind(on_release=self.cycle_sim)
        for w in [self.btn_gps, self.btn_fltr, self.btn_env, self.btn_sim]: row2.add_widget(w)
        self.sv_contacts = ScrollView(size_hint_y=0.5); self.threat_panel = Label(size_hint_y=None, halign='left', valign='top', markup=True, font_size=UI_FONT_SIZE, bold=True, **OUTLINE_PARAMS)
        self.threat_panel.bind(texture_size=self.threat_panel.setter('size'), width=lambda l, w: setattr(l, 'text_size', (w, None))); self.sv_contacts.add_widget(self.threat_panel)
        for w in [row1, row2, self.sv_contacts]: top_dash.add_widget(w)
        self.root.add_widget(top_dash)
        bot_dash = StyledBox(orientation='vertical', size_hint=(0.98, 0.1), pos_hint={'center_x': 0.5, 'y': 0.01}, padding=5, spacing=5)
        brow1 = BoxLayout(size_hint_y=0.5, spacing=5)
        self.btn_wp = ToggleButton(text="MARK", size_hint_x=0.18, font_size=UI_FONT_SIZE, bold=True); self.btn_wp.bind(on_press=self.toggle_waypoint)
        self.readout = Label(text="", bold=True, size_hint_x=0.64, font_size=UI_FONT_SIZE, **OUTLINE_PARAMS)
        self.btn_ctr = ToggleButton(text="CTR", size_hint_x=0.18, state='down', font_size=UI_FONT_SIZE, bold=True); self.btn_ctr.bind(on_press=lambda inst: setattr(self.ui, 'map_auto_center', inst.state == 'down'))
        brow1.add_widget(self.btn_wp); brow1.add_widget(self.readout); brow1.add_widget(self.btn_ctr)
        brow2 = BoxLayout(size_hint_y=0.6, spacing=10)
        alt_ctrl, spd_ctrl = BoxLayout(spacing=2), BoxLayout(spacing=2)
        btn_am = Button(text="-5", size_hint_x=0.25, bold=True); btn_am.bind(on_release=lambda _: self._adjust_val('alt', -5))
        self.alt_input = TextInput(text="0", multiline=False, halign='center', input_filter='float', font_size=UI_FONT_SIZE, size_hint_x=0.5); self.alt_input.bind(text=self._on_alt_input)
        btn_ap = Button(text="+5", size_hint_x=0.25, bold=True); btn_ap.bind(on_release=lambda _: self._adjust_val('alt', 5))
        alt_ctrl.add_widget(btn_am); alt_ctrl.add_widget(self.alt_input); alt_ctrl.add_widget(btn_ap)
        btn_sm = Button(text="-5", size_hint_x=0.25, bold=True); btn_sm.bind(on_release=lambda _: self._adjust_val('spd', -5))
        self.speed_input = TextInput(text="0", multiline=False, halign='center', input_filter='float', font_size=UI_FONT_SIZE, size_hint_x=0.5); self.speed_input.bind(text=self._on_speed_input)
        btn_sp = Button(text="+5", size_hint_x=0.25, bold=True); btn_sp.bind(on_release=lambda _: self._adjust_val('spd', 5))
        spd_ctrl.add_widget(btn_sm); spd_ctrl.add_widget(self.speed_input); spd_ctrl.add_widget(btn_sp)
        brow2.add_widget(alt_ctrl); brow2.add_widget(spd_ctrl); bot_dash.add_widget(brow1); brow2.opacity=0.4 if self.gps_active else 1.0; bot_dash.add_widget(brow2); self.root.add_widget(bot_dash)
        self._start_sensors(); self._start_networking()
        Clock.schedule_once(lambda dt: self.ui.update_layout(), 0.1); return self.root

    def cycle_env(self, inst):
        self.env_idx = (self.env_idx + 1) % len(self.environments)
        name, val = self.environments[self.env_idx]
        self.n_value = val; inst.text = name

    def process_contact(self, p):
        if len(p) < 8: return
        sid = p[0]
        if sid != self.device_id and len(self.contacts) >= MAX_CONTACTS and sid not in self.contacts: return
        name, h, alt, spd, lat, lon = p[1], float(p[2]), float(p[3]), float(p[5]), float(p[6]), float(p[7])
        dist = haversine(self.my_lat, self.my_lon, lat, lon)
        if dist > MAX_RANGE_KM * 1000: return
        my_k = self.key_input.text; g_key = p[8] if len(p) > 8 else ""; remote_gps = bool(int(p[9])) if len(p) > 9 else True
        name = name.replace("(ghost)", "") + ("(ghost)" if not remote_gps else "")
        wp_lat = float(p[10]) if (len(p) > 10 and p[10] != "X") else None; wp_lon = float(p[11]) if (len(p) > 11 and p[11] != "X") else None
        my_spd_ms, target_spd_ms = (self.gps_speed if self.gps_active else self.my_speed_kmh) / 3.6, spd / 3.6
        dx, dy = (lon - self.my_lon) * 111320 * math.cos(math.radians(self.my_lat)), (lat - self.my_lat) * 111320
        vx_my, vy_my = my_spd_ms * math.sin(math.radians(self.smoothed_heading)), my_spd_ms * math.cos(math.radians(self.smoothed_heading))
        vx_target, vy_target = target_spd_ms * math.sin(math.radians(h)), target_spd_ms * math.cos(math.radians(h))
        dvx, dvy = vx_my - vx_target, vy_my - vy_target; dv2 = dvx**2 + dvy**2
        if dv2 > 0.1: tcpa = (dx * dvx + dy * dvy) / dv2; dcpa = math.sqrt((dx - dvx * tcpa)**2 + (dy - dvy * tcpa)**2)
        else: tcpa, dcpa = 999, dist
        alt_diff = alt - self.my_alt_m; is_moving = (my_spd_ms*3.6 > 5 or spd > 5); is_col, is_cau = False, False
        if is_moving and sid != self.device_id and abs(alt_diff) < COLLISION_ALT_M:
            if 0 < tcpa < 180 and dcpa < 150: 
                if tcpa < TAU_COLLISION_SEC: is_col = True
                elif tcpa < TAU_CAUTION_SEC: is_cau = True
        if is_col and time.time() - self.last_voice_alert > 5:
            tts.speak("TRAFFIC" + (", DESCEND" if alt_diff > 0 else ", CLIMB")); self.last_voice_alert = time.time()
        self.contacts[sid] = {'last_seen': time.time(), 'name': name, 'key': g_key, 'heading': h, 'dist_m': dist, 'alt': alt, 'speed': spd, 'collision': is_col, 'tau': tcpa if tcpa > 0 else 999, 'caution': is_cau, 'lat': lat, 'lon': lon, 'gps_active': remote_gps, 'wp_lat': wp_lat, 'wp_lon': wp_lon}

    def toggle_waypoint(self, inst):
        self.ui.waypoint_active = inst.state == 'down'
        self.ui.waypoint_coords = (self.ui.map_view.lat, self.ui.map_view.lon) if self.ui.waypoint_active else None

    def toggle_gps(self, inst):
        if inst.state == 'down':
            if platform == 'android':
                try:
                    from jnius import autoclass
                    activity = autoclass('org.kivy.android.PythonActivity').mActivity
                    lm = activity.getSystemService(autoclass('android.content.Context').LOCATION_SERVICE)
                    if not lm.isProviderEnabled(autoclass('android.location.LocationManager').GPS_PROVIDER):
                        inst.state = 'normal'; intent = autoclass('android.content.Intent')(autoclass('android.provider.Settings').ACTION_LOCATION_SOURCE_SETTINGS); activity.startActivity(intent); return
                except: pass
            self.gps_active = True; inst.text = "GPS ON"
            try: gps.start()
            except: pass
        else:
            self.gps_active = False; inst.text = "GPS OFF"
            try: gps.stop()
            except: pass
            self.my_speed_kmh, self.speed_input.text, self.alt_input.text = self.gps_speed, str(int(self.gps_speed)), str(int(self.my_alt_m))
        self.alt_input.disabled = self.speed_input.disabled = self.gps_active

    @mainthread
    def on_gps_location(self, **kwargs):
        if self.gps_active:
            self.my_alt_m, self.gps_speed, self.my_lat, self.my_lon = kwargs.get('altitude', self.my_alt_m), kwargs.get('speed', 0)*3.6, kwargs.get('lat', 0), kwargs.get('lon', 0)
            self.speed_input.text, self.alt_input.text = str(int(self.gps_speed)), str(int(self.my_alt_m))

    def update_loop(self, dt):
        m, a = compass.field, accelerometer.acceleration
        if m and a and all(v is not None for v in m + a):
            mx, my, mz, ax, ay, az = *m, *a
            if (n := math.sqrt(ax**2 + ay**2 + az**2)) > 0:
                ax, ay, az = ax/n, ay/n, az/n; p, r = math.asin(ay), -math.asin(max(-1, min(1, ax / math.cos(math.asin(ay)))))
                tx, ty = mx * math.cos(r) + mz * math.sin(r), mx * math.sin(p) * math.sin(r) + my * math.cos(p) - mz * math.sin(p) * math.cos(r)
                rh = (math.atan2(-tx, ty) * (180 / math.pi) + 360) % 360
                self.smoothed_heading = (self.smoothed_heading + ((rh - self.smoothed_heading + 540) % 360 - 180) * 0.1) % 360
        cur_spd = self.gps_speed if self.gps_active else self.my_speed_kmh
        if not self.gps_active: self.my_lat, self.my_lon = dead_reckon(self.my_lat, self.my_lon, self.smoothed_heading, cur_spd, dt)
        
        lat_int, lon_int = int(self.my_lat), int(self.my_lon)
        if self.mqtt_connected and self.current_topic_base != (lat_int, lon_int):
            self.mqtt_client.unsubscribe("sky/traffic/#")
            for i in range(-1, 2):
                for j in range(-1, 2): self.mqtt_client.subscribe(f"sky/traffic/{lat_int + i}/{lon_int + j}")
            self.current_topic_base = (lat_int, lon_int)

        my_k, my_dn = self.key_input.text, self.id_input.text.replace("(ghost)", "") + ("(ghost)" if not self.gps_active else "")
        wp_lat_str, wp_lon_str = (f"{self.ui.waypoint_coords[0]:.6f}", f"{self.ui.waypoint_coords[1]:.6f}") if self.ui.waypoint_active and self.ui.waypoint_coords else ("X", "X")
        self.contacts[self.device_id] = {'last_seen': time.time(), 'name': my_dn, 'key': my_k, 'heading': self.smoothed_heading, 'dist_m': 0, 'alt': self.my_alt_m, 'speed': cur_spd, 'collision': False, 'tau': 999, 'caution': False, 'lat': self.my_lat, 'lon': self.my_lon, 'gps_active': self.gps_active, 'wp_lat': self.ui.waypoint_coords[0] if wp_lat_str != "X" else None, 'wp_lon': self.ui.waypoint_coords[1] if wp_lon_str != "X" else None}
        
        c_lines, filter_on = [], self.btn_fltr.state == 'down'
        sorted_contacts = sorted(self.contacts.items(), key=lambda x: (x[0] != self.device_id, x[1]['dist_m']))
        
        ui_count = 0
        for sid, c in sorted_contacts:
            if time.time() - c['last_seen'] > TIMEOUT_SECONDS: continue
            is_tm = my_k and c.get('key') == my_k
            if sid != self.device_id and filter_on and not is_tm: continue
            
            if ui_count < MAX_UI_TEXT_LINES:
                c_color = "ff0000" if c['collision'] else ("ffcc00" if c['caution'] else ("00ff00" if is_tm and sid != self.device_id else "ffffff"))
                c_lines.append(f"[color={c_color}][b]{c['name']} | D={int(c['dist_m'])} | A={int(c['alt'])}m | S={int(c['speed'])}k[/b][/color]")
                ui_count += 1
        
        self.threat_panel.text = "\n".join(c_lines)
        self.ui.update_rotation(self.smoothed_heading, self.contacts, self.device_id, self.my_lat, self.my_lon, self.map_zoom_levels[self.zoom_index], filter_on, my_k, self.gps_active)
        self.readout.text = f"ALT: {int(self.my_alt_m)}m | HDG: {int(self.smoothed_heading)}° | S{self.selected_sim}: {int(self.sim_distances[self.selected_sim])}m"
        
        target_topic = get_geo_topic(self.my_lat, self.my_lon)
        msg = f"{self.device_id}|{my_dn}|{self.smoothed_heading:.1f}|{self.my_alt_m:.1f}|0|{cur_spd:.1f}|{self.my_lat:.6f}|{self.my_lon:.6f}|{my_k}|{1 if self.gps_active else 0}|{wp_lat_str}|{wp_lon_str}"
        try:
            if self.sock: self.sock.sendto(msg.encode(), ('255.255.255.255', UDP_PORT))
            if self.mqtt_connected: self.mqtt_client.publish(target_topic, msg)
        except: pass

    def get_signal_passive(self, dt):
        if platform != 'android' or not self.tm: return
        try:
            dbm = None; ci = self.tm.getAllCellInfo()
            if ci and ci.size() > (self.selected_sim - 1): dbm = ci.get(self.selected_sim - 1).getCellSignalStrength().getDbm()
            if not dbm or dbm == -1 or dbm > 0:
                sig = self.tm.getSignalStrength()
                if sig:
                    raw = str(sig.toString())
                    if "rsrp=" in raw: dbm = int(raw.split("rsrp=")[1].split(" ")[0])
            if dbm and -145 < dbm < 0:
                raw_dist = math.pow(10, (-40 - dbm) / (10.0 * self.n_value))
                self.sim_distances[self.selected_sim] = (self.sim_distances[self.selected_sim] * 0.9) + (raw_dist * 0.1)
        except: pass

    def _start_sensors(self):
        try: compass.enable(); accelerometer.enable(); gps.configure(on_location=self.on_gps_location)
        except: pass
        Clock.schedule_interval(self.update_loop, 0.05); Clock.schedule_interval(self.get_signal_passive, 1.0)
    def _start_networking(self): Clock.schedule_interval(self.network_watchdog, 2.0); self.reset_all_network()
    def network_watchdog(self, dt): threading.Thread(target=self._check_ip_bg, daemon=True).start()
    def _check_ip_bg(self):
        ip = self.get_my_ip()
        if ip != self.last_ip: Clock.schedule_once(lambda _: self.reset_all_network())
    def get_my_ip(self):
        try: s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close(); return ip
        except: return None
    def reset_all_network(self):
        try: (self.mqtt_client.loop_stop(), self.mqtt_client.disconnect()) if self.mqtt_client else None
        except: pass
        self.last_ip, self.sock = self.get_my_ip(), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for opt in [(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1), (socket.SOL_SOCKET, socket.SO_BROADCAST, 1)]: self.sock.setsockopt(*opt)
        self.sock.settimeout(0.2); self.sock.bind(('', UDP_PORT))
        if not hasattr(self, 'udp_thread') or not self.udp_thread.is_alive():
            self.udp_thread = threading.Thread(target=self.udp_receiver, daemon=True); self.udp_thread.start()
        self.mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.device_id, clean_session=True); self.mqtt_client.on_connect = self.on_mqtt_connect
        self.mqtt_client.on_message = lambda c, u, m: Clock.schedule_once(lambda _: self.process_contact(m.payload.decode().split('|')))
        try: self.mqtt_client.connect_async(MQTT_BROKER, MQTT_PORT, keepalive=15); self.mqtt_client.loop_start()
        except: pass

    def on_mqtt_connect(self, client, userdata, flags, rc, properties):
        if rc == 0: self.mqtt_connected = True; self.current_topic_base = None
    def udp_receiver(self):
        while True:
            try:
                if self.sock: d, _ = self.sock.recvfrom(1024); Clock.schedule_once(lambda _: self.process_contact(d.decode().split('|')))
            except: time.sleep(1)
    def _on_speed_input(self, i, v): (setattr(self, 'my_speed_kmh', float(v)) if v else None) if not self.gps_active else None
    def _on_alt_input(self, i, v): (setattr(self, 'my_alt_m', float(v)) if v else None) if not self.gps_active else None
    def cycle_sim(self, inst): self.selected_sim = 2 if self.selected_sim == 1 else 1; inst.text = f"SIM{self.selected_sim}"
    def change_zoom(self, d): self.zoom_index = max(0, min(len(self.map_zoom_levels)-1, self.zoom_index+d))
    def _adjust_val(self, t, a):
        if self.gps_active: return
        if t == 'alt': self.my_alt_m = max(0, self.my_alt_m + a); self.alt_input.text = str(int(self.my_alt_m))
        else: self.my_speed_kmh = max(0, self.my_speed_kmh + a); self.speed_input.text = str(int(self.my_speed_kmh))
    def on_stop(self): [Config.set('userdata', k, str(v)) for k, v in [('last_lat', self.my_lat), ('last_lon', self.my_lon)]]; Config.write()
    def on_key(self, w, k, *a): (self.stop() if k == 27 else None); return k == 27

if __name__ == '__main__': CCAS().run()
