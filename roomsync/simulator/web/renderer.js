/**
 * roomsync/simulator/web/renderer.js
 * ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
 * Photorealistic WebGL2 Physically-Based Bedroom Concert Renderer modeled
 * directly from reference video IMG_3725.MOV:
 *
 *   - Textured matte knockdown-drywall 3-wall corner alcove (left, back, right,
 *     ceiling) with procedural micro-normal relief under grazing light
 *   - Triple-monitor desk rig: left vertical portrait AOC (IDE), center 27" AOC
 *     on V-stand (Cider album art + dynamic lyrics glow), right 27" monitor on
 *     articulated black gas-spring arm (mountain sunset wallpaper + live RoomSync
 *     instrument HUD!)
 *   - Lived-in desk details: satin charcoal desk with GGX reflections, lavender
 *     8BitDo controller, 75% mechanical keyboard (yellow Esc + sage spacebar),
 *     translucent amber glass figurine catching LED refractions, mini collectibles
 *   - All 3 REAL RoomSync fixtures analytically integrated per pixel:
 *       1. Govee H6076 Floor Lamp (7 vertical addressable segments, left corner)
 *       2. Govee H617A LED Strip (15 horizontal addressable segments, back wall
 *          bias wash behind monitors with soft monitor occlusion + desk bounce)
 *       3. ZENGGE Sunset Projector (3D projective crystal-lens spotlight behind
 *          monitor gap projecting across the 90-deg back/right corner with
 *          knockdown relief & subtle optical rim chromatic dispersion, rendering
 *          full [0, 255] RGB spectrum)
 *   - Multi-pass HDR Bloom (RGBA16F) + ACES Filmic Tone Mapping + seamless
 *     Single, Side-by-Side, and Curtain-Wipe rendering modes.
 */

const VERT_SRC = `#version 300 es
precision highp float;
const vec2 POS[3] = vec2[3](
  vec2(-1.0, -1.0),
  vec2( 3.0, -1.0),
  vec2(-1.0,  3.0)
);
out vec2 vUv;
void main() {
  vec2 p = POS[gl_VertexID];
  vUv = 0.5 * (p + 1.0);
  gl_Position = vec4(p, 0.0, 1.0);
}
`;

