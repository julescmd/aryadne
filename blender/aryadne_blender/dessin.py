# Composition de l'image du moteur dans la vue 3D de Blender.
#
# - Une passe « distances » (une fois par image ou par changement de sélection) : pour chaque
#   pixel de l'image du moteur, la distance signée, au sous-pixel près, au bord des objets choisis
#   (contour de sélection) et au bord de tous les objets (bord adouci, comme l'anticrénelage de
#   Blender). Le masque des objets est adouci (flou 3 × 3) puis on mesure la distance à sa ligne de
#   niveau 0,5 : un bord lisse, même quand l'image est réduite pendant le mouvement.
# - La composition : un rectangle plein écran qui écrit la profondeur du moteur (gl_FragDepth) avec
#   le test de profondeur de Blender, le bord adouci et le contour lisse, d'une épaisseur en pixels
#   d'écran fixée par le thème et la taille de l'interface.
# - Si la caméra ou un objet a bougé depuis l'image : une grille qui reprojette l'image (un sommet
#   par pixel), chaque objet avec son propre déplacement.
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector

_shaders = {}
_grilles = {}
_quad = {}

COMMUN = """
float etat_de(float id)
{
  int i = int(id + 0.5);
  ivec2 ts = textureSize(etats, 0);
  if (i <= 0 || i >= ts.x) {
    return 0.0;
  }
  return texelFetch(etats, ivec2(i, 0), 0).r;
}

/* Les couleurs du moteur et du thème sont en sRGB ; le framebuffer de la vue 3D de Blender
 * attend du linéaire (il encode lui-même en sRGB), un framebuffer hors écran non. */
vec4 sortie(vec4 c)
{
  if (lineaire != 0) {
    vec3 lo = c.rgb / 12.92;
    vec3 hi = pow((c.rgb + 0.055) / 1.055, vec3(2.4));
    c.rgb = mix(hi, lo, vec3(lessThanEqual(c.rgb, vec3(0.04045))));
  }
  return c;
}
"""

# ---------- passe des distances ----------


def _bloc_distance(masque, sortie, r):
    """GLSL : distance signée (en pixels de l'image, + dedans) du centre du pixel à la ligne 0,5
    du masque adouci. `masque` : expression GLSL vraie dedans, avec `cl` l'identifiant visible."""
    n = 2 * r + 3
    return """
  {
    float b[%(m2)d];
    for (int y = 0; y < %(m)d; y++) {
      for (int x = 0; x < %(m)d; x++) {
        float s = 0.0;
        for (int dy = 0; dy < 3; dy++) {
          for (int dx = 0; dx < 3; dx++) {
            float cl = cls[(y + dy) * %(n)d + x + dx];
            float w = (dx == 1 ? 0.5 : 0.25) * (dy == 1 ? 0.5 : 0.25);
            s += (%(masque)s) ? w : 0.0;
          }
        }
        b[y * %(m)d + x] = s;
      }
    }
    float dmin = %(r)d.0;
    for (int y = 0; y < %(m)d - 1; y++) {
      for (int x = 0; x < %(m)d - 1; x++) {
        float b00 = b[y * %(m)d + x] - 0.5, b10 = b[y * %(m)d + x + 1] - 0.5;
        float b01 = b[(y + 1) * %(m)d + x] - 0.5, b11 = b[(y + 1) * %(m)d + x + 1] - 0.5;
        vec2 o = vec2(float(x - %(r)d), float(y - %(r)d));
        vec2 pt[4];
        int k = 0;
        if (b00 * b10 < 0.0) { pt[k] = o + vec2(b00 / (b00 - b10), 0.0); k++; }
        if (b10 * b11 < 0.0) { pt[k] = o + vec2(1.0, b10 / (b10 - b11)); k++; }
        if (b01 * b11 < 0.0) { pt[k] = o + vec2(b01 / (b01 - b11), 1.0); k++; }
        if (b00 * b01 < 0.0) { pt[k] = o + vec2(0.0, b00 / (b00 - b01)); k++; }
        for (int i = 0; i + 1 < k; i++) {
          for (int j = i + 1; j < k; j++) {
            vec2 a = pt[i], e = pt[j] - pt[i];
            float t = clamp(dot(-a, e) / max(dot(e, e), 1e-12), 0.0, 1.0);
            dmin = min(dmin, length(a + e * t));
          }
        }
      }
    }
    %(sortie)s = (b[%(r)d * %(m)d + %(r)d] >= 0.5 ? 1.0 : -1.0) * dmin;
  }
""" % {"m": 2 * r + 1, "m2": (2 * r + 1) ** 2, "n": n, "r": r, "masque": masque, "sortie": sortie}


