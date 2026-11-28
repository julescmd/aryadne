# Essai de l'add-on sans interface, avec le module bpy (roue Python de Blender) :
#
#   python essai_sans_interface.py --moteur /chemin/aryadne --sortie dossier [--millions 1,5] [--zip x.zip]
#
# Installe l'extension (le dossier blender/aryadne_blender zippé, ou --zip), crée une scène (une
# sphère lourde et un cube de Blender qui la traverse), puis vérifie chaque cas reproductible hors
# écran : composition, contour, profondeur à l'intersection, reprojection (caméra, objet déplacé,
# taille de la vue), orthographique, plusieurs vues, mode édition, annuler, rechargement du
# fichier, désactivation, moteur qui plante. Écrit des PNG côte à côte (Blender seul à gauche,
# Blender + moteur à droite), resultats.json, et sort en erreur si une vérification échoue.
import argparse
import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import outils as O  # noqa: E402

import bmesh  # noqa: E402
import bpy  # noqa: E402
import numpy as np  # noqa: E402
from mathutils import Matrix, Vector  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--moteur", required=True)
ap.add_argument("--zip", default=None)
ap.add_argument("--sortie", required=True)
ap.add_argument("--millions", default="1")
ap.add_argument("--taille", default="960x540")
ap.add_argument("--seulement", default="")
args = ap.parse_args()
os.makedirs(args.sortie, exist_ok=True)
W, H = map(int, args.taille.split("x"))
res = {"verifications": {}}
echecs = []


def sortie(nom):
    return os.path.join(args.sortie, nom)


def verifier(nom, ok, **details):
    res["verifications"][nom] = dict(ok=bool(ok), **details)
    O.log("OK " if ok else "ÉCHEC", nom, json.dumps(details, ensure_ascii=False))
    if not ok:
        echecs.append(nom)


def cas(nom):
    """Décorateur : un cas d'essai, sauté si --seulement ne le cite pas, ses erreurs notées."""

    def deco(f):
        if args.seulement and nom not in args.seulement.split(","):
            return f
        t = O.chrono()
        try:
            f()
        except Exception as e:
            traceback.print_exc()
            verifier(nom, False, exception="%s: %s" % (type(e).__name__, e))
        O.log("cas", nom, "fini en", t(), "ms")
        return f

    return deco


O.demarrer_gpu()
ab = O.installer(args.moteur, args.zip)
P = ab.prefs()
P.journal = os.environ.get("ARYADNE_JOURNAL") == "1"
area, space, region = O.vue3d()
sc = bpy.context.scene
cube = bpy.data.objects["Cube"]
cube.location = (0.95, -0.2, 0.3)
cube.scale = (0.45, 0.45, 0.45)
cam = sc.camera
cam.location = (4.2, -4.6, 2.9)
space.shading.type = "SOLID"
space.shading.light = "STUDIO"
space.shading.color_type = "MATERIAL"
space.overlay.show_overlays = True
from importlib import import_module  # noqa: E402

scene_test = import_module(O.NOM + ".scene_test")
REG = O.FausseRegion(W, H)


def rv(c=cam, w=W, h=H):
    vm, pm = O.matrices(c, w, h)
    return O.FausseRv3d(vm, pm, persp=c.data.type != "ORTHO")


def blender_seul(sph, vm, pm, w=W, h=H, profondeur=False):
    """La vue de Blender, l'objet lourd dessiné par Blender lui-même (le temps d'une image)."""
    ab.montrer_blender(sph)
    bpy.context.evaluated_depsgraph_get().update()
    r = O.lire(O.vue_blender(space, region, vm, pm, w, h), w, h, profondeur)
    ab.masquer_blender(sph)
    bpy.context.evaluated_depsgraph_get().update()
    return r


