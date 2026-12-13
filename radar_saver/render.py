"""Drawing: the PPI scope (bezel, bearing ring, map, echoes, rotating beam with
phosphor afterglow) and the two teletype-style readout panels.

Everything here is plain cairo on image surfaces, so the same code drives the
GTK window and the headless --snapshot mode.

How the afterglow works: `lit` holds the picture at full brightness. As the
beam turns, the wedge it swept since the last frame is copied from `lit` into
the `phosphor` buffer, and the whole buffer is dimmed a little at regular
intervals. Each frame is then just `static` (the faded picture that never
fully disappears) with `phosphor` on top.
"""
import datetime as dt
import math
import time

import cairo
import numpy as np

from . import data
from .config import PHOSPHORS
from .geo import AzEq, load_basemap, project_lines

FONT = "DejaVu Sans Mono"
TAU = 2.0 * math.pi
AMBER = (1.00, 0.70, 0.22)
RED = (1.00, 0.38, 0.30)
HAZE = 0.11          # faint glow the beam leaves on an empty tube
FADE_STEP = 0.12     # seconds between afterglow dimming steps
MAX_CITIES = 14


def ring_step(range_km):
    """Spacing of the range rings: the largest round number giving 4-6 rings."""
    for step in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000):
        if range_km / step <= 6:
            return step
    return 1000


def _fit(cr, text, size, max_w, min_scale=0.62):
    """Set a font size at which `text` fits max_w, shrinking it by at most
    min_scale and then cutting it short; returns (text, size)."""
    cr.set_font_size(size)
    w = cr.text_extents(text).x_advance
    if w > max_w > 0:
        size *= max(min_scale, 0.98 * max_w / w)  # 2% slack for glyph rounding
        cr.set_font_size(size)
        while len(text) > 2 and cr.text_extents(text).x_advance > max_w:
            text = text[:-2] + "…"
    return text, size


def draw_text(cr, text, x, y, size, colour, alpha=1.0, align="l", bold=False,
              glow=True, max_w=0, min_scale=0.62):
    """Phosphor-style text. (x, y) is the baseline start / centre / end."""
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL,
                        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    text, size = _fit(cr, text, size, max_w, min_scale)
    adv = cr.text_extents(text).x_advance
    if align == "c":
        x -= adv / 2.0
    elif align == "r":
        x -= adv
    if glow:
        cr.move_to(x, y)
        cr.text_path(text)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_width(min(size * 0.30, 4.0 + size * 0.06))
        cr.set_source_rgba(*colour, alpha * 0.16)
        cr.stroke()
    cr.move_to(x, y)
    cr.set_source_rgba(*colour, alpha)
    cr.show_text(text)
    return adv


def _centred(cr, text, px, py, size, colour, alpha):
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(size)
    ext = cr.text_extents(text)
    cr.move_to(px - ext.x_bearing - ext.width / 2.0, py - ext.y_bearing - ext.height / 2.0)
    cr.set_source_rgba(*colour, alpha)
    cr.show_text(text)


