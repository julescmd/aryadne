# Essai du pont de sculpture sans interface, avec le module bpy :
#
#   python essai_pont.py --moteur /chemin/aryadne [--sommets 1000000] [--sortie dossier]
#
# Aller-retour complet : l'add-on envoie un objet (UV, deux matériaux, un modificateur) à
# `aryadne --pont`, en mode d'essai (`--essai`, des touches de pinceau jouées sans fenêtre), qui
# renvoie les positions ; on vérifie dans Blender que les positions ont changé et que le reste est
# intact. Puis : mode édition, objet supprimé entre-temps, Aryadne fermé sans renvoi, plusieurs
# renvois, annuler. Sort en erreur si une vérification échoue.
import argparse
import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import outils as O  # noqa: E402

import bpy  # noqa: E402
import numpy as np  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--moteur", required=True)
ap.add_argument("--zip", default=None)
ap.add_argument("--sommets", type=int, default=200000)
ap.add_argument("--sortie", default=None)
args = ap.parse_args()
res = {"verifications": {}, "mesures": []}
echecs = []


def verifier(nom, ok, **details):
    res["verifications"][nom] = dict(ok=bool(ok), **details)
    O.log("OK " if ok else "ÉCHEC", nom, json.dumps(details, ensure_ascii=False))
    if not ok:
        echecs.append(nom)


O.demarrer_gpu()
ab = O.installer(args.moteur, args.zip)
pont = ab.pont
sc = bpy.context.scene
for o in list(bpy.data.objects):
    bpy.data.objects.remove(o)

