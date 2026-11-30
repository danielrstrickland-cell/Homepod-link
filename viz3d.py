"""HomePod Link - 3D visualizer.

Runs in its own process (so it can never disturb the audio stream) and renders
with the GPU through OpenGL 3.3: instanced glossy bars with lighting and glow,
floor reflections, fog, HDR bloom, beat-reactive camera and sparks.

The main app writes the live spectrum into shared memory; this process only reads.

Shared memory layout (float32):
  [0] sequence counter     [1] beat/bass energy (unused, computed here)
  [2] palette index        [3] paused (1 = pause, e.g. while a sim runs)
  [4] mode (0 waterfall, 1 bars, 2 ring, 3 highway)   [5] quit flag
  [6] quality level (0 Low, 1 Medium, 2 High, 3 Ultra)
  [8:16] customisation (CUSTOM_KEYS)
  [16:16+BANDS] band levels 0..1
  [1]  MilkDrop theme bitmask (bit 11 = favourites only)
  [7]  PCM write counter (frames, mod WRAP); PCM ring follows the bands
"""

import math
import time

import numpy as np

BANDS = 64
HDR = 16  # header floats; bands start here
RING = 8192  # stereo PCM frames kept for MilkDrop (raw audio, speaker-synced)
PCM_OFF = HDR + BANDS
SHM_FLOATS = HDR + BANDS + RING * 2
WRAP = 1 << 20  # PCM write counter wraps here (exact in float32)
# per-mode customisation, written by the app into slots 8..15
CUSTOM_KEYS = ["sens", "height", "speed", "glow", "beat", "width", "spin", "reflect"]
CUSTOM_DEFAULT = {"sens": 1.0, "height": 1.0, "speed": 1.0, "glow": 1.0, "beat": 1.0,
                  "width": 1.0, "spin": 1.0, "reflect": 1.0}
HIST = 64  # reference waterfall depth (rows at High)
# rows, MSAA samples, bloom divisors (None = off), max sparks, fps cap (0 = monitor refresh)
QUALITY = {
    0: dict(name="Low", rows=32, samples=0, bloom=None, sparks=800, fps=30),
    1: dict(name="Medium", rows=48, samples=2, bloom=(4, 8), sparks=2000, fps=60),
    2: dict(name="High", rows=64, samples=4, bloom=(2, 4), sparks=3500, fps=0),
    3: dict(name="Ultra", rows=128, samples=8, bloom=(1, 2), sparks=8000, fps=0),
}

PALETTES = [
    # Theme (Apple blue -> purple), Rainbow, Sunset, Ocean, Neon, Mono
    ["#0A84FF", "#5E5CE6", "#BF5AF2", "#FF375F"],
    ["#E40303", "#FF8C00", "#FFED00", "#008026", "#004DFF", "#750787"],
    ["#FF5F6D", "#FF8A5B", "#FFC371", "#F857A6", "#B24592"],
    ["#00E5FF", "#00A8FF", "#005BEA", "#3A0CA3"],
    ["#39FF14", "#00FFF0", "#FF00E6", "#FFE600"],
    ["#C7C7CC", "#8E8E93", "#E5E5EA"],
    ["#00F0FF", "#7B2FFF", "#FF00C8", "#FF2E63"],   # Nightclub
    ["#FFD60A", "#FF8C00", "#FF3B00", "#D00000"],   # Turbo
    ["#00F5FF", "#00A2FF", "#4D4DFF", "#B400FF"],   # Hyperdrive
    ["#39FF14", "#00FF9C", "#00E0FF", "#0A6CFF"],   # Street Tuner
]
PALETTE_NAMES = ["Theme", "Rainbow", "Sunset", "Ocean", "Neon", "Mono", "Nightclub", "Turbo", "Hyperdrive", "Street Tuner"]
TUNER = PALETTE_NAMES.index("Street Tuner")
MODE_NAMES = ["3D Waterfall", "3D Bars", "3D Ring", "Neon Highway", "Mandelbrot Zoom", "Liquid (MilkDrop-style)",
              "MilkDrop"]
MILKDROP = 6
# projectM mesh detail and frame-rate per quality level
MD_MESH = {0: (32, 24, 30), 1: (48, 36, 60), 2: (64, 48, 60), 3: (128, 96, 144)}
MODE_VIEWS = {0: (0.0, 0.5, 21.0), 1: (-0.35, 0.32, 13.0), 2: (-0.4, 0.45, 14.0), 3: (0.0, 0.10, 14.0),
              4: (0.0, 0.5, 21.0), 5: (0.0, 0.5, 21.0), 6: (0.0, 0.5, 21.0)}
FRACTAL_RES = {0: 0.5, 1: 0.75, 2: 1.0, 3: 1.0}       # render scale per quality level
FRACTAL_ITERS = {0: 300, 1: 700, 2: 1400, 3: 3000}    # iteration cap per quality level


def _hex(c):
    c = c.lstrip("#")
    return [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]


def palette_array(idx):
    cols = [_hex(c) for c in PALETTES[int(idx) % len(PALETTES)]]
    while len(cols) < 8:
        cols.append(cols[-1])
    return np.array(cols[:8], dtype="f4"), len(PALETTES[int(idx) % len(PALETTES)])


# ----------------------------------------------------------------- shaders --

COMMON_PAL = """
uniform vec3 palette[8];
uniform int pal_n;
vec3 pal(float t) {
    t = clamp(t, 0.0, 0.9999) * float(pal_n - 1);
    int i = int(floor(t));
    return mix(palette[i], palette[min(i + 1, pal_n - 1)], fract(t));
}
"""

BAR_VS = """
#version 330
in vec3 in_pos;
in vec3 in_norm;
in vec4 in_inst;   // x, z, height, band 0..1
in float in_age;   // 0 = newest row, 1 = oldest
uniform mat4 mvp;
uniform float bar_w;
uniform float bar_d;
uniform float mirror;   // 1 normal, -1 reflection
out vec3 v_world;
out vec3 v_norm;
out float v_h;
out float v_band;
out float v_age;
out float v_local_y;
void main() {
    float h = max(in_inst.z, 0.02);
    vec3 p = vec3(in_inst.x + in_pos.x * bar_w, in_pos.y * h, in_inst.y + in_pos.z * bar_d);
    p.y *= mirror;
    v_world = p;
    v_norm = vec3(in_norm.x, in_norm.y * mirror, in_norm.z);
    v_h = in_inst.z;
    v_band = in_inst.w;
    v_age = in_age;
    v_local_y = in_pos.y;
    gl_Position = mvp * vec4(p, 1.0);
}
"""

BAR_FS = """
#version 330
""" + COMMON_PAL + """
in vec3 v_world;
in vec3 v_norm;
in float v_h;
in float v_band;
in float v_age;
in float v_local_y;
uniform vec3 cam_pos;
uniform float mirror;
uniform float beat;
uniform float dim;
uniform float fog_far;
out vec4 frag;
void main() {
    vec3 n = normalize(v_norm);
    vec3 base = pal(v_band);
    vec3 L1 = normalize(vec3(0.4, 1.0, 0.6));
    vec3 L2 = normalize(vec3(-0.7, 0.4, -0.3));
    vec3 V = normalize(cam_pos - v_world);
    float diff = max(dot(n, L1), 0.0) * 0.75 + max(dot(n, L2), 0.0) * 0.25;
    vec3 H = normalize(L1 + V);
    float spec = pow(max(dot(n, H), 0.0), 48.0) * 0.9;
    float rim = pow(1.0 - max(dot(n, V), 0.0), 3.0) * 0.6;
    // glow: brighter toward the top of tall bars
    float hn = clamp(v_h / 4.5, 0.0, 1.0);                       // 0..1 bar height
    float glow = pow(v_local_y, 2.0) * (0.05 + 0.9 * hn * hn) * (1.0 + beat * 0.6);
    float is_top = step(0.98, v_local_y);
    vec3 side = base * (0.02 + diff * 0.16) + base * glow * 1.4 + vec3(spec) * 0.25 + base * rim * 0.35;
    vec3 topc = base * (0.18 + 1.0 * hn) * (1.0 + beat * 0.5);
    vec3 col = mix(side, topc, is_top);
    col += mix(base, vec3(1.0), 0.35) * is_top * smoothstep(0.75, 1.0, hn) * 1.4;   // white-hot peaks only
    float age_fade = 1.0 - v_age;
    col *= mix(0.03, 1.0, pow(age_fade, 1.6));
    float dist = length(cam_pos - v_world);
    float fog = clamp((dist - fog_far * 0.25) / (fog_far * 0.55), 0.0, 1.0);
    col = mix(col, vec3(0.008, 0.01, 0.03), fog);
    float a = 1.0;
    if (mirror < 0.0) {           // reflection: faded with depth below the floor
        col *= 0.32 * exp(v_world.y * 0.9);
    }
    frag = vec4(col * dim, a);
}
"""

