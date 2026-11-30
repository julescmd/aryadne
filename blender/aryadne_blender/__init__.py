# Aryadne : affichage lourd dans Blender.
#
# Les objets restent de vrais objets Blender (outliner, modificateurs, annuler, sauvegarde). Seule
# la façon de dessiner les objets marqués « Affichage lourd » change : leur maillage évalué est
# envoyé au moteur Aryadne (programme séparé, `aryadne --moteur`), Blender ne dessine plus leurs
# faces, et la vue 3D reçoit du moteur une image et sa profondeur qu'elle compose avec la sienne.
# Désactiver l'add-on rend tout comme avant.
#
# Rien ne bloque Blender : chaque dessin de la vue envoie sa demande (vue, matrices des objets au
# même instant) et montre la dernière image reçue, reprojetée si la caméra ou un objet a bougé.
import atexit
import os
import shutil
import sys
import time

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty
from mathutils import Matrix, Vector

from . import journal, maillage, pont, reglages
from .moteur import ErreurMoteur, Moteur, matrice

# ---------- état ----------


class Vue:
    """Une vue 3D (une région) : la dernière image reçue, les demandes en route."""

    def __init__(self, ptr):
        self.ptr = ptr
        self.flux = str(ptr)
        self.zone = 0  # pointeur de la zone, pour la redessiner
        self.image = None  # dict : rgba, prof, ids, vp, persp, matrices, versions, cle, plein, n
        self.tex = None
        self.tex_n = -1
        self.cle = None  # contenu de la dernière demande
        self.plein_envoye = False
        self.attendues = {}  # n -> ce qu'on a demandé
        self.dessin = 0.0  # dernier dessin
        self.taille = (1, 1)
        self.persp = True
        self.view_matrix = None
        self.demandes = set()  # objets visibles dans la dernière demande
        self.journal_n = -1


class Obj:
    """Ce qu'on sait d'un objet lourd."""

    def __init__(self, uid):
        self.uid = uid
        self.nom = ""
        self.version = 0  # dernière géométrie envoyée
        self.version_moteur = 0  # géométrie en place dans le moteur
        self.en_vol = None  # numéro de l'envoi en cours
        self.empreinte = None
        self.sale = True
        self.montre = False  # Blender ne le dessine plus : c'est l'image du moteur qui le montre
        self.depuis = 0.0  # moment où le moteur l'a reçu
        self.stats = {}
        self.ptr = 0  # identité de l'objet Blender (un nouvel objet peut reprendre le numéro)


class Etat:
    def __init__(self):
        self.moteur = None
        self.erreur = ""
        self.objets = {}  # uid -> Obj
        self.vues = {}  # pointeur de région -> Vue
        self.handle = None
        self.stats = {}
        self.dernier_op = 0
        self.ignorer = {}  # uid -> instant jusqu'auquel on ignore ses mises à jour (nos propres changements)
        self.redemarrages = []
        self.reprise = False  # après un redémarrage : on attend que tout soit renvoyé
        self.echecs_dessin = 0
        self.prochaine_version = 1

    def actif(self):
        return self.moteur is not None and self.moteur.vivant()


G = Etat()


def prefs():
    return bpy.context.preferences.addons[__package__].preferences


def exe_par_defaut():
    nom = "aryadne.exe" if sys.platform == "win32" else "aryadne"
    return shutil.which(nom) or ""


def chemin_exe():
    return os.environ.get("ARYADNE_MOTEUR") or bpy.path.abspath(prefs().chemin) or exe_par_defaut()


def ident(o):
    """Identité de l'objet dans la session (gardée par annuler ; un nouvel objet en a une autre,
    même s'il reprend la mémoire ou le numéro d'un objet supprimé)."""
    return getattr(o, "session_uid", None) or o.as_pointer()


def est_lourd(o):
    return o is not None and o.type == "MESH" and o.aryadne_lourd


def lourds(scene=None):
    scene = scene or bpy.context.scene
    return [o for o in scene.objects if est_lourd(o)]


def lourds_partout():
    return [o for o in bpy.data.objects if est_lourd(o)]


def scenes_affichees():
    wm = bpy.context.window_manager
    out = []
    for win in getattr(wm, "windows", []):
        if win.scene not in out:
            out.append(win.scene)
    if not out and bpy.context.scene is not None:
        out.append(bpy.context.scene)
    return out


def par_uid(scene=None):
    return {o.aryadne_uid: o for o in lourds(scene)}


def redessiner(zone=None):
    """Redessine les vues 3D (ou seulement la zone donnée par son pointeur)."""
    wm = bpy.context.window_manager
    for win in getattr(wm, "windows", []):
        for area in win.screen.areas:
            if area.type == "VIEW_3D" and (zone is None or area.as_pointer() == zone):
                area.tag_redraw()


def signaler(texte, niveau="WARNING"):
    """Un message clair : dans le panneau, la console et la barre d'état de Blender."""
    G.erreur = texte
    print("Aryadne :", texte, flush=True)
    wm = bpy.context.window_manager
    wins = list(getattr(wm, "windows", []))
    if wins:
        try:
            with bpy.context.temp_override(window=wins[0]):
                bpy.ops.aryadne.signaler(texte=texte[:500], niveau=niveau)
        except Exception:
            pass


# ---------- moteur ----------