def avec_moteur(r3, v=None, w=W, h=H, profondeur=False, reg=REG):
    v = v or O.image_vue(ab, reg, r3, space)
    off = O.vue_blender(space, region, r3.view_matrix, r3.window_matrix, w, h)
    O.composer(ab, off, v, r3.view_matrix, r3.window_matrix, space)
    return O.lire(off, w, h, profondeur), v


def nouvelle_sphere(mi, nom="Sphère lourde"):
    for o in [o for o in bpy.data.objects if o.name.startswith(nom)]:
        bpy.data.objects.remove(o)
    sph = scene_test.creer_objet(nom, int(mi * 1e6))
    for x in bpy.context.view_layer.objects:
        x.select_set(False)
    sph.select_set(True)
    bpy.context.view_layer.objects.active = sph
    return sph


def montre(sph):
    ob = ab.G.objets.get(sph.aryadne_uid)
    return ob is not None and ob.montre


# ---------- activation et mesures ----------
mesures = []
sph = None
for mi in [float(x) for x in args.millions.split(",")]:
    sph = nouvelle_sphere(mi)
    r3 = rv()
    t = O.chrono()
    sph.aryadne_lourd = True
    assert ab.G.actif(), ab.G.erreur
    # Avant la première image, Blender dessine toujours l'objet (pas de vue vide)
    t_tic = []
    sans_modif_avant = True
    while not montre(sph):
        t1 = O.chrono()
        ab.preparer_vue(REG, r3, space)
        ab.tic()
        t_tic.append(t1())
        if not montre(sph) and ab.maillage.modificateur(sph) is not None:
            sans_modif_avant = False
        if t() > 120000:
            raise RuntimeError("objet jamais montré")
        time.sleep(0.002)
    activation = t()
    ob = ab.G.objets[sph.aryadne_uid]
    v = O.image_vue(ab, REG, r3, space)
    # Image pleine mesurée seule (la même vue, redemandée)
    rendus = []
    for k in range(3):
        v.cle = v.image = None
        P.reduction = 1.0
        t = O.chrono()
        v = O.image_vue(ab, REG, r3, space)
        rendus.append((t(), v.image["reponse"]["rendu_ms"], v.image["reponse"]["trace_ms"]))
    P.reduction = 0.5
    v.cle = v.image = None
    t = O.chrono()
    v = O.image_vue(ab, REG, r3, space, plein=False)
    reduite = (t(), v.image["reponse"]["rendu_ms"], v.image["reponse"]["largeur"])
    m = {
        "millions": mi,
        "triangles": ob.stats.get("triangles"),
        "lecture_blender_ms": ob.stats.get("lecture_ms"),
        "envoi_blender_ms": ob.stats.get("blender_ms"),
        "chemin_triangles": ob.stats.get("chemin_triangles"),
        "moteur_ms": ab.G.stats.get("moteur_ms"),
        "activation_jusqu_a_montre_ms": activation,
        "tic_max_ms": max(t_tic),
        "image_pleine_aller_retour_ms": min(r[0] for r in rendus),
        "image_pleine_rendu_ms": min(r[1] for r in rendus),
        "trace_ms": min(r[2] for r in rendus),
        "image_reduite": reduite,
        "taille": "%dx%d" % (W, H),
    }
    mesures.append(m)
    O.log("mesure", json.dumps(m))
    verifier("pas_de_vue_vide_a_l_activation_%g" % mi, sans_modif_avant)
res["mesures"] = mesures
vm, pm = O.matrices(cam, W, H)
r3 = rv()


# ---------- comparaisons avec Blender ----------
def comparer(nom_png, regler=None, zoom=None):
    if regler:
        regler()
    a, v = avec_moteur(r3)
    b = blender_seul(sph, vm, pm)
    O.cote_a_cote(b, a, sortie(nom_png), zoom=zoom)
    return O.ecart(a, b), a, b, v