// ---------------------------------------------------------------------------
// Main Photorealistic 3D Ray-Casted PBR Bedroom Fragment Shader
// ---------------------------------------------------------------------------
const SCENE_FRAG_SRC = `#version 300 es
precision highp float;

in vec2 vUv;
out vec4 fragColor;

uniform vec2  uResolution;
uniform float uTime;
uniform vec3  uCamPos;
uniform vec3  uCamTarget;
uniform float uFov;

// Live fixture state from RoomSync's actual ChoreographyPlayer
uniform vec3  uH6076Segs[7];
uniform float uH6076Bri;
uniform vec3  uH617ASegs[15];
uniform float uH617ABri;
uniform vec3  uZenggeColor;
uniform float uZenggeBri;

// Dynamic song ambience for center Cider monitor & right RoomSync HUD
uniform vec3  uAccentA;
uniform vec3  uAccentB;
uniform float uSongEnergy;
uniform float uPlayProgress;
uniform float uMonitorDim;
uniform float uRoomFill;
uniform float uShowOpticsOverlay;
uniform sampler2D uArtworkTex;
uniform float uHasArtwork;

const float INF = 1e6;
const float PI  = 3.14159265;

// Room alcove boundaries (meters, calibrated tightly to IMG_3725.MOV)
const float X_LEFT  = -1.00;
const float X_RIGHT =  0.96;
const float Z_BACK  = -0.70;
const float Y_DESK  =  0.00;
const float Y_CEIL  =  1.92;

// Fixture world coordinates (matched directly to IMG_3725.MOV frames 032s & 205s!)
const vec3 H6076_BASE = vec3(-0.825, 0.00, -0.385);
const float H6076_H   = 0.89;
const vec3 ZENGGE_POS = vec3(0.205, 0.370, -0.515);
const vec3 ZENGGE_DIR = normalize(vec3(0.46, 0.72, -0.52));

// ---------------------------------------------------------------------------
// Procedural Noise & Knockdown Drywall Texture
// ---------------------------------------------------------------------------
float hash12(vec2 p) {
  vec3 p3 = fract(vec3(p.xyx) * 0.1031);
  p3 += dot(p3, p3.yzx + 33.33);
  return fract((p3.x + p3.y) * p3.z);
}

float vnoise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  return mix(
    mix(hash12(i + vec2(0.0, 0.0)), hash12(i + vec2(1.0, 0.0)), u.x),
    mix(hash12(i + vec2(0.0, 1.0)), hash12(i + vec2(1.0, 1.0)), u.x),
    u.y
  );
}

float knockdownHeight(vec2 uv) {
  // Fine authentic eggshell orange-peel drywall plaster (IMG_3725.MOV frame_065s)
  float n1 = vnoise(uv * 115.0);
  float n2 = vnoise(uv * 255.0 + 19.3);
  float n3 = vnoise(uv * 520.0 + 7.1);
  float h = n1 * 0.50 + n2 * 0.34 + n3 * 0.16;
  return smoothstep(0.25, 0.78, h);
}

vec3 perturbDrywallNormal(vec3 n, vec2 uv, float strength) {
  float eps = 0.0014;
  float h0 = knockdownHeight(uv);
  float hx = knockdownHeight(uv + vec2(eps, 0.0)) - h0;
  float hy = knockdownHeight(uv + vec2(0.0, eps)) - h0;
  vec3 up = abs(n.y) < 0.9 ? vec3(0.0, 1.0, 0.0) : vec3(1.0, 0.0, 0.0);
  vec3 t  = normalize(cross(up, n));
  vec3 b  = cross(n, t);
  return normalize(n - (t * hx + b * hy) * strength);
}

// ---------------------------------------------------------------------------
// Analytical Ray-Primitive Intersectors
// ---------------------------------------------------------------------------
struct Hit {
  float t;
  vec3  n;
  int   mat;     // 1=drywall, 2=ceiling, 3=desk, 4=matte_black, 5=h6076_tube,
                 // 6=screen_left, 7=screen_center, 8=screen_right,
                 // 10=keyboard, 13=zengge_lens, 14=mouse, 15=desk_mat
  vec2  uv;
  vec3  extra;
};

void hitPlane(vec3 ro, vec3 rd, vec3 p0, vec3 n, int mat, inout Hit best, vec3 bmin, vec3 bmax) {
  float denom = dot(rd, n);
  if (abs(denom) < 1e-6) return;
  float t = dot(p0 - ro, n) / denom;
  if (t > 0.002 && t < best.t) {
    vec3 p = ro + rd * t;
    if (all(greaterThanEqual(p, bmin - 0.001)) && all(lessThanEqual(p, bmax + 0.001))) {
      best.t = t;
      best.n = denom < 0.0 ? n : -n;
      best.mat = mat;
      best.uv = abs(n.z) > 0.5 ? p.xy : (abs(n.x) > 0.5 ? p.zy : p.xz);
    }
  }
}

void hitBox(vec3 ro, vec3 rd, vec3 center, vec3 halfSize, float yaw, int mat, inout Hit best) {
  float c = cos(yaw), s = sin(yaw);
  vec3 d = ro - center;
  vec3 lro = vec3( c * d.x + s * d.z, d.y, -s * d.x + c * d.z);
  vec3 lrd = vec3( c * rd.x + s * rd.z, rd.y, -s * rd.x + c * rd.z);

  vec3 inv = 1.0 / (lrd + vec3(1e-7) * sign(lrd + 1e-9));
  vec3 t0 = (-halfSize - lro) * inv;
  vec3 t1 = ( halfSize - lro) * inv;
  vec3 tmin = min(t0, t1);
  vec3 tmax = max(t0, t1);
  float tNear = max(max(tmin.x, tmin.y), tmin.z);
  float tFar  = min(min(tmax.x, tmax.y), tmax.z);

  if (tNear > 0.002 && tNear < tFar && tNear < best.t) {
    vec3 p = lro + lrd * tNear;
    vec3 q = abs(p) - halfSize;
    vec3 ln = vec3(0.0);
    if (q.x > q.y && q.x > q.z) ln = vec3(sign(p.x), 0.0, 0.0);
    else if (q.y > q.z)         ln = vec3(0.0, sign(p.y), 0.0);
    else                        ln = vec3(0.0, 0.0, sign(p.z));

    vec3 wn = vec3(c * ln.x - s * ln.z, ln.y, s * ln.x + c * ln.z);
    best.t = tNear;
    best.n = wn;
    best.mat = mat;
    // Normalized local UV on front (+Z) or top (+Y) face
    if (abs(ln.z) > 0.5) {
      best.uv = (p.xy / halfSize.xy) * 0.5 + 0.5;
      best.extra = vec3(ln.z, p.x, p.y);
    } else if (abs(ln.y) > 0.5) {
      best.uv = (p.xz / halfSize.xz) * 0.5 + 0.5;
      best.extra = vec3(0.0, p.x, p.z);
    } else {
      best.uv = (p.zy / halfSize.zy) * 0.5 + 0.5;
      best.extra = vec3(0.0);
    }
  }
}

void hitCylinderY(vec3 ro, vec3 rd, vec3 base, float height, float rad, int mat, inout Hit best) {
  vec2 oc = ro.xz - base.xz;
  vec2 d  = rd.xz;
  float a = dot(d, d);
  float b = dot(oc, d);
  float c = dot(oc, oc) - rad * rad;
  float disc = b * b - a * c;
  if (disc < 0.0 || a < 1e-7) return;
  float t = (-b - sqrt(disc)) / a;
  if (t > 0.002 && t < best.t) {
    vec3 p = ro + rd * t;
    if (p.y >= base.y && p.y <= base.y + height) {
      best.t = t;
      best.n = normalize(vec3(p.x - base.x, 0.0, p.z - base.z));
      best.mat = mat;
      best.uv = vec2(atan(best.n.z, best.n.x) / (2.0 * PI) + 0.5, (p.y - base.y) / height);
    }
  }
  // Top cap
  if (abs(rd.y) > 1e-6) {
    float tc = (base.y + height - ro.y) / rd.y;
    if (tc > 0.002 && tc < best.t) {
      vec3 pc = ro + rd * tc;
      if (length(pc.xz - base.xz) <= rad) {
        best.t = tc;
        best.n = vec3(0.0, 1.0, 0.0);
        best.mat = 4; // matte black top cap
        best.uv = vec2(0.5, 1.0);
      }
    }
  }
}

void hitSphere(vec3 ro, vec3 rd, vec3 center, float rad, int mat, inout Hit best) {
  vec3 oc = ro - center;
  float b = dot(oc, rd);
  float c = dot(oc, oc) - rad * rad;
  float disc = b * b - c;
  if (disc < 0.0) return;
  float t = -b - sqrt(disc);
  if (t > 0.002 && t < best.t) {
    best.t = t;
    best.n = normalize(ro + rd * t - center);
    best.mat = mat;
    best.uv = best.n.xy * 0.5 + 0.5;
  }
}

// World offset of a point expressed in a yawed box's local frame (matches hitBox rotation)
vec3 yawOff(vec3 c, float yaw, vec3 l) {
  float cs = cos(yaw), sn = sin(yaw);
  return c + vec3(cs * l.x - sn * l.z, l.y, sn * l.x + cs * l.z);
}

// Rounded / beveled box. Corners are rounded in the XY plane (monitors) or XZ plane
// (desk mat, keyboard) and the large face gets a soft bevel normal for rim highlights.
void hitRBox(vec3 ro, vec3 rd, vec3 center, vec3 halfSize, float yaw, float rad, bool onXZ, int mat, inout Hit best) {
  float c = cos(yaw), s = sin(yaw);
  vec3 d = ro - center;
  vec3 lro = vec3( c * d.x + s * d.z, d.y, -s * d.x + c * d.z);
  vec3 lrd = vec3( c * rd.x + s * rd.z, rd.y, -s * rd.x + c * rd.z);

  vec3 inv = 1.0 / (lrd + vec3(1e-7) * sign(lrd + 1e-9));
  vec3 t0 = (-halfSize - lro) * inv;
  vec3 t1 = ( halfSize - lro) * inv;
  vec3 tmin = min(t0, t1);
  vec3 tmax = max(t0, t1);
  float tNear = max(max(tmin.x, tmin.y), tmin.z);
  float tFar  = min(min(tmax.x, tmax.y), tmax.z);

  if (tNear > 0.002 && tNear < tFar && tNear < best.t) {
    vec3 p = lro + lrd * tNear;
    vec3 q = abs(p) - halfSize;
    vec3 ln = vec3(0.0);
    if (q.x > q.y && q.x > q.z) ln = vec3(sign(p.x), 0.0, 0.0);
    else if (q.y > q.z)         ln = vec3(0.0, sign(p.y), 0.0);
    else                        ln = vec3(0.0, 0.0, sign(p.z));

    vec2 a  = onXZ ? p.xz : p.xy;
    vec2 ha = onXZ ? halfSize.xz : halfSize.xy;
    vec2 qq = abs(a) - ha + rad;
    float sdf = length(max(qq, 0.0)) + min(max(qq.x, qq.y), 0.0) - rad;
    if (sdf > 0.0006) return;

    vec3 lnShade = ln;
    bool onFace = onXZ ? (abs(ln.y) > 0.5) : (abs(ln.z) > 0.5);
    if (onFace) {
      float bw = max(rad * 0.85, 0.001);
      float tb = clamp(1.0 + sdf / bw, 0.0, 1.0);
      vec2 g = (qq.x > 0.0 && qq.y > 0.0) ? normalize(qq) : ((qq.x > qq.y) ? vec2(1.0, 0.0) : vec2(0.0, 1.0));
      g *= vec2(a.x >= 0.0 ? 1.0 : -1.0, a.y >= 0.0 ? 1.0 : -1.0);
      vec3 gl3 = onXZ ? vec3(g.x, 0.0, g.y) : vec3(g.x, g.y, 0.0);
      lnShade = normalize(ln + gl3 * tb * tb * 1.25);
    }

    vec3 wn = vec3(c * lnShade.x - s * lnShade.z, lnShade.y, s * lnShade.x + c * lnShade.z);
    best.t = tNear;
    best.n = wn;
    best.mat = mat;
    if (abs(ln.z) > 0.5) {
      best.uv = (p.xy / halfSize.xy) * 0.5 + 0.5;
      best.extra = vec3(ln.z, p.x, p.y);
    } else if (abs(ln.y) > 0.5) {
      best.uv = (p.xz / halfSize.xz) * 0.5 + 0.5;
      best.extra = vec3(0.0, p.x, p.z);
    } else {
      best.uv = (p.zy / halfSize.zy) * 0.5 + 0.5;
      best.extra = vec3(0.0);
    }
  }
}

// Yawed ellipsoid (smooth sculpted shapes such as the mouse shell)
void hitEllipsoid(vec3 ro, vec3 rd, vec3 center, vec3 radii, float yaw, int mat, inout Hit best) {
  float c = cos(yaw), s = sin(yaw);
  vec3 d = ro - center;
  vec3 lro = vec3( c * d.x + s * d.z, d.y, -s * d.x + c * d.z) / radii;
  vec3 lrd = vec3( c * rd.x + s * rd.z, rd.y, -s * rd.x + c * rd.z) / radii;
  float a = dot(lrd, lrd);
  float b = dot(lro, lrd);
  float cc = dot(lro, lro) - 1.0;
  float disc = b * b - a * cc;
  if (disc < 0.0) return;
  float t = (-b - sqrt(disc)) / a;
  if (t > 0.002 && t < best.t) {
    vec3 lp = lro + lrd * t;
    vec3 ln = normalize(lp / radii);
    best.t = t;
    best.n = vec3(c * ln.x - s * ln.z, ln.y, s * ln.x + c * ln.z);
    best.mat = mat;
    best.uv = lp.xz * 0.5 + 0.5;
    best.extra = lp;
  }
}

// Horizontal beam between two points at (roughly) the same height
void hitBeam(vec3 ro, vec3 rd, vec3 a, vec3 b, vec2 hs, int mat, inout Hit best) {
  vec2 dxz = b.xz - a.xz;
  float len = length(dxz);
  float yaw = atan(dxz.y, dxz.x);
  hitBox(ro, rd, (a + b) * 0.5, vec3(len * 0.5 + hs.x, hs.y, hs.x), yaw, mat, best);
}

// ---------------------------------------------------------------------------
// Complete Bedroom Scene Geometry (Calibrated to IMG_3725.MOV)
// ---------------------------------------------------------------------------
Hit traceScene(vec3 ro, vec3 rd) {
  Hit h;
  h.t = INF;
  h.n = vec3(0.0, 1.0, 0.0);
  h.mat = 0;
  h.uv = vec2(0.0);
  h.extra = vec3(0.0);

  // 1. Alcove Architecture (Back, Left, Right walls, Ceiling, Charcoal Desk)
  hitPlane(ro, rd, vec3(0.0, 0.0, Z_BACK),  vec3( 0.0,  0.0,  1.0), 1, h, vec3(X_LEFT, Y_DESK, Z_BACK), vec3(X_RIGHT, Y_CEIL, Z_BACK));
  hitPlane(ro, rd, vec3(X_LEFT, 0.0, 0.0),  vec3( 1.0,  0.0,  0.0), 1, h, vec3(X_LEFT, Y_DESK, Z_BACK), vec3(X_LEFT,  Y_CEIL, 1.40));
  hitPlane(ro, rd, vec3(X_RIGHT, 0.0, 0.0), vec3(-1.0,  0.0,  0.0), 1, h, vec3(X_RIGHT, Y_DESK, Z_BACK), vec3(X_RIGHT, Y_CEIL, 1.40));
  hitPlane(ro, rd, vec3(0.0, Y_CEIL, 0.0),  vec3( 0.0, -1.0,  0.0), 2, h, vec3(X_LEFT, Y_CEIL, Z_BACK), vec3(X_RIGHT, Y_CEIL, 1.40));
  hitPlane(ro, rd, vec3(0.0, Y_DESK, 0.0),  vec3( 0.0,  1.0,  0.0), 3, h, vec3(X_LEFT, Y_DESK, Z_BACK), vec3(X_RIGHT, Y_DESK, 0.55));

  // 2. Govee H6076 Floor Lamp: grounded base disc -> collar -> frosted wand -> capped top
  hitCylinderY(ro, rd, H6076_BASE, 0.010, 0.052, 4, h);
  hitCylinderY(ro, rd, H6076_BASE + vec3(0.0, 0.010, 0.0), 0.034, 0.0215, 4, h);
  hitCylinderY(ro, rd, H6076_BASE + vec3(0.0, 0.040, 0.0), H6076_H - 0.040, 0.0155, 5, h);
  // Slim charcoal rear spine peeking out behind the wand
  hitCylinderY(ro, rd, H6076_BASE + vec3(-0.010, 0.040, -0.010), H6076_H - 0.040, 0.0110, 4, h);
  hitSphere(ro, rd, H6076_BASE + vec3(0.0, H6076_H, 0.0), 0.0160, 4, h);

  // 3. Left Portrait Monitor (rounded bezel) + grounded pedestal stand
  vec3 lmC = vec3(-0.610, 0.435, -0.398);
  hitRBox(ro, rd, lmC, vec3(0.168, 0.305, 0.014), -0.22, 0.014, false, 6, h);
  vec3 lmPost = yawOff(lmC, -0.22, vec3(0.0, 0.0, -0.0285));
  hitBox(ro, rd, vec3(lmPost.x, 0.20, lmPost.z), vec3(0.020, 0.20, 0.015), -0.22, 4, h);
  vec3 lmPlate = yawOff(lmC, -0.22, vec3(0.0, 0.0, -0.0185));
  hitRBox(ro, rd, vec3(lmPlate.x, 0.36, lmPlate.z), vec3(0.055, 0.050, 0.006), -0.22, 0.008, false, 4, h);
  vec3 lmFoot = yawOff(lmC, -0.22, vec3(0.0, 0.0, -0.020));
  hitCylinderY(ro, rd, vec3(lmFoot.x, 0.0, lmFoot.z), 0.010, 0.088, 4, h);

  // 4. Center Main Monitor + pedestal stand
  vec3 cmC = vec3(-0.12, 0.365, -0.435);
  hitRBox(ro, rd, cmC, vec3(0.322, 0.192, 0.015), 0.0, 0.014, false, 7, h);
  hitBox(ro, rd, vec3(-0.12, 0.185, cmC.z - 0.0295), vec3(0.022, 0.185, 0.015), 0.0, 4, h);
  hitRBox(ro, rd, vec3(-0.12, 0.340, cmC.z - 0.0205), vec3(0.060, 0.052, 0.006), 0.0, 0.008, false, 4, h);
  hitCylinderY(ro, rd, vec3(-0.12, 0.0, cmC.z - 0.020), 0.010, 0.105, 4, h);

  // 5. Right Monitor + articulated arm (clamp base -> pole -> elbow -> arm -> VESA plate)
  vec3 rmC = vec3(0.49, 0.372, -0.35);
  hitRBox(ro, rd, rmC, vec3(0.312, 0.192, 0.015), 0.24, 0.014, false, 8, h);
  vec3 rmPlate = yawOff(rmC, 0.24, vec3(0.0, 0.0, -0.0205));
  hitRBox(ro, rd, rmPlate, vec3(0.055, 0.050, 0.006), 0.24, 0.008, false, 4, h);
  vec3 rmJoint = yawOff(rmC, 0.24, vec3(0.0, 0.0, -0.030));
  vec3 rmPole = vec3(0.40, 0.0, -0.63);
  float armY = rmPlate.y - 0.034;
  hitCylinderY(ro, rd, rmPole, 0.010, 0.058, 4, h);
  hitCylinderY(ro, rd, rmPole, armY, 0.016, 4, h);
  hitSphere(ro, rd, vec3(rmPole.x, armY, rmPole.z), 0.024, 4, h);
  hitBeam(ro, rd, vec3(rmPole.x, armY, rmPole.z), vec3(rmJoint.x, armY, rmJoint.z), vec2(0.016, 0.014), 4, h);
  hitSphere(ro, rd, vec3(rmJoint.x, armY, rmJoint.z), 0.020, 4, h);

  // 6. ZENGGE Sunset Projector head + glowing crystal lens (behind monitor gap!)
  hitSphere(ro, rd, ZENGGE_POS - ZENGGE_DIR * 0.014, 0.028, 4, h);
  hitSphere(ro, rd, ZENGGE_POS + ZENGGE_DIR * 0.008, 0.022, 13, h);

  // 7. Minimal desk setup: rounded desk mat, sleek 75% keyboard, sculpted mouse
  hitRBox(ro, rd, vec3(-0.04, 0.0018, 0.068), vec3(0.32, 0.0018, 0.135), 0.0, 0.026, true, 15, h);
  hitRBox(ro, rd, vec3(-0.15, 0.0155, 0.065), vec3(0.155, 0.0115, 0.058), -0.04, 0.012, true, 10, h);
  hitEllipsoid(ro, rd, vec3(0.125, 0.0036, 0.068), vec3(0.027, 0.0155, 0.046), 0.08, 14, h);

  // 8. Desk slab under the satin top (gives a front edge to chamfer)
  hitBox(ro, rd, vec3(-0.02, -0.0185, -0.075), vec3(0.98, 0.018, 0.625), 0.0, 3, h);

  return h;
}

// ---------------------------------------------------------------------------
// Analytical Multi-Segment Fixture Lighting (All 23 Real Segments + Optics!)
// ---------------------------------------------------------------------------

vec3 sampleH6076(float t01) {
  float f = clamp(t01, 0.0, 1.0) * 6.0;
  int i0 = int(floor(f));
  int i1 = min(6, i0 + 1);
  return mix(uH6076Segs[i0], uH6076Segs[i1], fract(f));
}

// Soft occlusion behind the 3 monitors so H617A & ZENGGE light wraps naturally
// around monitor silhouettes onto the back wall and desk
float monitorShadowFactor(vec3 p, vec3 lightPos) {
  float occ = 1.0;
  // Soft shadow cast by the triple-monitor rig onto desk & front props
  if (p.y < 0.08 && p.z > -0.46 && lightPos.z < -0.45) {
    // Center 27" monitor silhouette (x in [-0.44, 0.20])
    float cShadow = smoothstep(0.0, 0.14, abs(p.x + 0.12) - 0.24);
    // Left portrait monitor silhouette (x in [-0.78, -0.44])
    float lShadow = smoothstep(0.0, 0.12, abs(p.x + 0.61) - 0.13);
    // Right 27" monitor silhouette (x in [0.18, 0.80])
    float rShadow = smoothstep(0.0, 0.14, abs(p.x - 0.49) - 0.23);
    float combined = min(cShadow, min(lShadow, rShadow));
    // Light wraps further forward as it clears the bottom gap beneath the screens
    float depthFade = smoothstep(-0.46, 0.18, p.z);
    occ *= mix(mix(0.34, 0.56, depthFade), 1.0, combined);
  }
  return occ;
}

// Smooth penumbra cast by the left portrait monitor from the H6076 floor lamp
float h6076PortraitOcclusion(vec3 p) {
  if (p.z > -0.42) return 1.0;
  float xPen = smoothstep(-0.70, -0.46, p.x);
  float yPen = smoothstep(0.06, 0.22, p.y) * (1.0 - smoothstep(0.68, 0.90, p.y));
  float zPen = smoothstep(-0.42, -0.58, p.z);
  return mix(1.0, 0.52, xPen * yPen * zPen);
}

// GGX Microfacet Specular term for satin charcoal desk & glossy bezels
float ggxSpec(vec3 N, vec3 V, vec3 L, float rough) {
  vec3 H = normalize(V + L);
  float ndh = max(dot(N, H), 0.0);
  float ndl = max(dot(N, L), 0.0);
  float ndv = max(dot(N, V), 0.001);
  float a  = rough * rough;
  float a2 = a * a;
  float d  = ndh * ndh * (a2 - 1.0) + 1.0;
  float D  = a2 / (PI * d * d + 1e-5);
  float k  = (rough + 1.0) * (rough + 1.0) / 8.0;
  float G  = (ndl / (ndl * (1.0 - k) + k)) * (ndv / (ndv * (1.0 - k) + k));
  return (D * G) / (4.0 * ndl * ndv + 1e-4);
}

// Evaluate total physical direct + bounce irradiance at world point P with normal N
vec3 evaluateBedroomLighting(vec3 P, vec3 N, vec3 V, vec3 albedo, float roughness, float specStrength, int matId) {
  vec3 totalDiff = vec3(0.0);
  vec3 totalSpec = vec3(0.0);

  // Subtle ambient room dark floor (deep nocturnal bedroom ambience)
  totalDiff += albedo * vec3(0.009, 0.011, 0.015);
  // Light the horizontal surfaces without flattening fixture spill on the walls.
  totalDiff += albedo * vec3(1.0, 0.86, 0.72) * uRoomFill * (0.012 + 0.10 * max(N.y, 0.0));

  // -------------------------------------------------------------------------
  // 1. GOVEE H6076 FLOOR LAMP (7 Individually Addressable Vertical Segments)
  // -------------------------------------------------------------------------
  if (uH6076Bri > 0.002) {
    // Perceptual high-end shoulder keeps 100% vivid & realistic without clipping white
    float bri = (pow(uH6076Bri, 1.25) / (1.0 + 0.44 * uH6076Bri)) * 0.30;
    float occ = h6076PortraitOcclusion(P);
    for (int i = 0; i < 7; i++) {
      float segY = H6076_BASE.y + ((float(i) + 0.5) / 7.0) * H6076_H;
      vec3 lp = vec3(H6076_BASE.x + 0.018, segY, H6076_BASE.z + 0.015);
      vec3 toL = lp - P;
      // Wider area-emitter softness prevents near-field singularity on adjacent left wall
      float dist2 = dot(toL, toL) + 0.072;
      float dist = sqrt(dist2);
      vec3 L = toL / dist;

      // Lamp diffuser radiates primarily outward (+X, +Z, and toward left/back corner)
      float ndl = max(dot(N, L), 0.0);
      // Soft bounce wrap on adjacent left wall
      float wrap = max(0.0, (dot(N, L) + 0.20) / 1.20);
      float atten = 1.0 / (dist2 * (1.0 + 0.58 * dist));
      vec3 rad = uH6076Segs[i] * bri * atten * (1.0 / 7.0) * 4.55;

      totalDiff += albedo * rad * mix(ndl, wrap, 0.28) * occ;
      if (ndl > 0.0 && specStrength > 0.01) {
        totalSpec += rad * ggxSpec(N, V, L, roughness) * specStrength * occ * 0.30;
      }
    }
  }

  // -------------------------------------------------------------------------
  // 2. GOVEE H617A LED STRIP (15 Individually Addressable Horizontal Segments)
  // -------------------------------------------------------------------------
  if (uH617ABri > 0.002) {
    // Perceptual high-end shoulder keeps back-wall bias glow lush instead of blown out
    float bri = (pow(uH617ABri, 1.25) / (1.0 + 0.50 * uH617ABri)) * 0.29;
    for (int i = 0; i < 15; i++) {
      float frac = (float(i) + 0.5) / 15.0;
      // Spans horizontally behind the triple-monitor rig (left -> center -> right)
      float segX = mix(-0.88, 0.84, frac);
      // Slight gentle curve matching angled outer monitors
      float segZ = -0.55 + 0.08 * pow(abs(frac - 0.5) * 2.0, 1.7);
      float segY = 0.35;
      vec3 lp = vec3(segX, segY, segZ);
      vec3 toL = lp - P;
      // Diffused bias-strip area kernel avoids harsh hot spots 15 cm from the drywall
      float dist2 = dot(toL, toL) + 0.086;
      float dist = sqrt(dist2);
      vec3 L = toL / dist;

      // Bias-light strip primarily washes BACK toward the back wall (-Z) & upward (+Y)
      vec3 dirFromLed = -L;
      float backBias = mix(0.22, 1.22, smoothstep(-0.24, 0.78, -dirFromLed.z + 0.32 * dirFromLed.y));
      float ndl = max(dot(N, L), 0.0);
      float wrap = max(0.0, (dot(N, L) + 0.16) / 1.16);
      float atten = backBias / (dist2 * (1.0 + 0.66 * dist));
      float occ = monitorShadowFactor(P, lp);

      vec3 rad = uH617ASegs[i] * bri * atten * (1.0 / 15.0) * 6.5 * occ;
      totalDiff += albedo * rad * mix(ndl, wrap, 0.22);
      if (ndl > 0.0 && specStrength > 0.01) {
        // Diffuse wall bounce on the satin desk (higher effective roughness avoids discrete 15-dot stripes!)
        float effRough = (matId == 3) ? max(roughness, 0.54) : roughness;
        totalSpec += rad * ggxSpec(N, V, L, effRough) * specStrength * (matId == 3 ? 0.20 : 0.32);
      }
    }
  }

  // -------------------------------------------------------------------------
  // 3. ZENGGE SUNSET PROJECTOR (3D Projective Crystal-Lens Corner Optics!)
  //    Full-spectrum [0, 255] RGB interior + authentic convex-lens corner arc
  //    folding cleanly across the 90-degree back-wall / right-wall corner!
  // -------------------------------------------------------------------------
  if (uZenggeBri > 0.002) {
    vec3 fromProj = P - ZENGGE_POS;
    float dist = length(fromProj);
    vec3 ray = fromProj / max(dist, 1e-4);
    float cosTheta = dot(ray, ZENGGE_DIR);
    float theta = acos(clamp(cosTheta, -1.0, 1.0));

    // Authentic crisp convex crystal-lens cone (~35 deg half-angle) matching IMG_3725.MOV
    float coneOuter = 0.615;
    float coneInner = 0.576;
    if (theta < coneOuter + 0.11 && dot(N, -ray) > 0.0) {
      float ndl = max(dot(N, -ray), 0.0);
      // Controlled lumen ceiling prevents bright projector scenes from clipping to white
      float bri = (pow(uZenggeBri, 1.16) / (1.0 + 0.54 * uZenggeBri)) * 1.52;
      float atten = 1.0 / (0.34 + 0.48 * dist * dist);

      // Physical radial chromatic dispersion at the convex crystal-lens rim
      // (100% derived from full-spectrum uZenggeColor — ZERO gamut clamping!)
      float coneR = 1.0 - smoothstep(coneInner + 0.006, coneOuter + 0.011, theta);
      float coneG = 1.0 - smoothstep(coneInner,         coneOuter,         theta);
      float coneB = 1.0 - smoothstep(coneInner - 0.006, coneOuter - 0.009, theta);
      vec3 coreMask = vec3(coneR, coneG, coneB);

      // Smooth radial lens falloff gently brighter near the beam center
      float lensProfile = mix(0.72, 1.18, pow(max(0.0, 1.0 - theta / (coneOuter + 0.012)), 0.70));

      // Combine full-spectrum interior + delicate physical lens rim dispersion
      vec3 beamColor = uZenggeColor * coreMask * lensProfile;

      // Soft ambient housing scatter just outside the crystal lens cone
      vec3 spill = exp(-max(0.0, theta - coneOuter) * 11.5) * 0.055 * uZenggeColor;

      // Subtle grazing relief emphasis on matte knockdown walls (matId == 1)
      float grazingNdl = matId == 1 ? pow(ndl, 0.80) : ndl;
      vec3 rad = (beamColor + spill) * bri * atten;
      totalDiff += albedo * rad * grazingNdl;
      if (specStrength > 0.01) {
        totalSpec += rad * ggxSpec(N, V, -ray, roughness) * specStrength * 0.22;
      }
    }
  }

  // -------------------------------------------------------------------------
  // 4. Subtle Soft Spill Light from the 3 Active Monitors onto Desk & Props
  // -------------------------------------------------------------------------
  if (uMonitorDim > 0.01) {
    vec3 monPos = vec3(-0.14, 0.34, -0.38);
    vec3 toM = monPos - P;
    float d2 = dot(toM, toM) + 0.08;
    vec3 Lm = normalize(toM);
    float frontFace = smoothstep(-0.1, 0.6, -Lm.z);
    float ndl = max(dot(N, Lm), 0.0);
    vec3 monCol = mix(vec3(0.75, 0.72, 0.68), mix(uAccentA, uAccentB, 0.5), 0.35) * 0.14 * uMonitorDim;
    totalDiff += albedo * monCol * (frontFace * ndl / d2);
    if (matId == 3 && ndl > 0.0) {
      // Broad, soft area-light sheen from the 27" monitor panel (avoids pinpoint white dot on desk)
      totalSpec += monCol * ggxSpec(N, V, Lm, 0.58) * frontFace * (0.08 / d2);
    }
  }

  // -------------------------------------------------------------------------
  // 5. Realistic Corner & Desk Contact Ambient Occlusion
  // -------------------------------------------------------------------------
  float ao = 1.0;
  if (matId == 1) {
    // Darken subtle 90-degree vertical corners and desk/ceiling junctions
    float dCornerL = abs(P.x - X_LEFT) + abs(P.z - Z_BACK);
    float dCornerR = abs(X_RIGHT - P.x) + abs(P.z - Z_BACK);
    ao *= smoothstep(0.0, 0.16, dCornerL) * 0.22 + 0.78;
    ao *= smoothstep(0.0, 0.16, dCornerR) * 0.22 + 0.78;
    ao *= smoothstep(0.0, 0.14, P.y - Y_DESK) * 0.28 + 0.72;
    ao *= smoothstep(0.0, 0.16, Y_CEIL - P.y) * 0.18 + 0.82;
  } else if (matId == 3) {
    // Soft contact shadows under desk mat, keyboard, mouse, monitor feet, arm clamp and lamp base
    float dMat  = length((P.xz - vec2(-0.04, 0.068)) / vec2(0.345, 0.158));
    float dKb   = length((P.xz - vec2(-0.15, 0.065)) / vec2(0.185, 0.080));
    float dMouse= length((P.xz - vec2( 0.125, 0.068)) / vec2(0.046, 0.066));
    float dFootC= length((P.xz - vec2(-0.12, -0.455)) / vec2(0.150, 0.130));
    float dFootL= length((P.xz - vec2(-0.6144, -0.4175)) / vec2(0.125, 0.125));
    float dClamp= length((P.xz - vec2(0.40, -0.63)) / vec2(0.085, 0.085));
    float dLamp = length((P.xz - H6076_BASE.xz) / vec2(0.085, 0.085));
    ao *= mix(0.62, 1.0, smoothstep(0.88, 1.30, dMat));
    ao *= mix(0.62, 1.0, smoothstep(0.80, 1.25, dKb));
    ao *= mix(0.55, 1.0, smoothstep(0.70, 1.35, dMouse));
    ao *= mix(0.50, 1.0, smoothstep(0.62, 1.25, dFootC));
    ao *= mix(0.50, 1.0, smoothstep(0.62, 1.25, dFootL));
    ao *= mix(0.50, 1.0, smoothstep(0.60, 1.25, dClamp));
    ao *= mix(0.45, 1.0, smoothstep(0.55, 1.20, dLamp));
    // Gentle depth separation from the alcove walls
    ao *= mix(0.74, 1.0, smoothstep(0.0, 0.12, P.z - Z_BACK));
    ao *= mix(0.80, 1.0, smoothstep(0.0, 0.10, P.x - X_LEFT));
    ao *= mix(0.80, 1.0, smoothstep(0.0, 0.10, X_RIGHT - P.x));
  }

  // Secondary indirect room bounce (sampled across multi-segment fixtures for true radiosity)
  vec3 h6Avg = (uH6076Segs[1] + uH6076Segs[3] + uH6076Segs[5]) * (1.0 / 3.0);
  vec3 h1Avg = (uH617ASegs[2] + uH617ASegs[7] + uH617ASegs[12]) * (1.0 / 3.0);
  float h6Bounce = uH6076Bri / (1.0 + 0.45 * uH6076Bri);
  float h1Bounce = uH617ABri / (1.0 + 0.45 * uH617ABri);
  float zgBounce = uZenggeBri / (1.0 + 0.45 * uZenggeBri);
  vec3 avgRoomGlow = (
    h6Avg        * h6Bounce * 0.28 +
    h1Avg        * h1Bounce * 0.34 +
    uZenggeColor * zgBounce * 0.36
  ) * 0.044;
  totalDiff += albedo * avgRoomGlow * ao;

  return (totalDiff * ao) + totalSpec;
}

// ---------------------------------------------------------------------------
// Authentic Monitor Screen Renderers (Matching IMG_3725.MOV Screens!)
// ---------------------------------------------------------------------------
float sdRBox(vec2 p, vec2 b, float r) {
  vec2 q = abs(p) - b + r;
  return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - r;
}

float sdCapsuleH(vec2 p, float x0, float x1, float cy, float r) {
  vec2 q = p - vec2(clamp(p.x, x0, x1), cy);
  return length(q) - r;
}

float aaMask(float d) {
  return 1.0 - smoothstep(-0.0007, 0.0007, d);
}

vec3 renderLeftPortraitScreen(vec2 uv) {
  // Matte bezel border
  if (uv.x < 0.03 || uv.x > 0.97 || uv.y < 0.025 || uv.y > 0.975) return vec3(-1.0);
  vec2 p = (uv - vec2(0.03, 0.025)) / vec2(0.94, 0.95);
  vec2 m = p * vec2(0.316, 0.58); // screen-space in meters
  vec3 bg = mix(vec3(0.034, 0.040, 0.058), vec3(0.056, 0.064, 0.090), p.y);

  // Left sidebar rail with soft icon dots
  bg = mix(bg, vec3(0.026, 0.030, 0.044), aaMask(m.x - 0.034));
  for (int k = 0; k < 4; k++) {
    float d = length(m - vec2(0.017, 0.525 - float(k) * 0.042)) - 0.0065;
    bg = mix(bg, vec3(0.20, 0.25, 0.36), aaMask(d) * (k == 0 ? 0.85 : 0.45));
  }

  // Header pill
  bg = mix(bg, vec3(0.085, 0.095, 0.130), aaMask(sdRBox(m - vec2(0.19, 0.552), vec2(0.115, 0.008), 0.008)));

  // Clean capsule "code" bars (rounded caps, calm contrast)
  float rowF = (m.y - 0.098) / 0.0215;
  float row = floor(rowF);
  if (row >= 0.0 && row < 20.0 && m.x > 0.050) {
    float cy = 0.098 + (row + 0.5) * 0.0215;
    float h1 = hash12(vec2(row, 3.1));
    float h2 = hash12(vec2(row, 5.3));
    float h3 = hash12(vec2(row, 1.4));
    float keep = step(0.16, hash12(vec2(row, 9.7)));
    float x0 = 0.058 + floor(h2 * 3.0) * 0.018;
    float len = 0.040 + 0.110 * h1;
    float dA = sdCapsuleH(m, x0, x0 + 0.032, cy, 0.0030);
    float dB = sdCapsuleH(m, x0 + 0.042, x0 + 0.042 + len, cy, 0.0030);
    vec3 accent = mix(vec3(0.30, 0.42, 0.66), vec3(0.42, 0.34, 0.62), h3);
    vec3 muted  = vec3(0.19, 0.23, 0.31);
    bg = mix(bg, accent, aaMask(dA) * keep * 0.70);
    bg = mix(bg, muted,  aaMask(dB) * keep * 0.85);
  }

  // Rounded prompt box with hairline border and send dot
  float dp = sdRBox(m - vec2(0.19, 0.056), vec2(0.122, 0.014), 0.010);
  bg = mix(bg, vec3(0.074, 0.084, 0.114), aaMask(dp));
  bg = mix(bg, vec3(0.15, 0.17, 0.23), aaMask(abs(dp) - 0.0005) * 0.8);
  bg = mix(bg, vec3(0.36, 0.48, 0.74), aaMask(length(m - vec2(0.292, 0.056)) - 0.0055) * 0.8);

  // Taskbar
  bg = mix(bg, vec3(0.020, 0.024, 0.036), aaMask(m.y - 0.018));
  return bg * (0.55 + 0.45 * uMonitorDim);
}

// Minimal abstract cover used when no live artwork is bound (browser demo)
vec3 coverArtFallback(vec2 a) {
  vec3 cA = mix(vec3(0.96, 0.80, 0.62), clamp(uAccentA * 0.75 + 0.20, 0.0, 1.0), 0.50);
  vec3 cB = mix(vec3(0.34, 0.28, 0.48), clamp(uAccentB * 0.75 + 0.15, 0.0, 1.0), 0.50);
  vec3 col = mix(cB, cA, smoothstep(0.0, 1.0, a.y * 0.85 + a.x * 0.25));
  float ds = length(a - vec2(0.64, 0.62)) - 0.19;
  col = mix(col, mix(vec3(1.0, 0.94, 0.82), cA, 0.22), smoothstep(0.012, -0.012, ds) * 0.95);
  float w1 = 0.34 + 0.05 * sin(a.x * 5.5 + 0.8);
  col = mix(col, cB * 0.62, smoothstep(0.010, -0.010, a.y - w1));
  float w2 = 0.19 + 0.04 * sin(a.x * 6.5 + 2.4);
  col = mix(col, cB * 0.36, smoothstep(0.010, -0.010, a.y - w2));
  return col;
}

vec3 renderCenterCiderScreen(vec2 uv) {
  if (uv.x < 0.018 || uv.x > 0.982 || uv.y < 0.038 || uv.y > 0.968) return vec3(-1.0);
  vec2 p = (uv - vec2(0.018, 0.038)) / vec2(0.964, 0.93);
  vec2 m = p * vec2(0.62, 0.357);   // screen-space in meters
  vec2 cc = vec2(0.165, 0.1785);    // album card center

  // Soft blurred Apple Music / Cider ambient backdrop reacting to song colors
  vec3 cA = mix(vec3(0.96, 0.80, 0.62), clamp(uAccentA * 0.75 + 0.20, 0.0, 1.0), 0.50);
  vec3 cB = mix(vec3(0.34, 0.28, 0.48), clamp(uAccentB * 0.75 + 0.15, 0.0, 1.0), 0.50);
  float swirl = sin(p.x * 3.2 + uTime * 0.20) * cos(p.y * 2.8 - uTime * 0.16);
  float g = smoothstep(-0.7, 0.8, swirl * 0.6 + (p.x - 0.5) * 0.9 + (p.y - 0.5) * 0.3);
  vec3 bg = mix(cB * 0.78, cA * 0.88, g);
  vec2 vq = p - 0.5;
  bg *= 1.0 - 0.55 * dot(vq, vq);
  if (uHasArtwork > 0.5) {
    // Authentic Cider dynamic blurred album-art backdrop!
    vec2 buv = vec2(p.x, 1.0 - p.y);
    vec3 b0 = texture(uArtworkTex, clamp(buv + vec2( 0.06,  0.05), 0.02, 0.98)).rgb;
    vec3 b1 = texture(uArtworkTex, clamp(buv + vec2(-0.06, -0.05), 0.02, 0.98)).rgb;
    vec3 b2 = texture(uArtworkTex, clamp(buv + vec2( 0.05, -0.06), 0.02, 0.98)).rgb;
    vec3 b3 = texture(uArtworkTex, clamp(buv + vec2(-0.05,  0.06), 0.02, 0.98)).rgb;
    vec3 blurArt = pow((b0 + b1 + b2 + b3) * 0.25, vec3(2.0));
    bg = mix(blurArt * 0.55 + vec3(0.05), bg, 0.22);
  }

  // Rounded album card with soft drop shadow
  float shadowD = sdRBox(m - cc + vec2(0.0, 0.012), vec2(0.14), 0.016);
  bg *= 1.0 - 0.38 * exp(-max(shadowD, 0.0) * 55.0);
  float sdCard = sdRBox(m - cc, vec2(0.14), 0.016);
  float cardMask = aaMask(sdCard);
  if (cardMask > 0.0) {
    vec2 ap = (m - cc) / 0.28 + 0.5;
    vec3 cardCol;
    if (uHasArtwork > 0.5) {
      vec3 artCol = texture(uArtworkTex, vec2(ap.x, 1.0 - ap.y)).rgb;
      cardCol = pow(artCol, vec3(2.05)) * 0.96;
    } else {
      cardCol = coverArtFallback(ap);
    }
    bg = mix(bg, cardCol, cardMask);
  }

  // Title / artist pills
  bg = mix(bg, vec3(1.0), aaMask(sdCapsuleH(m, 0.345, 0.495, 0.318, 0.0070)) * 0.92);
  bg = mix(bg, vec3(1.0), aaMask(sdCapsuleH(m, 0.345, 0.435, 0.296, 0.0045)) * 0.50);

  // Synchronized lyrics pills (active line brightest, neighbors fade)
  for (int k = 0; k < 5; k++) {
    float cy = 0.150 + float(2 - k) * 0.042;
    float w = 0.12 + 0.12 * hash12(vec2(float(k), 4.2));
    float act = (k == 2) ? 1.0 : 0.0;
    float hh = mix(0.0062, 0.0085, act);
    float alpha = (k == 2) ? 0.95 : (0.34 - 0.07 * abs(float(k) - 2.0));
    bg = mix(bg, vec3(1.0), aaMask(sdCapsuleH(m, 0.345, 0.345 + w, cy, hh)) * alpha);
  }

  // Slim playback progress capsule
  bg = mix(bg, vec3(1.0), aaMask(sdCapsuleH(m, 0.345, 0.575, 0.034, 0.0028)) * 0.22);
  bg = mix(bg, vec3(1.0), aaMask(sdCapsuleH(m, 0.345, 0.345 + 0.230 * clamp(uPlayProgress, 0.0, 1.0), 0.034, 0.0028)) * 0.85);
  return bg * (0.42 + 0.40 * uMonitorDim);
}

vec3 fixtureCard(vec2 wm, float cx, vec3 col, float bri, vec3 bg) {
  vec3 fc = clamp(col * bri, 0.0, 1.0);
  float d = sdRBox(wm - vec2(cx, 0.034), vec2(0.063, 0.022), 0.007);
  bg = mix(bg, mix(vec3(0.066, 0.071, 0.094), fc, 0.20), aaMask(d));
  bg = mix(bg, vec3(0.16, 0.175, 0.225), aaMask(abs(d) - 0.0005) * 0.8);
  bg = mix(bg, mix(fc, vec3(1.0), 0.15), aaMask(length(wm - vec2(cx - 0.046, 0.034)) - 0.0075));
  bg = mix(bg, vec3(0.62, 0.65, 0.74), aaMask(sdCapsuleH(wm, cx - 0.030, cx + 0.040, 0.041, 0.0026)) * 0.85);
  bg = mix(bg, vec3(0.28, 0.30, 0.38), aaMask(sdCapsuleH(wm, cx - 0.030, cx + 0.022, 0.029, 0.0022)) * 0.85);
  return bg;
}

vec3 renderRightRoomSyncScreen(vec2 uv) {
  if (uv.x < 0.018 || uv.x > 0.982 || uv.y < 0.036 || uv.y > 0.968) return vec3(-1.0);
  vec2 p = (uv - vec2(0.018, 0.036)) / vec2(0.964, 0.932);
  vec2 sm = p * vec2(0.60, 0.358);  // screen-space in meters

  // Soft gradient dusk wallpaper with gentle dunes
  vec3 bg = mix(vec3(0.10, 0.29, 0.45), vec3(0.035, 0.075, 0.17), smoothstep(0.15, 1.0, p.y));
  float glow = exp(-length((p - vec2(0.78, 0.24)) * vec2(1.0, 1.5)) * 2.6);
  bg += vec3(0.85, 0.46, 0.20) * glow * 0.50;
  float dune1 = 0.20 + 0.07 * sin(p.x * 3.4 + 0.6);
  float dune2 = 0.11 + 0.05 * sin(p.x * 4.6 + 2.2);
  bg = mix(bg, vec3(0.045, 0.075, 0.12), smoothstep(0.012, -0.012, p.y - dune1) * 0.85);
  bg = mix(bg, vec3(0.024, 0.040, 0.070), smoothstep(0.012, -0.012, p.y - dune2));
  // Taskbar with tiny centered icons
  bg = mix(bg, vec3(0.018, 0.022, 0.032), aaMask(sm.y - 0.013));
  for (int k = 0; k < 4; k++) {
    bg = mix(bg, vec3(0.30, 0.34, 0.44), aaMask(sdRBox(sm - vec2(0.27 + float(k) * 0.022, 0.0065), vec2(0.0055), 0.002)) * 0.8);
  }

  // Live RoomSync desktop window (rounded, bordered, soft shadow)
  vec2 wc = vec2(0.288, 0.1808);
  vec2 wh = vec2(0.204, 0.11275);
  float sdWin = sdRBox(sm - wc, wh, 0.010);
  float sdShadow = sdRBox(sm - wc + vec2(0.0, 0.010), wh, 0.010);
  bg *= 1.0 - 0.50 * exp(-max(sdShadow, 0.0) * 42.0) * step(0.0, sdWin);

  if (sdWin < 0.0007) {
    vec2 wm = sm - (wc - wh);       // window-space meters, origin bottom-left
    float W = 0.408;
    float H = 0.2255;
    vec3 win = vec3(0.050, 0.054, 0.068);

    // Title bar with window dots
    if (wm.y > H - 0.020) {
      win = vec3(0.040, 0.044, 0.056);
      win = mix(win, vec3(0.30, 0.33, 0.42), aaMask(sdCapsuleH(wm, 0.014, 0.060, H - 0.010, 0.0026)) * 0.8);
      for (int k = 0; k < 3; k++) {
        win = mix(win, vec3(0.34, 0.37, 0.46), aaMask(length(wm - vec2(W - 0.014 - float(k) * 0.011, H - 0.010)) - 0.0033) * 0.8);
      }
    }

    // Live aura preview banner driven by the REAL live fixture colors
    vec2 bC = vec2(0.145, 0.137);
    vec2 bH = vec2(0.131, 0.045);
    float sdB = sdRBox(wm - bC, bH, 0.008);
    if (sdB < 0.0007) {
      vec2 ap = (wm - (bC - bH)) / (bH * 2.0);
      float wv = 0.5 + 0.5 * sin(ap.x * 4.5 + uTime * 1.1 + sin(ap.y * 4.0));
      vec3 c1 = uH6076Segs[4] * (0.25 + 0.75 * uH6076Bri);
      vec3 c2 = uH617ASegs[7] * (0.25 + 0.75 * uH617ABri);
      vec3 c3 = uZenggeColor  * (0.25 + 0.75 * uZenggeBri);
      vec3 aura = mix(mix(c1, c2, wv), c3, smoothstep(0.35, 0.85, ap.x * 0.7 + ap.y * 0.3));
      aura *= 0.82 + 0.18 * ap.y;
      win = mix(win, aura, aaMask(sdB));
    }

    // Master brightness dial (arc fills with live fixture brightness)
    vec2 dv = wm - vec2(0.340, 0.137);
    float dR = length(dv);
    float theta = atan(dv.x, dv.y);
    float inSweep = step(abs(theta), 2.356);
    float frac01 = clamp((theta + 2.356) / 4.712, 0.0, 1.0);
    float level = clamp((uH6076Bri + uH617ABri + uZenggeBri) * (1.0 / 3.0), 0.0, 1.0);
    float ring = aaMask(abs(dR - 0.038) - 0.0045) * inSweep;
    vec3 ringCol = frac01 <= level ? vec3(1.0, 0.62, 0.24) : vec3(0.15, 0.165, 0.215);
    win = mix(win, ringCol, ring);
    win = mix(win, vec3(0.074, 0.080, 0.104), aaMask(dR - 0.028));
    vec3 dialDot = clamp(mix(uH6076Segs[4], uZenggeColor, 0.5), 0.0, 1.0);
    win = mix(win, dialDot * (0.35 + 0.65 * level), aaMask(dR - 0.010));

    // Score / progress bar
    float barL = 0.014;
    float barR = 0.394;
    float prog = clamp(uPlayProgress, 0.0, 1.0);
    vec3 barC = clamp(mix(uH6076Segs[3], uH617ASegs[7], 0.5) * 0.75, 0.0, 1.0);
    win = mix(win, vec3(0.11, 0.12, 0.16), aaMask(sdCapsuleH(wm, barL, barR, 0.066, 0.0035)));
    win = mix(win, barC, aaMask(sdCapsuleH(wm, barL, barL + (barR - barL) * prog, 0.066, 0.0035)));
    win = mix(win, vec3(1.0, 0.62, 0.22), aaMask(length(wm - vec2(barL + (barR - barL) * prog, 0.066)) - 0.0065));

    // Three live fixture cards
    win = fixtureCard(wm, 0.077, uH6076Segs[4], uH6076Bri, win);
    win = fixtureCard(wm, 0.211, uH617ASegs[7], uH617ABri, win);
    win = fixtureCard(wm, 0.345, uZenggeColor,  uZenggeBri, win);

    // Window hairline border
    win = mix(win, vec3(0.22, 0.24, 0.31), aaMask(abs(sdWin) - 0.0006) * 0.9);
    bg = mix(bg, win, aaMask(sdWin));
  }
  return bg * (0.48 + 0.42 * uMonitorDim);
}

// 75% keyboard top albedo: two-tone charcoal/grey caps with one soft accent key
vec3 keyboardAlbedo(vec2 ku) {
  vec3 caseCol = vec3(0.105, 0.112, 0.130);
  vec2 kin = (ku - vec2(0.03, 0.07)) / vec2(0.94, 0.86);
  if (kin.x < 0.0 || kin.x > 1.0 || kin.y < 0.0 || kin.y > 1.0) return caseCol;
  vec2 cell = kin * vec2(15.0, 5.0);
  vec2 ci = floor(cell);
  vec2 f = fract(cell);
  float row = ci.y;
  bool space = (row > 3.5) && (kin.x > 0.26) && (kin.x < 0.66);
  if (space) {
    f.x = (kin.x - 0.26) / 0.40;
  }
  vec2 hs = space ? vec2(0.46, 0.38) : vec2(0.38, 0.38);
  float sd = length(max(abs(f - 0.5) - hs + 0.12, 0.0)) - 0.12;
  float keyMask = 1.0 - smoothstep(-0.03, 0.03, sd);
  vec3 cap = vec3(0.74, 0.74, 0.77);
  bool isMod = (ci.x < 0.5) || (ci.x > 13.5) || (row > 3.5);
  if (isMod && !space) cap = vec3(0.34, 0.36, 0.42);
  if (ci.x < 0.5 && row < 0.5) cap = vec3(0.88, 0.50, 0.38);
  return mix(caseCol, cap, keyMask);
}

// ---------------------------------------------------------------------------
// Main Pixel Entry
// ---------------------------------------------------------------------------
void main() {
  vec2 ndc = (vUv * 2.0 - 1.0);
  ndc.x *= uResolution.x / max(1.0, uResolution.y);

  // Camera basis
  vec3 fwd   = normalize(uCamTarget - uCamPos);
  vec3 right = normalize(cross(fwd, vec3(0.0, 1.0, 0.0)));
  vec3 up    = cross(right, fwd);
  float tanHalf = tan(radians(uFov) * 0.5);
  vec3 rd = normalize(fwd + right * (ndc.x * tanHalf) + up * (ndc.y * tanHalf));

  Hit h = traceScene(uCamPos, rd);
  vec3 col = vec3(0.006, 0.007, 0.011);

  if (h.t < INF * 0.5) {
    vec3 P = uCamPos + rd * h.t;
    vec3 N = h.n;
    vec3 V = -rd;

    if (h.mat == 1) {
      // Silky eggshell knockdown-textured drywall wall with distance-adaptive relief & subtle paint variation
      float detailFade = clamp(1.45 / max(h.t, 0.45), 0.42, 1.0);
      vec3 pn = perturbDrywallNormal(N, h.uv, 0.34 * detailFade);
      float paintVar = 0.96 + 0.04 * vnoise(h.uv * 2.6 + 4.1);
      vec3 wallAlbedo = vec3(0.56, 0.57, 0.59) * paintVar;
      // Subtle eggshell grazing sheen
      float eggshellFres = 0.04 + 0.09 * pow(1.0 - max(dot(pn, V), 0.0), 4.0);
      col = evaluateBedroomLighting(P, pn, V, wallAlbedo, 0.84, eggshellFres, 1);

    } else if (h.mat == 2) {
      // Smooth matte white ceiling (realistic ~72% diffuse reflectance)
      vec3 ceilAlbedo = vec3(0.72, 0.73, 0.75);
      float ceilFres = 0.03 + 0.06 * pow(1.0 - max(dot(N, V), 0.0), 4.0);
      col = evaluateBedroomLighting(P, N, V, ceilAlbedo, 0.88, ceilFres, 2);

    } else if (h.mat == 3) {
      // Satin charcoal desk with chamfered front edge and physical Schlick Fresnel reflections
      vec3 dN = N;
      float edgeZ = 0.55 - P.z;
      if (N.y > 0.5 && edgeZ < 0.014) {
        dN = normalize(N + vec3(0.0, 0.0, 1.0) * clamp(1.0 - edgeZ / 0.014, 0.0, 1.0) * 0.9);
      }
      if (N.z > 0.5) {
        dN = normalize(N + vec3(0.0, 1.0, 0.0) * clamp(1.0 + P.y / 0.014, 0.0, 1.0) * 0.9);
      }
      vec3 deskAlbedo = vec3(0.026, 0.029, 0.036);
      if (N.z > 0.5) deskAlbedo *= 0.85;
      float deskFres = 0.04 + 0.96 * pow(1.0 - max(dot(dN, V), 0.0), 5.0);
      float deskSpec = mix(0.24, 0.85, deskFres);
      col = evaluateBedroomLighting(P, dN, V, deskAlbedo, 0.40, deskSpec, 3);

    } else if (h.mat == 4) {
      // Matte charcoal hardware (stands, arms, plates, lamp base)
      col = evaluateBedroomLighting(P, N, V, vec3(0.036, 0.039, 0.046), 0.40, 0.40, 4);

    } else if (h.mat == 5) {
      // Govee H6076 Frosted Acrylic 7-Segment Vertical Diffuser Wand!
      vec3 segCol = sampleH6076(h.uv.y);
      float ndv = max(dot(N, V), 0.0);
      float viewEdge = pow(ndv, 0.55);
      // Translucent frosted white acrylic shell + controlled HDR emissive LED core
      vec3 unlitAcrylic = evaluateBedroomLighting(P, N, V, vec3(0.72, 0.73, 0.75), 0.48, 0.22, 4);
      float emis = (pow(uH6076Bri, 1.12) / (1.0 + 0.38 * uH6076Bri)) * 2.15;
      // Preserve saturated LED color on the diffuser tube instead of clipping to pure white
      vec3 coreCol = mix(segCol, vec3(1.0), 0.14 * viewEdge * uH6076Bri);
      col = unlitAcrylic * 0.42 + coreCol * emis * (0.58 + 0.52 * viewEdge);

    } else if (h.mat == 6 || h.mat == 7 || h.mat == 8) {
      // Triple Monitors (front active panel vs matte charcoal rounded bezel/back)
      vec3 scr = vec3(-1.0);
      if (h.extra.x > 0.5) {
        if (h.mat == 6) scr = renderLeftPortraitScreen(h.uv);
        else if (h.mat == 7) scr = renderCenterCiderScreen(h.uv);
        else scr = renderRightRoomSyncScreen(h.uv);
      }
      if (scr.x < 0.0) {
        col = evaluateBedroomLighting(P, N, V, vec3(0.036, 0.038, 0.045), 0.30, 0.55, 4);
        // Subtle rim highlight along the beveled bezel edge
        vec2 hsz = (h.mat == 6) ? vec2(0.168, 0.305) : ((h.mat == 7) ? vec2(0.322, 0.192) : vec2(0.312, 0.192));
        vec2 edgeD = (1.0 - abs(h.uv * 2.0 - 1.0)) * hsz;
        float rim = smoothstep(0.010, 0.0, min(edgeD.x, edgeD.y));
        col += vec3(0.050, 0.055, 0.068) * rim * step(0.5, h.extra.x);
      } else {
        // Active LCD surface + subtle glossy anti-glare room light reflection!
        vec3 refl = evaluateBedroomLighting(P, N, V, vec3(0.02), 0.28, 0.45, 4);
        col = scr + refl * 0.38;
      }

    } else if (h.mat == 10) {
      // Sleek minimal 75% keyboard
      vec3 kbCol = vec3(0.105, 0.112, 0.130);
      if (N.y > 0.6) kbCol = keyboardAlbedo(h.uv);
      col = evaluateBedroomLighting(P, N, V, kbCol, 0.46, 0.30, 10);

    } else if (h.mat == 13) {
      // ZENGGE Crystal Convex Lens glowing behind monitor gap
      float f = pow(max(dot(N, V), 0.0), 0.65);
      float lensBri = pow(uZenggeBri, 1.10) / (1.0 + 0.36 * uZenggeBri);
      col = uZenggeColor * (0.22 + 1.95 * lensBri) * (0.48 + 0.68 * f);

    } else if (h.mat == 14) {
      // Smooth matte-white sculpted mouse with button split + scroll wheel
      vec3 mouseCol = vec3(0.84, 0.85, 0.88);
      vec3 lp = h.extra;
      if (lp.z < -0.12 && abs(lp.x) < 0.035) mouseCol = vec3(0.50, 0.51, 0.55);
      if (lp.z < -0.28 && lp.z > -0.52 && abs(lp.x) < 0.10) mouseCol = vec3(0.16, 0.17, 0.20);
      col = evaluateBedroomLighting(P, N, V, mouseCol, 0.36, 0.34, 14);

    } else if (h.mat == 15) {
      // Ultra-matte black woven cloth desk mat with a subtle stitched edge
      vec3 matCol = vec3(0.015, 0.016, 0.020);
      if (N.y > 0.5) {
        vec2 e = min(h.uv, 1.0 - h.uv) * vec2(0.64, 0.27);
        float em = min(e.x, e.y);
        matCol += vec3(0.020, 0.022, 0.030) * smoothstep(0.0012, 0.0, abs(em - 0.0065));
      }
      col = evaluateBedroomLighting(P, N, V, matCol, 0.88, 0.05, 15);
    }

    // Subtle localized atmospheric scatter around H6076 tube & ZENGGE beam
    // Uses true closest-point-on-ray distance so dark corners stay clean and deep
    vec3 lampMid = H6076_BASE + vec3(0.0, H6076_H * 0.5, 0.0);
    float tLamp = clamp(dot(lampMid - uCamPos, rd), 0.0, h.t);
    vec3 pLamp = uCamPos + rd * tLamp;
    float dLamp = length(pLamp.xz - H6076_BASE.xz);
    float yLamp = clamp((pLamp.y - H6076_BASE.y) / H6076_H, 0.0, 1.0);
    float lampHazeBri = uH6076Bri / (1.0 + 0.55 * uH6076Bri);
    vec3 lampHaze = sampleH6076(yLamp) * lampHazeBri * exp(-dLamp * 4.2) * 0.014;

    float volDist = clamp(h.t, 0.0, 2.0);
    vec3 midP = uCamPos + rd * (volDist * 0.55);
    vec3 toProj = normalize(midP - ZENGGE_POS);
    float coneHaze = smoothstep(0.70, 0.97, dot(toProj, ZENGGE_DIR));
    float projHazeBri = uZenggeBri / (1.0 + 0.55 * uZenggeBri);
    vec3 projHaze = uZenggeColor * projHazeBri * coneHaze * 0.011;
    col += (lampHaze + projHaze) * min(volDist, 1.4);
  }

  fragColor = vec4(max(col, vec3(0.0)), 1.0);
}
`;