FLOOR_VS = """
#version 330
in vec2 in_pos;
uniform mat4 mvp;
uniform float size;
out vec3 v_world;
void main() {
    v_world = vec3(in_pos.x * size, 0.0, in_pos.y * size);
    gl_Position = mvp * vec4(v_world, 1.0);
}
"""

FLOOR_FS = """
#version 330
""" + COMMON_PAL + """
in vec3 v_world;
uniform vec3 cam_pos;
uniform float beat;
uniform float time;
uniform float dim;
uniform float fog_far;
uniform float road;
uniform float road_off;
out vec4 frag;
void main() {
    // glossy dark floor: translucent so reflections show through, with a fine grid
    vec2 g = abs(fract(v_world.xz * 0.5) - 0.5) / fwidth(v_world.xz * 0.5);
    float line = 1.0 - min(min(g.x, g.y), 1.0);
    float dist = length(cam_pos - v_world);
    float fade = 1.0 - clamp((dist - fog_far * 0.25) / (fog_far * 0.75), 0.0, 1.0);
    vec3 grid = pal(0.5 + 0.5 * sin(v_world.x * 0.05 + time * 0.2)) * line * (0.10 + beat * 0.35) * fade;
    float sheen = pow(fade, 3.0) * 0.05;
    vec3 col = grid + vec3(0.02, 0.025, 0.05) * sheen;
    if (road > 0.5) {
        float ax = abs(v_world.x);
        float zz = v_world.z - road_off;
        float onroad = 1.0 - smoothstep(2.9, 3.0, ax);
        col = mix(col, vec3(0.006, 0.006, 0.012), onroad * 0.9);                 // asphalt
        float dash = step(0.5, fract(zz / 3.0)) * (1.0 - smoothstep(0.06, 0.1, ax));
        float edge = 1.0 - smoothstep(0.04, 0.1, abs(ax - 2.85));
        col += pal(0.15) * dash * 2.2 * fade + pal(0.85) * edge * (1.6 + beat * 2.0) * fade;
    }
    frag = vec4(col * dim, 0.80);
}
"""

SPARK_VS = """
#version 330
in vec3 in_pos;
in vec3 in_col;
in float in_life;
uniform mat4 mvp;
uniform float px;
out vec3 v_col;
out float v_life;
void main() {
    gl_Position = mvp * vec4(in_pos, 1.0);
    gl_PointSize = px * (0.6 + in_life) / max(gl_Position.w, 0.1);
    v_col = in_col;
    v_life = in_life;
}
"""

SPARK_FS = """
#version 330
in vec3 v_col;
in float v_life;
uniform float dim;
out vec4 frag;
void main() {
    vec2 d = gl_PointCoord - 0.5;
    float r = dot(d, d) * 4.0;
    float a = exp(-r * 3.0) * v_life;
    frag = vec4((v_col * 2.5 + vec3(0.6)) * a * dim, 1.0);
}
"""

QUAD_VS = """
#version 330
in vec2 in_pos;
out vec2 uv;
void main() { uv = in_pos * 0.5 + 0.5; gl_Position = vec4(in_pos, 0.0, 1.0); }
"""

BG_FS = """
#version 330
""" + COMMON_PAL + """
in vec2 uv;
uniform float beat;
uniform float dim;
out vec4 frag;
void main() {
    vec3 top = vec3(0.004, 0.006, 0.02);
    vec3 horizon = mix(vec3(0.02, 0.025, 0.07), pal(0.4) * 0.10, 0.6) * (1.0 + beat * 0.6);
    float t = smoothstep(0.25, 0.75, uv.y);
    vec3 c = mix(horizon, top, t);
    frag = vec4(c * dim, 1.0);
}
"""

BRIGHT_FS = """
#version 330
in vec2 uv;
uniform sampler2D tex;
out vec4 frag;
void main() {
    vec3 c = texture(tex, uv).rgb;
    float l = max(max(c.r, c.g), c.b);
    frag = vec4(c * smoothstep(0.9, 2.2, l), 1.0);
}
"""

BLUR_FS = """
#version 330
in vec2 uv;
uniform sampler2D tex;
uniform vec2 dir;
out vec4 frag;
void main() {
    float w[5] = float[](0.227027, 0.1945946, 0.1216216, 0.054054, 0.016216);
    vec3 c = texture(tex, uv).rgb * w[0];
    for (int i = 1; i < 5; i++) {
        c += texture(tex, uv + dir * float(i)).rgb * w[i];
        c += texture(tex, uv - dir * float(i)).rgb * w[i];
    }
    frag = vec4(c, 1.0);
}
"""

COMPOSITE_FS = """
#version 330
in vec2 uv;
uniform sampler2D scene;
uniform sampler2D bloom1;
uniform sampler2D bloom2;
uniform float bloom_amt;
out vec4 frag;
vec3 aces(vec3 x) {
    return clamp((x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0);
}
void main() {
    vec3 c = texture(scene, uv).rgb;
    c += (texture(bloom1, uv).rgb * 0.7 + texture(bloom2, uv).rgb * 0.9) * bloom_amt;
    c = aces(c * 0.95);
    float v = smoothstep(1.15, 0.35, length(uv - 0.5) * 1.4);   // vignette
    c *= mix(0.55, 1.0, v);
    frag = vec4(pow(c, vec3(1.0 / 2.2)), 1.0);
}
"""


FRACTAL_FS_TMPL = """
#version {ver}
""" + COMMON_PAL + """
in vec2 uv;
uniform {T}vec2 center;
uniform {S} scale;          // half-height of the view in fractal units
uniform float aspect;
uniform float rot;
uniform int max_iter;
uniform float hue;
uniform float beat;
uniform float glow;
uniform float dim;
out vec4 frag;
void main() {{
    vec2 p = (uv - 0.5) * 2.0;
    p.x *= aspect;
    float cr = cos(rot), sr = sin(rot);
    p = vec2(p.x * cr - p.y * sr, p.x * sr + p.y * cr);
    {T}vec2 c = center + {T}vec2(p) * scale;
    {T}vec2 z = {T}vec2(0.0);
    {T}vec2 dz = {T}vec2(0.0);    // derivative, for distance-estimated edge glow
    int i;
    {S} r2 = 0.0;
    for (i = 0; i < max_iter; i++) {{
        dz = 2.0 * {T}vec2(z.x * dz.x - z.y * dz.y, z.x * dz.y + z.y * dz.x) + {T}vec2(1.0, 0.0);
        z = {T}vec2(z.x * z.x - z.y * z.y, 2.0 * z.x * z.y) + c;
        r2 = dot(z, z);
        if (r2 > 1e6) break;
    }}
    if (i >= max_iter) {{                 // inside: deep black with a faint pulse
        frag = vec4(pal(hue) * 0.015 * (1.0 + beat) * dim, 1.0);
        return;
    }}
    float zl = float(sqrt(r2));
    float nu = float(i) + 1.0 - log2(log2(zl));          // smooth iteration count
    float t = fract(nu * 0.018 + hue);
    vec3 col = pal(t);
    // distance estimate -> bright neon on the fractal's edges
    float de = float(zl * log(zl) / (length(vec2(dz)) * scale));
    float edge = clamp(1.0 - de * 400.0, 0.0, 1.0);
    float bands = 0.55 + 0.45 * cos(nu * 0.35 + hue * 6.2831);
    col = col * (0.18 + 0.6 * bands) + col * edge * (1.6 + beat * 2.5) * glow;
    frag = vec4(col * dim, 1.0);
}}
"""

def fractal_src(fp64):
    src = FRACTAL_FS_TMPL.replace("{{", "{").replace("}}", "}")
    src = src.replace("{ver}", "400" if fp64 else "330").replace("{T}", "d" if fp64 else "")
    src = src.replace("{S}", "double" if fp64 else "float")
    if not fp64:
        src = src.replace("vec2(p) * scale", "p * scale")
    return src


