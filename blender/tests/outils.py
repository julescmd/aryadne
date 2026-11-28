# Outils communs des essais sans interface (module bpy, rendu hors écran de la vue 3D).
#
# Le module gpu de bpy ne marche qu'après un premier rendu (Blender crée alors son contexte EGL).
# On installe l'extension comme depuis le .zip, puis on dessine la vue 3D de Blender hors écran
# (GPUOffScreen.draw_view3d) et on y compose l'image du moteur avec le vrai code de l'add-on.
import os
import sys
import tempfile
import time
import zipfile

import bpy
import gpu
import numpy as np

ICI = os.path.dirname(os.path.abspath(__file__))
DOSSIER_ADDON = os.path.join(os.path.dirname(ICI), "aryadne_blender")
NOM = "bl_ext.user_default.aryadne_blender"


def log(*a):
    print("[essai]", *a, flush=True)


def demarrer_gpu():
    sc = bpy.context.scene
    sc.render.engine = "BLENDER_WORKBENCH"
    sc.render.resolution_x = sc.render.resolution_y = 16
    bpy.ops.render.render()


def construire_zip(dossier=DOSSIER_ADDON):
    """Zip de l'extension, comme la CI : le dossier tel quel, sans caches."""
    fd, chemin = tempfile.mkstemp(prefix="aryadne_blender-", suffix=".zip")
    os.close(fd)
    with zipfile.ZipFile(chemin, "w", zipfile.ZIP_DEFLATED) as z:
        for racine, dossiers, fichiers in os.walk(dossier):
            dossiers[:] = [d for d in dossiers if d != "__pycache__"]
            for f in fichiers:
                if f.endswith(".pyc"):
                    continue
                p = os.path.join(racine, f)
                z.write(p, os.path.relpath(p, dossier))
    return chemin


def installer(moteur, zip_=None):
    """Installe et active l'extension ; rend son module."""
    os.environ["ARYADNE_MOTEUR"] = moteur
    zip_ = zip_ or construire_zip()
    bpy.ops.extensions.package_install_files(filepath=zip_, repo="user_default", enable_on_install=True)
    import addon_utils

    addon_utils.enable(NOM, default_set=True)
    return sys.modules[NOM]


def vue3d():
    scr = bpy.data.screens["Layout"]
    area = [a for a in scr.areas if a.type == "VIEW_3D"][0]
    space = area.spaces.active
    region = [r for r in area.regions if r.type == "WINDOW"][0]
    return area, space, region


def matrices(cam, w, h):
    vm = cam.matrix_world.inverted()
    pm = cam.calc_matrix_camera(bpy.context.evaluated_depsgraph_get(), x=w, y=h)
    return vm, pm


class FausseRegion:
    """Ce que l'add-on lit d'une région de vue 3D."""

    def __init__(self, w, h, ptr=12345):
        self.width, self.height, self.ptr = w, h, ptr

    def as_pointer(self):
        return self.ptr


class FausseRv3d:
    def __init__(self, vm, pm, persp=True):
        self.view_matrix, self.window_matrix = vm.copy(), pm.copy()
        self.is_perspective = persp
        self.perspective_matrix = pm @ vm


def vue_blender(space, region, vm, pm, w, h):
    """Rendu hors écran de la vue 3D de Blender (avec overlays)."""
    sc = bpy.context.scene
    off = gpu.types.GPUOffScreen(w, h)
    off.draw_view3d(sc, bpy.context.view_layer, space, region, vm, pm, do_color_management=True)
    return off


def lire(off, w, h, profondeur=False):
    """Couleur (lignes de haut en bas, RGBA8) et, si demandé, profondeur (lignes de bas en haut)."""
    with off.bind():
        fb = gpu.state.active_framebuffer_get()
        c = np.array(fb.read_color(0, 0, w, h, 4, 0, "UBYTE").to_list(), dtype=np.uint8).reshape(h, w, 4)[::-1].copy()
        d = np.array(fb.read_depth(0, 0, w, h).to_list(), dtype=np.float32).reshape(h, w) if profondeur else None
    return (c, d) if profondeur else c


def png(a, chemin):
    from PIL import Image

    Image.fromarray(a).save(chemin)
    log("écrit", chemin)


def cote_a_cote(a, b, chemin, zoom=None):
    """Deux images côte à côte ; `zoom` (x0, y0, x1, y1, facteur) ajoute une rangée agrandie."""
    sep = np.full((a.shape[0], 6, 4), 255, dtype=np.uint8)
    out = np.concatenate([a, sep, b], axis=1)
    if zoom:
        x0, y0, x1, y1, f = zoom
        za = a[y0:y1, x0:x1].repeat(f, 0).repeat(f, 1)
        zb = b[y0:y1, x0:x1].repeat(f, 0).repeat(f, 1)
        z = np.concatenate([za, np.full((za.shape[0], 6, 4), 255, dtype=np.uint8), zb], axis=1)
        if z.shape[1] < out.shape[1]:
            z = np.concatenate([z, np.full((z.shape[0], out.shape[1] - z.shape[1], 4), 255, dtype=np.uint8)], axis=1)
        out = np.concatenate([out, np.full((6, out.shape[1], 4), 255, dtype=np.uint8), z[:, : out.shape[1]]], axis=0)
    png(out, chemin)


def chrono():
    t0 = time.perf_counter()
    return lambda: round((time.perf_counter() - t0) * 1000.0, 1)


def image_vue(ab, region, rv3d, space, plein=True, delai=60.0):
    """Comme la vue 3D qui se redessine pendant que le timer tourne, jusqu'à avoir l'image (pleine
    si demandé) de la vue telle qu'elle est."""
    t0 = time.time()
    v = ab.preparer_vue(region, rv3d, space)
    while time.time() - t0 < delai:
        ab.tic()
        img = v.image
        if img is not None and img["cle"] == v.cle and (img["plein"] or not plein) and (not v.attendues or not plein):
            return v
        time.sleep(0.002)
        v = ab.preparer_vue(region, rv3d, space)
    raise RuntimeError("pas d'image du moteur (attendues %s, erreur %r)" % (list(v.attendues), ab.G.erreur))


def attendre(cond, delai=60.0, ab=None):
    t0 = time.time()
    while time.time() - t0 < delai:
        if ab is not None:
            ab.tic()
        if cond():
            return True
        time.sleep(0.002)
    return False


def composer(ab, off, v, vm, pm, space):
    """Compose l'image du moteur dans le rendu hors écran, comme le draw handler POST_VIEW."""
    with off.bind():
        gpu.matrix.load_matrix(vm)
        gpu.matrix.load_projection_matrix(pm)
        # Le framebuffer hors écran est en octets sRGB tels quels : pas de conversion
        return ab.composer_vue(v, pm @ vm, space, lineaire=False)


def ecart(a, b, masque=None):
    d = np.abs(a[..., :3].astype(int) - b[..., :3].astype(int)).mean(axis=2)
    if masque is not None:
        d = d[masque]
    return round(float(d.mean()), 3) if d.size else 0.0