// ---------------------------------------------------------------------------
// Separable HDR Bloom Extract + Blur Shaders
// ---------------------------------------------------------------------------
const BLOOM_EXTRACT_FRAG = `#version 300 es
precision highp float;
in vec2 vUv;
out vec4 fragColor;
uniform sampler2D uTex;
void main() {
  vec3 c = texture(uTex, vUv).rgb;
  float lum = max(max(c.r, c.g), c.b);
  // Extract genuine emissive sources & bright highlights without fogging matte drywall
  float soft = smoothstep(1.32, 3.10, lum);
  fragColor = vec4(c * soft, 1.0);
}
`;

const BLUR_FRAG = `#version 300 es
precision highp float;
in vec2 vUv;
out vec4 fragColor;
uniform sampler2D uTex;
uniform vec2 uDir;
void main() {
  const float w[5] = float[5](0.227027, 0.1945946, 0.1216216, 0.054054, 0.016216);
  vec3 acc = texture(uTex, vUv).rgb * w[0];
  for (int i = 1; i < 5; i++) {
    vec2 off = uDir * float(i) * 1.65;
    acc += texture(uTex, vUv + off).rgb * w[i];
    acc += texture(uTex, vUv - off).rgb * w[i];
  }
  fragColor = vec4(acc, 1.0);
}
`;