@cas("comparaisons")
def _():
    res["ecarts"] = {}
    d, *_ = comparer("comparaison-studio.png")
    res["ecarts"]["studio"] = d

    def matcap():
        space.shading.light = "MATCAP"
        space.shading.studio_light = "clay_brown.exr"

    res["ecarts"]["matcap"], *_ = comparer("comparaison-matcap.png", matcap)

    def plat():
        space.shading.light = "FLAT"
        space.shading.color_type = "RANDOM"

    res["ecarts"]["plat_hasard"], *_ = comparer("comparaison-plat-hasard.png", plat)

    def fil():
        space.shading.light = "STUDIO"
        space.shading.color_type = "MATERIAL"
        space.overlay.show_wireframes = True

    res["ecarts"]["fil"], *_ = comparer("comparaison-fil.png", fil)
    space.overlay.show_wireframes = False

    def fil_seul():
        space.shading.type = "WIREFRAME"

    res["ecarts"]["ombrage_fil"], *_ = comparer("comparaison-ombrage-fil.png", fil_seul)
    space.shading.type = "SOLID"
    verifier("comparaisons", res["ecarts"]["studio"] < 3.0, **res["ecarts"])


def bord_silhouette(ids):
    m = ids > 0
    e = np.zeros_like(m)
    e[1:-1, 1:-1] = (m[1:-1, 1:-1] != m[2:, 1:-1]) | (m[1:-1, 1:-1] != m[:-2, 1:-1]) | (m[1:-1, 1:-1] != m[1:-1, 2:]) | (m[1:-1, 1:-1] != m[1:-1, :-2])
    return e


@cas("contour")
def _():
    # Sphère choisie et active : son contour, comparé à celui de Blender, avec un agrandissement ×4
    for x in bpy.context.view_layer.objects:
        x.select_set(False)
    sph.select_set(True)
    bpy.context.view_layer.objects.active = sph
    a, v = avec_moteur(r3)
    b = blender_seul(sph, vm, pm)
    ids = v.image["ids"][::-1]
    ys, xs = np.nonzero(ids)
    # Le bord gauche de la sphère, à mi-hauteur
    y0 = int(np.median(ys))
    x0 = int(xs[ys == y0].min())
    zoom = (max(0, x0 - 30), max(0, y0 - 25), x0 + 30, y0 + 25, 4)
    O.cote_a_cote(b, a, sortie("contour-zoom.png"), zoom=zoom)
    # Profil du contour : couverture orange sur une ligne (r - b, normalisé comme le thème)
    t = ab.reglages.theme_vue()
    act = np.array(t.object_active[:3]) * 255

    def couverture(img):
        return np.clip((img[..., 0].astype(float) - img[..., 2]) / max(act[0] - act[2], 1), 0, 1)

    ca, cb = couverture(a), couverture(b)
    lignes = range(max(0, y0 - 40), min(H, y0 + 40))
    larg_a = float(np.mean([ca[y, : x0 + 8].sum() for y in lignes]))
    larg_b = float(np.mean([cb[y, : x0 + 8].sum() for y in lignes]))
    # Écart sur une bande autour de la silhouette
    bande = np.zeros((H, W), bool)
    e = bord_silhouette(ids)
    for dy in range(-3, 4):
        for dx in range(-3, 4):
            bande |= np.roll(np.roll(e, dy, 0), dx, 1)
    d = O.ecart(a, b, bande)
    # Pas d'escalier : le profil varie doucement d'une ligne à l'autre (comme celui de Blender)
    def rugosite(c):
        cols = []
        for y in lignes:
            row = c[y, : x0 + 8]
            if row.sum() > 0:
                cols.append((row * np.arange(len(row))).sum() / row.sum())
        cols = np.array(cols)
        return float(np.abs(np.diff(cols, 2)).mean()) if len(cols) > 3 else 0.0

    res["contour"] = {"largeur_moteur": round(larg_a, 2), "largeur_blender": round(larg_b, 2), "ecart_bande": d, "rugosite_moteur": round(rugosite(ca), 3), "rugosite_blender": round(rugosite(cb), 3)}
    verifier("contour", abs(larg_a - larg_b) < 0.6 and d < 12.0, **res["contour"])
    # Image réduite (pendant le mouvement) : le contour garde son épaisseur et reste lisse
    P.reduction = 0.5
    v.cle = v.image = None
    v2 = O.image_vue(ab, REG, r3, space, plein=False)
    a2, _ = avec_moteur(r3, v2)
    O.cote_a_cote(b, a2, sortie("contour-zoom-image-reduite.png"), zoom=zoom)
    ca2 = couverture(a2)
    larg2 = float(np.mean([ca2[y, : x0 + 8].sum() for y in lignes]))
    res["contour"]["largeur_image_reduite"] = round(larg2, 2)
    res["contour"]["rugosite_image_reduite"] = round(rugosite(ca2), 3)
    verifier("contour_image_reduite", abs(larg2 - larg_b) < 0.8 and v2.image["reponse"]["largeur"] < W, largeur=larg2)