def _source_distances(r):
    n = 2 * r + 3
    return COMMUN + """
void main()
{
  ivec2 ts = textureSize(ids, 0);
  ivec2 c = ivec2(gl_FragCoord.xy);
  float cls[%(n2)d];
  float meilleur = 0.0, etat_m = 0.0, note = -1e9;
  bool pareil = true;
  float premier = -1.0;
  for (int y = 0; y < %(n)d; y++) {
    for (int x = 0; x < %(n)d; x++) {
      ivec2 q = clamp(c + ivec2(x - %(r1)d, y - %(r1)d), ivec2(0), ts - 1);
      float id = texelFetch(ids, q, 0).r;
      float e = etat_de(id);
      if (e < 0.0) {
        id = 0.0; /* objet masqué : comme le fond */
      }
      cls[y * %(n)d + x] = id;
      if (premier < 0.0) {
        premier = id;
      }
      else if (abs(id - premier) > 0.5) {
        pareil = false;
      }
      if (id > 0.5 && e > 0.5) {
        float d2 = float((x - %(r1)d) * (x - %(r1)d) + (y - %(r1)d) * (y - %(r1)d));
        float s = e * 1000.0 - d2;
        if (s > note) {
          note = s;
          meilleur = id;
          etat_m = e;
        }
      }
    }
  }
  float centre = cls[%(r1)d * %(n)d + %(r1)d];
  if (pareil) {
    /* Loin de tout bord */
    float dd = %(r)d.0;
    fragColor = vec4(-dd, (meilleur > 0.5) ? etat_m : 0.0, texelFetch(profondeur, c, 0).r, centre > 0.5 ? dd : -dd);
    if (meilleur > 0.5) {
      fragColor.r = dd;
    }
    return;
  }
  float dsel = -%(r)d.0, dobj;
  if (meilleur > 0.5) {
%(dsel)s
  }
%(dobj)s
  /* Profondeur du côté de l'objet (choisi s'il y en a un) le plus proche : pour le contour et le
   * bord adouci posés sur le fond */
  float pm = 1.0, dm = 1e9;
  for (int y = 0; y < %(n)d; y++) {
    for (int x = 0; x < %(n)d; x++) {
      float cl = cls[y * %(n)d + x];
      bool ok = (meilleur > 0.5) ? abs(cl - meilleur) < 0.5 : cl > 0.5;
      float d2 = float((x - %(r1)d) * (x - %(r1)d) + (y - %(r1)d) * (y - %(r1)d));
      if (ok && d2 < dm) {
        dm = d2;
        pm = texelFetch(profondeur, clamp(c + ivec2(x - %(r1)d, y - %(r1)d), ivec2(0), ts - 1), 0).r;
      }
    }
  }
  fragColor = vec4(dsel, (meilleur > 0.5) ? etat_m : 0.0, pm, dobj);
}
""" % {"n": n, "n2": n * n, "r": r, "r1": r + 1, "dsel": _bloc_distance("abs(cl - meilleur) < 0.5", "dsel", r), "dobj": _bloc_distance("cl > 0.5", "dobj", r)}


# ---------- composition ----------

