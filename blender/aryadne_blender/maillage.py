# Lecture d'un maillage Blender vers le moteur, la plus rapide possible : chaque tableau va par
# foreach_get directement dans le fichier partagé (aucune liste Python). Le moteur reçoit la
# forme de Blender telle quelle (sommet de chaque coin, coins de chaque triangle, face de chaque
# triangle) et en tire lui-même triangles, arêtes réelles et matériaux, en parallèle.
import ctypes
import zlib

import bpy
import numpy as np

NOM_MOD = "Aryadne (affichage lourd)"
NOM_GROUPE = ".Aryadne affichage lourd v2"


def groupe_cache():
    """Groupe de nœuds qui remplace la géométrie par les 8 coins de sa boîte, en points de rayon nul :
    Blender ne dessine plus rien en mode Solid, mais garde les bonnes bornes (cadrer la vue avec
    « . » du pavé numérique), l'origine et les gizmos."""
    g = bpy.data.node_groups.get(NOM_GROUPE)
    if g is not None and g.bl_idname == "GeometryNodeTree":
        return g
    g = bpy.data.node_groups.new(NOM_GROUPE, "GeometryNodeTree")
    g.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    g.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    n = g.nodes
    gi = n.new("NodeGroupInput")
    go = n.new("NodeGroupOutput")
    bb = n.new("GeometryNodeBoundBox")
    mp = n.new("GeometryNodeMeshToPoints")
    mp.inputs["Radius"].default_value = 0.0
    gi.location, bb.location, mp.location, go.location = (-500, 0), (-300, 0), (-100, 0), (100, 0)
    g.links.new(gi.outputs[0], bb.inputs[0])
    g.links.new(bb.outputs[0], mp.inputs[0])
    g.links.new(mp.outputs[0], go.inputs[0])
    return g


def modificateur(obj):
    return obj.modifiers.get(NOM_MOD)


def ajouter_cache(obj):
    m = modificateur(obj)
    if m is None:
        m = obj.modifiers.new(NOM_MOD, "NODES")
        m.node_group = groupe_cache()
        m.show_render = False
        # En mode édition, Blender dessine lui-même le maillage : le modificateur ne s'y applique pas
        m.show_in_editmode = False
        m.show_on_cage = False
        m.show_expanded = False
    return m


def retirer_cache(obj):
    m = modificateur(obj)
    if m is not None:
        obj.modifiers.remove(m)


def autres_modificateurs(obj):
    return [m for m in obj.modifiers if m.name != NOM_MOD and m.show_viewport]


def maillage_evalue(obj, depsgraph):
    """Maillage tel que Blender le montrerait (avec les modificateurs), sans notre cache.
    Rend (mesh, fin) : appeler fin() une fois la lecture faite."""
    if not autres_modificateurs(obj):
        # Pas d'autre modificateur : le maillage d'origine suffit, sans rien réévaluer
        return obj.data, lambda: None
    m = modificateur(obj)
    remis = False
    if m is not None and m.show_viewport:
        m.show_viewport = False
        remis = True
        depsgraph.update()
    ev = obj.evaluated_get(depsgraph)
    me = ev.to_mesh()

    def fin():
        ev.to_mesh_clear()
        if remis:
            m.show_viewport = True

    return me, fin


# ---------- lecture rapide ----------


def _attribut(me, nom, champ, dest):
    """foreach_get sur un attribut (chemin rapide : copie d'un bloc) ; False s'il n'existe pas."""
    a = me.attributes.get(nom)
    if a is None:
        return False
    try:
        a.data.foreach_get(champ, dest)
        return True
    except (TypeError, RuntimeError, ValueError):
        return False


def lire_positions(me, dest):
    if not _attribut(me, "position", "vector", dest):
        me.vertices.foreach_get("co", dest)


def lire_coins(me, dest):
    """Sommet de chaque coin (int32)."""
    if not _attribut(me, ".corner_vert", "value", dest):
        me.loops.foreach_get("vertex_index", dest)