def demarrer():
    if G.actif():
        return True
    G.erreur = ""
    try:
        m = Moteur(chemin_exe())
        m.demarrer()
    except (ErreurMoteur, OSError) as e:
        G.erreur = str(e)
        G.moteur = None
        return False
    G.moteur = m
    oublier_moteur()
    journal.log("moteur", etat="démarré", version=m.version)
    if not bpy.app.timers.is_registered(tic):
        bpy.app.timers.register(tic, first_interval=0.01, persistent=True)
    return True


def oublier_moteur():
    """Le moteur ne sait plus rien : tout est à renvoyer (les images reçues restent affichées)."""
    for ob in G.objets.values():
        ob.version_moteur = 0
        ob.en_vol = None
        ob.sale = True
    for v in G.vues.values():
        v.attendues.clear()
        v.cle = None


def arreter():
    if G.moteur is not None:
        G.moteur.arreter()
    G.moteur = None
    G.vues.clear()
    G.objets.clear()
    G.reprise = False
    # Sans moteur, Blender redessine lui-même les objets lourds
    for o in lourds_partout():
        montrer_blender(o)


def _fermer():
    if G.moteur is not None:
        G.moteur.arreter()


atexit.register(_fermer)

# ---------- objets ----------


def assurer_uid(o):
    """Numéro stable de l'objet (aussi écrit dans le tampon d'identifiants). Un objet dupliqué
    hérite du numéro de l'original : il en reçoit un nouveau."""
    if o.aryadne_uid:
        ob = G.objets.get(o.aryadne_uid)
        if ob is not None and ob.nom == o.name:
            return o.aryadne_uid
    pris = {}
    for x in bpy.data.objects:
        if x.aryadne_uid:
            pris.setdefault(x.aryadne_uid, []).append(x)
    if o.aryadne_uid == 0 or (len(pris.get(o.aryadne_uid, [])) > 1 and pris[o.aryadne_uid][0] != o):
        o.aryadne_uid = max(pris.keys(), default=0) + 1
    return o.aryadne_uid


def masquer_blender(o):
    """Blender ne dessine plus les faces de l'objet (il garde l'origine, la boîte pour cadrer, les gizmos)."""
    G.ignorer[o.aryadne_uid] = time.time() + 0.5
    if prefs().methode == "BOITE":
        if "aryadne_affichage" not in o:
            o["aryadne_affichage"] = o.display_type
        o.display_type = "BOUNDS"
    else:
        m = maillage.ajouter_cache(o)
        if not m.show_viewport:
            m.show_viewport = True


def montrer_blender(o):
    G.ignorer[o.aryadne_uid] = time.time() + 0.5
    maillage.retirer_cache(o)
    if "aryadne_affichage" in o:
        o.display_type = o["aryadne_affichage"]
        del o["aryadne_affichage"]


def cache_en_place(o):
    if prefs().methode == "BOITE":
        return o.display_type == "BOUNDS"
    m = maillage.modificateur(o)
    return m is not None and m.show_viewport


def envoyer(o, ob, depsgraph=None, attendre=False):
    """Envoie la géométrie au moteur, sans attendre qu'il l'ait lue."""
    depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
    ob.version = G.prochaine_version
    G.prochaine_version += 1
    t0 = journal.maintenant()
    r, mesures, emp = maillage.envoyer(G.moteur, str(ob.uid), o, depsgraph, attendre=attendre, num=ob.uid, matrice=matrice(o.matrix_world), version=ob.version)
    ob.empreinte = emp
    ob.stats = mesures
    ob.envoi_t0 = t0
    G.stats.update({"triangles": mesures.get("triangles", 0), "envoi_ms": mesures.get("blender_ms")})
    journal.log("envoi", objet=o.name, version=ob.version, **mesures)
    if attendre:
        objet_recu(dict(r, n=None), ob)
    else:
        ob.en_vol = r


def maj_lourd(self, context):
    o = self
    if o.aryadne_lourd:
        assurer_uid(o)
        if not G.actif() and prefs().demarrage_auto:
            demarrer()
        if G.actif():
            ob = G.objets.get(o.aryadne_uid)
            if ob is None or ob.ptr != ident(o):
                # Un nouvel objet (même s'il reprend le numéro d'un objet supprimé)
                ob = G.objets[o.aryadne_uid] = Obj(o.aryadne_uid)
                ob.ptr = ident(o)
            ob.nom = o.name
            ob.sale = True
    else:
        montrer_blender(o)
        uid = o.aryadne_uid
        if G.actif() and uid in G.objets:
            G.moteur.envoyer({"cmd": "retirer", "id": str(uid)})
        G.objets.pop(uid, None)
    redessiner()


def maj_journal(self, context):
    journal.actif[0] = bool(self.journal)


# ---------- boucle (timer) ----------


def tic():
    if G.moteur is None:
        return None
    if not G.moteur.vivant():
        return panne()
    try:
        recevoir()
        synchroniser()
        selection_auto()
        nettoyer()
    except Exception as e:  # le timer ne doit jamais mourir
        G.erreur = "%s: %s" % (type(e).__name__, e)
        journal.log("erreur", texte=G.erreur)
    return 0.01