COMPOSER = """
/* Couleur et profondeur lissées entre les pixels du même objet (image réduite : pas de blocs) */
void lisse(vec2 p, float id, out vec4 c, out float d)
{
  ivec2 ts = textureSize(profondeur, 0);
  vec2 pc = p - 0.5;
  ivec2 b0 = ivec2(floor(pc));
  vec2 f = pc - vec2(b0);
  vec4 sc = vec4(0.0);
  float sd = 0.0, sw = 0.0;
  for (int j = 0; j < 2; j++) {
    for (int i = 0; i < 2; i++) {
      ivec2 q = clamp(b0 + ivec2(i, j), ivec2(0), ts - 1);
      float w = (i == 1 ? f.x : 1.0 - f.x) * (j == 1 ? f.y : 1.0 - f.y);
      if (abs(texelFetch(ids, q, 0).r - id) < 0.5 && w > 0.0) {
        sc += texelFetch(couleur, q, 0) * w;
        sd += texelFetch(profondeur, q, 0).r * w;
        sw += w;
      }
    }
  }
  if (sw > 0.0) {
    c = sc / sw;
    d = sd / sw;
  }
  else {
    ivec2 q = clamp(ivec2(floor(p)), ivec2(0), ts - 1);
    c = texelFetch(couleur, q, 0);
    d = texelFetch(profondeur, q, 0).r;
  }
}

/* Le pixel d'écran au point p (en pixels de l'image du moteur) : rend faux s'il n'y a rien */
bool composer(vec2 p, out vec4 sortie_c, out float sortie_d)
{
  ivec2 ts = textureSize(profondeur, 0);
  vec2 pc = p - 0.5;
  ivec2 b0 = ivec2(floor(pc));
  vec2 f = pc - vec2(b0);
  vec4 s00 = texelFetch(sdf, clamp(b0, ivec2(0), ts - 1), 0);
  vec4 s10 = texelFetch(sdf, clamp(b0 + ivec2(1, 0), ivec2(0), ts - 1), 0);
  vec4 s01 = texelFetch(sdf, clamp(b0 + ivec2(0, 1), ivec2(0), ts - 1), 0);
  vec4 s11 = texelFetch(sdf, clamp(b0 + ivec2(1, 1), ivec2(0), ts - 1), 0);
  vec4 s = mix(mix(s00, s10, f.x), mix(s01, s11, f.x), f.y);
  float dsel = s.r * echelle;
  float dobj = s.a * echelle;
  float etat_s = max(max(s00.g, s10.g), max(s01.g, s11.g));
  float prof_s = s00.g > 0.5 ? s00.b : (s10.g > 0.5 ? s10.b : (s01.g > 0.5 ? s01.b : s11.b));
  float prof_o = s00.b;

  ivec2 q = clamp(ivec2(floor(p)), ivec2(0), ts - 1);
  float id = texelFetch(ids, q, 0).r;
  bool visible = id > 0.5 && etat_de(id) >= 0.0;
  float cov = (bords != 0) ? clamp(0.5 + dobj, 0.0, 1.0) : (visible ? 1.0 : 0.0);
  vec4 base = vec4(0.0);
  float dbase = 1.0;
  bool trouve = false;
  if (visible) {
    lisse(p, id, base, dbase);
    trouve = true;
  }
  else if (cov > 0.0) {
    /* Bord adouci posé sur le fond : couleur et profondeur du pixel d'objet le plus proche */
    float dm = 1e9;
    for (int j = -1; j <= 1; j++) {
      for (int i = -1; i <= 1; i++) {
        ivec2 r = clamp(q + ivec2(i, j), ivec2(0), ts - 1);
        float idr = texelFetch(ids, r, 0).r;
        if (idr > 0.5 && etat_de(idr) >= 0.0) {
          vec2 dv = vec2(r) + 0.5 - p;
          float d2 = dot(dv, dv);
          if (d2 < dm) {
            dm = d2;
            base = texelFetch(couleur, r, 0);
            dbase = texelFetch(profondeur, r, 0).r;
            trouve = true;
          }
        }
      }
    }
    if (!trouve) {
      cov = 0.0;
    }
  }
  float a_obj = trouve ? cov * base.a * alpha : 0.0;
  float a_c = (rayon > 0 && etat_s > 0.5) ? clamp(demi + 0.5 - abs(dsel), 0.0, 1.0) : 0.0;
  vec4 oc = etat_s > 1.5 ? actcol : selcol;
  if (passe == 1) {
    /* Contour caché derrière un objet de Blender : plus pâle */
    if (a_c <= 0.0) {
      return false;
    }
    sortie_c = sortie(vec4(oc.rgb, a_c * oc.a * attenue));
    sortie_d = visible ? dbase : prof_s;
    return true;
  }
  a_c *= oc.a;
  float a = 1.0 - (1.0 - a_obj) * (1.0 - a_c);
  if (a <= 0.002) {
    return false;
  }
  vec3 rgb = (oc.rgb * a_c + base.rgb * a_obj * (1.0 - a_c)) / a;
  sortie_c = sortie(vec4(rgb, a));
  sortie_d = trouve ? dbase : prof_s;
  return true;
}
"""