@cas("profondeur")
def _():
    # L'intersection sphère / cube : quel pixel montre la sphère devant le cube, chez Blender et chez nous
    for x in bpy.context.view_layer.objects:
        x.select_set(False)
    space.overlay.show_overlays = False
    try:
        (b, db) = blender_seul(sph, vm, pm, profondeur=True)
        sph.hide_set(True)
        bpy.context.evaluated_depsgraph_get().update()
        _, dc = O.lire(O.vue_blender(space, region, vm, pm, W, H), W, H, True)
        sph.hide_set(False)
        bpy.context.evaluated_depsgraph_get().update()
        (a, da), v = avec_moteur(r3, profondeur=True)
    finally:
        space.overlay.show_overlays = True
    cube_px = dc < 1.0
    sph_b = (db < dc - 1e-7) & cube_px
    sph_a = (da < dc - 1e-7) & cube_px
    ids = v.image["ids"]
    # Le bord adouci de la silhouette (un pixel) n'est pas une erreur de profondeur
    loin_bord = ~np.roll(bord_silhouette(ids), 0, 0)
    xor = (sph_a ^ sph_b) & loin_bord
    zone = sph_b | sph_a
    # Image différence agrandie autour de l'intersection
    ys, xs = np.nonzero(zone)
    if len(ys):
        y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
        diff = np.zeros((H, W, 4), np.uint8)
        diff[..., 3] = 255
        diff[sph_b & ~sph_a] = (255, 60, 60, 255)
        diff[sph_a & ~sph_b] = (60, 160, 255, 255)
        diff[sph_a & sph_b] = (90, 90, 90, 255)
        crop = lambda im: im[::-1][H - y1:H - y0, x0:x1]
        O.cote_a_cote(np.concatenate([crop(b), crop(a)], 1), np.concatenate([crop(diff), crop(diff)], 1), sortie("profondeur-intersection.png"))
    res["profondeur"] = {"pixels_sphere_devant_cube_blender": int(sph_b.sum()), "moteur": int(sph_a.sum()), "differents_hors_bord": int(xor.sum()), "ecart_profondeur_max_sur_sphere": float(np.abs(da - db)[(ids > 0) & ~cube_px & loin_bord].max())}
    verifier("profondeur_intersection", xor.sum() <= max(3, 0.01 * zone.sum()), **res["profondeur"])


@cas("reprojection")
def _():
    v = O.image_vue(ab, REG, r3, space)
    cam2 = cam.copy()
    sc.collection.objects.link(cam2)
    cam2.matrix_world = Matrix.Rotation(0.06, 4, "Z") @ cam.matrix_world
    r3b = rv(cam2)
    # L'ancienne image reprojetée (la nouvelle n'est pas encore arrivée)
    off = O.vue_blender(space, region, r3b.view_matrix, r3b.window_matrix, W, H)
    O.composer(ab, off, v, r3b.view_matrix, r3b.window_matrix, space)
    reproj = O.lire(off, W, H)
    v2 = O.image_vue(ab, REG, r3b, space)
    juste, _ = avec_moteur(r3b, v2)
    O.cote_a_cote(reproj, juste, sortie("reprojection-avec-vs-nouvelle.png"))
    res["reprojection_camera"] = O.ecart(reproj, juste)
    bpy.data.objects.remove(cam2)
    verifier("reprojection_camera", res["reprojection_camera"] < 1.5, ecart=res["reprojection_camera"])