def panne():
    """Le moteur s'est arrêté tout seul : on le relance (la dernière image reste affichée), au plus
    trois fois par minute ; ensuite Blender reprend le dessin."""
    m = G.moteur
    code = m.code if m is not None else None
    # Les dernières lignes d'erreur du moteur, sans son message de démarrage
    fin = " ".join(l for l in (m.journal[-3:] if m else []) if l and "moteur prêt" not in l)
    now = time.time()
    G.redemarrages = [t for t in G.redemarrages if now - t < 60.0]
    journal.log("moteur", etat="arrêté", code=code)
    if len(G.redemarrages) < 3:
        G.redemarrages.append(now)
        try:
            n = Moteur(m.exe if m else chemin_exe())
            n.demarrer()
        except (ErreurMoteur, OSError) as e:
            n = None
            fin = str(e)
        if n is not None:
            G.moteur = n
            oublier_moteur()
            G.reprise = True
            signaler("Le moteur Aryadne s'est arrêté (code %s) : il a redémarré. %s" % (code, fin))
            return 0.01
    G.moteur = None
    arreter()
    signaler("Le moteur Aryadne s'arrête sans cesse (code %s) : Blender dessine de nouveau les objets lourds. %s" % (code, fin), "ERROR")
    redessiner()
    return None


def recevoir():
    for r in G.moteur.reponses():
        cmd = r.get("cmd")
        if cmd == "image":
            image_recue(r)
        elif cmd == "objet":
            for ob in G.objets.values():
                if ob.en_vol is not None and ob.en_vol == r.get("n"):
                    objet_recu(r, ob)
                    break
        elif cmd != "_fin" and not r.get("ok"):
            G.erreur = r.get("erreur", "")


def objet_recu(r, ob):
    ob.en_vol = None
    if r.get("ok"):
        ob.version_moteur = int(r.get("version", ob.version))
        ob.depuis = time.time()
        G.stats["moteur_ms"] = r.get("ms")
        journal.log("objet", objet=ob.nom, version=ob.version_moteur, moteur=float(r.get("ms") or 0.0), lecture=float(r.get("lecture_ms") or 0.0))
        redessiner()
    elif not r.get("remplace"):
        G.erreur = "Envoi de %s : %s" % (ob.nom, r.get("erreur", ""))


def image_recue(r):
    n = r.get("n")
    for v in G.vues.values():
        meta = v.attendues.pop(n, None)
        if meta is None:
            continue
        # Les réponses arrivent dans l'ordre : les demandes plus anciennes sont dépassées
        for k in [k for k in v.attendues if k < n]:
            v.attendues.pop(k)
        if r.get("annule"):
            journal.log("annulée", n=n, vue=v.flux)
            return
        if not r.get("ok"):
            G.erreur = r.get("erreur", "")
            return
        img = r.get("_image")
        if img is None:
            journal.log("perdue", n=n, vue=v.flux)
            return
        meta["t_pris"] = journal.maintenant()
        v.image = dict(meta, rgba=img[0], prof=img[1], ids=img[2], versions={int(k): int(x) for k, x in r.get("versions", {}).items()}, n=n, reponse=r)
        G.stats["image_ms"] = r.get("rendu_ms")
        G.stats["image"] = "%d × %d" % (r["largeur"], r["hauteur"])
        redessiner(v.zone or None)
        return


def synchroniser():
    """Objets ajoutés, retirés, en mode édition, ou dont la géométrie a changé."""
    dg = None
    vus = set()
    for scene in scenes_affichees():
        for o in lourds(scene):
            uid = assurer_uid(o)
            if uid in vus:
                continue
            vus.add(uid)
            ob = G.objets.get(uid)
            if ob is None:
                ob = G.objets[uid] = Obj(uid)
            ob.nom = o.name
            nouveau = ob.ptr != ident(o)
            if nouveau:
                # Un nouvel objet qui reprend le numéro d'un objet supprimé : l'empreinte dira
                # s'il faut renvoyer
                ob.ptr = ident(o)
                ob.sale = True
            mode = o.mode
            if mode not in ("OBJECT", "EDIT"):
                # Sculpture, peinture : Blender dessine lui-même (le modificateur s'y appliquerait)
                if ob.montre or cache_en_place(o):
                    montrer_blender(o)
                    ob.montre = False
                continue
            if mode == "EDIT":
                # Le modificateur ne s'applique pas en mode édition : rien à faire, Blender dessine
                # le maillage d'édition et la composition cache l'objet
                continue
            if ob.sale and ob.en_vol is None:
                ob.sale = False
                emp = maillage.empreinte(o)
                if emp is None or emp != ob.empreinte or ob.version_moteur == 0:
                    if ob.version_moteur > 0 and emp is not None:
                        journal.log("changé", objet=o.name)
                    if nouveau and ob.montre and emp != ob.empreinte:
                        # Pas la même géométrie : Blender le dessine jusqu'à la nouvelle image
                        ob.montre = False
                        montrer_blender(o)
                    dg = dg or bpy.context.evaluated_depsgraph_get()
                    envoyer(o, ob, dg)
            if ob.montre and not cache_en_place(o):
                # Annuler peut avoir rendu l'objet sans son modificateur
                masquer_blender(o)
            if not ob.montre and ob.version_moteur > 0 and ob.version_moteur == ob.version and pret_partout(ob):
                # L'image du moteur le montre partout : Blender peut cesser de le dessiner
                masquer_blender(o)
                ob.montre = True
                journal.log("montré", objet=o.name)
                redessiner()
    for uid in list(G.objets):
        if uid in vus:
            continue
        # Objet supprimé ou décoché (un objet d'une scène qui n'est plus affichée reste au moteur)
        if not any(x.aryadne_uid == uid and est_lourd(x) for x in bpy.data.objects):
            G.moteur.envoyer({"cmd": "retirer", "id": str(uid)})
            G.objets.pop(uid, None)
    if G.reprise and all(ob.version_moteur > 0 for ob in G.objets.values() if ob.montre):
        G.reprise = False
        redessiner()