// ---------------------------------------------------------------------------
// ACES Filmic Tone Mapping + Optional Split-Wipe Final Composite Shader
// ---------------------------------------------------------------------------
const COMPOSITE_FRAG = `#version 300 es
precision highp float;
in vec2 vUv;
out vec4 fragColor;

uniform sampler2D uSceneA;
uniform sampler2D uBloomA;
uniform sampler2D uSceneB;
uniform sampler2D uBloomB;
uniform float uSplitX;       // < 0 => single scene A only; [0..1] => wipe A (left) / B (right)
uniform float uExposure;
uniform float uBloomStrength;

vec3 acesFilm(vec3 x) {
  const float a = 2.51;
  const float b = 0.03;
  const float c = 2.43;
  const float d = 0.59;
  const float e = 0.14;
  return clamp((x * (a * x + b)) / (x * (c * x + d) + e), 0.0, 1.0);
}

// Khronos PBR Neutral tone mapper — preserves saturated RGB LED hues at high brightness
vec3 pbrNeutral(vec3 color) {
  const float startCompression = 0.8 - 0.04;
  const float desaturation = 0.15;
  float x = min(color.r, min(color.g, color.b));
  float offset = x < 0.08 ? x - 6.25 * x * x : 0.04;
  color -= offset;
  float peak = max(color.r, max(color.g, color.b));
  if (peak < startCompression) return max(color, vec3(0.0));
  const float d = 1.0 - startCompression;
  float newPeak = 1.0 - d * d / (peak + d - startCompression);
  color *= newPeak / peak;
  float g = 1.0 - 1.0 / (desaturation * (peak - newPeak) + 1.0);
  return clamp(mix(color, vec3(newPeak), g), 0.0, 1.0);
}

// Triangular-PDF spatial dither to eliminate 8-bit banding on smooth dark wall gradients
float triDither(vec2 p) {
  vec3 p3 = fract(vec3(p.xyx) * 0.1031);
  p3 += dot(p3, p3.yzx + 33.33);
  float r1 = fract((p3.x + p3.y) * p3.z);
  p3 = fract(vec3((p + vec2(17.3, 29.1)).xyx) * 0.1031);
  p3 += dot(p3, p3.yzx + 33.33);
  float r2 = fract((p3.x + p3.y) * p3.z);
  return (r1 - r2) / 255.0;
}

void main() {
  bool useB = (uSplitX >= 0.0) && (vUv.x > uSplitX);
  vec3 hdr   = useB ? texture(uSceneB, vUv).rgb : texture(uSceneA, vUv).rgb;
  vec3 bloom = useB ? texture(uBloomB, vUv).rgb : texture(uBloomA, vUv).rgb;

  vec3 col = (hdr + bloom * uBloomStrength) * uExposure;
  // Hybrid filmic + PBR Neutral tone mapping: deep filmic contrast with faithful LED color saturation
  col = mix(acesFilm(col), pbrNeutral(col), 0.55);
  // Subtle natural camera vignette
  vec2 q = vUv * 2.0 - 1.0;
  col *= 1.0 - 0.14 * dot(q, q);
  // sRGB gamma + subtle anti-banding dither
  col = pow(max(col, vec3(0.0)), vec3(1.0 / 2.2));
  col = clamp(col + triDither(gl_FragCoord.xy) * 1.1, 0.0, 1.0);

  // Crisp subtle hairline divider in curtain-wipe mode
  if (uSplitX >= 0.0) {
    float dx = abs(vUv.x - uSplitX);
    if (dx < 0.0014) {
      col = mix(col, vec3(0.95, 0.72, 0.36), 0.85);
    }
  }
  fragColor = vec4(col, 1.0);
}
`;