# Feedback-warp ("MilkDrop-style") shaders: each frame re-draws the previous one
# slightly zoomed, rotated and swirled, fades it a little, then the live spectrum is
# drawn on top. Parameters morph on beats.
WARP_FS = """
#version 330
in vec2 uv;
uniform sampler2D prev;
uniform float zoom;      // <1 zooms in, >1 out
uniform float rot;
uniform float swirl;
uniform float wave;      // liquid wobble amount
uniform float time;
uniform float decay;
uniform float hue_step;
uniform float sym;       // kaleidoscope wedges (0 = off)
uniform float aspect;
out vec4 frag;
vec3 hue_rotate(vec3 c, float a) {
    const mat3 toYIQ = mat3(0.299, 0.596, 0.211, 0.587, -0.274, -0.523, 0.114, -0.322, 0.312);
    const mat3 toRGB = mat3(1.0, 1.0, 1.0, 0.956, -0.272, -1.106, 0.621, -0.647, 1.703);
    vec3 y = toYIQ * c;
    float h = atan(y.z, y.y) + a, ch = length(y.yz);
    return toRGB * vec3(y.x, ch * cos(h), ch * sin(h));
}
void main() {
    vec2 p = (uv - 0.5) * vec2(aspect, 1.0);
    float r = length(p);
    float a = atan(p.y, p.x) + rot + swirl * (0.6 - r);
    if (sym > 0.5) {                      // kaleidoscope: fold the angle into wedges
        float w = 6.28318 / sym;
        a = abs(mod(a, w) - w * 0.5);
    }
    p = vec2(cos(a), sin(a)) * r * zoom;
    p += wave * 0.006 * vec2(sin(p.y * 9.0 + time * 1.1), cos(p.x * 8.0 + time * 1.3));
    vec2 q = p / vec2(aspect, 1.0) + 0.5;
    vec3 c = texture(prev, q).rgb * decay;
    c = hue_rotate(c, hue_step);
    float m = max(max(c.r, c.g), c.b);
    if (m > 1.6) c *= 1.6 / m;            // keep colours saturated instead of piling up to white
    frag = vec4(max(c, 0.0), 1.0);
}
"""

RING_VS = """
#version 330
in vec2 in_pos;
in vec3 in_col;
uniform float px;
out vec3 v_col;
void main() { gl_Position = vec4(in_pos, 0.0, 1.0); gl_PointSize = px; v_col = in_col; }
"""

RING_FS = """
#version 330
in vec3 v_col;
out vec4 frag;
void main() {
    vec2 d = gl_PointCoord - 0.5;
    float a = exp(-dot(d, d) * 14.0);
    frag = vec4(v_col * a, 1.0);
}
"""


# Famous deep-zoom spots: (re, im, deepest log-zoom that stays sharp in doubles)
FRACTAL_TARGETS = [
    (-0.743643887037158704752, 0.131825904205311970493, 29.0),   # Seahorse Valley
    (0.001643721971153, -0.822467633298876, 27.0),                 # spiral arm
    (-1.768573656315270993281, 0.000964296851358280000, 27.0),   # mini-brot on the needle
    (0.250006, 0.0, 11.0),                                         # Elephant Valley edge
    (-0.101096363845622, 0.956286510809140, 24.0),                 # dendrite tip
]

# ------------------------------------------------------------------- math --


def perspective(fov, aspect, near, far):
    f = 1 / math.tan(fov / 2)
    m = np.zeros((4, 4), "f4")
    m[0, 0], m[1, 1] = f / aspect, f
    m[2, 2], m[2, 3] = (far + near) / (near - far), 2 * far * near / (near - far)
    m[3, 2] = -1
    return m


def look_at(eye, target, up=(0, 1, 0)):
    eye, target, up = (np.array(v, "f4") for v in (eye, target, up))
    f = target - eye
    f /= np.linalg.norm(f)
    s = np.cross(f, up)
    s /= np.linalg.norm(s)
    u = np.cross(s, f)
    m = np.identity(4, "f4")
    m[0, :3], m[1, :3], m[2, :3] = s, u, -f
    m[0, 3], m[1, 3], m[2, 3] = -s @ eye, -u @ eye, f @ eye
    return m


def box_mesh():
    """Unit bar: x,z in [-0.5,0.5], y in [0,1]; per-face normals."""
    faces = [
        ((0, 1, 0), [(-.5, 1, -.5), (.5, 1, -.5), (.5, 1, .5), (-.5, 1, .5)]),
        ((0, 0, 1), [(-.5, 0, .5), (.5, 0, .5), (.5, 1, .5), (-.5, 1, .5)]),
        ((0, 0, -1), [(.5, 0, -.5), (-.5, 0, -.5), (-.5, 1, -.5), (.5, 1, -.5)]),
        ((1, 0, 0), [(.5, 0, .5), (.5, 0, -.5), (.5, 1, -.5), (.5, 1, .5)]),
        ((-1, 0, 0), [(-.5, 0, -.5), (-.5, 0, .5), (-.5, 1, .5), (-.5, 1, -.5)]),
    ]
    out = []
    for n, q in faces:
        for i in (0, 1, 2, 0, 2, 3):
            out += list(q[i]) + list(n)
    return np.array(out, "f4")


# --------------------------------------------------------------- renderer --