QUAD_VS = """
void main()
{
  uv = pos * 0.5 + 0.5;
  gl_Position = vec4(pos, 0.0, 1.0);
}
"""

QUAD_FS = """
void main()
{
  vec4 c;
  float d;
  ivec2 ts = textureSize(profondeur, 0);
  if (!composer(uv * vec2(ts), c, d) || d >= 1.0) {
    discard;
  }
  fragColor = c;
  gl_FragDepth = d;
}
"""

GRILLE_VS = """
float prof(ivec2 p, ivec2 ts)
{
  return texelFetch(profondeur, clamp(p, ivec2(0), ts - 1), 0).r;
}

float id_visible(ivec2 p, ivec2 ts)
{
  float id = texelFetch(ids, clamp(p, ivec2(0), ts - 1), 0).r;
  return (id > 0.5 && etat_de(id) >= 0.0) ? id : 0.0;
}

mat4 delta_de(float id)
{
  int i = int(id + 0.5);
  if (i <= 0 || i >= textureSize(deltas, 0).y) {
    return mat4(1.0);
  }
  return mat4(texelFetch(deltas, ivec2(0, i), 0), texelFetch(deltas, ivec2(1, i), 0), texelFetch(deltas, ivec2(2, i), 0), texelFetch(deltas, ivec2(3, i), 0));
}

vec4 reprojeter(vec2 u, float d, mat4 dl)
{
  return vp_nouv * (dl * (inv_image * vec4(u * 2.0 - 1.0, d * 2.0 - 1.0, 1.0)));
}

void main()
{
  ivec2 ts = textureSize(profondeur, 0);
  ivec2 p = ivec2(pos * vec2(ts));
  uv = pos;
  float id = id_visible(p, ts);
  float d = id > 0.5 ? prof(p, ts) : 1.0;
  /* Un pixel de fond près d'un objet prend la profondeur et le mouvement de son voisin le plus
   * proche : le bord adouci et le contour suivent l'objet au lieu d'être rognés */
  if (id < 0.5) {
    float dm = 1e9;
    for (int j = -2; j <= 2; j++) {
      for (int i = -2; i <= 2; i++) {
        float idn = id_visible(p + ivec2(i, j), ts);
        float d2 = float(i * i + j * j);
        if (idn > 0.5 && d2 < dm) {
          dm = d2;
          id = idn;
          d = prof(p + ivec2(i, j), ts);
        }
      }
    }
  }
  mat4 dl = delta_de(id);
  vec4 c = reprojeter(pos, d, dl);
  float ok = id > 0.5 ? 1.0 : 0.0;
  vec2 texel = 1.0 / vec2(ts);
  ivec2 os[4] = ivec2[4](ivec2(1, 0), ivec2(-1, 0), ivec2(0, 1), ivec2(0, -1));
  for (int k = 0; k < 4 && ok > 0.5; k++) {
    float idn = id_visible(p + os[k], ts);
    if (idn < 0.5) {
      continue;
    }
    float dn = prof(p + os[k], ts);
    mat4 dln = delta_de(idn);
    if (abs(idn - id) > 0.5 && dln != dl) {
      ok = 0.0; /* deux objets qui bougent différemment : on ne tend pas de maille entre eux */
    }
    else if (persp != 0) {
      vec4 cn = reprojeter(pos + vec2(os[k]) * texel, dn, dln);
      float r = max(cn.w, c.w) / max(min(cn.w, c.w), 1e-6);
      if (r > 1.03) {
        ok = 0.0;
      }
    }
    else if (abs(dn - d) > 0.01) {
      ok = 0.0;
    }
  }
  valide = ok;
  gl_Position = c;
}
"""