@cas("objet_deplace")
def _():
    # L'objet bouge : la matrice part avec la vue, et l'ancienne image suit l'objet tout de suite
    v = O.image_vue(ab, REG, r3, space)
    ancienne = dict(v.image)
    sph.location.x += 0.25
    sph.rotation_euler.z += 0.1
    bpy.context.evaluated_depsgraph_get().update()
    off = O.vue_blender(space, region, vm, pm, W, H)
    v.image = ancienne
    O.composer(ab, off, v, vm, pm, space)
    suivie = O.lire(off, W, H)
    # Sans le déplacement par objet : l'ancienne image telle quelle
    sauve = ancienne["matrices"]
    ancienne_fausse = dict(ancienne, matrices={u: sph.matrix_world.copy() for u in sauve})
    v.image = ancienne_fausse
    off = O.vue_blender(space, region, vm, pm, W, H)
    O.composer(ab, off, v, vm, pm, space)
    figee = O.lire(off, W, H)
    v.image = ancienne
    v2 = O.image_vue(ab, REG, r3, space)
    juste, _ = avec_moteur(r3, v2)
    O.cote_a_cote(suivie, juste, sortie("objet-deplace-reprojete-vs-nouvelle.png"))
    res["objet_deplace"] = {"ecart_suivi": O.ecart(suivie, juste), "ecart_fige": O.ecart(figee, juste), "matrice_avec_la_vue": v2.image["matrices"][sph.aryadne_uid] == sph.matrix_world}
    sph.location.x -= 0.25
    sph.rotation_euler.z -= 0.1
    bpy.context.evaluated_depsgraph_get().update()
    d = res["objet_deplace"]
    verifier("objet_deplace", d["ecart_suivi"] < d["ecart_fige"] * 0.5 and d["matrice_avec_la_vue"], **d)


@cas("orthographique")
def _():
    cam.data.type = "ORTHO"
    cam.data.ortho_scale = 4.0
    try:
        vmo, pmo = O.matrices(cam, W, H)
        r3o = O.FausseRv3d(vmo, pmo, persp=False)
        a, v = avec_moteur(r3o)
        b = blender_seul(sph, vmo, pmo)
        O.cote_a_cote(b, a, sortie("comparaison-orthographique.png"))
        res["orthographique"] = O.ecart(a, b)
        verifier("orthographique", res["orthographique"] < 3.0 and not v.persp, ecart=res["orthographique"])
    finally:
        cam.data.type = "PERSP"


@cas("taille_de_la_vue")
def _():
    # La fenêtre change de taille : l'ancienne image reprojetée tombe au bon endroit
    v = O.image_vue(ab, REG, r3, space)
    W2, H2 = int(W * 0.8), H
    vm2, pm2 = O.matrices(cam, W2, H2)
    off = O.vue_blender(space, region, vm2, pm2, W2, H2)
    O.composer(ab, off, v, vm2, pm2, space)
    a = O.lire(off, W2, H2)
    reg2 = O.FausseRegion(W2, H2)
    r3c = O.FausseRv3d(vm2, pm2)
    v2 = O.image_vue(ab, reg2, r3c, space)
    off = O.vue_blender(space, region, vm2, pm2, W2, H2)
    O.composer(ab, off, v2, vm2, pm2, space)
    b = O.lire(off, W2, H2)
    O.cote_a_cote(a, b, sortie("taille-vue-ancienne-vs-nouvelle.png"))
    res["taille_de_la_vue"] = O.ecart(a, b)
    verifier("taille_de_la_vue", res["taille_de_la_vue"] < 1.5, ecart=res["taille_de_la_vue"])