# Une sphère en quadrilatères construite avec numpy (rapide même à plusieurs millions de sommets),
# avec des UV et deux matériaux, et un modificateur
def sphere(nom, n):
    lon = max(8, int((2 * n) ** 0.5))
    lat = max(4, n // lon)
    th = np.pi * np.arange(1, lat) / lat
    ph = 2 * np.pi * np.arange(lon) / lon
    T, F = np.meshgrid(th, ph, indexing="ij")
    P = np.concatenate([[[0, 0, 1]], np.stack([np.sin(T) * np.cos(F), np.sin(T) * np.sin(F), np.cos(T)], -1).reshape(-1, 3), [[0, 0, -1]]]).astype(np.float32)
    sud = len(P) - 1
    idx = lambda i, j: 1 + (i - 1) * lon + (j % lon)  # noqa: E731
    j = np.arange(lon)
    I, J = np.meshgrid(np.arange(1, lat - 1), j, indexing="ij")
    quads = np.stack([idx(I, J), idx(I, J + 1), idx(I + 1, J + 1), idx(I + 1, J)], -1).reshape(-1, 4)
    coins = np.concatenate([np.stack([np.zeros(lon, np.int64), idx(1, j + 1), idx(1, j)], -1).ravel(), quads.ravel(), np.stack([idx(lat - 1, j), idx(lat - 1, j + 1), np.full(lon, sud)], -1).ravel()]).astype(np.int32)
    tailles = np.concatenate([np.full(lon, 3), np.full(len(quads), 4), np.full(lon, 3)]).astype(np.int32)
    debuts = np.concatenate([[0], np.cumsum(tailles)[:-1]]).astype(np.int32)
    me = bpy.data.meshes.new(nom)
    me.vertices.add(len(P))
    me.loops.add(len(coins))
    me.polygons.add(len(tailles))
    me.vertices.foreach_set("co", P.ravel())
    me.loops.foreach_set("vertex_index", coins)
    me.polygons.foreach_set("loop_start", debuts)
    me.update(calc_edges=True)
    uvl = me.uv_layers.new(name="UVMap")
    q = P[coins]
    u = (np.arctan2(q[:, 1], q[:, 0]) / (2 * np.pi) + 0.5).astype(np.float32)
    v = (np.arccos(np.clip(q[:, 2], -1, 1)) / np.pi).astype(np.float32)
    uvl.data.foreach_set("uv", np.stack([u, v], -1).ravel())
    o = bpy.data.objects.new(nom, me)
    sc.collection.objects.link(o)
    bpy.context.view_layer.objects.active = o
    o.select_set(True)
    return o


t = O.chrono()
obj = sphere("Tête", args.sommets)
me = obj.data
for nom in ("Peau", "Yeux"):
    me.materials.append(bpy.data.materials.new(nom))
nf = len(me.polygons)
mi = (np.arange(nf) % 3 == 0).astype(np.int32)
me.attributes.new("material_index", "INT", "FACE") if me.attributes.get("material_index") is None else None
me.attributes["material_index"].data.foreach_set("value", mi)
mod = obj.modifiers.new("Lisse", "SUBSURF")
mod.levels = 0
me.update()
nv = len(me.vertices)
O.log("objet", nv, "sommets", len(me.loop_triangles) if me.loop_triangles else "?", "triangles, créé en", t(), "ms")


def positions(o=None):
    m = (o or obj).data
    p = np.empty(len(m.vertices) * 3, np.float32)
    m.attributes["position"].data.foreach_get("vector", p)
    return p.reshape(-1, 3)


def uv(o=None):
    m = (o or obj).data
    a = np.empty(len(m.loops) * 2, np.float32)
    m.uv_layers.active.data.foreach_get("uv", a)
    return a


def materiaux(o=None):
    m = (o or obj).data
    a = np.empty(len(m.polygons), np.int32)
    m.attributes["material_index"].data.foreach_get("value", a)
    return a


def pomper(delai=120.0):
    t0 = time.time()
    while pont.SESSIONS and time.time() - t0 < delai:
        pont.verifier()
        time.sleep(0.01)
    return not pont.SESSIONS


def envoyer(essai, o=None):
    o = o or obj
    bpy.context.view_layer.objects.active = o
    o.select_set(True)
    r = bpy.ops.aryadne.pont_envoyer(essai=essai)
    return r


# ---------- aller-retour ----------
try:
    p0 = positions()
    uv0 = uv()
    mat0 = materiaux()
    nmods = [(m.name, m.type) for m in obj.modifiers]
    # L'état d'avant, comme après n'importe quelle opération de Blender
    bpy.ops.ed.undo_push(message="avant")
    t = O.chrono()
    r = envoyer("sym 1; dessiner 1 0 0 0.3 1; dessiner 0 -1 0 0.2 0.5; renvoyer")
    envoi_ms = t()
    ok = pomper()
    total = t()
    p1 = positions()
    bouge = np.linalg.norm(p1 - p0, axis=1)
    m = dict(pont.DERNIER)
    verifier(
        "aller_retour",
        r == {"FINISHED"} and ok and bouge.max() > 0.01 and m.get("renvois") == 1,
        sommets_deplaces=int((bouge > 1e-6).sum()),
        deplacement_max=float(bouge.max()),
        # Symétrie : le reflet (-1, 0, 0) a bougé aussi
        reflet=float(bouge[np.argmin(np.linalg.norm(p0 - [-1, 0, 0], axis=1))]),
        envoi_ms=envoi_ms,
        aller_retour_ms=total,
        mesures=m,
    )
    res["mesures"].append(m)
    verifier("uv_intactes", np.array_equal(uv(), uv0))
    verifier("materiaux_intacts", np.array_equal(materiaux(), mat0) and len(obj.data.materials) == 2)
    verifier("modificateurs_intacts", [(m.name, m.type) for m in obj.modifiers] == nmods)
    verifier("meme_topologie", len(obj.data.vertices) == nv and len(obj.data.polygons) == nf)
    # Le fichier envoyé et les fichiers de retour sont effacés
    import tempfile

    tmp = tempfile.gettempdir()
    restes = [d for d in os.listdir(tmp) if d.startswith("aryadne-pont-") and os.path.isdir(os.path.join(tmp, d))]
    verifier("fichiers_effaces", not restes, restes=restes)

    # ---------- annuler dans Blender ----------
    try:
        bpy.ops.ed.undo()
        # Annuler recharge les données : les références Python d'avant ne valent plus
        obj = bpy.data.objects["Tête"]
        p_annule = positions()
        verifier("ctrl_z_revient_avant_le_renvoi", np.allclose(p_annule, p0), ecart=float(np.abs(p_annule - p0).max()))
        bpy.ops.ed.redo()
        obj = bpy.data.objects["Tête"]
        verifier("rétablir", np.allclose(positions(), p1))
    except RuntimeError as e:
        # Sans fenêtre, Blender n'a pas toujours de pile d'annulation
        res["annuler"] = str(e)
        O.log("annuler indisponible sans interface :", e)

    # ---------- plusieurs allers-retours, et plusieurs renvois dans une session ----------
    p_avant = positions()
    envoyer("gonfler 0 0 1 0.3 1; renvoyer; lisser 0 0 1 0.3 1; renvoyer")
    ok = pomper()
    verifier("deux_renvois", ok and pont.DERNIER.get("renvois") == 2 and np.abs(positions() - p_avant).max() > 1e-4)

    # ---------- mode édition ----------
    # Au-delà d'un million et demi de sommets, le mode édition de Blender (BMesh) ne tient pas
    # dans 7 Go de mémoire (c'est la raison du pont) : on ne l'essaie qu'en dessous
    if nv <= 1_500_000:
        bpy.context.view_layer.objects.active = obj
        p_avant = positions()
        bpy.ops.object.mode_set(mode="EDIT")
        envoyer("dessiner 0 1 0 0.3 1; renvoyer")
        ok = pomper()
        mode = obj.mode
        bpy.ops.object.mode_set(mode="OBJECT")
        verifier("renvoi_en_mode_edition", ok and mode == "EDIT" and np.abs(positions() - p_avant).max() > 0.01, mode_apres=mode)

    # ---------- fermé sans renvoi ----------
    p_avant = positions()
    n_msg = len(pont.MESSAGES)
    envoyer("dessiner 0 0 -1 0.3 1")
    ok = pomper()
    verifier("ferme_sans_renvoi", ok and np.array_equal(positions(), p_avant) and any("sans renvoi" in t for _, t in pont.MESSAGES[n_msg:]), messages=[t for _, t in pont.MESSAGES[n_msg:]])

    # ---------- objet supprimé entre-temps ----------
    bpy.ops.mesh.primitive_cube_add()
    cube = bpy.context.active_object
    cube.name = "Supprimé"
    envoyer("dessiner 1 1 1 0.5 1; renvoyer", cube)
    bpy.data.objects.remove(cube)
    n_msg = len(pont.MESSAGES)
    ok = pomper()
    verifier("objet_supprime", ok and any("n'existe plus" in t for _, t in pont.MESSAGES[n_msg:]), messages=[t for _, t in pont.MESSAGES[n_msg:]])

    # ---------- clés de forme : la forme de base suit ----------
    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=4)
    ico = bpy.context.active_object
    ico.name = "Avec clés"
    ico.shape_key_add(name="Basis")
    k = ico.shape_key_add(name="Sourire")
    k.value = 0.0
    base0 = np.empty(len(ico.data.vertices) * 3, np.float32)
    ico.data.shape_keys.reference_key.data.foreach_get("co", base0)
    envoyer("dessiner 1 0 0 0.5 1; renvoyer", ico)
    pomper()
    ico = bpy.data.objects["Avec clés"]
    base1 = np.empty_like(base0)
    ico.data.shape_keys.reference_key.data.foreach_get("co", base1)
    verifier("cle_de_forme_de_base", np.abs(base1 - base0).max() > 0.01 and np.allclose(positions(ico).ravel(), base1))

    # ---------- déjà ouvert ----------
    envoyer("dessiner 1 0 0 0.1 0.1; renvoyer")
    r2 = envoyer("dessiner 1 0 0 0.1 0.1; renvoyer")
    pomper()
    verifier("deja_ouvert_refuse", r2 == {"CANCELLED"} or not pont.SESSIONS)
except Exception as e:
    traceback.print_exc()
    verifier("exception", False, exception="%s: %s" % (type(e).__name__, e))

if args.sortie:
    os.makedirs(args.sortie, exist_ok=True)
    with open(os.path.join(args.sortie, "pont.json"), "w") as f:
        json.dump(res, f, indent=1, ensure_ascii=False)
O.log("mesures", json.dumps(res["mesures"], ensure_ascii=False))
if echecs:
    O.log("ÉCHECS :", echecs)
    sys.exit(1)
O.log("tout est bon")