GRILLE_FS = """
void main()
{
  if (valide < 0.999) {
    discard;
  }
  vec4 c;
  float d;
  ivec2 ts = textureSize(profondeur, 0);
  if (!composer(uv * vec2(ts), c, d)) {
    discard;
  }
  fragColor = c;
}
"""

ORIGINE_VS = """
void main()
{
  local = coin;
  gl_Position = vec4(pos, 0.0, 1.0);
}
"""

ORIGINE_FS = """
void main()
{
  /* Un disque de la couleur du thème cerclé de sombre, bord adouci (comme les origines de Blender) */
  float r = length(local);
  float a_ext = clamp(rayon_ext + 0.5 - r, 0.0, 1.0);
  float a_int = clamp(rayon_ext - 0.5 - r, 0.0, 1.0);
  if (a_ext <= 0.0) {
    discard;
  }
  vec3 c = mix(vec3(0.0), couleur_o.rgb, a_int);
  float a = mix(0.75 * a_ext, 1.0, a_int);
  fragColor = vec4(c, a);
  if (lineaire != 0) {
    vec3 lo = fragColor.rgb / 12.92;
    vec3 hi = pow((fragColor.rgb + 0.055) / 1.055, vec3(2.4));
    fragColor.rgb = mix(hi, lo, vec3(lessThanEqual(fragColor.rgb, vec3(0.04045))));
  }
}
"""


def _info(nom, sorte, r=3):
    info = gpu.types.GPUShaderCreateInfo()
    iface = gpu.types.GPUStageInterfaceInfo("aryadne_" + nom)
    if sorte == "origine":
        iface.smooth("VEC2", "local")
        info.vertex_in(0, "VEC2", "pos")
        info.vertex_in(1, "VEC2", "coin")
        info.vertex_out(iface)
        info.push_constant("VEC4", "couleur_o")
        info.push_constant("FLOAT", "rayon_ext")
        info.push_constant("INT", "lineaire")
        info.fragment_out(0, "VEC4", "fragColor")
        info.vertex_source(ORIGINE_VS)
        info.fragment_source(ORIGINE_FS)
        return info
    iface.smooth("VEC2", "uv")
    if sorte == "grille":
        iface.smooth("FLOAT", "valide")
    info.vertex_in(0, "VEC2", "pos")
    info.vertex_out(iface)
    info.sampler(0, "FLOAT_2D", "couleur")
    info.sampler(1, "FLOAT_2D", "profondeur")
    info.sampler(2, "FLOAT_2D", "ids")
    info.sampler(3, "FLOAT_2D", "etats")
    info.push_constant("INT", "lineaire")
    info.fragment_out(0, "VEC4", "fragColor")
    if sorte == "distances":
        info.vertex_source(QUAD_VS)
        info.fragment_source(_source_distances(r))
        return info
    info.sampler(4, "FLOAT_2D", "sdf")
    if sorte == "grille":
        info.sampler(5, "FLOAT_2D", "deltas")
        info.push_constant("MAT4", "vp_nouv")
        info.push_constant("MAT4", "inv_image")
        info.push_constant("INT", "persp")
    info.push_constant("VEC4", "selcol")
    info.push_constant("VEC4", "actcol")
    info.push_constant("FLOAT", "alpha")
    info.push_constant("FLOAT", "echelle")
    info.push_constant("FLOAT", "demi")
    info.push_constant("FLOAT", "attenue")
    info.push_constant("INT", "rayon")
    info.push_constant("INT", "bords")
    info.push_constant("INT", "passe")
    if sorte == "quad" and hasattr(info, "depth_write"):
        info.depth_write("ANY")
    if sorte == "grille":
        info.vertex_source(COMMUN + GRILLE_VS)
        info.fragment_source(COMMUN + COMPOSER + GRILLE_FS)
    else:
        info.vertex_source(QUAD_VS)
        info.fragment_source(COMMUN + COMPOSER + QUAD_FS)
    return info