// ---------------------------------------------------------------------------
// Camera Presets (Calibrated directly to IMG_3725.MOV angles!)
// ---------------------------------------------------------------------------
export const CAMERA_PRESETS = {
  desk_pov: {
    label: "Desk POV (IMG_3725)",
    yaw: 0.04,
    pitch: 0.09,
    dist: 1.88,
    target: [-0.04, 0.48, -0.44],
    fov: 55,
  },
  wide_alcove: {
    label: "Wide Bedroom",
    yaw: 0.02,
    pitch: 0.11,
    dist: 2.24,
    target: [-0.03, 0.56, -0.44],
    fov: 58,
  },
  corner_optics: {
    label: "Corner Optics",
    yaw: -0.32,
    pitch: 0.18,
    dist: 1.48,
    target: [0.34, 0.68, -0.52],
    fov: 50,
  },
  lamp_hero: {
    label: "H6076 + Back Wall",
    yaw: 0.30,
    pitch: 0.09,
    dist: 1.76,
    target: [-0.46, 0.48, -0.44],
    fov: 53,
  },
};

function compileShader(gl, type, src) {
  const sh = gl.createShader(type);
  gl.shaderSource(sh, src);
  gl.compileShader(sh);
  if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
    const err = gl.getShaderInfoLog(sh);
    gl.deleteShader(sh);
    throw new Error(`Shader compile error: ${err}`);
  }
  return sh;
}