def pret_partout(ob):
    """Chaque vue récente qui montre l'objet a reçu une image avec sa géométrie."""
    now = time.time()
    recentes = [v for v in G.vues.values() if now - v.dessin < 2.0 and ob.uid in v.demandes]
    if not recentes:
        # Aucune vue ne l'a encore demandé : on attend un peu qu'une vue se dessine
        return now - ob.depuis > 3.0
    return all(v.image is not None and v.image["versions"].get(ob.uid) == ob.version for v in recentes)


def nettoyer():
    """Oublie les vues fermées (plus dessinées depuis longtemps) et leurs textures."""
    now = time.time()
    for k in [k for k, v in G.vues.items() if now - v.dessin > 30.0]:
        G.vues.pop(k)


# ---------- dessin ----------


def etat_vue(scene, view_layer, space):
    """Pour une vue : l'état de chaque objet envoyé avec la demande (matrice, visibilité, couleurs),
    pris au même instant que la vue, et l'état pour la composition (-1 masqué, 0, 1 choisi, 2 actif)."""
    actif = view_layer.objects.active
    shading = space.shading
    fil_ov, _ = reglages.fil_overlay(space)
    fil = fil_ov or shading.type == "WIREFRAME"
    moteur = {}
    compo = {}
    for o in lourds(scene):
        uid = o.aryadne_uid
        ob = G.objets.get(uid)
        if ob is None or ob.version_moteur == 0:
            continue
        try:
            vis = o.visible_get(view_layer=view_layer, viewport=space)
        except TypeError:
            vis = o.visible_get(viewport=space)
        # Hors du mode Objet, l'image du moteur le garde (caché à la composition) : au retour
        # en mode Objet, il est là tout de suite, sans attendre une nouvelle image
        e = {"matrice": matrice(o.matrix_world), "visible": vis, "couleurs": reglages.couleurs(o, shading)}
        if fil:
            e["fil_couleur"] = reglages.couleur_fil(o, actif, shading.type == "WIREFRAME")
        moteur[str(uid)] = e
        if not (vis and ob.montre and o.mode == "OBJECT"):
            compo[uid] = -1.0
        elif o.select_get(view_layer=view_layer):
            compo[uid] = 2.0 if o == actif else 1.0
        else:
            compo[uid] = 0.0
    return moteur, compo


def preparer_vue(region, rv3d, space, scene=None, view_layer=None, zone=None, now=None):
    """Mémorise la vue et envoie sa demande d'image si elle a changé : d'abord réduite (rapide),
    puis pleine quand la réduite est arrivée sans que rien ne bouge."""
    scene = scene or bpy.context.scene
    view_layer = view_layer or bpy.context.view_layer
    v = G.vues.get(region.as_pointer())
    if v is None:
        v = G.vues[region.as_pointer()] = Vue(region.as_pointer())
    v.dessin = now or time.time()
    if zone is not None:
        v.zone = zone
    vm, wm = rv3d.view_matrix.copy(), rv3d.window_matrix.copy()
    w, h = region.width, region.height
    v.taille = (w, h)
    v.persp = bool(rv3d.is_perspective)
    v.view_matrix = vm
    etat_m, compo = etat_vue(scene, view_layer, space)
    v.compo = compo
    v.scene = scene.name
    if G.reprise or not etat_m:
        return v
    shading = space.shading
    ecl = reglages.eclairage(shading, vm)
    fil, op = reglages.fil_overlay(space)
    ecl["fil"] = fil and shading.type != "WIREFRAME"
    ecl["fil_opacite"] = op
    versions = tuple(sorted((uid, G.objets[uid].version_moteur) for uid in map(int, etat_m)))
    cle = (tuple(map(tuple, vm)), tuple(map(tuple, wm)), w, h, repr(sorted(etat_m.items())), repr(ecl), versions)
    k = prefs().reduction if w * h > 160000 else 1.0
    plein = None
    if cle != v.cle:
        v.cle = cle
        v.plein_envoye = k >= 1.0
        plein = k >= 1.0
    elif not v.plein_envoye and v.image is not None and v.image["cle"] == cle:
        v.plein_envoye = True
        plein = True
    if plein is None:
        return v
    kk = 1.0 if plein else k
    iw, ih = max(1, int(round(w * kk))), max(1, int(round(h * kk)))
    demande = {"cmd": "image", "flux": v.flux, "vue": matrice(vm), "projection": matrice(wm), "largeur": iw, "hauteur": ih, "perspective": v.persp, "eclairage": ecl, "objets": etat_m}
    # L'image pleine d'une vue arrêtée peut être abandonnée si la vue repart ; pas celles du mouvement
    if plein and k < 1.0:
        demande["annulable"] = True
    n, _ = G.moteur.envoyer(demande)
    v.attendues[n] = {
        "cle": cle,
        "vp": wm @ vm,
        "persp": v.persp,
        "matrices": {int(u): Matrix([e["matrice"][i * 4:i * 4 + 4] for i in range(4)]) for u, e in etat_m.items()},
        "plein": plein,
        "flux": v.flux,
        "t_demande": journal.maintenant(),
    }
    v.demandes = {int(u) for u, e in etat_m.items() if e["visible"]}
    return v