def _uniforme(sh, genre, nom, valeur):
    """Un uniforme que le compilateur a pu retirer (inutilisé) n'est pas une erreur."""
    try:
        getattr(sh, genre)(nom, valeur)
    except ValueError:
        pass


def shader(sorte, r=3):
    k = (sorte, r)
    if k not in _shaders:
        _shaders[k] = gpu.shader.create_from_info(_info("%s%d" % (sorte, r), sorte, r))
    return _shaders[k]


def vider_caches():
    """À la désactivation : plus rien ne doit garder de ressources de la carte graphique."""
    _shaders.clear()
    _grilles.clear()
    _quad.clear()


def batch_quad(sorte="quad", r=3):
    k = (sorte, r)
    if k not in _quad:
        _quad[k] = batch_for_shader(shader(sorte, r), "TRI_FAN", {"pos": ((-1, -1), (1, -1), (1, 1), (-1, 1))})
    return _quad[k]


def batch_grille(w, h):
    """Une maille par pixel de l'image (sommets aux centres des pixels). Gardée par taille."""
    k = (w, h)
    if k not in _grilles:
        if len(_grilles) > 3:
            _grilles.clear()
        xs = (np.arange(w, dtype=np.float32) + 0.5) / w
        ys = (np.arange(h, dtype=np.float32) + 0.5) / h
        gx, gy = np.meshgrid(xs, ys)
        pos = np.stack([gx.ravel(), gy.ravel()], axis=1).astype(np.float32)
        i = np.arange(w * h, dtype=np.int32).reshape(h, w)
        a, b, c, d = i[:-1, :-1].ravel(), i[:-1, 1:].ravel(), i[1:, 1:].ravel(), i[1:, :-1].ravel()
        idx = np.concatenate([np.stack([a, b, c], 1), np.stack([a, c, d], 1)]).astype(np.int32)
        _grilles[k] = batch_for_shader(shader("grille"), "TRIS", {"pos": pos}, indices=idx)
    return _grilles[k]