class Scope:
    def __init__(self, cfg):
        self.cfg = cfg
        loc, disp = cfg["location"], cfg["display"]
        self.lat, self.lon = float(loc["lat"]), float(loc["lon"])
        self.name = (loc["name"] or "").upper()
        self.range = float(cfg["radar"]["range_km"])
        self.proj = AzEq(self.lat, self.lon)
        self.base, self.hot = PHOSPHORS[disp["phosphor"]]
        self.warn = RED if disp["phosphor"] == "amber" else AMBER
        self.sweep = float(disp["sweep_seconds"])
        self.halflife = max(0.2, float(disp["persistence"]))
        self.floor = float(disp["floor"])

        self.frame = None          # data.RadarFrame
        self.cond = None           # dict from data.fetch_conditions
        self.link_error = False    # last download failed
        self.version = 0           # bumped whenever data shown in panels changes

        self.S = 0                 # side of the scope square, device pixels
        self.R = 0                 # radius of the tube face
        self.n = 0                 # side of the echo image (2R)
        self._lines = None
        self._cities = None
        self._base = self._overlay = self._static = self._lit = self._phosphor = None
        self._echo = None
        self._echo_arr = None
        self._last_angle = None
        self._fade_acc = 0.0
        self.serial = 0            # bumped whenever the scope artwork is rebuilt

    # ------------------------------------------------------------ geometry

    def resize(self, side):
        """Set the scope size in device pixels. True if anything changed."""
        side = int(side)
        if side == self.S or side < 64:
            return False
        self.S = side
        self.R = int(0.405 * side)
        self.n = 2 * self.R
        self._echo = self._echo_arr = None
        self._phosphor = cairo.ImageSurface(cairo.FORMAT_ARGB32, side, side)
        self._last_angle = None
        self._build_base()
        self._compose()
        return True

    def _project_map(self):
        bm = load_basemap()
        bbox = self.proj.bbox(self.range)
        self._lines = {k: project_lines(bm.get(k, []), self.proj, self.range, bbox)
                       for k in ("coast", "lakes", "borders", "rivers")}
        cities = []
        lat_min, lon_min, lat_max, lon_max = bbox
        for name, lat, lon, pop in bm.get("cities", []):
            if lat_min <= lat <= lat_max and lon_min <= lon <= lon_max:
                x, y = self.proj.forward(lat, lon)
                if math.hypot(x, y) <= 0.93 * self.range:
                    cities.append((name.upper(), float(x), float(y), pop))
        self._cities = cities  # already sorted by population

    # --------------------------------------------------------- static art

    def _map_path(self, cr, layer):
        cx = cy = self.S / 2.0
        k = self.R / self.range
        for x, y in self._lines[layer]:
            pts = np.round(np.stack([cx + x * k, cy - y * k], axis=1) * 2.0) / 2.0
            keep = np.ones(len(pts), dtype=bool)
            keep[1:] = np.any(pts[1:] != pts[:-1], axis=1)
            pts = pts[keep].tolist()
            if len(pts) < 2:
                continue
            cr.move_to(*pts[0])
            for px, py in pts[1:]:
                cr.line_to(px, py)

    def _draw_map(self, cr, gain):
        lw = max(1.0, self.S / 1150.0)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for layer, alpha, width, dash in (
                ("rivers", 0.17, lw * 0.8, None),
                ("borders", 0.30, lw, (lw * 5, lw * 4)),
                ("lakes", 0.40, lw, None),
                ("coast", 0.44, lw * 1.15, None)):
            cr.new_path()
            self._map_path(cr, layer)
            cr.set_dash(dash or [])
            cr.set_line_width(width)
            cr.set_source_rgba(*self.base, min(1.0, alpha * gain))
            cr.stroke()
        cr.set_dash([])

    def _draw_graticule(self, cr, gain):
        S, R = self.S, self.R
        cx = cy = S / 2.0
        k = R / self.range
        step = ring_step(self.range)
        lw = max(1.0, S / 1100.0)
        cr.set_line_width(lw)
        # spokes every 30 degrees, the cardinal ones a little stronger
        for d in range(0, 360, 30):
            b = math.radians(d)
            sx, sy = math.sin(b), -math.cos(b)
            r0 = step * k * 0.25
            cr.move_to(cx + r0 * sx, cy + r0 * sy)
            cr.line_to(cx + R * sx, cy + R * sy)
            cr.set_source_rgba(*self.base, (0.20 if d % 90 == 0 else 0.11) * gain)
            cr.stroke()
        # range rings
        km = step
        while km < self.range - 1e-6:
            cr.arc(cx, cy, km * k, 0, TAU)
            cr.set_source_rgba(*self.base, 0.27 * gain)
            cr.stroke()
            km += step

    def _draw_ring_labels(self, cr):
        S, R = self.S, self.R
        cx = cy = S / 2.0
        k = R / self.range
        step = ring_step(self.range)
        size = max(8.0, 0.0105 * S)
        km = step
        while km < self.range - 1e-6:
            draw_text(cr, f"{km:g}", cx + size * 0.45, cy - km * k + size * 1.15, size,
                      self.base, 0.50, glow=False)
            km += step

    def _draw_cities(self, cr):
        S, R = self.S, self.R
        cx = cy = S / 2.0
        k = R / self.range
        size = max(8.0, 0.0105 * S)
        arm = max(3.0, S / 380.0)
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(size)
        placed = []
        for name, x, y, _pop in self._cities:
            if len(placed) >= MAX_CITIES:
                break
            px, py = cx + x * k, cy - y * k
            w = cr.text_extents(name).x_advance
            # label to the right unless it would leave the tube; then to the left
            lx = px + arm * 1.8
            if math.hypot(lx + w - cx, py - cy) > R * 0.97:
                lx = px - arm * 1.8 - w
            box = (min(lx, px - arm) - 4, py - size * 1.1, max(lx + w, px + arm) + 4,
                   py + size * 0.6)
            if any(box[0] < q[2] and box[2] > q[0] and box[1] < q[3] and box[3] > q[1]
                   for q in placed):
                continue
            placed.append(box)
            cr.set_line_width(max(1.0, S / 1000.0))
            cr.move_to(px - arm, py)
            cr.line_to(px + arm, py)
            cr.move_to(px, py - arm)
            cr.line_to(px, py + arm)
            cr.set_source_rgba(*self.base, 0.70)
            cr.stroke()
            draw_text(cr, name, lx, py + size * 0.36, size, self.base, 0.56, glow=False)

    def _build_base(self):
        if self._lines is None:
            self._project_map()
        S, R, base = self.S, self.R, self.base
        cx = cy = S / 2.0
        disp = self.cfg["display"]
        r_ring = 0.462 * S          # outer edge of the bearing ring
        r_lip = r_ring + 0.006 * S
        r_out = 0.497 * S           # outer edge of the bezel

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, S, S)
        cr = cairo.Context(surf)
        cr.set_source_rgb(0, 0, 0)
        cr.paint()

        # gunmetal bezel, lit from the top left, with a recessed inner lip
        g = cairo.LinearGradient(cx - r_out * 0.7, cy - r_out * 0.7,
                                 cx + r_out * 0.7, cy + r_out * 0.7)
        g.add_color_stop_rgb(0.0, 0.215, 0.225, 0.225)
        g.add_color_stop_rgb(0.5, 0.085, 0.090, 0.090)
        g.add_color_stop_rgb(1.0, 0.030, 0.032, 0.032)
        cr.arc(cx, cy, r_out, 0, TAU)
        cr.set_source(g)
        cr.fill()
        g = cairo.LinearGradient(cx - r_lip * 0.7, cy - r_lip * 0.7,
                                 cx + r_lip * 0.7, cy + r_lip * 0.7)
        g.add_color_stop_rgb(0.0, 0.020, 0.022, 0.022)
        g.add_color_stop_rgb(1.0, 0.170, 0.180, 0.180)
        cr.arc(cx, cy, r_lip, 0, TAU)
        cr.set_source(g)
        cr.fill()
        r_screw = (r_lip + r_out) / 2.0
        for i in range(8):
            a = TAU * (i + 0.5) / 8.0
            x, y = cx + r_screw * math.cos(a), cy + r_screw * math.sin(a)
            rs = 0.0078 * S
            cr.arc(x, y, rs, 0, TAU)
            cr.set_source_rgb(0.035, 0.037, 0.037)
            cr.fill_preserve()
            cr.set_line_width(max(1.0, S / 1200.0))
            cr.set_source_rgb(0.26, 0.27, 0.27)
            cr.stroke()
            t = a * 2.3 + 0.6
            cr.move_to(x - rs * 0.75 * math.cos(t), y - rs * 0.75 * math.sin(t))
            cr.line_to(x + rs * 0.75 * math.cos(t), y + rs * 0.75 * math.sin(t))
            cr.set_source_rgb(0.0, 0.0, 0.0)
            cr.set_line_width(max(1.2, S / 800.0))
            cr.stroke()

        # bearing ring: engraved ticks every 2 degrees, figures every 30
        cr.arc(cx, cy, r_ring, 0, TAU)
        cr.set_source_rgb(0.010, 0.013, 0.012)
        cr.fill()
        cr.set_line_cap(cairo.LINE_CAP_BUTT)
        for d in range(0, 360, 2):
            b = math.radians(d)
            major, medium = d % 30 == 0, d % 10 == 0
            length = (0.020 if major else 0.013 if medium else 0.0065) * S
            alpha = 0.85 if major else 0.62 if medium else 0.36
            r0 = R + 0.006 * S
            sx, sy = math.sin(b), -math.cos(b)
            cr.move_to(cx + r0 * sx, cy + r0 * sy)
            cr.line_to(cx + (r0 + length) * sx, cy + (r0 + length) * sy)
            cr.set_line_width(max(1.0, S / 900.0) * (1.7 if major else 1.0))
            cr.set_source_rgba(*base, alpha)
            cr.stroke()
        for d in range(0, 360, 30):
            b = math.radians(d)
            r = R + 0.0405 * S
            _centred(cr, f"{d:03d}", cx + r * math.sin(b), cy - r * math.cos(b),
                     0.0168 * S, base, 0.85)

        # the tube face
        g = cairo.RadialGradient(cx, cy, 0, cx, cy, R)
        g.add_color_stop_rgb(0.0, *[c * 0.075 for c in base])
        g.add_color_stop_rgb(0.7, *[c * 0.048 for c in base])
        g.add_color_stop_rgb(1.0, *[c * 0.016 for c in base])
        cr.arc(cx, cy, R, 0, TAU)
        cr.set_source(g)
        cr.fill()

        cr.save()
        cr.arc(cx, cy, R, 0, TAU)
        cr.clip()
        self._draw_graticule(cr, 1.0)
        if disp["show_map"]:
            self._draw_map(cr, 1.0)
        self._draw_ring_labels(cr)
        if disp["show_cities"]:
            self._draw_cities(cr)
        # own position
        cr.arc(cx, cy, max(2.0, S / 480.0), 0, TAU)
        cr.set_source_rgba(*self.hot, 0.9)
        cr.fill()
        # darker towards the rim of the tube, and a soft reflection on the glass
        g = cairo.RadialGradient(cx, cy, R * 0.55, cx, cy, R)
        g.add_color_stop_rgba(0.0, 0, 0, 0, 0.0)
        g.add_color_stop_rgba(1.0, 0, 0, 0, 0.42)
        cr.set_source(g)
        cr.paint()
        g = cairo.RadialGradient(cx - R * 0.36, cy - R * 0.42, 0,
                                 cx - R * 0.36, cy - R * 0.42, R * 0.62)
        g.add_color_stop_rgba(0.0, 1, 1, 1, 0.040)
        g.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
        cr.set_source(g)
        cr.paint()
        cr.restore()
        cr.arc(cx, cy, R, 0, TAU)
        cr.set_line_width(max(1.5, S / 600.0))
        cr.set_source_rgba(*base, 0.50)
        cr.stroke()
        self._base = surf

        # what the passing beam lights up besides the echoes
        over = cairo.ImageSurface(cairo.FORMAT_ARGB32, S, S)
        cr = cairo.Context(over)
        cr.arc(cx, cy, R, 0, TAU)
        cr.clip()
        self._draw_graticule(cr, 0.9)
        if disp["show_map"]:
            self._draw_map(cr, 1.5)
        self._overlay = over

    def _compose(self):
        """Rebuild `static` and `lit` from the base art and the current echoes."""
        S, R = self.S, self.R
        cx = cy = S / 2.0
        static = cairo.ImageSurface(cairo.FORMAT_ARGB32, S, S)
        cr = cairo.Context(static)
        cr.set_source_surface(self._base, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if self._echo is not None and self.floor > 0:
            cr.arc(cx, cy, R, 0, TAU)
            cr.clip()
            cr.set_source_surface(self._echo, cx - R, cy - R)
            cr.paint_with_alpha(self.floor)
        self._static = static

        lit = cairo.ImageSurface(cairo.FORMAT_ARGB32, S, S)
        cr = cairo.Context(lit)
        cr.arc(cx, cy, R, 0, TAU)
        cr.clip()
        g = cairo.RadialGradient(cx, cy, 0, cx, cy, R)
        g.add_color_stop_rgba(0.0, *self.base, HAZE)
        g.add_color_stop_rgba(1.0, *self.base, HAZE * 0.6)
        cr.set_source(g)
        cr.paint()
        cr.set_source_surface(self._overlay, 0, 0)
        cr.paint()
        if self._echo is not None:
            cr.set_source_surface(self._echo, cx - R, cy - R)
            cr.paint()
        self._lit = lit
        self.serial += 1

    # ---------------------------------------------------------------- data

    def set_echo(self, img, frame):
        """Install a new echo image (from data.echo_image). False if it was
        built for a different size and must be rebuilt."""
        if img is None or img.shape[0] != self.n or self.S == 0:
            return False
        arr = np.ascontiguousarray(img)
        self._echo_arr = arr  # cairo borrows this memory; keep it alive
        self._echo = cairo.ImageSurface.create_for_data(
            memoryview(arr), cairo.FORMAT_ARGB32, self.n, self.n, self.n * 4)
        self.frame = frame
        self.version += 1
        self._compose()
        return True

    def set_conditions(self, cond):
        self.cond = cond
        self.version += 1

    def set_link_error(self, flag):
        if flag != self.link_error:
            self.link_error = flag
            self.version += 1

    # ----------------------------------------------------------- animation

    def angle_at(self, t):
        """Beam bearing (radians clockwise from north) at time t seconds."""
        return TAU * ((t / self.sweep) % 1.0)

    def advance(self, angle, dt_s):
        """Move the beam to `angle`, updating the afterglow buffer.

        Returns True when the whole tube was dimmed a step (so everything
        changed), False when only the wedge just swept changed."""
        if self._phosphor is None:
            return False
        S, R = self.S, self.R
        cx = cy = S / 2.0
        cr = cairo.Context(self._phosphor)
        faded = False
        self._fade_acc += max(0.0, min(dt_s, 1.0))
        if self._fade_acc >= FADE_STEP:
            cr.set_operator(cairo.OPERATOR_DEST_OUT)
            cr.set_source_rgba(0, 0, 0, 1.0 - 0.5 ** (self._fade_acc / self.halflife))
            cr.rectangle(cx - R - 2, cy - R - 2, 2 * R + 4, 2 * R + 4)
            cr.fill()
            self._fade_acc = 0.0
            faded = True
        last = self._last_angle
        self._last_angle = angle
        if last is None:
            return faded
        swept = (angle - last) % TAU
        if swept <= 0.0:
            return faded
        swept = min(swept, 1.3)  # after a stall, don't paint a giant wedge
        a1 = angle - math.pi / 2.0
        a0 = a1 - swept - 0.004
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.move_to(cx, cy)
        cr.arc(cx, cy, R + 2, a0, a1)
        cr.close_path()
        cr.clip()
        cr.set_source_surface(self._lit, 0, 0)
        cr.paint()
        return faded

    def warm_up(self, t_end, fps=60.0):
        """Run the sweep as if it had been turning for a while (snapshots)."""
        t = max(0.0, t_end - 1.6 * self.sweep)
        step = 1.0 / fps
        self._last_angle = None
        while t < t_end:
            self.advance(self.angle_at(t), step)
            t += step
        self.advance(self.angle_at(t_end), step)

    def draw_face(self, cr):
        """Paint the tube without the beam into the square (0,0)-(S,S)."""
        if self._static is None:
            return
        cr.save()
        cr.rectangle(0, 0, self.S, self.S)
        cr.clip()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_surface(self._static, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_source_surface(self._phosphor, 0, 0)
        cr.paint()
        cr.restore()

    def draw_beam(self, cr, angle):
        """The beam: a short bright trailing glow and the trace itself."""
        S, R = self.S, self.R
        cx = cy = S / 2.0
        cr.save()
        a = angle - math.pi / 2.0
        for width, alpha in ((0.130, 0.050), (0.055, 0.075), (0.020, 0.110)):
            cr.move_to(cx, cy)
            cr.arc(cx, cy, R, a - width, a)
            cr.close_path()
            cr.set_source_rgba(*self.base, alpha)
            cr.fill()
        ex, ey = cx + R * math.cos(a), cy + R * math.sin(a)
        cr.set_line_cap(cairo.LINE_CAP_BUTT)
        cr.move_to(cx, cy)
        cr.line_to(ex, ey)
        cr.set_line_width(max(3.0, S / 300.0))
        cr.set_source_rgba(*self.base, 0.22)
        cr.stroke()
        cr.move_to(cx, cy)
        cr.line_to(ex, ey)
        cr.set_line_width(max(1.3, S / 820.0))
        cr.set_source_rgba(*self.hot, 0.92)
        cr.stroke()
        cr.arc(cx, cy, max(2.5, S / 400.0), 0, TAU)
        cr.set_source_rgba(*self.hot, 1.0)
        cr.fill()
        cr.restore()

    def draw(self, cr, angle):
        """Paint the complete scope into the square (0,0)-(S,S) of `cr`."""
        self.draw_face(cr)
        self.draw_beam(cr, angle)

    BEAM_TRAIL = 0.16   # radians behind the beam that draw_beam() touches

    def sector_bbox(self, a_from, a_to, pad=8):
        """Pixel box (x, y, w, h) around the sector between two bearings,
        going clockwise from a_from to a_to."""
        S = self.S
        span = (a_to - a_from) % TAU
        if span > TAU * 0.8:
            return 0, 0, S, S
        cx = cy = S / 2.0
        r = self.R + 2
        xs, ys = [cx], [cy]
        steps = int(span / 0.1) + 2
        for i in range(steps + 1):
            b = a_from + span * i / steps
            xs.append(cx + r * math.sin(b))
            ys.append(cy - r * math.cos(b))
        x0 = max(0, int(min(xs)) - pad)
        y0 = max(0, int(min(ys)) - pad)
        x1 = min(S, int(max(xs)) + pad + 1)
        y1 = min(S, int(max(ys)) + pad + 1)
        return x0, y0, max(1, x1 - x0), max(1, y1 - y0)

    # -------------------------------------------------------------- panels

    def station_name(self):
        if self.name:
            return self.name
        if self.cond and self.cond.get("site"):
            return self.cond["site"].upper()
        return "—"

    def link_state(self, now=None):
        """(label, colour) describing how fresh the picture is."""
        now = now or time.time()
        if self.frame is None:
            return ("NO LINK", self.warn) if self.link_error else ("ACQUIRING", self.base)
        if self.data_age_min(now) > 25:
            return ("STALE", self.warn)
        if self.link_error:
            return ("HOLDING LAST SCAN", self.warn)
        return ("LIVE", self.base)

    def data_age_min(self, now=None):
        now = now or time.time()
        if self.frame is None:
            return 0.0
        t = self.frame.time.timestamp() if self.frame.time else self.frame.fetched
        return max(0.0, (now - t) / 60.0)

    def kind(self):
        if self.frame is not None:
            return self.frame.kind
        return data.choose_kind(self.cfg["radar"]["precip"], self.cond)

    def left_rows(self, now=None):
        now = now or time.time()
        local = dt.datetime.fromtimestamp(now).astimezone()
        utc = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        step = ring_step(self.range)
        product = "SNOWFALL RATE" if self.kind() == "snow" else "RAINFALL RATE"
        if self.cfg["radar"]["precip"] == "auto":
            product += " (AUTO)"
        pos = (f"{abs(self.lat):05.2f}°{'N' if self.lat >= 0 else 'S'} "
               f"{abs(self.lon):06.2f}°{'E' if self.lon >= 0 else 'W'}")
        scan = self.frame.time.strftime("%H:%MZ") if self.frame and self.frame.time else "--:--Z"
        age = f"{self.data_age_min(now):.0f} MIN" if self.frame else "---"
        link, link_colour = self.link_state(now)
        return [
            ("title", "WEATHER SURVEILLANCE RADAR"),
            ("sub", "PLAN POSITION INDICATOR"),
            ("rule",),
            ("kv", "STATION", self.station_name()),
            ("kv", "POSITION", pos),
            ("kv", "RANGE", f"{self.range:g} KM"),
            ("kv", "RINGS", f"EVERY {step:g} KM"),
            ("kv", "PRODUCT", product),
            ("rule",),
            ("cap", "LOCAL TIME " + (local.tzname() or "")),
            ("big", local.strftime("%H:%M:%S")),
            ("kv", "DATE", local.strftime("%a %d %b %Y").upper()),
            ("kv", "ZULU", utc.strftime("%H:%M:%SZ")),
            ("rule",),
            ("kv", "SCAN TIME", scan),
            ("kv", "SCAN AGE", age),
            ("kv", "LINK", link, link_colour),
            ("kv", "ANTENNA", f"{60.0 / self.sweep:.0f} RPM"),
            ("gap", 26),
            ("note", "RADAR AND OBSERVATIONS: ENVIRONMENT AND"),
            ("note", "CLIMATE CHANGE CANADA · MAP: NATURAL EARTH"),
        ]

    def right_rows(self, now=None):
        c = self.cond or {}

        def temp(v):
            return "---" if v is None else f"{v:+.1f}°C"

        station = (c.get("station") or c.get("site") or "NO OBSERVATION").upper()
        if c.get("obs_time"):
            station += c["obs_time"].strftime(" · %H:%MZ")
        speed, wdir = c.get("wind_speed"), (c.get("wind_dir") or "").upper()
        if isinstance(speed, (int, float)):
            wind = f"{wdir} {speed:.0f} KM/H".strip()
            if c.get("wind_gust"):
                wind += f" G{c['wind_gust']:.0f}"
            if c.get("wind_bearing") is not None and speed:
                wind += f" · {c['wind_bearing']:03.0f}°"
        elif speed:
            wind = str(speed).upper()
        else:
            wind = "---"
        pressure = "---"
        if c.get("pressure") is not None:
            pressure = f"{c['pressure']:.1f} KPA {c.get('tendency', '').upper()}".strip()
        rows = [
            ("title", "SURFACE OBSERVATION"),
            ("sub", station),
            ("rule",),
            ("cap", "AIR TEMPERATURE"),
            ("big", temp(c.get("temp"))),
            ("kv", "SKY", (c.get("condition") or "---").upper()),
            ("kv", "WIND", wind),
            ("kv", "PRESSURE", pressure),
            ("kv", "HUMIDITY", "---" if c.get("humidity") is None else f"{c['humidity']:.0f}%"),
            ("kv", "DEW POINT", temp(c.get("dewpoint"))),
        ]
        if c.get("wind_chill") is not None:
            rows.append(("kv", "WIND CHILL", f"{c['wind_chill']:+.0f}"))
        if c.get("humidex") is not None:
            rows.append(("kv", "HUMIDEX", f"{c['humidex']:.0f}"))

        st = self.frame.stats if self.frame else {}
        rows += [("rule",), ("title2", "SCOPE CONTACTS")]
        if not self.frame:
            rows.append(("kv", "STATUS", "AWAITING FIRST SCAN"))
        else:
            rows.append(("kv", "COVERAGE", f"{st.get('coverage', 0) * 100:.1f}% OF SCOPE"))
            if st.get("nearest"):
                brg, rng = st["nearest"]
                rows.append(("kv", "NEAREST", f"{brg:03.0f}° · {rng:.0f} KM"))
            else:
                rows.append(("kv", "NEAREST", "NO ECHOES"))
            if st.get("strongest"):
                _lvl, label, brg, rng = st["strongest"]
                rows.append(("kv", "STRONGEST", f"{label}+ · {brg:03.0f}° · {rng:.0f} KM"))
            else:
                rows.append(("kv", "STRONGEST", "---"))
            rows.append(("kv", "OVERHEAD", "PRECIPITATION" if st.get("overhead") else "CLEAR"))
        rows += [("rule",),
                 ("cap", "ECHO INTENSITY · " + data.RATES[self.kind()][1]),
                 ("legend",),
                 ("rule",),
                 ("title2", "WARNINGS")]
        warnings = c.get("warnings") or []
        if warnings:
            for w in warnings[:4]:
                rows.append(("line", w, self.warn))
            if len(warnings) > 4:
                rows.append(("line", f"+ {len(warnings) - 4} MORE", self.warn))
        else:
            rows.append(("line", "NONE IN EFFECT", None))
        return rows

    ROW_H = {"title": 46, "title2": 42, "sub": 28, "rule": 30, "kv": 36, "big": 126,
             "cap": 30, "legend": 70, "note": 24, "line": 34}

    def draw_panel(self, cr, w, h, rows, unit=None):
        """Lay out `rows` as a centred column in a w x h area."""
        u = unit or h / 1440.0
        bw = min(w - 90.0 * u, 640.0 * u)
        if bw < 380.0 * u:
            return False
        x0 = (w - bw) / 2.0

        def height(row):
            return (row[1] if row[0] == "gap" else self.ROW_H[row[0]]) * u

        y = max(24.0 * u, (h - sum(height(r) for r in rows)) / 2.0)
        base = self.base
        for row in rows:
            kind, rh = row[0], height(row)
            if kind == "title":
                draw_text(cr, row[1], x0, y + rh * 0.72, 28 * u, base, 1.0, bold=True, max_w=bw)
            elif kind == "title2":
                draw_text(cr, row[1], x0, y + rh * 0.70, 21 * u, base, 0.92, bold=True,
                          max_w=bw)
            elif kind == "sub":
                draw_text(cr, row[1], x0, y + rh * 0.62, 16 * u, base, 0.62, max_w=bw,
                          glow=False)
            elif kind == "cap":
                draw_text(cr, row[1], x0, y + rh * 0.74, 15 * u, base, 0.52, glow=False)
            elif kind == "note":
                draw_text(cr, row[1], x0, y + rh * 0.72, 13.5 * u, base, 0.40, max_w=bw,
                          glow=False)
            elif kind == "line":
                colour = row[2] or base
                draw_text(cr, row[1], x0, y + rh * 0.70, 19 * u, colour,
                          1.0 if row[2] else 0.55, max_w=bw, glow=bool(row[2]))
            elif kind == "rule":
                cr.move_to(x0, y + rh * 0.5)
                cr.line_to(x0 + bw, y + rh * 0.5)
                cr.set_line_width(max(1.0, u))
                cr.set_source_rgba(*base, 0.26)
                cr.stroke()
            elif kind == "kv":
                colour = row[3] if len(row) > 3 and row[3] else base
                draw_text(cr, row[1], x0, y + rh * 0.70, 17.5 * u, base, 0.50, glow=False)
                draw_text(cr, row[2], x0 + bw * 0.31, y + rh * 0.70, 19.5 * u, colour, 0.96,
                          max_w=bw * 0.69)
            elif kind == "big":
                draw_text(cr, row[1], x0, y + rh * 0.84, 110 * u, base, 1.0, bold=True,
                          max_w=bw, min_scale=0.25)
            elif kind == "legend":
                self._draw_legend(cr, x0, y, bw, u)
            y += rh
        return True

    def _draw_legend(self, cr, x0, y, bw, u):
        rates, _unit = data.RATES[self.kind()]
        seg = bw / 14.0
        top, bar_h = y + 6 * u, 20 * u
        for i in range(14):
            lv = i + 1
            b = float(data.level_brightness(lv))
            heat = float(data.level_heat(lv))
            colour = [self.base[j] * (1 - heat) + self.hot[j] * heat for j in range(3)]
            cr.rectangle(x0 + i * seg, top, seg - max(1.0, 2 * u), bar_h)
            cr.set_source_rgba(*colour, b)
            cr.fill()
        for i in (0, 2, 4, 6, 8, 10, 12):
            draw_text(cr, f"{rates[i]:g}", x0 + i * seg, top + bar_h + 22 * u, 14 * u,
                      self.base, 0.55, glow=False)

    def draw_corner_labels(self, cr, now=None):
        """Minimal readouts in the corners of the scope square, used when the
        screen is too narrow for the side panels."""
        now = now or time.time()
        S = self.S
        size = max(9.0, 0.0155 * S)
        m = 0.022 * S
        local = dt.datetime.fromtimestamp(now).astimezone()
        scan = self.frame.time.strftime("%H:%MZ") if self.frame and self.frame.time else "--:--Z"
        link, colour = self.link_state(now)
        c = self.cond or {}
        draw_text(cr, self.station_name(), m, m + size, size, self.base, 0.9, bold=True,
                  max_w=0.22 * S)
        draw_text(cr, local.strftime("%H:%M:%S"), m, m + size * 2.5, size, self.base, 0.7)
        draw_text(cr, "SCAN " + scan, S - m, m + size, size, self.base, 0.9, align="r")
        draw_text(cr, link, S - m, m + size * 2.5, size, colour, 0.8, align="r")
        if c.get("temp") is not None:
            draw_text(cr, f"{c['temp']:+.1f}°C", m, S - m - size * 1.5, size, self.base, 0.9,
                      bold=True)
            draw_text(cr, (c.get("condition") or "").upper(), m, S - m, size, self.base, 0.7,
                      max_w=0.22 * S)
        draw_text(cr, f"{self.range:g} KM", S - m, S - m - size * 1.5, size, self.base, 0.9,
                  align="r")
        draw_text(cr, "ECCC DATA", S - m, S - m, size, self.base, 0.5, align="r", glow=False)


def render_still(scope, width, height, t=None, now=None):
    """Render one complete frame (panels + scope) to a new image surface."""
    t = scope.sweep * 0.16 if t is None else t
    scope.resize(min(width, height))
    scope.warm_up(t + 4 * scope.sweep)
    return compose_frame(scope, width, height, scope.angle_at(t + 4 * scope.sweep), now)


def compose_frame(scope, width, height, angle, now=None):
    """Draw the scope as it stands, beam at `angle`, plus panels or labels."""
    side = min(width, height)
    scope.resize(side)
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    cr = cairo.Context(surf)
    cr.set_source_rgb(0, 0, 0)
    cr.paint()
    x0, y0 = (width - side) // 2, (height - side) // 2
    cr.save()
    cr.translate(x0, y0)
    scope.draw(cr, angle)
    cr.restore()
    panels = False
    if scope.cfg["display"]["show_panels"] and x0 > 0:
        unit = side / 1440.0
        cr.save()
        panels = scope.draw_panel(cr, x0, height, scope.left_rows(now), unit)
        cr.restore()
        cr.save()
        cr.translate(x0 + side, 0)
        scope.draw_panel(cr, x0, height, scope.right_rows(now), unit)
        cr.restore()
    if not panels:
        cr.save()
        cr.translate(x0, y0)
        scope.draw_corner_labels(cr, now)
        cr.restore()
    return surf