def lire_tri_coins(me, dest):
    """Coins des triangles de Blender (int32, nt × 3), dans le même ordre que loop_triangles.
    foreach_get passe par chaque triangle (lent : 0,4 s pour 5 M) ; le tableau est pourtant
    d'un seul bloc en mémoire : on le copie directement, après avoir vérifié sa disposition sur
    quelques triangles. Sinon, le chemin lent."""
    lt = me.loop_triangles
    nt = len(lt)
    if nt >= 2:
        try:
            p0 = lt[0].as_pointer()
            pas = lt[1].as_pointer() - p0
            if pas in (12, 16) and lt[nt - 1].as_pointer() == p0 + pas * (nt - 1):
                k = pas // 4
                src = np.ctypeslib.as_array((ctypes.c_int32 * (nt * k)).from_address(p0)).reshape(nt, k)
                d = dest.reshape(nt, 3)
                d[:] = src[:, :3]
                # Vérification sur des triangles pris un peu partout
                for i in set(np.linspace(0, nt - 1, 33).astype(int).tolist()):
                    if tuple(lt[i].loops) != tuple(int(x) for x in d[i]):
                        raise ValueError("disposition inattendue")
                return "direct"
        except (ValueError, TypeError, AttributeError, OverflowError):
            pass
    lt.foreach_get("loops", dest)
    return "foreach_get"


def lire_tri_faces(me, dest):
    tp = getattr(me, "loop_triangle_polygons", None)
    if tp is not None:
        try:
            tp.foreach_get("value", dest)
            return
        except (TypeError, RuntimeError):
            pass
    me.loop_triangles.foreach_get("polygon_index", dest)


def lire_materiaux(me, dest):
    if not _attribut(me, "material_index", "value", dest):
        dest[:] = 0


def tailles(me):
    """Nombre de sommets, coins, faces et triangles (triangulation de Blender)."""
    me.calc_loop_triangles()
    return len(me.vertices), len(me.loops), len(me.polygons), len(me.loop_triangles)


def empreinte_de(me, pos=None, coins=None):
    """Empreinte rapide de la géométrie (positions, coins, matériaux) : 20 ms pour 5 M triangles.
    Égale : rien à renvoyer au moteur."""
    nv, nc, nf = len(me.vertices), len(me.loops), len(me.polygons)
    if pos is None:
        pos = np.empty(nv * 3, dtype=np.float32)
        lire_positions(me, pos)
    if coins is None:
        coins = np.empty(nc, dtype=np.int32)
        lire_coins(me, coins)
    mi = 0
    a = me.attributes.get("material_index")
    if a is not None and len(me.materials) > 1:
        t = np.empty(nf, dtype=np.int32)
        if _attribut(me, "material_index", "value", t):
            mi = zlib.crc32(t)
    return (nv, nc, nf, zlib.crc32(pos), zlib.crc32(coins), mi, tuple(m.name if m else "" for m in me.materials))


def envoyer(moteur, ident, obj, depsgraph, attendre=False, **champs):
    """Envoie le maillage évalué de `obj` au moteur, sans attendre sa lecture. Rend (numéro de la
    commande ou réponse, mesures, empreinte)."""
    import time

    t0 = time.perf_counter()
    me, fin = maillage_evalue(obj, depsgraph)
    mesures = {}
    emp = [None]
    try:
        nv, nc, nf, nt = tailles(me)
        avec_mat = len(me.materials) > 1 and me.attributes.get("material_index") is not None
        t = [("sommets_pos", np.float32, nv * 3), ("coins", np.int32, nc), ("tri_coins", np.int32, nt * 3), ("tri_faces", np.int32, nt)]
        if avec_mat:
            t.append(("materiaux_faces", np.int32, nf))

        def remplir(v):
            t1 = time.perf_counter()
            lire_positions(me, v["sommets_pos"])
            lire_coins(me, v["coins"])
            mesures["chemin_triangles"] = lire_tri_coins(me, v["tri_coins"])
            lire_tri_faces(me, v["tri_faces"])
            if avec_mat:
                lire_materiaux(me, v["materiaux_faces"])
            mesures["lecture_ms"] = round((time.perf_counter() - t1) * 1000.0, 1)
            if me == obj.data:
                emp[0] = empreinte_de(me, v["sommets_pos"], v["coins"])

        champs = dict(champs, sommets=nv, triangles=nt, coins=nc, faces=nf)
        t2 = time.perf_counter()
        r = moteur.envoyer_maillage(ident, remplir, t, champs, attendre=attendre)
        mesures["fichier_ms"] = round((time.perf_counter() - t2) * 1000.0 - mesures.get("lecture_ms", 0.0), 1)
    finally:
        fin()
    mesures["triangles"] = nt
    mesures["blender_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return r, mesures, emp[0]


def empreinte(obj):
    """Empreinte du maillage d'origine quand aucun autre modificateur ne le change. None quand
    il y en a d'autres : on renvoie alors à chaque changement signalé par Blender."""
    if autres_modificateurs(obj):
        return None
    return empreinte_de(obj.data)