class Textures:
    """Textures d'une image du moteur (créées dans le contexte de dessin), et la passe des
    distances, refaite quand la sélection ou la taille du contour change."""

    def __init__(self, rgba, prof, ids):
        h, w = prof.shape
        self.w, self.h = w, h
        c = gpu.types.Buffer("FLOAT", w * h * 4, (rgba.astype(np.float32) * (1.0 / 255.0)).ravel())
        self.couleur = gpu.types.GPUTexture((w, h), format="RGBA8", data=c)
        self.profondeur = gpu.types.GPUTexture((w, h), format="R32F", data=gpu.types.Buffer("FLOAT", w * h, prof.ravel()))
        self.ids = gpu.types.GPUTexture((w, h), format="R32F", data=gpu.types.Buffer("FLOAT", w * h, ids.astype(np.float32).ravel()))
        self.sdf = None
        self.sdf_cle = None

    def distances(self, etats_tex, etats_cle, r):
        """La passe des distances (si la sélection ou r ont changé). Rend la texture."""
        cle = (etats_cle, r)
        if self.sdf is not None and self.sdf_cle == cle:
            return self.sdf
        if self.sdf is None:
            self.sdf = gpu.types.GPUTexture((self.w, self.h), format="RGBA32F")
            self.fb_sdf = gpu.types.GPUFrameBuffer(color_slots=self.sdf)
        sh = shader("distances", r)
        # Une passe dans une texture à part, au milieu du dessin de la vue. Un GPUFrameBuffer
        # rend la main au framebuffer de la vue en sortant (un GPUOffScreen imbriqué, non) ;
        # la zone de dessin et le découpage sont remis à la main.
        zone = gpu.state.viewport_get()
        decoupe = gpu.state.scissor_get()
        with self.fb_sdf.bind():
            gpu.state.viewport_set(0, 0, self.w, self.h)
            gpu.state.scissor_set(0, 0, self.w, self.h)
            gpu.state.depth_test_set("NONE")
            gpu.state.depth_mask_set(False)
            gpu.state.blend_set("NONE")
            sh.bind()
            sh.uniform_sampler("couleur", self.couleur)
            sh.uniform_sampler("profondeur", self.profondeur)
            sh.uniform_sampler("ids", self.ids)
            sh.uniform_sampler("etats", etats_tex)
            batch_quad("distances", r).draw(sh)
        gpu.state.viewport_set(*zone)
        gpu.state.scissor_set(*decoupe)
        self.sdf_cle = cle
        return self.sdf


def texture_etats(etats):
    """États par numéro d'objet : -1 masqué (mode édition, pas encore prêt), 0 rien, 1 choisi, 2 actif."""
    n = max(2, len(etats))
    a = np.zeros(n, dtype=np.float32)
    a[: len(etats)] = etats
    return gpu.types.GPUTexture((n, 1), format="R32F", data=gpu.types.Buffer("FLOAT", n, a))


def texture_deltas(deltas):
    """Déplacement de chaque objet depuis l'image (matrices monde, colonnes rangées en x)."""
    n = max(2, len(deltas))
    a = np.zeros((n, 4, 4), dtype=np.float32)
    a[:] = np.eye(4, dtype=np.float32)
    for i, m in enumerate(deltas):
        if m is not None:
            a[i] = np.array(m, dtype=np.float32).T  # colonnes
    return gpu.types.GPUTexture((4, n), format="RGBA32F", data=gpu.types.Buffer("FLOAT", n * 16, a.ravel()))


def rayon_distances(demi, echelle):
    """Portée de la passe des distances, en pixels de l'image du moteur."""
    return int(max(2, min(5, np.ceil((demi + 1.5) / max(echelle, 1e-3)))))