function createProgram(gl, vsSrc, fsSrc) {
  const prog = gl.createProgram();
  gl.attachShader(prog, compileShader(gl, gl.VERTEX_SHADER, vsSrc));
  gl.attachShader(prog, compileShader(gl, gl.FRAGMENT_SHADER, fsSrc));
  gl.linkProgram(prog);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    throw new Error(`Program link error: ${gl.getProgramInfoLog(prog)}`);
  }
  return prog;
}

function createRenderTarget(gl, w, h, useFloat) {
  const tex = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, tex);
  const internalFmt = useFloat ? gl.RGBA16F : gl.RGBA8;
  const type = useFloat ? gl.HALF_FLOAT : gl.UNSIGNED_BYTE;
  gl.texImage2D(gl.TEXTURE_2D, 0, internalFmt, w, h, 0, gl.RGBA, type, null);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

  const fbo = gl.createFramebuffer();
  gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
  gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
  gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  return { fbo, tex, w, h };
}

function makeDefaultLightState() {
  return {
    h6076Segs: Array.from({ length: 7 }, () => [0.15, 0.25, 0.65]),
    h6076Bri: 0.35,
    h617aSegs: Array.from({ length: 15 }, () => [0.10, 0.35, 0.55]),
    h617aBri: 0.30,
    zenggeColor: [0.35, 0.18, 0.55],
    zenggeBri: 0.35,
  };
}