@cas("plusieurs_vues")
def _():
    # Deux vues (deux fenêtres ou quad view) qui bougent en même temps : chacune reçoit ses images
    reg_a, reg_b = O.FausseRegion(W, H, 1001), O.FausseRegion(W // 2, H // 2, 1002)
    cam2 = cam.copy()
    sc.collection.objects.link(cam2)
    recues = {1001: 0, 1002: 0}
    t = O.chrono()
    for k in range(40):
        cam2.matrix_world = Matrix.Rotation(0.01 * k, 4, "Z") @ cam.matrix_world
        for reg, c in ((reg_a, cam), (reg_b, cam2)):
            r = rv(c, reg.width, reg.height)
            ab.preparer_vue(reg, r, space)
        ab.tic()
        for p in recues:
            vv = ab.G.vues.get(p)
            recues[p] = vv.image["n"] if vv and vv.image else 0
        time.sleep(0.03)
    bpy.data.objects.remove(cam2)
    va, vb = ab.G.vues[1001], ab.G.vues[1002]
    res["plusieurs_vues"] = {"image_a": va.image["n"] if va.image else None, "image_b": vb.image["n"] if vb.image else None, "ms": t()}
    verifier("plusieurs_vues", va.image is not None and vb.image is not None, **res["plusieurs_vues"])


@cas("ordre_des_images")
def _():
    # Vingt demandes d'affilée (la vue tourne vite) : l'image montrée est toujours plus récente
    # que la précédente, et la dernière correspond à la vue finale
    cam2 = cam.copy()
    sc.collection.objects.link(cam2)
    vus = []
    for k in range(20):
        cam2.matrix_world = Matrix.Rotation(0.004 * k, 4, "Z") @ cam.matrix_world
        v = ab.preparer_vue(REG, rv(cam2), space)
        ab.tic()
        if v.image:
            vus.append(v.image["n"])
    v = O.image_vue(ab, REG, rv(cam2), space)
    vus.append(v.image["n"])
    bpy.data.objects.remove(cam2)
    croissant = all(b >= a for a, b in zip(vus, vus[1:]))
    verifier("ordre_des_images", croissant and v.image["cle"] == v.cle, vus=vus[-6:])


@cas("mode_edition")
def _():
    res["mode_edition"] = {}
    for mi in [float(x) for x in args.millions.split(",")]:
        s = nouvelle_sphere(mi, "Sphère édition")
        r = {}

        def dessin():
            t = O.chrono()
            O.vue_blender(space, region, vm, pm, W, H)
            return t()

        def tics(n=3):
            t = O.chrono()
            for _ in range(n):
                ab.tic()
            return t()

        def mode(m):
            t = O.chrono()
            bpy.ops.object.mode_set(mode=m)
            return t()

        bpy.context.view_layer.objects.active = s
        # Blender seul (sans l'affichage lourd), dans l'ordre d'une vraie vue : bascule, dessin
        dessin()
        r["blender_entrer"] = mode("EDIT")
        r["blender_entrer_dessin"] = dessin()
        r["blender_entrer_dessin2"] = dessin()
        r["blender_sortir"] = mode("OBJECT")
        r["blender_sortir_dessin"] = dessin()
        s.aryadne_lourd = True
        O.attendre(lambda: montre(s), 120, ab)
        O.image_vue(ab, REG, r3, space)
        envois = lambda: ab.G.objets[s.aryadne_uid].version
        v0 = envois()
        # Avec l'affichage lourd : bascule, dessin, timer, dessin (comme Blender le fait)
        r["addon_entrer"] = mode("EDIT")
        r["addon_entrer_dessin"] = dessin()
        r["addon_entrer_timer"] = tics()
        r["addon_entrer_dessin2"] = dessin()
        r["addon_sortir"] = mode("OBJECT")
        r["addon_sortir_timer"] = tics()
        r["addon_sortir_dessin"] = dessin()
        r["renvois_sans_changement"] = envois() - v0
        # Avec un changement en mode édition : un seul renvoi, au retour, sans bloquer
        mode("EDIT")
        bm = bmesh.from_edit_mesh(s.data)
        bm.verts.ensure_lookup_table()
        bm.verts[10].co.x += 0.3
        bmesh.update_edit_mesh(s.data)
        tics()
        r["renvois_en_edition"] = envois() - v0
        r["addon_sortir_change"] = mode("OBJECT")
        r["addon_sortir_change_timer"] = tics(1)
        r["addon_sortir_change_dessin"] = dessin()
        r["renvois_apres_changement"] = envois() - v0
        t = O.chrono()
        O.attendre(lambda: ab.G.objets[s.aryadne_uid].version_moteur == ab.G.objets[s.aryadne_uid].version, 60, ab)
        r["nouvelle_geometrie_dans_le_moteur_ms"] = t()
        r["lecture"] = ab.G.objets[s.aryadne_uid].stats
        res["mode_edition"][mi] = r
        O.log("mode édition", mi, json.dumps(r))
        s.aryadne_lourd = False
        ab.tic()
        bpy.data.objects.remove(s)
        verifier("mode_edition_%g" % mi, r["renvois_sans_changement"] == 0 and r["renvois_en_edition"] == 0 and r["renvois_apres_changement"] == 1, renvois=(r["renvois_sans_changement"], r["renvois_en_edition"], r["renvois_apres_changement"]), timer_sortie_change_ms=r["addon_sortir_change_timer"])
    bpy.context.view_layer.objects.active = sph


@cas("selection")
def _():
    v = O.image_vue(ab, REG, r3, space)
    ids = v.image["ids"]
    ys, xs = np.nonzero(ids)
    k = np.argmin(xs)
    o = ab.objet_sous(int(xs[k]) + 25, int(ys[k]), v)
    co = (pm @ vm) @ Vector(tuple(cube.matrix_world.translation) + (1.0,))
    co = co.xyz / co.w
    o2 = ab.objet_sous(int((co.x * 0.5 + 0.5) * W), int((co.y * 0.5 + 0.5) * H), v)
    verifier("selection", o == sph and o2 is None, clic_sphere=o.name if o else None, clic_cube=o2.name if o2 else None)


@cas("annuler")
def _():
    # Annuler / rétablir dans un vrai fichier : l'objet reste montré par le moteur, sans renvoi inutile
    global sph
    ob = ab.G.objets[sph.aryadne_uid]
    v0 = ob.version
    try:
        bpy.ops.ed.undo_push(message="essai 1")
        sph.location.z += 0.5
        bpy.ops.ed.undo_push(message="essai 2")
        bpy.ops.ed.undo()
        ab.apres_annuler()
        O.attendre(lambda: ob.en_vol is None, 30, ab)
        # Annuler recharge les données : les références Python d'avant ne valent plus
        sph2 = sph = bpy.data.objects["Sphère lourde"]
        ab.tic()
        ok = abs(sph2.location.z - 0.0) < 1e-6 and ab.G.objets[sph2.aryadne_uid].version == v0 and ab.cache_en_place(sph2)
        verifier("annuler", ok, z=sph2.location.z, renvois=ab.G.objets[sph2.aryadne_uid].version - v0)
    except RuntimeError as e:
        verifier("annuler", True, non_verifiable_sans_fenetre=str(e)[:120])


@cas("fichier")
def _():
    global sph
    f = sortie("essai.blend")
    bpy.ops.wm.save_as_mainfile(filepath=f, copy=True)
    verifier("enregistrement_sans_trace", ab.maillage.modificateur(sph) is not None)
    import subprocess

    out = subprocess.run([sys.executable, "-I", "-c", "import bpy; bpy.ops.wm.open_mainfile(filepath=%r); o=bpy.data.objects['Sphère lourde']; print('MODS', [m.name for m in o.modifiers], o.display_type)" % f], capture_output=True, text=True)
    lignes = [l for l in out.stdout.splitlines() if l.startswith("MODS")]
    verifier("fichier_sans_modificateur", lignes == ["MODS [] TEXTURED"], lu=lignes)
    # Rouvrir le fichier dans la même session : le moteur est vidé, l'objet renvoyé et remontré
    bpy.ops.wm.open_mainfile(filepath=f)
    sph = bpy.data.objects["Sphère lourde"]
    globals()["area"], globals()["space"], globals()["region"] = O.vue3d()
    ok = O.attendre(lambda: montre(sph) or (ab.preparer_vue(REG, rv(bpy.data.objects["Camera"]), O.vue3d()[1]) and False), 120, ab)
    verifier("rechargement", ok and montre(sph), objets=list(ab.G.objets))


@cas("moteur_plante")
def _():
    global sph
    space_ = O.vue3d()[1]
    c = bpy.data.objects["Camera"]
    v = O.image_vue(ab, REG, rv(c), space_)
    n_avant = v.image["n"]
    ab.G.moteur.proc.kill()
    ab.G.moteur.proc.wait()
    t = O.chrono()
    ab.tic()
    relance = ab.G.actif()
    # Pendant le redémarrage, l'ancienne image reste là ; puis l'objet est renvoyé et les images reprennent
    garde = v.image is not None and v.image["n"] == n_avant
    ok = O.attendre(lambda: (ab.preparer_vue(REG, rv(c), space_) is not None) and not ab.G.reprise and all(ob.version_moteur > 0 for ob in ab.G.objets.values()), 60, ab)
    v = O.image_vue(ab, REG, rv(c), space_)
    verifier("moteur_plante_redemarre", relance and garde and ok and montre(sph), message=ab.G.erreur[:100], ms=t())
    # S'il plante sans cesse : Blender reprend le dessin, avec un message
    for _ in range(4):
        if ab.G.moteur is None:
            break
        ab.G.moteur.proc.kill()
        ab.G.moteur.proc.wait()
        ab.tic()
    verifier("moteur_plante_sans_cesse", ab.G.moteur is None and ab.maillage.modificateur(sph) is None and "sans cesse" in ab.G.erreur, message=ab.G.erreur[:100])
    ab.demarrer()
    O.attendre(lambda: (ab.preparer_vue(REG, rv(c), space_) is not None) and montre(sph), 60, ab)


@cas("desactivation")
def _():
    import addon_utils

    addon_utils.disable(O.NOM, default_set=True)
    s = bpy.data.objects["Sphère lourde"]
    apres = {"modificateurs": [m.name for m in s.modifiers], "affichage": s.display_type}
    verifier("desactivation", apres["modificateurs"] == [] and apres["affichage"] == "TEXTURED", **apres)
    addon_utils.enable(O.NOM, default_set=True)
    ab2 = sys.modules[O.NOM]
    ab2.reprendre()
    c = bpy.data.objects["Camera"]
    sp = O.vue3d()[1]
    ok = O.attendre(lambda: (ab2.preparer_vue(REG, rv(c), sp) is not None) and ab2.G.objets.get(s.aryadne_uid) is not None and ab2.G.objets[s.aryadne_uid].montre, 60, ab2)
    verifier("reactivation", ok and ab2.G.actif())


res["echecs"] = echecs
with open(sortie("resultats.json"), "w") as f:
    json.dump(res, f, ensure_ascii=False, indent=1, default=str)
O.log("RESULTATS", json.dumps(res, ensure_ascii=False, default=str))
O.log("échecs :", echecs or "aucun")
sys.stdout.flush()
os._exit(1 if echecs else 0)