def dessiner():
    if not G.actif() or not G.objets:
        return
    ctx = bpy.context
    region, rv3d, space = ctx.region, ctx.region_data, ctx.space_data
    if region is None or rv3d is None or space is None:
        return
    try:
        zone = ctx.area.as_pointer() if ctx.area is not None else None
        v = preparer_vue(region, rv3d, space, ctx.scene, ctx.view_layer, zone)
        composer_vue(v, rv3d.perspective_matrix.copy(), space, ctx.scene, ctx.view_layer)
        G.echecs_dessin = 0
    except Exception as e:
        G.echecs_dessin += 1
        G.erreur = "Dessin : %s: %s" % (type(e).__name__, e)
        journal.log("erreur", texte=G.erreur)
        if G.echecs_dessin > 30:
            # Le dessin échoue sans cesse : on rend la main à Blender plutôt que de laisser un trou
            arreter()


def largeur_contour():
    """Épaisseur du contour de sélection en pixels d'écran, comme Blender : 2 pixels (3 à partir
    d'une épaisseur de contour de 3 dans le thème), multipliés par la taille de l'interface."""
    t = reglages.theme_vue()
    ow = int(getattr(t, "outline_width", 1))
    ps = float(getattr(bpy.context.preferences.system, "pixel_size", 1.0) or 1.0)
    return (2.0 if ow <= 2 else 3.0) * ps


def composer_vue(v, vp, space, scene=None, view_layer=None, lineaire=None):
    from . import dessin

    img = v.image
    if img is None:
        return False
    scene = scene or bpy.context.scene
    view_layer = view_layer or bpy.context.view_layer
    if v.tex is None or v.tex_n != img["n"]:
        v.tex = dessin.Textures(img["rgba"], img["prof"], img["ids"])
        v.tex_n = img["n"]
        img["t_tex"] = journal.maintenant()
    t = reglages.theme_vue()
    sel = tuple(t.object_selected) + (1.0,)
    act = tuple(t.object_active) + (1.0,)
    contour = space.overlay.show_overlays and getattr(space.overlay, "show_outline_selected", True)
    alpha = reglages.xray(space.shading)
    if lineaire is None:
        lineaire = prefs().srgb_viewport
    compo = getattr(v, "compo", {})
    objs = par_uid(scene)
    n = max([0] + list(compo) + list(img["matrices"])) + 1
    etats = [-1.0] * n
    deltas = [None] * n
    for uid, e in compo.items():
        etats[uid] = e
    for uid, m_img in img["matrices"].items():
        o = objs.get(uid)
        if o is None:
            etats[uid] = -1.0
            continue
        mw = o.matrix_world
        if any(abs(mw[i][j] - m_img[i][j]) > 1e-7 for i in range(4) for j in range(4)):
            try:
                deltas[uid] = mw @ m_img.inverted()
            except ValueError:
                etats[uid] = -1.0
    demi = largeur_contour() * 0.5
    echelle = v.taille[0] / max(1, v.tex.w)
    # Bord adouci par le masque des objets : pas en ombrage fil de fer (des lignes d'un pixel)
    aa = getattr(bpy.context.preferences.system, "viewport_aa", "8") != "OFF" and space.shading.type != "WIREFRAME"
    grille = dessin.composer(v.tex, etats, img["vp"], vp, img["persp"], sel, act, alpha, 1 if contour else 0, lineaire, demi=demi, echelle=echelle, deltas=deltas, attenue=prefs().contour_cache, bords=aa)
    ov = space.overlay
    if ov.show_overlays and ov.show_object_origins:
        pts, cols = [], []
        actif = view_layer.objects.active
        tout = getattr(ov, "show_object_origins_all", False)
        for o in objs.values():
            if compo.get(o.aryadne_uid, -1.0) < 0.0:
                continue
            choisi = o.select_get(view_layer=view_layer)
            if choisi or tout:
                pts.append(tuple(o.matrix_world.translation))
                cols.append(act if o == actif else (sel if choisi else (0.9, 0.9, 0.9, 1.0)))
        taille = float(getattr(bpy.context.preferences.view, "object_origin_size", 6))
        ps = float(getattr(bpy.context.preferences.system, "pixel_size", 1.0) or 1.0)
        dessin.origines(pts, cols, vp, v.taille, taille * ps * 0.5, lineaire)
    if v.journal_n != img["n"]:
        v.journal_n = img["n"]
        journal.image(img, img["reponse"], img.get("t_tex", img["t_pris"]), journal.maintenant())
    return grille


# ---------- sélection ----------


def objet_sous(px, py, v=None):
    """Objet lourd visible au pixel (px, py) d'une vue (coordonnées de région, origine en bas à
    gauche), ou None. Si un objet de Blender est devant, rend None : la sélection de Blender vaut."""
    vues = [v] if v is not None else list(G.vues.values())
    objs = par_uid()
    for v in vues:
        img = v.image
        if img is None:
            continue
        prof, ids = img["prof"], img["ids"]
        ih, iw = prof.shape
        w, h = v.taille
        ix, iy = int(px * iw / max(w, 1)), int(py * ih / max(h, 1))
        if not (0 <= ix < iw and 0 <= iy < ih):
            continue
        uid = int(ids[iy, ix])
        if uid == 0 or getattr(v, "compo", {}).get(uid, -1.0) < 0.0:
            continue
        o = objs.get(uid)
        if o is None:
            continue
        # Point touché, dans le monde
        ndc = Vector(((ix + 0.5) / iw * 2 - 1, (iy + 0.5) / ih * 2 - 1, float(prof[iy, ix]) * 2 - 1, 1.0))
        p = img["vp"].inverted() @ ndc
        p = p.xyz / p.w
        inv = v.view_matrix.inverted()
        if v.persp:
            orig = inv.translation
        else:
            d = (inv.to_3x3() @ Vector((0, 0, -1))).normalized()
            orig = p - d * 1e5
        dirv = p - orig
        dist = dirv.length
        if dist > 0:
            hit, loc, _n, _i, obj_touche, _m = bpy.context.scene.ray_cast(bpy.context.evaluated_depsgraph_get(), orig, dirv / dist, distance=dist * 0.999)
            if hit and (obj_touche is None or not obj_touche.original.aryadne_lourd):
                return None
        return o
    return None