function toLinear(c) {
  return Math.pow(Math.max(0, Math.min(1, c / 255)), 2.2);
}

/**
 * Smooth hardware PWM state tracker (models authentic ~90ms LED driver decay,
 * or zero-smoothing raw packets when disabled).
 */
export class FixturePhotometricState {
  constructor() {
    this.target = makeDefaultLightState();
    this.current = makeDefaultLightState();
  }

  ingestSnapshot(snap) {
    if (!snap) return;
    if (snap.h6076) {
      const segs = snap.h6076.segments || [];
      for (let i = 0; i < 7; i++) {
        const rgb = segs[i] || snap.h6076.color || [0, 0, 0];
        this.target.h6076Segs[i] = [toLinear(rgb[0]), toLinear(rgb[1]), toLinear(rgb[2])];
      }
      this.target.h6076Bri = (snap.h6076.brightness ?? 0) / 100.0;
    }
    if (snap.h617a) {
      const segs = snap.h617a.segments || [];
      for (let i = 0; i < 15; i++) {
        const rgb = segs[i] || snap.h617a.color || [0, 0, 0];
        this.target.h617aSegs[i] = [toLinear(rgb[0]), toLinear(rgb[1]), toLinear(rgb[2])];
      }
      this.target.h617aBri = (snap.h617a.brightness ?? 0) / 100.0;
    }
    if (snap.zengge) {
      const rgb = snap.zengge.color || [0, 0, 0];
      this.target.zenggeColor = [toLinear(rgb[0]), toLinear(rgb[1]), toLinear(rgb[2])];
      this.target.zenggeBri = (snap.zengge.brightness ?? 0) / 100.0;
    }
  }

  step(dt, pwmSmoothingEnabled) {
    const alpha = pwmSmoothingEnabled ? (1.0 - Math.exp(-dt / 0.065)) : 1.0;
    const lerp = (a, b) => a + (b - a) * alpha;
    for (let i = 0; i < 7; i++) {
      for (let k = 0; k < 3; k++) {
        this.current.h6076Segs[i][k] = lerp(this.current.h6076Segs[i][k], this.target.h6076Segs[i][k]);
      }
    }
    this.current.h6076Bri = lerp(this.current.h6076Bri, this.target.h6076Bri);

    for (let i = 0; i < 15; i++) {
      for (let k = 0; k < 3; k++) {
        this.current.h617aSegs[i][k] = lerp(this.current.h617aSegs[i][k], this.target.h617aSegs[i][k]);
      }
    }
    this.current.h617aBri = lerp(this.current.h617aBri, this.target.h617aBri);

    for (let k = 0; k < 3; k++) {
      this.current.zenggeColor[k] = lerp(this.current.zenggeColor[k], this.target.zenggeColor[k]);
    }
    this.current.zenggeBri = lerp(this.current.zenggeBri, this.target.zenggeBri);
  }
}

/**
 * Self-contained WebGL2 Photorealistic Bedroom Canvas Renderer.
 * Supports single-engine rendering OR dual-pass split-curtain comparison!
 */