class Renderer:
    """Draws one frame into a framebuffer. Independent of the window system so it
    can also render offscreen (used for testing)."""

    def __init__(self, ctx, width, height, quality=2):
        self.ctx = ctx
        self.q = QUALITY[int(quality) % 4]
        self.ultra = self.q["name"] == "Ultra"
        self.rows = self.q["rows"]
        self.max_sparks = self.q["sparks"]
        self.mode = 0
        self.palette_idx = 0
        self.levels = np.zeros(BANDS, "f4")
        self.peaks = np.zeros(BANDS, "f4")
        self.hist = np.zeros((self.rows, BANDS), "f4")
        self.scroll = 0.0
        self.beat = 0.0
        self._bass_avg = 0.0
        self._last_beat = 0.0
        self.yaw, self.pitch, self.dist = MODE_VIEWS[0]
        self.yaw_v = 0.0
        self.road_off = 0.0
        self._mode_seen = 0
        self.idle_since = time.monotonic()
        self.t = 0.0
        self.dim = 1.0
        self.sparks = np.zeros((0, 8), "f4")  # pos3, vel3, life, band
        self.cfg = dict(CUSTOM_DEFAULT)
        self._build(width, height)

    # -- GL resources -----------------------------------------------------
    def _build(self, w, h):
        ctx = self.ctx
        self.w, self.h = w, h
        self.bar_prog = ctx.program(vertex_shader=BAR_VS, fragment_shader=BAR_FS)
        self.floor_prog = ctx.program(vertex_shader=FLOOR_VS, fragment_shader=FLOOR_FS)
        self.spark_prog = ctx.program(vertex_shader=SPARK_VS, fragment_shader=SPARK_FS)
        self.bg_prog = ctx.program(vertex_shader=QUAD_VS, fragment_shader=BG_FS)
        self.bright_prog = ctx.program(vertex_shader=QUAD_VS, fragment_shader=BRIGHT_FS)
        self.blur_prog = ctx.program(vertex_shader=QUAD_VS, fragment_shader=BLUR_FS)
        self.comp_prog = ctx.program(vertex_shader=QUAD_VS, fragment_shader=COMPOSITE_FS)
        self.frac_prog32 = ctx.program(vertex_shader=QUAD_VS, fragment_shader=fractal_src(False))
        self.frac_prog64 = None
        if ctx.version_code >= 400:
            try:
                self.frac_prog64 = ctx.program(vertex_shader=QUAD_VS.replace("#version 330", "#version 400"),
                                               fragment_shader=fractal_src(True))
            except Exception:
                self.frac_prog64 = None
        self.fp64 = self.frac_prog64 is not None
        self.frac_prog = self.frac_prog32
        self.frac_depth = 29.0 if self.fp64 else 11.5   # float32 pixelates past ~1e-5
        self.frac_target = 0
        self.frac_zoom = 0.0
        self.frac_hue = 0.0
        self.frac_rot = 0.0
        self.frac_fade = 1.0

        self.box_vbo = ctx.buffer(box_mesh().tobytes())
        self.inst_vbo = ctx.buffer(reserve=128 * BANDS * 5 * 4 + 1024, dynamic=True)
        self.bar_vao = ctx.vertex_array(self.bar_prog, [
            (self.box_vbo, "3f 3f", "in_pos", "in_norm"),
            (self.inst_vbo, "4f 1f/i", "in_inst", "in_age"),
        ])
        quad = ctx.buffer(np.array([-1, -1, 1, -1, -1, 1, 1, 1], "f4").tobytes())
        self.quad_buf = quad
        self.floor_vao = ctx.vertex_array(self.floor_prog, [(quad, "2f", "in_pos")])
        self.quads = {p: ctx.vertex_array(p, [(quad, "2f", "in_pos")])
                      for p in (self.bg_prog, self.bright_prog, self.blur_prog, self.comp_prog, self.frac_prog32)
                      if p is not None}
        if self.frac_prog64 is not None:
            self.quads[self.frac_prog64] = ctx.vertex_array(self.frac_prog64, [(quad, "2f", "in_pos")])
        self.frac_scale = 1.0
        self.warp_prog = ctx.program(vertex_shader=QUAD_VS, fragment_shader=WARP_FS)
        self.quads[self.warp_prog] = ctx.vertex_array(self.warp_prog, [(quad, "2f", "in_pos")])
        self.ring_prog = ctx.program(vertex_shader=RING_VS, fragment_shader=RING_FS)
        self.ring_vbo = ctx.buffer(reserve=1024 * 5 * 4, dynamic=True)
        self.ring_vao = ctx.vertex_array(self.ring_prog, [(self.ring_vbo, "2f 3f", "in_pos", "in_col")])
        self.liq = dict(zoom=0.985, rot=0.004, swirl=0.02, wave=1.0, sym=0.0, beats=0)
        self.spark_vbo = ctx.buffer(reserve=8200 * 7 * 4, dynamic=True)
        self.spark_vao = ctx.vertex_array(self.spark_prog, [(self.spark_vbo, "3f 3f 1f", "in_pos", "in_col", "in_life")])
        self._targets(w, h)

    def _targets(self, w, h):
        ctx = self.ctx
        self.w, self.h = max(2, w), max(2, h)
        self.scene_tex = ctx.texture((self.w, self.h), 4, dtype="f2")
        self.scene_depth = ctx.depth_renderbuffer((self.w, self.h))
        self.scene_fbo = ctx.framebuffer([self.scene_tex], self.scene_depth)
        fs = FRACTAL_RES[[k for k, v in QUALITY.items() if v is self.q][0]] * getattr(self, "frac_scale", 1.0)
        self.frac_size = (max(2, int(self.w * fs)), max(2, int(self.h * fs)))
        self.frac_tex = ctx.texture(self.frac_size, 4, dtype="f2")
        self.frac_tex.filter = (ctx.LINEAR, ctx.LINEAR)
        self.frac_fbo = ctx.framebuffer([self.frac_tex])
        self.liq_tex = []
        self.liq_fbo = []
        for _ in range(2):  # ping-pong feedback buffers
            t = ctx.texture(self.frac_size, 4, dtype="f2")
            t.filter = (ctx.LINEAR, ctx.LINEAR)
            t.repeat_x = t.repeat_y = False
            f = ctx.framebuffer([t])
            f.clear(0, 0, 0, 1)
            self.liq_tex.append(t)
            self.liq_fbo.append(f)
        self.liq_i = 0
        self.bloom = []
        for div in (self.q["bloom"] or (8, 16)):
            size = (max(2, self.w // div), max(2, self.h // div))
            a = ctx.texture(size, 4, dtype="f2")
            b = ctx.texture(size, 4, dtype="f2")
            for t in (a, b):
                t.repeat_x = t.repeat_y = False
            self.bloom.append((size, a, b, ctx.framebuffer([a]), ctx.framebuffer([b])))

    def resize(self, w, h):
        if (w, h) != (self.w, self.h) and w > 1 and h > 1:
            self._targets(w, h)

    # -- input --------------------------------------------------------------
    def drag(self, dx, dy):
        if self.mode == 4:
            self.frac_rot += dx * 0.005
            self.idle_since = time.monotonic()
            return
        self.yaw += dx * 0.008
        self.pitch = float(np.clip(self.pitch + dy * 0.006, 0.05, 1.35))
        self.yaw_v = dx * 0.008
        self.idle_since = time.monotonic()

    def zoom(self, amount):
        if self.mode == 4:
            self.frac_zoom = float(np.clip(self.frac_zoom + amount * 0.4, 0, self.frac_depth - 1.2))
            return
        self.dist = float(np.clip(self.dist * (0.9 ** amount), 6, 40))
        self.idle_since = time.monotonic()

    def reset_view(self):
        if self.mode == 4:
            self.frac_zoom, self.frac_rot = 0.0, 0.0
        self.yaw, self.pitch, self.dist = MODE_VIEWS[self.mode]
        self.yaw_v = 0.0

    # -- per-frame update ---------------------------------------------------
    def feed(self, bands, dt):
        c = self.cfg
        # sensitivity as a dB shift of the 66 dB display range (x2 = +~10 dB)
        bands = np.clip(np.asarray(bands, "f4") + np.log2(max(c["sens"], 0.05)) * 0.15, 0, 1)
        # fast attack, smooth fall (frame-rate independent)
        fall = math.exp(-dt * 7.5)
        self.levels = np.maximum(bands, self.levels * fall)
        self.peaks = np.maximum(self.levels, self.peaks - dt * 0.35)
        # beat detection on the bass
        bass = float(self.levels[:8].mean())
        self._bass_avg = self._bass_avg * 0.95 + bass * 0.05
        now = time.monotonic()
        if bass > self._bass_avg * 1.30 + 0.04 and bass > 0.25 and now - self._last_beat > 0.22:
            self._last_beat = now
            self.beat = min(2.0, c["beat"])
            if self.mode == 5:
                self._liquid_beat()
            self._spawn_sparks(int(c["beat"] * 1.0 *28 * (1.7 if self.palette_idx == TUNER else 1.0) * self.max_sparks / 3500))
        self.beat *= math.exp(-dt * 5.0)
        if self.mode == 4:
            self._fractal_update(dt, energy_pre=float(self.levels.mean()))
        if self.mode != self._mode_seen:
            self._mode_seen = self.mode
            self.reset_view()
        energy = float(self.levels.mean())
        dens = self.rows / HIST * c["speed"]
        tuner = self.palette_idx == TUNER
        if self.mode == 3:  # driving: speed follows the music
            speed = (18.0 + 55.0 * energy + 25.0 * self.beat) * (1.35 if tuner else 1.0) * dens
            self.road_off += dt * speed * 0.42 / dens
            self.scroll += dt * speed
        else:
            self.scroll += dt * 26.0 * dens
        while self.scroll >= 1.0:
            self.scroll -= 1.0
            self.hist = np.roll(self.hist, 1, axis=0)
        self.hist[0] = self.levels
        # sparks: physics
        if len(self.sparks):
            s = self.sparks
            if self.mode != 3:
                s[:, 4] -= 9.0 * dt      # gravity (streaks fly straight)
            s[:, 0:3] += s[:, 3:6] * dt
            s[:, 6] -= dt * 0.8          # life
            self.sparks = s[(s[:, 6] > 0) & (s[:, 1] > -0.2) & (s[:, 2] < 12)]
        # camera: inertia + gentle auto-orbit when idle
        self.yaw_v *= math.exp(-dt * 3)
        self.yaw += self.yaw_v
        if time.monotonic() - self.idle_since > 2.5 and c["spin"] > 0.5:
            if self.mode in (0, 3):
                sway = 0.35 if self.mode == 0 else 0.12
                self.yaw += (sway * math.sin(self.t * 0.15) - self.yaw) * min(1, dt * 0.5)  # slow sway
            else:
                self.yaw += dt * 0.12
        self.t += dt

    def _liquid_beat(self):
        L = self.liq
        L["beats"] += 1
        if L["beats"] % 8 == 0:  # every 8 beats morph to a new random "preset"
            rnd = np.random.default_rng()
            L["target"] = dict(
                zoom=float(rnd.choice([0.975, 0.985, 0.992, 1.008, 1.015])),
                rot=float(rnd.uniform(-0.012, 0.012)),
                swirl=float(rnd.uniform(-0.08, 0.08)),
                wave=float(rnd.uniform(0.3, 2.2)),
                sym=float(rnd.choice([0, 0, 4, 6, 8])),
            )

    def adapt(self, frame_dt):
        """Fractal & liquid modes: keep >= ~50 fps by trading render resolution."""
        if self.mode not in (4, 5):
            return
        steps = (0.35, 0.5, 0.7, 0.85, 1.0)
        i = min(range(len(steps)), key=lambda k: abs(steps[k] - self.frac_scale))
        self._adapt_acc = getattr(self, "_adapt_acc", 0.0) * 0.9 + frame_dt * 0.1
        if self._adapt_acc > 1 / 48 and i > 0:
            self.frac_scale = steps[i - 1]
        elif self._adapt_acc < 1 / 90 and i < len(steps) - 1:
            self.frac_scale = steps[i + 1]
        else:
            return
        self._adapt_acc = 1 / 60
        self._targets(self.w, self.h)

    def _fractal_update(self, dt, energy_pre):
        c = self.cfg
        lv = self.levels
        energy = float(lv.mean())
        # spectral centroid (0 = all bass, 1 = all treble) steers the colour flow
        w = lv + 1e-6
        centroid = float((np.arange(len(lv)) * w).sum() / w.sum() / (len(lv) - 1))
        speed = (0.10 + 0.55 * energy + 0.35 * self.beat) * c["speed"]
        self.frac_zoom += dt * speed
        self.frac_hue = (self.frac_hue + dt * (0.02 + 0.10 * energy) + dt * (centroid - 0.4) * 0.08) % 1.0
        self.frac_rot += dt * 0.25 * float(lv[:8].mean()) * c["beat"]
        tgt = FRACTAL_TARGETS[self.frac_target]
        limit = min(tgt[2], self.frac_depth)
        if self.frac_zoom > limit - 1.0:        # fade out near the math limit...
            self.frac_fade = max(0.0, self.frac_fade - dt * 0.8)
            if self.frac_fade <= 0.0:           # ...and dive into the next spot
                self.frac_target = (self.frac_target + 1) % len(FRACTAL_TARGETS)
                self.frac_zoom = 0.0
        else:
            self.frac_fade = min(1.0, self.frac_fade + dt * 0.8)

    def _layout(self):
        """Instance data (x, z, height, band, age) for the current mode, with the
        user's height/width customisation applied."""
        inst, bw, bd, ty = self._layout_raw()
        inst = inst.copy()
        inst[:, 2] *= self.cfg["height"]
        return inst, bw * self.cfg["width"], bd * self.cfg["width"], ty

    def _layout_raw(self):
        b = np.arange(BANDS, dtype="f4")
        band_t = b / (BANDS - 1)
        if self.mode == 0:  # waterfall
            n = self.rows
            spacing = 0.42 * HIST / n  # same depth, denser in Ultra
            rows = np.arange(n, dtype="f4")
            xs = (b - (BANDS - 1) / 2) * 0.30
            zs = (rows + self.scroll) * spacing - 2.0
            X, Z = np.meshgrid(xs, zs)
            H = self.hist * 4.5
            T = np.broadcast_to(band_t, (n, BANDS))
            A = np.broadcast_to((rows / (n - 1))[:, None], (n, BANDS))
            inst = np.stack([X, -Z, H, T, A], axis=-1).reshape(-1, 5)
            return inst, 0.22, 0.34 * HIST / n, 13.0
        if self.mode == 1:  # bars with floating peak caps
            xs = (b - (BANDS - 1) / 2) * 0.30
            bars = np.stack([xs, np.zeros(BANDS), self.levels * 5.5, band_t, np.zeros(BANDS)], axis=1)
            return bars.astype("f4"), 0.22, 0.22, 11.0
        if self.mode == 3:  # neon highway: light walls both sides, rushing toward you
            n = self.rows
            sp = 0.6 * HIST / n
            rows = np.arange(n, dtype="f4")
            z = -n * sp + (rows + self.scroll) * sp + 6.0  # newest far ahead, rushing past
            groups = self.hist.reshape(n, 8, 8).mean(axis=2)  # 8 bands per row
            inst = []
            for k in range(4):
                left_h, right_h = groups[:, k] * 4.0, groups[:, 7 - k] * 4.0
                xl, xr = -(3.7 + k * 0.75), 3.7 + k * 0.75
                zeros = np.zeros(n, "f4")
                inst.append(np.stack([np.full(n, xl), z, left_h, np.full(n, k / 7), zeros], 1))
                inst.append(np.stack([np.full(n, xr), z, right_h, np.full(n, (7 - k) / 7), zeros], 1))
            return np.concatenate(inst).astype("f4"), 0.45, 0.42 * HIST / n, 0.0
        ang = b / BANDS * 2 * np.pi  # ring
        r = 5.0
        ring = np.stack([np.cos(ang) * r, np.sin(ang) * r, self.levels * 4.8, band_t, np.zeros(BANDS)], axis=1)
        return ring.astype("f4"), 0.36, 0.36, 9.0

    def _spawn_sparks(self, n):
        if self.mode == 3:  # speed streaks flying past
            x = np.random.choice([-1, 1], n) * np.random.uniform(1.5, 6.0, n)
            new = np.column_stack([x, np.random.uniform(0.2, 4.0, n), np.random.uniform(-40, -25, n),
                                   np.zeros(n), np.random.uniform(-1, 1, n), np.random.uniform(45, 70, n),
                                   np.random.uniform(0.7, 1.0, n), np.random.rand(n)]).astype("f4")
            self.sparks = np.concatenate([self.sparks, new])[-self.max_sparks:]
            return
        inst, *_ = self._layout()
        if self.mode == 0:
            inst = inst[:BANDS]  # newest row
        tall = inst[np.argsort(-inst[:, 2])[: max(4, len(inst) // 6)]]
        pick = tall[np.random.randint(0, len(tall), n)]
        vel = np.random.randn(n, 3).astype("f4") * [1.2, 0.8, 1.2] + [0, 5.0, 0]
        new = np.column_stack([pick[:, 0], pick[:, 2] + 0.1, pick[:, 1], vel,
                               np.random.uniform(0.6, 1.0, n), pick[:, 3]]).astype("f4")
        self.sparks = np.concatenate([self.sparks, new])[-self.max_sparks:]

    # -- draw ------------------------------------------------------------------
    def render(self, fbo):
        if self.mode == 4:
            return self._render_fractal(fbo)
        if self.mode == 5:
            return self._render_liquid(fbo)
        ctx = self.ctx
        pal, pal_n = palette_array(self.palette_idx)
        inst, bw, bd, target_y = self._layout()
        self.inst_vbo.orphan(inst.nbytes)
        self.inst_vbo.write(inst.astype("f4").tobytes())

        zoom_kick = 1.0 - self.beat * 0.04
        eye = np.array([
            math.sin(self.yaw) * math.cos(self.pitch),
            math.sin(self.pitch),
            math.cos(self.yaw) * math.cos(self.pitch),
        ]) * self.dist * zoom_kick
        center = np.array([0.0, 1.0, {0: -8.5, 3: -14.0}.get(self.mode, 0.0)])
        eye = eye + center
        proj = perspective(math.radians(45), self.w / self.h, 0.1, 200)
        mvp = (proj @ look_at(eye, center)).T.copy()
        fog_far = self.dist * 2.6 + 10

        for p in (self.bar_prog, self.floor_prog, self.bg_prog):
            p["palette"].write(pal.tobytes())
            p["pal_n"].value = pal_n
        for p, names in ((self.bar_prog, ("beat", "dim", "fog_far")), (self.floor_prog, ("beat", "dim", "fog_far")),
                         (self.bg_prog, ("beat", "dim"))):
            for nm in names:
                p[nm].value = {"beat": self.beat * min(1.5, self.cfg["glow"]), "dim": self.dim, "fog_far": fog_far}[nm]

        # 1) scene into HDR buffer
        self.scene_fbo.use()
        ctx.viewport = (0, 0, self.w, self.h)
        self.scene_fbo.clear(0.0, 0.0, 0.0, 1.0, depth=1.0)
        ctx.disable(ctx.DEPTH_TEST | ctx.BLEND)
        self.quads[self.bg_prog].render(ctx.TRIANGLE_STRIP)  # no depth test = no depth writes

        ctx.enable(ctx.DEPTH_TEST)
        bp = self.bar_prog
        bp["mvp"].write(mvp.tobytes())
        bp["cam_pos"].value = tuple(eye)
        bp["bar_w"].value, bp["bar_d"].value = bw, bd
        n_inst = len(inst)
        # reflections first (below floor), then the floor, then real bars
        ctx.front_face = "cw"
        if self.cfg["reflect"] > 0.5:
            bp["mirror"].value = -1.0
            self.bar_vao.render(instances=n_inst)
        ctx.front_face = "ccw"
        ctx.enable(ctx.BLEND)
        ctx.blend_func = ctx.SRC_ALPHA, ctx.ONE_MINUS_SRC_ALPHA
        fp = self.floor_prog
        fp["mvp"].write(mvp.tobytes())
        fp["cam_pos"].value = tuple(eye)
        fp["size"].value = 60.0
        fp["time"].value = self.t
        fp["road"].value = 1.0 if self.mode == 3 else 0.0
        fp["road_off"].value = self.road_off
        ctx.depth_mask = False
        self.floor_vao.render(ctx.TRIANGLE_STRIP)
        ctx.depth_mask = True
        ctx.disable(ctx.BLEND)
        bp["mirror"].value = 1.0
        self.bar_vao.render(instances=n_inst)

        # sparks (additive)
        if len(self.sparks):
            s = self.sparks
            cols = np.array([_pal_lookup(pal, pal_n, t) for t in s[:, 7]], "f4")
            data = np.column_stack([s[:, 0:3], cols, s[:, 6]]).astype("f4")
            self.spark_vbo.orphan(data.nbytes)
            self.spark_vbo.write(data.tobytes())
            sp = self.spark_prog
            sp["mvp"].write(mvp.tobytes())
            sp["px"].value = 22.0 * self.h / 720
            sp["dim"].value = self.dim
            ctx.enable(ctx.BLEND | ctx.PROGRAM_POINT_SIZE)
            ctx.blend_func = ctx.ONE, ctx.ONE
            ctx.depth_mask = False
            self.spark_vao.render(ctx.POINTS, vertices=len(data))
            ctx.depth_mask = True
            ctx.disable(ctx.BLEND)
        ctx.disable(ctx.DEPTH_TEST)

        # 2) bloom: bright pass -> blur at 1/2 and 1/4 res
        src = self.scene_tex
        for size, a, b, fa, fb in (self.bloom if self.q["bloom"] else []):
            fa.use()
            ctx.viewport = (0, 0, *size)
            src.use(0)
            self.bright_prog["tex"].value = 0
            self.quads[self.bright_prog].render(ctx.TRIANGLE_STRIP)
            for _ in range(2):
                fb.use()
                a.use(0)
                self.blur_prog["tex"].value = 0
                self.blur_prog["dir"].value = (1.5 / size[0], 0)
                self.quads[self.blur_prog].render(ctx.TRIANGLE_STRIP)
                fa.use()
                b.use(0)
                self.blur_prog["dir"].value = (0, 1.5 / size[1])
                self.quads[self.blur_prog].render(ctx.TRIANGLE_STRIP)
            src = a

        # 3) composite + tone map to the window
        fbo.use()
        ctx.viewport = (0, 0, self.w, self.h)
        self.scene_tex.use(0)
        self.bloom[0][1].use(1)
        self.bloom[1][1].use(2)
        cp = self.comp_prog
        cp["scene"].value, cp["bloom1"].value, cp["bloom2"].value = 0, 1, 2
        cp["bloom_amt"].value = ((0.55 + self.beat * 0.7) * self.cfg["glow"]) if self.q["bloom"] else 0.0
        self.quads[self.comp_prog].render(ctx.TRIANGLE_STRIP)


def _render_fractal(self, fbo):
    ctx = self.ctx
    pal, pal_n = palette_array(self.palette_idx)
    deep = self.frac_zoom > 10.0 and self.frac_prog64 is not None  # float32 is exact enough until ~e^10
    fp = self.frac_prog64 if deep else self.frac_prog32
    tgt = FRACTAL_TARGETS[self.frac_target]
    fp["palette"].write(pal.tobytes())
    fp["pal_n"].value = pal_n
    scale = 1.6 * math.exp(-self.frac_zoom)
    fp["center"].value = (tgt[0], tgt[1]) if deep else (float(np.float32(tgt[0])), float(np.float32(tgt[1])))
    fp["scale"].value = scale
    fp["aspect"].value = self.w / self.h
    fp["rot"].value = self.frac_rot
    qlevel = [k for k, v in QUALITY.items() if v is self.q][0]
    fp["max_iter"].value = int(min(FRACTAL_ITERS[qlevel], 150 + 75 * self.frac_zoom))
    fp["hue"].value = self.frac_hue
    fp["beat"].value = self.beat
    fp["glow"].value = self.cfg["glow"]
    fp["dim"].value = self.dim * self.frac_fade
    ctx.disable(ctx.DEPTH_TEST | ctx.BLEND)
    self.frac_fbo.use()
    ctx.viewport = (0, 0, *self.frac_size)
    self.quads[fp].render(ctx.TRIANGLE_STRIP)
    # bloom + tone map, same as the 3D modes
    src = self.frac_tex
    for size, a, b, fa, fb in (self.bloom if self.q["bloom"] else []):
        fa.use()
        ctx.viewport = (0, 0, *size)
        src.use(0)
        self.bright_prog["tex"].value = 0
        self.quads[self.bright_prog].render(ctx.TRIANGLE_STRIP)
        for _ in range(2):
            fb.use()
            a.use(0)
            self.blur_prog["tex"].value = 0
            self.blur_prog["dir"].value = (1.5 / size[0], 0)
            self.quads[self.blur_prog].render(ctx.TRIANGLE_STRIP)
            fa.use()
            b.use(0)
            self.blur_prog["dir"].value = (0, 1.5 / size[1])
            self.quads[self.blur_prog].render(ctx.TRIANGLE_STRIP)
        src = a
    fbo.use()
    ctx.viewport = (0, 0, self.w, self.h)
    self.frac_tex.use(0)
    self.bloom[0][1].use(1)
    self.bloom[1][1].use(2)
    cp = self.comp_prog
    cp["scene"].value, cp["bloom1"].value, cp["bloom2"].value = 0, 1, 2
    cp["bloom_amt"].value = ((0.45 + self.beat * 0.8) * self.cfg["glow"]) if self.q["bloom"] else 0.0
    self.quads[self.comp_prog].render(ctx.TRIANGLE_STRIP)


Renderer._render_fractal = _render_fractal


def _render_liquid(self, fbo):
    ctx = self.ctx
    pal, pal_n = palette_array(self.palette_idx)
    L = self.liq
    tgt = L.get("target")
    if tgt:  # glide toward the new preset
        for k, v in tgt.items():
            L[k] = v if k == "sym" else L[k] + (v - L[k]) * 0.03
    c = self.cfg
    energy = float(self.levels.mean())
    src_t = self.liq_tex[self.liq_i]
    dst_i = 1 - self.liq_i
    ctx.disable(ctx.DEPTH_TEST | ctx.BLEND)
    self.liq_fbo[dst_i].use()
    ctx.viewport = (0, 0, *self.frac_size)
    wp = self.warp_prog
    src_t.use(0)
    wp["prev"].value = 0
    zoom = L["zoom"] - (0.012 * self.beat if L["zoom"] < 1 else -0.012 * self.beat)
    wp["zoom"].value = 1 + (zoom - 1) * c["speed"]
    wp["rot"].value = L["rot"] * c["speed"] * (1 + energy)
    wp["swirl"].value = L["swirl"] * (0.5 + energy)
    wp["wave"].value = L["wave"] * (0.5 + 2 * float(self.levels[:12].mean()))
    wp["time"].value = self.t
    wp["decay"].value = 0.925 + 0.04 * min(1.0, c["glow"])
    wp["hue_step"].value = 0.004 + 0.02 * energy
    wp["sym"].value = 0.0
    wp["aspect"].value = self.w / self.h
    self.quads[wp].render(ctx.TRIANGLE_STRIP)
    # draw the live spectrum as a glowing ring (measured data, 64 bands -> 256 points)
    n = 256
    ang = np.linspace(0, 2 * np.pi, n, endpoint=False)
    lv = np.interp(np.abs(((ang / np.pi) % 2) - 1) * (BANDS - 1), np.arange(BANDS), self.levels)  # mirrored
    rad = (0.18 + 0.32 * lv * c["height"]) * (1 + 0.15 * self.beat)
    asp = self.w / self.h
    xy = np.column_stack([np.cos(ang + self.t * 0.3) * rad / asp, np.sin(ang + self.t * 0.3) * rad])
    cols = np.array([_pal_lookup(pal, pal_n, (i / n + self.t * 0.05) % 1.0) for i in range(n)], "f4") \
        * (0.35 + 1.4 * lv[:, None])
    data = np.column_stack([xy, cols]).astype("f4")
    self.ring_vbo.orphan(data.nbytes)
    self.ring_vbo.write(data.tobytes())
    ctx.enable(ctx.BLEND | ctx.PROGRAM_POINT_SIZE)
    ctx.blend_func = ctx.ONE, ctx.ONE
    self.ring_prog["px"].value = max(3.0, 9.0 * self.frac_size[1] / 720 * c["width"])
    self.ring_vao.render(ctx.POINTS, vertices=n)
    ctx.disable(ctx.BLEND)
    self.liq_i = dst_i
    out_t = self.liq_tex[dst_i]
    if L["sym"] > 0.5:  # kaleidoscope on the displayed image only
        self.frac_fbo.use()
        ctx.viewport = (0, 0, *self.frac_size)
        out_t.use(0)
        wp["prev"].value = 0
        wp["zoom"].value, wp["rot"].value, wp["swirl"].value = 1.0, self.t * 0.05, 0.0
        wp["wave"].value, wp["decay"].value, wp["hue_step"].value = 0.0, 1.0, 0.0
        wp["sym"].value = L["sym"]
        self.quads[wp].render(ctx.TRIANGLE_STRIP)
        out_t = self.frac_tex
    # bloom + tone map
    src = out_t
    for size, a, b, fa, fb in (self.bloom if self.q["bloom"] else []):
        fa.use()
        ctx.viewport = (0, 0, *size)
        src.use(0)
        self.bright_prog["tex"].value = 0
        self.quads[self.bright_prog].render(ctx.TRIANGLE_STRIP)
        for _ in range(2):
            fb.use()
            a.use(0)
            self.blur_prog["tex"].value = 0
            self.blur_prog["dir"].value = (1.5 / size[0], 0)
            self.quads[self.blur_prog].render(ctx.TRIANGLE_STRIP)
            fa.use()
            b.use(0)
            self.blur_prog["dir"].value = (0, 1.5 / size[1])
            self.quads[self.blur_prog].render(ctx.TRIANGLE_STRIP)
        src = a
    fbo.use()
    ctx.viewport = (0, 0, self.w, self.h)
    out_t.use(0)
    self.bloom[0][1].use(1)
    self.bloom[1][1].use(2)
    cp = self.comp_prog
    cp["scene"].value, cp["bloom1"].value, cp["bloom2"].value = 0, 1, 2
    cp["bloom_amt"].value = ((0.5 + self.beat * 0.6) * c["glow"]) if self.q["bloom"] else 0.0
    self.quads[self.comp_prog].render(ctx.TRIANGLE_STRIP)


Renderer._render_liquid = _render_liquid


def _pal_lookup(pal, n, t):
    t = min(max(float(t), 0.0), 0.9999) * (n - 1)
    i = int(t)
    f = t - i
    return pal[i] * (1 - f) + pal[min(i + 1, n - 1)] * f


# --------------------------------------------------------------- MilkDrop --


class MilkDropMode:
    """Real MilkDrop presets through projectM, fed the same speaker-synced audio."""

    def __init__(self, width, height, quality, log=print):
        import json
        import os

        import milkdrop as md

        self.md, self.log = md, log
        self.fav_path = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "HomePodLink",
                                     "milkdrop_favourites.json")
        try:
            favs = json.load(open(self.fav_path, encoding="utf-8"))
        except Exception:
            favs = []
        self.ps = md.Presets(favourites=favs)
        self.pm = md.ProjectM(width, height, md.texture_dirs(log), log)
        self.mesh = MD_MESH[int(quality) % 4]
        self.locked = False
        self.pending = None
        self.pm.on_switch = lambda hard: setattr(self, "pending", hard)
        self.pm.on_fail = self._failed
        self.size = (width, height)
        self.cfg = None
        self.mask = None
        self.title = ""
        self.started = False  # first preset loads after settings arrive, so its timer is right

    def _failed(self, msg):
        self.log(f"MilkDrop: preset skipped ({msg[:80]})")
        self.pending = True

    def configure(self, cfg, mask):
        key = (tuple(sorted(cfg.items())), mask, self.locked)
        if key == self.cfg:
            return
        self.cfg = key
        if mask != self.mask:
            self.mask = mask
            themes = [t for i, t in enumerate(self.md.THEMES) if mask & (1 << i)]
            self.ps.only_favs = bool(mask & 0x800)
            self.ps.set_themes(themes)
        auto = cfg["spin"] > 0.5
        self.pm.settings(duration=20.0 / max(cfg["speed"], 0.1), hard_cuts=cfg["beat"] > 0.05,
                         beat_sens=max(0.1, cfg["beat"]), mesh=self.mesh[:2], fps=self.mesh[2],
                         locked=self.locked or not auto)
        self.gain = cfg["sens"]
        if not self.started:
            self.started = True
            self.next(smooth=False)

    def load(self, name, smooth=True):
        if name:
            self.pm.load(self.ps.text(name), smooth)
            self.title = self.md.Presets.pretty(name)

    def next(self, smooth=True):
        self.load(self.ps.next(), smooth)

    def prev(self):
        self.load(self.ps.prev(), smooth=False)

    def toggle_lock(self):
        self.locked = not self.locked
        self.cfg = None  # re-apply settings

    def toggle_fav(self):
        import json
        import os

        on = self.ps.toggle_favourite()
        try:
            os.makedirs(os.path.dirname(self.fav_path), exist_ok=True)
            json.dump(sorted(self.ps.favourites), open(self.fav_path, "w", encoding="utf-8"))
        except Exception:
            pass
        return on

    def feed(self, pcm):
        if len(pcm):
            self.pm.add_pcm(np.clip(pcm * getattr(self, "gain", 1.0), -1, 1))

    def render(self, w, h):
        if (w, h) != self.size:
            self.size = (w, h)
            self.pm.resize(w, h)
        self.pm.render(0)
        if self.pending is not None:  # projectM asked for a new preset (timer or big beat)
            hard, self.pending = self.pending, None
            self.next(smooth=not hard)

    def caption(self):
        cur = self.ps.current()
        fav = " \u2665" if cur in self.ps.favourites else ""
        lock = "  [locked]" if self.locked else ""
        return f"{self.title}{fav}{lock}"


# ----------------------------------------------------------------- window --


def run_window(shm_name):
    """Entry point for the visualizer process (HomePodLink.exe --viz <shm>)."""
    from multiprocessing import shared_memory

    import moderngl
    import pyglet

    shm = shared_memory.SharedMemory(name=shm_name)
    try:  # POSIX only: don't let this process's tracker delete the parent's memory
        from multiprocessing import resource_tracker

        resource_tracker.unregister(shm._name, "shared_memory")
    except Exception:
        pass
    data = np.ndarray((SHM_FLOATS,), dtype="f4", buffer=shm.buf)

    import sys

    if sys.platform == "win32":  # audio always wins: the visualizer never outranks it
        try:
            import ctypes

            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x00004000)
        except Exception:
            pass
    level = int(data[6]) % 4
    q = QUALITY[level]
    if q["samples"]:
        cfg = pyglet.gl.Config(major_version=3, minor_version=3, forward_compatible=True,
                               double_buffer=True, depth_size=24, sample_buffers=1, samples=q["samples"])
    else:
        cfg = pyglet.gl.Config(major_version=3, minor_version=3, forward_compatible=True,
                               double_buffer=True, depth_size=24)
    try:
        win = pyglet.window.Window(1280, 720, "HomePod Link · 3D Visualizer", resizable=True, config=cfg, vsync=True)
    except Exception:
        cfg = pyglet.gl.Config(major_version=3, minor_version=3, forward_compatible=True,
                               double_buffer=True, depth_size=24)
        win = pyglet.window.Window(1280, 720, "HomePod Link · 3D Visualizer", resizable=True, config=cfg, vsync=True)
    ctx = moderngl.create_context(require=330)
    r = Renderer(ctx, *win.get_framebuffer_size(), quality=level)
    state = {"last": time.monotonic(), "title_t": 0.0, "hidden": False, "help_until": time.monotonic() + 6}

    def set_title(extra=""):
        name = MODE_NAMES[r.mode]
        help_txt = "  —  drag to spin · scroll to zoom · double-click reset · 1-7 modes · F full screen"
        if r.mode == MILKDROP and md_state["md"]:
            name = "MilkDrop · " + md_state["md"].caption()
            help_txt = "  —  N/→ next · P/← previous · L lock · H favourite · F full screen"
        win.set_caption(f"HomePod Link · {name} · {q['name']}{extra}"
                        + (help_txt if time.monotonic() < state["help_until"] else ""))

    import os

    snap = {"path": os.environ.get("HOMEPOD_VIZ_SNAPSHOT"), "frames": 0}

    md_state = {"md": None, "failed": False, "pcm_last": None}

    def milkdrop():
        if md_state["md"] is None and not md_state["failed"]:
            try:
                md_state["md"] = MilkDropMode(*win.get_framebuffer_size(), level)
            except Exception as ex:
                md_state["failed"] = True
                print("MilkDrop unavailable:", repr(ex), file=sys.stderr)
        return md_state["md"]

    @win.event
    def on_draw():
        r.resize(*win.get_framebuffer_size())
        if r.mode == MILKDROP and milkdrop():
            if r.dim > 0.5:
                md_state["md"].render(*win.get_framebuffer_size())
            else:  # paused while a sim runs: cheap dark frame, no GPU work
                ctx.screen.use()
                ctx.screen.clear(0.01, 0.01, 0.02, 1.0)
        else:
            if r.mode == MILKDROP:
                r.mode = 5  # projectM unavailable: fall back to the Liquid mode
            r.render(ctx.screen)
        snap["frames"] += 1
        if snap["path"] and snap["frames"] == int(os.environ.get("HOMEPOD_VIZ_SNAPSHOT_FRAME", "240")):  # debug: save what the window shows
            from PIL import Image

            w, h = win.get_framebuffer_size()
            Image.frombytes("RGB", (w, h), ctx.screen.read(components=3)).transpose(
                Image.FLIP_TOP_BOTTOM).save(snap["path"])

    @win.event
    def on_mouse_drag(x, y, dx, dy, buttons, mods):
        r.drag(dx, -dy)

    @win.event
    def on_mouse_scroll(x, y, sx, sy):
        r.zoom(sy)

    last_click = [0.0]

    @win.event
    def on_mouse_press(x, y, button, mods):
        now = time.monotonic()
        if now - last_click[0] < 0.35:
            r.reset_view()
        last_click[0] = now

    @win.event
    def on_key_press(sym, mods):
        k = pyglet.window.key
        keys = {k._1: 0, k._2: 1, k._3: 2, k._4: 3, k._5: 4, k._6: 5, k._7: 6}
        mdm = md_state["md"] if r.mode == MILKDROP else None
        if sym in keys:
            r.mode = keys[sym]
            data[4] = r.mode
            set_title()
        elif mdm and sym in (k.N, k.RIGHT, k.R):
            mdm.next(smooth=False)
        elif mdm and sym in (k.P, k.LEFT):
            mdm.prev()
        elif mdm and sym in (k.L, k.SPACE):
            mdm.toggle_lock()
        elif mdm and sym == k.H:
            mdm.toggle_fav()
        elif sym in (k.F, k.F11):
            win.set_fullscreen(not win.fullscreen)
        elif sym == k.ESCAPE and win.fullscreen:
            win.set_fullscreen(False)
            return pyglet.event.EVENT_HANDLED

    @win.event
    def on_hide():
        state["hidden"] = True

    @win.event
    def on_show():
        state["hidden"] = False

    def tick(_dt):
        now = time.monotonic()
        dt = min(0.1, now - state["last"])
        state["last"] = now
        if data[5] > 0.5:  # main app closed
            pyglet.app.exit()
            return
        paused = data[3] > 0.5 or state["hidden"]
        r.palette_idx = int(data[2])
        for i, k in enumerate(CUSTOM_KEYS):
            v = float(data[8 + i])
            r.cfg[k] = v if v > 0 or k in ("spin", "reflect") else CUSTOM_DEFAULT[k]
        r.mode = int(data[4]) % 7
        target_dim = 0.25 if paused else 1.0
        r.dim += (target_dim - r.dim) * min(1, dt * 4)
        # raw audio for MilkDrop: whatever the app wrote since last tick
        w = int(data[7])
        last = md_state["pcm_last"]
        n = 0 if last is None else min(RING, (w - last) % WRAP)
        md_state["pcm_last"] = w
        if not paused:
            r.feed(data[HDR:HDR + BANDS].copy(), dt)
            if r.mode == MILKDROP and md_state["md"]:
                mdm = md_state["md"]
                mdm.configure(dict(r.cfg), int(data[1]))
                if n:
                    ring = data[PCM_OFF:PCM_OFF + RING * 2].reshape(RING, 2)
                    chunk = ring[(last + np.arange(n)) % RING].copy()
                    mdm.feed(chunk)
                    if os.environ.get("HOMEPOD_VIZ_DEBUG"):
                        md_state["dbg"] = md_state.get("dbg", 0) + n
                        if md_state["dbg"] > 44100:
                            md_state["dbg"] = 0
                            print("md:", mdm.caption(), "rms %.3f" % float(np.sqrt((chunk ** 2).mean())),
                                  file=sys.stderr, flush=True)
            else:
                r.adapt(dt)
        state["title_t"] += dt
        if state["title_t"] > 0.5:
            state["title_t"] = 0
            set_title("  (paused while your sim runs)" if data[3] > 0.5 else "")

    set_title()
    pyglet.clock.schedule_interval(tick, 1 / 120)
    # redraw continuously; vsync caps at the monitor refresh, Low/Medium cap lower
    pyglet.app.run(interval=1 / q["fps"] if q["fps"] else 1 / 240)
    shm.close()


class Analyzer:
    """Measured spectrum, no decoration.

    Multi-resolution FFT like pro analyzers: below 150 Hz a 16384-point window
    (2.7 Hz resolution), 150-400 Hz 8192, 400 Hz-2 kHz 4096, above 2 kHz 1024
    (23 ms, so transients show immediately). Hann windows, calibrated so a
    full-scale sine reads 0 dBFS (window ENBW corrected). Each band is the total
    power within it, on log-spaced bands, so pink noise reads flat. Range shown:
    -66 to 0 dBFS."""

    RANGE_DB = 66.0

    def __init__(self, sample_rate, bands=BANDS):
        self.sr = sample_rate
        edges = np.geomspace(30, 16000, bands + 1)
        self.centers = np.sqrt(edges[:-1] * edges[1:])
        self.plans = []
        for n, lo_f, hi_f in ((16384, 0, 150), (8192, 150, 400), (4096, 400, 2000), (1024, 2000, 1e9)):
            win = np.hanning(n).astype("f8")
            fr = np.fft.rfftfreq(n, 1 / sample_rate)
            sel = [i for i, c in enumerate(self.centers) if lo_f <= c < hi_f]
            ranges = []
            for i in sel:
                lo = int(np.searchsorted(fr, edges[i]))
                hi = max(int(np.searchsorted(fr, edges[i + 1])), lo + 1)
                ranges.append((i, lo, hi))
            self.plans.append((n, win, 2.0 / win.sum(), ranges))
        # Log-spaced bands that sum power already show pink noise flat: no extra tilt.
        self.tilt = np.zeros(bands)
        self.db = np.full(bands, -120.0)

    def measure(self, mono):
        """mono: latest samples (>= 16384). Returns 0..1 per band; also sets self.db."""
        db = np.empty(len(self.centers))
        for n, win, scale, ranges in self.plans:
            amp = np.abs(np.fft.rfft(mono[-n:] * win)) * scale  # sine amplitude per bin
            pw = amp * amp / 2.0  # power (mean square) per bin
            for i, lo, hi in ranges:
                # /1.5: Hann equivalent-noise bandwidth; x2: full-scale sine = 0 dBFS
                db[i] = 10 * np.log10(pw[lo:hi].sum() / 1.5 * 2.0 + 1e-14)
        self.db = db
        return np.clip((db + self.tilt + self.RANGE_DB) / self.RANGE_DB, 0, 1).astype("f4")


class VizBridge:
    """Main-app side: measures the live audio and publishes it to the visualizer
    process through shared memory. Delayed by the speaker latency so the picture
    matches what you hear from the HomePods, not what the PC is about to send."""

    def __init__(self, timeline, sample_rate, log, delay_s=lambda: 0.0):
        from multiprocessing import shared_memory

        self.timeline, self.sr, self.log, self.delay_s = timeline, sample_rate, log, delay_s
        self.shm = shared_memory.SharedMemory(create=True, size=SHM_FLOATS * 4)
        self.data = np.ndarray((SHM_FLOATS,), dtype="f4", buffer=self.shm.buf)
        self.data[:] = 0
        self.data[1] = float(0x7FF & ~(1 << 10))  # all themes except the short transitions
        self.set_custom(CUSTOM_DEFAULT)
        self.proc = None
        self.alive = True
        self.analyzer = Analyzer(sample_rate)
        import threading

        threading.Thread(target=self._loop, daemon=True).start()

    def open(self, palette_idx=0, mode=0, quality=2):
        import subprocess
        import sys

        self.data[2], self.data[4], self.data[5], self.data[6] = palette_idx, mode, 0, quality
        if self.proc and self.proc.poll() is None:
            return
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--viz", self.shm.name]
        else:
            import os

            cmd = [sys.executable, os.path.abspath(sys.argv[0]), "--viz", self.shm.name]
        self.proc = subprocess.Popen(cmd)
        self.log("3D visualizer opened")

    def is_open(self):
        return self.proc is not None and self.proc.poll() is None

    def set_custom(self, cfg):
        for i, k in enumerate(CUSTOM_KEYS):
            self.data[8 + i] = float(cfg.get(k, CUSTOM_DEFAULT[k]))

    def set_milkdrop(self, theme_mask, favourites_only=False):
        self.data[1] = float((int(theme_mask) & 0x7FF) | (0x800 if favourites_only else 0))

    def set(self, palette_idx=None, mode=None, paused=None):
        if palette_idx is not None:
            self.data[2] = palette_idx
        if mode is not None:
            self.data[4] = mode
        if paused is not None:
            self.data[3] = 1.0 if paused else 0.0

    def _loop(self):
        n = 16384
        nxt = time.monotonic()
        while self.alive:
            nxt += 1 / 120
            time.sleep(max(0.0, nxt - time.monotonic()))
            if not self.is_open():
                nxt = time.monotonic()
                continue
            tl = self.timeline
            lag = int(self.delay_s() * self.sr)
            with tl.lock:
                wp = tl.write_pos
                if wp is None:
                    continue
                end = tl.now_pos() - lag  # what the speakers are playing right now
                end = min(end, wp)
                a = (end - n) % tl.size
                x = np.take(tl.ring[:, 0] + tl.ring[:, 1], range(a, a + n), mode="wrap") * 0.5
                # raw stereo for MilkDrop: everything new since last time, up to the ring size
                last = getattr(self, "_pcm_end", None)
                new = RING if last is None else int(min(RING, max(0, end - last)))
                pcm = None
                if new:
                    b0 = (end - new) % tl.size
                    pcm = np.take(tl.ring, range(b0, b0 + new), axis=0, mode="wrap").astype("f4")
                self._pcm_end = end
            if pcm is not None and len(pcm):
                w = int(self.data[7])
                idx = (w + np.arange(len(pcm))) % RING
                ring = self.data[PCM_OFF:PCM_OFF + RING * 2].reshape(RING, 2)
                ring[idx] = pcm
                self.data[7] = (w + len(pcm)) % WRAP
            self.data[HDR:HDR + BANDS] = self.analyzer.measure(x.astype("f8"))
            self.data[0] += 1

    def close(self):
        self.alive = False
        self.data[5] = 1
        time.sleep(0.1)
        try:
            self.shm.close()
            self.shm.unlink()
        except Exception:
            pass