def choisir(o, extend=False, deselect=False, toggle=False):
    vl = bpy.context.view_layer
    if deselect:
        o.select_set(False)
    elif toggle:
        if o.select_get() and vl.objects.active == o:
            o.select_set(False)
        elif o.select_get():
            vl.objects.active = o
        else:
            o.select_set(True)
            vl.objects.active = o
    elif extend:
        o.select_set(True)
        vl.objects.active = o
    else:
        for x in vl.objects:
            if x.select_get():
                x.select_set(False)
        o.select_set(True)
        vl.objects.active = o


def selection_auto():
    """Les clics de sélection passent par Blender (ses raccourcis, ses outils) ; après coup, si le
    clic tombait sur un objet lourd que Blender ne voit pas, on le choisit."""
    wm = bpy.context.window_manager
    if not wm.operators:
        return
    op = wm.operators[-1]
    p = op.as_pointer()
    if p == G.dernier_op:
        return
    G.dernier_op = p
    if bpy.context.mode != "OBJECT":
        return
    props = op.properties
    if op.bl_idname == "VIEW3D_OT_select":
        loc = tuple(props.location)
        o = objet_sous(loc[0], loc[1])
        if o is not None:
            choisir(o, props.extend, props.deselect, props.toggle)
            bpy.ops.ed.undo_push(message="Sélectionner")
            redessiner()
    elif op.bl_idname == "VIEW3D_OT_select_box":
        selection_cadre(props.xmin, props.xmax, props.ymin, props.ymax, props.mode)


def selection_cadre(x0, x1, y0, y1, mode):
    touches = set()
    for v in G.vues.values():
        img = v.image
        if img is None:
            continue
        ids = img["ids"]
        ih, iw = ids.shape
        w, h = v.taille
        a = ids[max(0, int(y0 * ih / h)):min(ih, int(y1 * ih / h) + 1), max(0, int(x0 * iw / w)):min(iw, int(x1 * iw / w) + 1)]
        touches.update(int(u) for u in set(a.ravel().tolist()) if u and getattr(v, "compo", {}).get(int(u), -1.0) >= 0.0)
    if not touches:
        return
    objs = par_uid()
    for uid in touches:
        o = objs.get(uid)
        if o is None:
            continue
        if mode == "SUB":
            o.select_set(False)
        elif mode == "XOR":
            o.select_set(not o.select_get())
        else:
            o.select_set(True)
    bpy.ops.ed.undo_push(message="Sélection au cadre")
    redessiner()


# ---------- gestionnaires ----------


@persistent
def apres_depsgraph(scene, depsgraph):
    if not G.actif():
        return
    now = time.time()
    for u in depsgraph.updates:
        idb = u.id
        if isinstance(idb, bpy.types.Object) and idb.type == "MESH" and u.is_updated_geometry:
            orig = idb.original
            if not orig.aryadne_lourd:
                continue
            ob = G.objets.get(orig.aryadne_uid)
            if ob is not None and G.ignorer.get(ob.uid, 0) <= now:
                ob.sale = True
        elif isinstance(idb, bpy.types.Mesh):
            for ob in G.objets.values():
                o = bpy.data.objects.get(ob.nom)
                if o is not None and o.data == idb.original:
                    ob.sale = True


@persistent
def avant_sauvegarde(*_):
    # Le fichier enregistré ne garde aucune trace de l'affichage lourd : sans l'add-on, il s'ouvre normalement
    for o in lourds_partout():
        montrer_blender(o)


@persistent
def apres_sauvegarde(*_):
    if G.actif():
        for o in lourds_partout():
            ob = G.objets.get(o.aryadne_uid)
            if ob is not None and ob.montre:
                masquer_blender(o)


@persistent
def avant_chargement(*_):
    G.vues.clear()


@persistent
def apres_chargement(*_):
    G.objets.clear()
    G.vues.clear()
    if G.actif():
        G.moteur.envoyer({"cmd": "vider"})
    elif lourds_partout() and prefs().demarrage_auto and chemin_exe():
        demarrer()


@persistent
def apres_annuler(*_):
    # Annuler peut rendre ou retirer le modificateur et changer la géométrie : on revérifie tout
    # (l'empreinte évite de renvoyer une géométrie identique)
    if G.actif():
        for ob in G.objets.values():
            ob.sale = True
        for o in bpy.data.objects:
            if not o.aryadne_lourd and maillage.modificateur(o) is not None:
                montrer_blender(o)
        for v in G.vues.values():
            v.cle = None


def reprendre():
    """Après l'activation de l'extension (ou son retour) : le moteur repart si des objets lourds
    attendent dans le fichier ouvert."""
    try:
        if not G.actif() and lourds_partout() and prefs().demarrage_auto and chemin_exe():
            demarrer()
            redessiner()
    except Exception as e:
        G.erreur = str(e)
    return None


# ---------- interface ----------


class AryadnePreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    chemin: StringProperty(name="Exécutable Aryadne", subtype="FILE_PATH", description="Le programme aryadne (aryadne.exe sous Windows)")
    demarrage_auto: BoolProperty(name="Démarrer le moteur au besoin", default=True)
    reduction: FloatProperty(name="Taille pendant le mouvement", default=0.5, min=0.2, max=1.0, subtype="FACTOR", description="Pendant que la vue bouge, l'image est d'abord rendue réduite (plus vite), puis pleine dès qu'elle s'arrête")
    srgb_viewport: BoolProperty(name="Couleurs linéaires vers la vue", default=True, description="La vue 3D de Blender encode elle-même ses couleurs en sRGB. Décoche si l'objet lourd paraît délavé ou trop sombre par rapport à Blender")
    contour_cache: FloatProperty(name="Contour caché", default=0.5, min=0.0, max=1.0, subtype="FACTOR", description="Opacité du contour de sélection là où un objet de Blender le cache")
    methode: EnumProperty(
        name="Masquer l'objet dans Blender par",
        items=[
            ("MODIF", "Modificateur (recommandé)", "Un modificateur de vue, retiré à l'enregistrement, ne laisse que les bornes : rien à l'écran"),
            ("BOITE", "Boîte", "Affichage en boîte : Blender dessine la boîte de l'objet"),
        ],
        default="MODIF",
    )
    journal: BoolProperty(name="Journal de débogage", default=False, update=maj_journal, description="Écrit dans la console de Blender chaque étape de chaque image (demande, rendu, réception, texture, dessin) et chaque envoi de maillage, avec leurs temps")

    def draw(self, context):
        l = self.layout
        l.prop(self, "chemin")
        if not self.chemin and exe_par_defaut():
            l.label(text="Trouvé : " + exe_par_defaut(), icon="CHECKMARK")
        l.prop(self, "demarrage_auto")
        l.prop(self, "reduction")
        l.prop(self, "methode")
        l.prop(self, "srgb_viewport")
        l.prop(self, "contour_cache")
        l.prop(self, "journal")
        etat_ui(l)


def etat_ui(l):
    r = l.row(align=True)
    if G.actif():
        r.label(text="Moteur en marche (%s)" % (G.moteur.version or "?"), icon="CHECKMARK")
        r.operator("aryadne.arreter", text="", icon="PAUSE")
    else:
        r.label(text="Moteur arrêté", icon="RADIOBUT_OFF")
        r.operator("aryadne.demarrer", text="", icon="PLAY")
    if G.erreur:
        l.label(text=G.erreur[:120], icon="ERROR")


class ARYADNE_OT_signaler(bpy.types.Operator):
    bl_idname = "aryadne.signaler"
    bl_label = "Message d'Aryadne"
    bl_options = {"INTERNAL"}

    texte: StringProperty()
    niveau: StringProperty(default="WARNING")

    def execute(self, context):
        self.report({self.niveau if self.niveau in {"INFO", "WARNING", "ERROR"} else "WARNING"}, self.texte)
        return {"FINISHED"}


class ARYADNE_OT_demarrer(bpy.types.Operator):
    bl_idname = "aryadne.demarrer"
    bl_label = "Démarrer le moteur"
    bl_description = "Lance le moteur Aryadne en arrière-plan"

    def execute(self, context):
        if not demarrer():
            self.report({"ERROR"}, G.erreur)
            return {"CANCELLED"}
        redessiner()
        return {"FINISHED"}


class ARYADNE_OT_arreter(bpy.types.Operator):
    bl_idname = "aryadne.arreter"
    bl_label = "Arrêter le moteur"
    bl_description = "Arrête le moteur ; Blender redessine lui-même les objets lourds"

    def execute(self, context):
        arreter()
        redessiner()
        return {"FINISHED"}


class ARYADNE_OT_scene_lourde(bpy.types.Operator):
    bl_idname = "aryadne.scene_lourde"
    bl_label = "Tester avec une scène lourde"
    bl_description = "Ajoute une sphère bruitée de plusieurs millions de triangles, en affichage lourd"
    bl_options = {"REGISTER", "UNDO"}

    millions: FloatProperty(name="Millions de triangles", default=5.0, min=0.1, max=40.0)

    def execute(self, context):
        from . import scene_test

        t0 = time.perf_counter()
        o = scene_test.creer_objet("Sphère lourde", int(self.millions * 1e6), context.collection)
        o.location = context.scene.cursor.location
        for x in context.view_layer.objects:
            x.select_set(False)
        o.select_set(True)
        context.view_layer.objects.active = o
        o.aryadne_lourd = True
        self.report({"INFO"}, "%d faces créées en %.1f s" % (len(o.data.polygons), time.perf_counter() - t0))
        return {"FINISHED"}