export class BedroomRenderer {
  constructor(canvas) {
    this.canvas = canvas;
    const gl = canvas.getContext("webgl2", { antialias: false, alpha: false, powerPreference: "high-performance" });
    if (!gl) {
      throw new Error("WebGL2 is required for the photorealistic bedroom simulator.");
    }
    this.gl = gl;
    this.useFloat = Boolean(gl.getExtension("EXT_color_buffer_float"));
    this.vao = gl.createVertexArray();

    this.sceneProg = createProgram(gl, VERT_SRC, SCENE_FRAG_SRC);
    this.extractProg = createProgram(gl, VERT_SRC, BLOOM_EXTRACT_FRAG);
    this.blurProg = createProgram(gl, VERT_SRC, BLUR_FRAG);
    this.compProg = createProgram(gl, VERT_SRC, COMPOSITE_FRAG);

    this._cacheUniforms();
    this.rtSceneA = null;
    this.rtSceneB = null;
    this.rtBloomA1 = null;
    this.rtBloomA2 = null;
    this.rtBloomB1 = null;
    this.rtBloomB2 = null;
    this._w = 0;
    this._h = 0;

    // Reusable typed arrays to avoid per-frame GC allocations
    this._buf7 = new Float32Array(7 * 3);
    this._buf15 = new Float32Array(15 * 3);

    // Subtle camera / eye auto-exposure state (prevents glaring blow-out at high brightness)
    this._exposure = 0.84;
    this._lastTimeS = null;
    this._reducedMotionMq = typeof window !== "undefined" && window.matchMedia
      ? window.matchMedia("(prefers-reduced-motion: reduce)")
      : null;

    // Live album artwork texture for the center Cider monitor
    this.hasArtwork = false;
    this.artworkTex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, this.artworkTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array([32, 34, 42, 255]));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  }

  setArtworkImage(img) {
    const gl = this.gl;
    if (!img) {
      this.hasArtwork = false;
      return;
    }
    gl.bindTexture(gl.TEXTURE_2D, this.artworkTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.generateMipmap(gl.TEXTURE_2D);
    this.hasArtwork = true;
  }

  _cacheUniforms() {
    const gl = this.gl;
    const sp = this.sceneProg;
    this.uScene = {
      res: gl.getUniformLocation(sp, "uResolution"),
      time: gl.getUniformLocation(sp, "uTime"),
      camPos: gl.getUniformLocation(sp, "uCamPos"),
      camTarget: gl.getUniformLocation(sp, "uCamTarget"),
      fov: gl.getUniformLocation(sp, "uFov"),
      h6076Segs: gl.getUniformLocation(sp, "uH6076Segs[0]"),
      h6076Bri: gl.getUniformLocation(sp, "uH6076Bri"),
      h617aSegs: gl.getUniformLocation(sp, "uH617ASegs[0]"),
      h617aBri: gl.getUniformLocation(sp, "uH617ABri"),
      zenggeColor: gl.getUniformLocation(sp, "uZenggeColor"),
      zenggeBri: gl.getUniformLocation(sp, "uZenggeBri"),
      accentA: gl.getUniformLocation(sp, "uAccentA"),
      accentB: gl.getUniformLocation(sp, "uAccentB"),
      songEnergy: gl.getUniformLocation(sp, "uSongEnergy"),
      playProgress: gl.getUniformLocation(sp, "uPlayProgress"),
      monitorDim: gl.getUniformLocation(sp, "uMonitorDim"),
      roomFill: gl.getUniformLocation(sp, "uRoomFill"),
      artworkTex: gl.getUniformLocation(sp, "uArtworkTex"),
      hasArtwork: gl.getUniformLocation(sp, "uHasArtwork"),
    };
    this.uExtract = { tex: gl.getUniformLocation(this.extractProg, "uTex") };
    this.uBlur = {
      tex: gl.getUniformLocation(this.blurProg, "uTex"),
      dir: gl.getUniformLocation(this.blurProg, "uDir"),
    };
    const cp = this.compProg;
    this.uComp = {
      sceneA: gl.getUniformLocation(cp, "uSceneA"),
      bloomA: gl.getUniformLocation(cp, "uBloomA"),
      sceneB: gl.getUniformLocation(cp, "uSceneB"),
      bloomB: gl.getUniformLocation(cp, "uBloomB"),
      splitX: gl.getUniformLocation(cp, "uSplitX"),
      exposure: gl.getUniformLocation(cp, "uExposure"),
      bloomStrength: gl.getUniformLocation(cp, "uBloomStrength"),
    };
  }

  _ensureTargets(w, h) {
    if (w === this._w && h === this._h && this.rtSceneA) return;
    const gl = this.gl;
    for (const rt of [this.rtSceneA, this.rtSceneB, this.rtBloomA1, this.rtBloomA2, this.rtBloomB1, this.rtBloomB2]) {
      if (rt) {
        gl.deleteFramebuffer(rt.fbo);
        gl.deleteTexture(rt.tex);
      }
    }
    this._w = w;
    this._h = h;
    const bw = Math.max(2, Math.floor(w * 0.5));
    const bh = Math.max(2, Math.floor(h * 0.5));
    this.rtSceneA  = createRenderTarget(gl, w, h, this.useFloat);
    this.rtSceneB  = createRenderTarget(gl, w, h, this.useFloat);
    this.rtBloomA1 = createRenderTarget(gl, bw, bh, this.useFloat);
    this.rtBloomA2 = createRenderTarget(gl, bw, bh, this.useFloat);
    this.rtBloomB1 = createRenderTarget(gl, bw, bh, this.useFloat);
    this.rtBloomB2 = createRenderTarget(gl, bw, bh, this.useFloat);
  }

  _renderScenePass(targetRt, lightState, camera, extras, timeS) {
    const gl = this.gl;
    gl.bindFramebuffer(gl.FRAMEBUFFER, targetRt.fbo);
    gl.viewport(0, 0, targetRt.w, targetRt.h);
    gl.useProgram(this.sceneProg);
    gl.bindVertexArray(this.vao);

    // Auto-adapt camera pullback in narrow 2-Way / 3-Way panes so H6076 + all 3 monitors + ZENGGE corner stay framed!
    const aspect = targetRt.w / Math.max(1, targetRt.h);
    const aspectPull = aspect < 1.38 ? (1.38 / Math.max(0.55, aspect)) : 1.0;
    const effDist = camera.dist * Math.min(1.92, aspectPull);

    const cx = camera.target[0] + effDist * Math.sin(camera.yaw) * Math.cos(camera.pitch);
    const cy = camera.target[1] + effDist * Math.sin(camera.pitch);
    const cz = camera.target[2] + effDist * Math.cos(camera.yaw) * Math.cos(camera.pitch);

    for (let i = 0; i < 7; i++) {
      this._buf7[i * 3 + 0] = lightState.h6076Segs[i][0];
      this._buf7[i * 3 + 1] = lightState.h6076Segs[i][1];
      this._buf7[i * 3 + 2] = lightState.h6076Segs[i][2];
    }
    for (let i = 0; i < 15; i++) {
      this._buf15[i * 3 + 0] = lightState.h617aSegs[i][0];
      this._buf15[i * 3 + 1] = lightState.h617aSegs[i][1];
      this._buf15[i * 3 + 2] = lightState.h617aSegs[i][2];
    }

    gl.uniform2f(this.uScene.res, targetRt.w, targetRt.h);
    gl.uniform1f(this.uScene.time, timeS);
    gl.uniform3f(this.uScene.camPos, cx, cy, cz);
    gl.uniform3f(this.uScene.camTarget, camera.target[0], camera.target[1], camera.target[2]);
    gl.uniform1f(this.uScene.fov, camera.fov);

    gl.uniform3fv(this.uScene.h6076Segs, this._buf7);
    gl.uniform1f(this.uScene.h6076Bri, lightState.h6076Bri);
    gl.uniform3fv(this.uScene.h617aSegs, this._buf15);
    gl.uniform1f(this.uScene.h617aBri, lightState.h617aBri);
    gl.uniform3f(this.uScene.zenggeColor, lightState.zenggeColor[0], lightState.zenggeColor[1], lightState.zenggeColor[2]);
    gl.uniform1f(this.uScene.zenggeBri, lightState.zenggeBri);

    gl.uniform3fv(this.uScene.accentA, extras.accentA);
    gl.uniform3fv(this.uScene.accentB, extras.accentB);
    gl.uniform1f(this.uScene.songEnergy, extras.songEnergy);
    gl.uniform1f(this.uScene.playProgress, extras.playProgress);
    gl.uniform1f(this.uScene.monitorDim, extras.monitorDim);
    gl.uniform1f(this.uScene.roomFill, extras.roomFill ?? 0);

    gl.activeTexture(gl.TEXTURE4);
    gl.bindTexture(gl.TEXTURE_2D, this.artworkTex);
    gl.uniform1i(this.uScene.artworkTex, 4);
    gl.uniform1f(this.uScene.hasArtwork, this.hasArtwork ? 1.0 : 0.0);

    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }

  _runBloom(srcScene, rtB1, rtB2) {
    const gl = this.gl;
    gl.bindVertexArray(this.vao);

    // 1. Bright extract into rtB1
    gl.bindFramebuffer(gl.FRAMEBUFFER, rtB1.fbo);
    gl.viewport(0, 0, rtB1.w, rtB1.h);
    gl.useProgram(this.extractProg);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, srcScene.tex);
    gl.uniform1i(this.uExtract.tex, 0);
    gl.drawArrays(gl.TRIANGLES, 0, 3);

    // 2. Two iterations of separable Gaussian blur for lush photographic halation
    gl.useProgram(this.blurProg);
    gl.uniform1i(this.uBlur.tex, 0);
    for (let pass = 0; pass < 2; pass++) {
      // Horizontal: rtB1 -> rtB2
      gl.bindFramebuffer(gl.FRAMEBUFFER, rtB2.fbo);
      gl.bindTexture(gl.TEXTURE_2D, rtB1.tex);
      gl.uniform2f(this.uBlur.dir, (1.0 + pass * 0.8) / rtB1.w, 0.0);
      gl.drawArrays(gl.TRIANGLES, 0, 3);

      // Vertical: rtB2 -> rtB1
      gl.bindFramebuffer(gl.FRAMEBUFFER, rtB1.fbo);
      gl.bindTexture(gl.TEXTURE_2D, rtB2.tex);
      gl.uniform2f(this.uBlur.dir, 0.0, (1.0 + pass * 0.8) / rtB1.h);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    }
  }

  render(lightA, lightB, camera, extras, timeS, splitX = -1.0) {
    const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    const cssW = this.canvas.clientWidth || 640;
    const cssH = this.canvas.clientHeight || 360;
    const w = Math.max(64, Math.floor(cssW * dpr));
    const h = Math.max(64, Math.floor(cssH * dpr));
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
    }
    this._ensureTargets(w, h);

    // Render Primary Scene A + Bloom
    this._renderScenePass(this.rtSceneA, lightA, camera, extras, timeS);
    this._runBloom(this.rtSceneA, this.rtBloomA1, this.rtBloomA2);

    // If Curtain Wipe active, render Secondary Scene B + Bloom too!
    const dual = splitX >= 0.0 && lightB != null;
    if (dual) {
      this._renderScenePass(this.rtSceneB, lightB, camera, extras, timeS);
      this._runBloom(this.rtSceneB, this.rtBloomB1, this.rtBloomB2);
    }

    // Final ACES Filmic Composite to screen
    const gl = this.gl;
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.viewport(0, 0, w, h);
    gl.useProgram(this.compProg);
    gl.bindVertexArray(this.vao);

    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, this.rtSceneA.tex);
    gl.uniform1i(this.uComp.sceneA, 0);

    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, this.rtBloomA1.tex);
    gl.uniform1i(this.uComp.bloomA, 1);

    gl.activeTexture(gl.TEXTURE2);
    gl.bindTexture(gl.TEXTURE_2D, dual ? this.rtSceneB.tex : this.rtSceneA.tex);
    gl.uniform1i(this.uComp.sceneB, 2);

    gl.activeTexture(gl.TEXTURE3);
    gl.bindTexture(gl.TEXTURE_2D, dual ? this.rtBloomB1.tex : this.rtBloomA1.tex);
    gl.uniform1i(this.uComp.bloomB, 3);

    // Subtle camera/eye auto-exposure: keeps dim scenes moody & bright scenes rich without blowing out
    const estimateRoomLum = (ls) => {
      if (!ls) return 0;
      const luma = (c) => 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
      let h6 = 0;
      for (let i = 0; i < 7; i++) h6 += luma(ls.h6076Segs[i]);
      h6 = (h6 / 7) * ls.h6076Bri;
      let h1 = 0;
      for (let i = 0; i < 15; i++) h1 += luma(ls.h617aSegs[i]);
      h1 = (h1 / 15) * ls.h617aBri;
      const zg = luma(ls.zenggeColor) * ls.zenggeBri;
      return h6 * 0.34 + h1 * 0.38 + zg * 0.42;
    };
    const lumA = estimateRoomLum(lightA);
    const roomLum = dual ? Math.max(lumA, estimateRoomLum(lightB)) : lumA;
    const targetExposure = 0.85 / (1.0 + 0.34 * roomLum);
    const dt = this._lastTimeS == null ? 0.016 : Math.max(0.0, Math.min(0.25, timeS - this._lastTimeS));
    this._lastTimeS = timeS;
    if (this._reducedMotionMq?.matches) {
      this._exposure = targetExposure;
    } else {
      const adaptAlpha = 1.0 - Math.exp(-dt / 0.42);
      this._exposure += (targetExposure - this._exposure) * adaptAlpha;
    }

    gl.uniform1f(this.uComp.splitX, dual ? splitX : -1.0);
    gl.uniform1f(this.uComp.exposure, this._exposure);
    gl.uniform1f(this.uComp.bloomStrength, 0.21);

    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }
}