def composer(tex, etats, img_vp, vp, persp, selcol, actcol, alpha=None, rayon=1, lineaire=True, demi=1.0, echelle=1.0, deltas=None, attenue=0.5, bords=True):
    """Dessine l'image `tex` (rendue avec la matrice vue-projection `img_vp`) dans la vue
    courante (matrice `vp`). `alpha` : opacité en rayons X (None : opaque, avec profondeur).
    `demi` : demi-épaisseur du contour en pixels d'écran ; `echelle` : pixels d'écran par pixel
    de l'image ; `deltas` : par numéro d'objet, sa matrice monde actuelle × l'inverse de celle de
    l'image (None : pas bougé). Deux passes : l'image avec la profondeur, puis le contour caché
    derrière les objets de Blender, plus pâle (comme Blender)."""
    meme = all(abs(img_vp[i][j] - vp[i][j]) < 1e-6 * (1.0 + abs(vp[i][j])) for i in range(4) for j in range(4))
    bouge = deltas is not None and any(d is not None for d in deltas)
    grille = not meme or bouge
    te = texture_etats(etats)
    cle_etats = tuple(etats)
    r = rayon_distances(demi, echelle)
    sdf = tex.distances(te, cle_etats, r)
    sh = shader("grille" if grille else "quad")
    batch = batch_grille(tex.w, tex.h) if grille else batch_quad()
    td = texture_deltas(deltas or []) if grille else None
    for passe in (0, 1) if (rayon > 0 and alpha is None) else (0,):
        if alpha is None and passe == 0:
            gpu.state.depth_test_set("LESS_EQUAL")
            gpu.state.depth_mask_set(True)
        elif passe == 1:
            # Seulement là où un objet de Blender est devant : ailleurs, la passe 0 a tout dit
            gpu.state.depth_test_set("GREATER")
            gpu.state.depth_mask_set(False)
        else:
            gpu.state.depth_test_set("NONE")
            gpu.state.depth_mask_set(False)
        gpu.state.blend_set("ALPHA")
        sh.bind()
        _uniforme(sh, "uniform_sampler", "couleur", tex.couleur)
        _uniforme(sh, "uniform_sampler", "profondeur", tex.profondeur)
        _uniforme(sh, "uniform_sampler", "ids", tex.ids)
        _uniforme(sh, "uniform_sampler", "etats", te)
        _uniforme(sh, "uniform_sampler", "sdf", sdf)
        _uniforme(sh, "uniform_float", "selcol", selcol)
        _uniforme(sh, "uniform_float", "actcol", actcol)
        _uniforme(sh, "uniform_float", "alpha", 1.0 if alpha is None else float(alpha))
        _uniforme(sh, "uniform_float", "echelle", float(echelle))
        _uniforme(sh, "uniform_float", "demi", float(demi))
        _uniforme(sh, "uniform_float", "attenue", float(attenue))
        _uniforme(sh, "uniform_int", "rayon", int(rayon))
        _uniforme(sh, "uniform_int", "bords", 1 if bords else 0)
        _uniforme(sh, "uniform_int", "lineaire", 1 if lineaire else 0)
        _uniforme(sh, "uniform_int", "passe", passe)
        if grille:
            try:
                inv = img_vp.inverted()
            except ValueError:
                inv = Matrix.Identity(4)
            _uniforme(sh, "uniform_sampler", "deltas", td)
            _uniforme(sh, "uniform_float", "vp_nouv", vp)
            _uniforme(sh, "uniform_float", "inv_image", inv)
            _uniforme(sh, "uniform_int", "persp", 1 if persp else 0)
        batch.draw(sh)
    gpu.state.blend_set("NONE")
    gpu.state.depth_mask_set(False)
    gpu.state.depth_test_set("NONE")
    return grille


def origines(points, couleurs, vp, taille_region, rayon_px, lineaire=True):
    """Points d'origine des objets lourds choisis, par-dessus l'image (comme ceux de Blender) :
    disques adoucis dessinés en coordonnées d'écran."""
    if not points:
        return
    w, h = taille_region
    sh = shader("origine")
    gpu.state.depth_test_set("NONE")
    gpu.state.blend_set("ALPHA")
    e = rayon_px + 1.5
    for p, c in zip(points, couleurs):
        v = vp @ Vector((p[0], p[1], p[2], 1.0))
        if v[3] <= 1e-6:
            continue
        x, y = v[0] / v[3], v[1] / v[3]
        dx, dy = e * 2.0 / max(w, 1), e * 2.0 / max(h, 1)
        pos = ((x - dx, y - dy), (x + dx, y - dy), (x + dx, y + dy), (x - dx, y + dy))
        coin = ((-e, -e), (e, -e), (e, e), (-e, e))
        b = batch_for_shader(sh, "TRI_FAN", {"pos": pos, "coin": coin})
        sh.bind()
        sh.uniform_float("couleur_o", c)
        sh.uniform_float("rayon_ext", float(rayon_px))
        sh.uniform_int("lineaire", 1 if lineaire else 0)
        b.draw(sh)
    gpu.state.blend_set("NONE")