class VIEW3D_PT_aryadne(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Aryadne"
    bl_label = "Affichage lourd"

    def draw(self, context):
        l = self.layout
        o = context.object
        if o is not None and o.type == "MESH":
            l.prop(o, "aryadne_lourd", text="Affichage lourd (Aryadne)")
            if o.aryadne_lourd and o.mode != "OBJECT":
                l.label(text="Hors du mode Objet : Blender dessine l'objet", icon="INFO")
        etat_ui(l)
        if G.stats:
            c = l.column(align=True)
            s = G.stats
            if s.get("triangles"):
                c.label(text="%s triangles" % format(s["triangles"], ",").replace(",", " "))
            if s.get("envoi_ms") is not None:
                c.label(text="Lecture : %.0f ms" % s["envoi_ms"])
            if s.get("image_ms") is not None:
                c.label(text="Image %s : %.0f ms" % (s.get("image", ""), s["image_ms"]))
        l.operator("aryadne.scene_lourde", icon="MESH_UVSPHERE")


class ARYADNE_OT_pont_envoyer(bpy.types.Operator):
    bl_idname = "aryadne.pont_envoyer"
    bl_label = "Sculpter dans Aryadne"
    bl_description = "Ouvre l'objet actif dans la fenêtre de sculpture d'Aryadne, faite pour des millions de points. Son bouton « Renvoyer à Blender » met ce maillage à jour (UV, matériaux et modificateurs restent)"
    bl_options = {"REGISTER"}

    essai: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        o = context.object
        return o is not None and o.type == "MESH"

    def execute(self, context):
        try:
            s = pont.envoyer(context.object, chemin_exe(), self.essai or None)
        except (RuntimeError, OSError) as e:
            self.report({"WARNING"}, str(e))
            return {"CANCELLED"}
        self.report({"INFO"}, "Envoyé à Aryadne (%.0f ms)" % s.mesures["blender_ms"])
        return {"FINISHED"}


def entete_pont(self, context):
    """Une icône discrète dans l'en-tête de la vue 3D, allumée quand l'objet est ouvert dans Aryadne."""
    o = context.object
    if o is None or o.type != "MESH":
        return
    self.layout.operator("aryadne.pont_envoyer", text="", icon="SCULPTMODE_HLT", depress=pont.session_de(o) is not None)


class VIEW3D_PT_aryadne_pont(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Aryadne"
    bl_label = "Pont de sculpture"

    def draw(self, context):
        l = self.layout
        o = context.object
        ouvert = pont.session_de(o)
        l.operator("aryadne.pont_envoyer", icon="SCULPTMODE_HLT", depress=ouvert is not None)
        c = l.column(align=True)
        if ouvert is not None:
            c.label(text="Ouvert dans Aryadne", icon="CHECKMARK")
        d = pont.DERNIER
        if d.get("blender_ms") is not None:
            c.label(text="Envoi : %.0f ms" % d["blender_ms"])
        if d.get("retour_ms") is not None:
            c.label(text="Retour : %.0f ms" % d["retour_ms"])
        if pont.MESSAGES:
            niveau, texte = pont.MESSAGES[-1]
            c.label(text=texte, icon="INFO" if niveau == "INFO" else "ERROR")


def menu_ajout(self, context):
    self.layout.operator("aryadne.scene_lourde", text="Sphère lourde (Aryadne)", icon="MESH_UVSPHERE")


CLASSES = (AryadnePreferences, ARYADNE_OT_signaler, ARYADNE_OT_demarrer, ARYADNE_OT_arreter, ARYADNE_OT_scene_lourde, ARYADNE_OT_pont_envoyer, VIEW3D_PT_aryadne, VIEW3D_PT_aryadne_pont)
HANDLERS = (
    (bpy.app.handlers.depsgraph_update_post, apres_depsgraph),
    (bpy.app.handlers.save_pre, avant_sauvegarde),
    (bpy.app.handlers.save_post, apres_sauvegarde),
    (bpy.app.handlers.load_pre, avant_chargement),
    (bpy.app.handlers.load_post, apres_chargement),
    (bpy.app.handlers.undo_post, apres_annuler),
    (bpy.app.handlers.redo_post, apres_annuler),
)


def register():
    # Un retour après désactivation repart d'un état neuf (le module peut être gardé par Blender)
    G.__init__()
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Object.aryadne_lourd = BoolProperty(name="Affichage lourd (Aryadne)", description="Le moteur Aryadne dessine cet objet : très rapide pour les maillages de millions de triangles", default=False, update=maj_lourd)
    bpy.types.Object.aryadne_uid = IntProperty(default=0, options={"HIDDEN"})
    for liste, f in HANDLERS:
        if f not in liste:
            liste.append(f)
    G.handle = bpy.types.SpaceView3D.draw_handler_add(dessiner, (), "WINDOW", "POST_VIEW")
    bpy.types.VIEW3D_MT_mesh_add.append(menu_ajout)
    bpy.types.VIEW3D_HT_header.append(entete_pont)
    try:
        journal.actif[0] = bool(prefs().journal)
    except Exception:
        pass
    bpy.app.timers.register(reprendre, first_interval=0.2)


def unregister():
    from . import dessin

    arreter()
    # Tout redevient comme avant : plus de modificateur, affichage d'origine
    for o in bpy.data.objects:
        if maillage.modificateur(o) is not None or "aryadne_affichage" in o:
            montrer_blender(o)
    g = bpy.data.node_groups.get(maillage.NOM_GROUPE)
    if g is not None and g.users == 0:
        bpy.data.node_groups.remove(g)
    for f in (tic, reprendre):
        if bpy.app.timers.is_registered(f):
            bpy.app.timers.unregister(f)
    if G.handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(G.handle, "WINDOW")
        G.handle = None
    for liste, f in HANDLERS:
        if f in liste:
            liste.remove(f)
    bpy.types.VIEW3D_MT_mesh_add.remove(menu_ajout)
    bpy.types.VIEW3D_HT_header.remove(entete_pont)
    pont.fermer_tout()
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
    G.vues.clear()
    dessin.vider_caches()
    journal.actif[0] = False
    # Les cases cochées restent dans le fichier (propriétés), sans effet sans l'add-on
    del bpy.types.Object.aryadne_lourd
    del bpy.types.Object.aryadne_uid
