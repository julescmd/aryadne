# Pont de sculpture (comme GoZ) : l'objet actif part dans la fenêtre de sculpture d'Aryadne
# (`aryadne --pont`), faite pour des dizaines de millions de points. « Renvoyer à Blender » y écrit
# les positions dans un fichier ; on les pose sur le maillage d'origine, sans rien d'autre :
# UV, matériaux, modificateurs et attributs restent ceux de Blender.
#
# Mémoire : aucun tableau Python. L'envoi lit le maillage avec foreach_get directement dans un
# fichier projeté en mémoire ; le retour pose les positions avec foreach_set depuis numpy sur le
# fichier projeté.
import json
import mmap
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import bpy
import numpy as np

from . import maillage

CLE = "aryadne_pont"


class Session:
    """Une fenêtre de sculpture ouverte sur un objet."""

    def __init__(self, obj, proc, dossier, donnees, jeton):
        self.nom = obj.name
        self.jeton = jeton
        self.proc = proc
        self.dossier = dossier
        self.donnees = donnees
        self.lignes = queue.Queue()
        self.erreurs = []
        self.renvois = 0
        self.mesures = {}
        self.fini = False
        threading.Thread(target=self._lire, daemon=True).start()
        threading.Thread(target=self._lire_erreurs, daemon=True).start()

    def _lire(self):
        try:
            for ligne in self.proc.stdout:
                try:
                    self.lignes.put(json.loads(ligne))
                except ValueError:
                    pass
        finally:
            self.lignes.put({"pont": "_fin"})

    def _lire_erreurs(self):
        for ligne in self.proc.stderr:
            self.erreurs.append(ligne.decode("utf-8", "replace").rstrip())
            del self.erreurs[:-30]

    def objet(self):
        """L'objet de la session, même renommé ; None s'il a été supprimé."""
        for o in bpy.data.objects:
            if o.get(CLE) == self.jeton:
                return o
        o = bpy.data.objects.get(self.nom)
        return o if o is not None and o.type == "MESH" else None

    def nettoyer(self):
        for f in os.listdir(self.dossier) if os.path.isdir(self.dossier) else []:
            try:
                os.remove(os.path.join(self.dossier, f))
            except OSError:
                pass
        try:
            os.rmdir(self.dossier)
        except OSError:
            pass


SESSIONS = {}  # jeton -> Session
DERNIER = {}  # dernières mesures, pour le panneau et les essais
MESSAGES = []  # (niveau, texte) des derniers événements


def dire(texte, niveau="INFO"):
    MESSAGES.append((niveau, texte))
    del MESSAGES[:-20]
    print("Aryadne (pont) :", texte, flush=True)
    try:
        from . import signaler

        if niveau != "INFO":
            signaler(texte, niveau)
    except Exception:
        pass


def session_de(obj):
    j = obj.get(CLE) if obj is not None else None
    s = SESSIONS.get(j) if j else None
    return s if s is not None and not s.fini else None


# ---------- envoi ----------


def ecrire_maillage(me, dossier):
    """Écrit le maillage d'origine dans un fichier projeté : (description, mesures)."""
    t0 = time.perf_counter()
    nv, nc, nf, nt = maillage.tailles(me)
    tailles = [("pos", np.float32, nv * 3), ("coins", np.int32, nc), ("tri_coins", np.int32, nt * 3), ("tri_faces", np.int32, nt)]
    dec = {}
    o = 0
    for nom, dt, nb in tailles:
        o = (o + 3) & ~3
        dec[nom] = (o, dt, nb)
        o += nb * np.dtype(dt).itemsize
    chemin = os.path.join(dossier, "maillage.bin")
    with open(chemin, "w+b") as f:
        f.truncate(max(o, 1))
        m = mmap.mmap(f.fileno(), max(o, 1))
        try:
            v = {nom: np.frombuffer(m, dtype=dt, count=nb, offset=off) for nom, (off, dt, nb) in dec.items()}
            maillage.lire_positions(me, v["pos"])
            maillage.lire_coins(me, v["coins"])
            chemin_tri = maillage.lire_tri_coins(me, v["tri_coins"])
            maillage.lire_tri_faces(me, v["tri_faces"])
            del v
        finally:
            m.close()
    desc = {
        "nom": "",
        "donnees": chemin,
        "retour": os.path.join(dossier, "retour.bin"),
        "sommets": nv,
        "coins": nc,
        "faces": nf,
        "triangles": nt,
        "decalage_coins": dec["coins"][0],
        "decalage_tri_coins": dec["tri_coins"][0],
        "decalage_tri_faces": dec["tri_faces"][0],
    }
    return desc, {"ecriture_ms": round((time.perf_counter() - t0) * 1000.0, 1), "chemin_triangles": chemin_tri, "octets": o}


def envoyer(obj, exe, essai=None):
    """Ouvre la fenêtre de sculpture sur `obj` (maillage de base, pas évalué). Rend la session."""
    if not exe or not os.path.isfile(exe):
        raise RuntimeError("Exécutable Aryadne introuvable : %r (préférences de l'extension)" % (exe,))
    if obj is None or obj.type != "MESH":
        raise RuntimeError("Choisis un objet maillage")
    s = session_de(obj)
    if s is not None and s.proc.poll() is None:
        raise RuntimeError("« %s » est déjà ouvert dans Aryadne" % obj.name)
    t0 = time.perf_counter()
    # En mode édition, les changements en cours passent d'abord dans le maillage
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    me = obj.data
    jeton = uuid.uuid4().hex[:12]
    obj[CLE] = jeton
    dossier = tempfile.mkdtemp(prefix="aryadne-pont-")
    desc, mes = ecrire_maillage(me, dossier)
    desc["nom"] = obj.name
    chemin_desc = os.path.join(dossier, "maillage.json")
    with open(chemin_desc, "w", encoding="utf-8") as f:
        json.dump(desc, f)
    cmd = [exe, "--pont", chemin_desc]
    if essai:
        cmd += ["--essai", essai]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" and essai else 0
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, creationflags=flags)
    s = Session(obj, proc, dossier, desc["donnees"], jeton)
    s.mesures = dict(mes, sommets=desc["sommets"], triangles=desc["triangles"], blender_ms=round((time.perf_counter() - t0) * 1000.0, 1))
    SESSIONS[jeton] = s
    DERNIER.clear()
    DERNIER.update(s.mesures)
    if not bpy.app.timers.is_registered(verifier):
        bpy.app.timers.register(verifier, first_interval=0.05, persistent=True)
    return s


# ---------- retour ----------


def _contexte(obj):
    """Ce qu'il faut à bpy.ops depuis un timer : une fenêtre, et l'objet actif."""
    d = {"active_object": obj, "object": obj, "selected_objects": [obj], "selected_editable_objects": [obj]}
    wm = bpy.context.window_manager
    wins = list(getattr(wm, "windows", []) or [])
    if wins:
        d["window"] = wins[0]
        for a in wins[0].screen.areas:
            if a.type == "VIEW_3D":
                d["area"] = a
                d["region"] = [r for r in a.regions if r.type == "WINDOW"][0]
                break
    return d


def changer_mode(obj, mode):
    if obj.mode == mode:
        return True
    try:
        vl = bpy.context.view_layer
        if vl.objects.active is not obj:
            vl.objects.active = obj
        with bpy.context.temp_override(**_contexte(obj)):
            bpy.ops.object.mode_set(mode=mode)
        return obj.mode == mode
    except Exception as e:
        print("Aryadne (pont) : changement de mode impossible :", e, flush=True)
        return False


def poser_positions(me, pos):
    """Positions (numpy float32 à plat) sur le maillage : chemin rapide par l'attribut."""
    a = me.attributes.get("position")
    try:
        if a is None:
            raise TypeError
        a.data.foreach_set("vector", pos)
    except (TypeError, RuntimeError, ValueError):
        me.vertices.foreach_set("co", pos)
    sk = me.shape_keys
    if sk is not None and sk.reference_key is not None:
        # Avec des clés de forme, la forme de base doit suivre
        sk.reference_key.data.foreach_set("co", pos)
    me.update()


def appliquer(s, r):
    t0 = time.perf_counter()
    chemin = r.get("retour")
    n = int(r.get("sommets", -1))
    try:
        obj = s.objet()
        if obj is None:
            dire("« %s » n'existe plus : le renvoi d'Aryadne est ignoré" % s.nom, "WARNING")
            return False
        me = obj.data
        if len(me.vertices) != n:
            dire("« %s » n'a plus le même nombre de sommets (%d, Aryadne en renvoie %d) : renvoi ignoré" % (obj.name, len(me.vertices), n), "WARNING")
            return False
        if os.path.getsize(chemin) != n * 12:
            dire("Fichier de retour incomplet : renvoi ignoré", "WARNING")
            return False
        mode = obj.mode
        if mode != "OBJECT" and not changer_mode(obj, "OBJECT"):
            dire("Impossible de repasser en mode Objet : renvoi ignoré", "WARNING")
            return False
        me = obj.data
        t1 = time.perf_counter()
        pos = np.memmap(chemin, dtype=np.float32, mode="r", shape=(n * 3,))
        try:
            poser_positions(me, pos)
        finally:
            # Le fichier doit être libre avant d'être effacé (Windows)
            m = getattr(pos, "_mmap", None)
            del pos
            if m is not None:
                m.close()
        pose_ms = (time.perf_counter() - t1) * 1000.0
        # Ctrl+Z dans Blender revient à avant le renvoi
        try:
            with bpy.context.temp_override(**_contexte(obj)):
                bpy.ops.ed.undo_push(message="Aryadne : sculpture")
        except Exception:
            pass
        if mode != "OBJECT":
            changer_mode(obj, "EDIT" if mode == "EDIT" else mode)
        s.renvois += 1
        DERNIER.update(retour_ms=round((time.perf_counter() - t0) * 1000.0, 1), pose_ms=round(pose_ms, 1), renvois=s.renvois, ecriture_aryadne_ms=r.get("ecriture_ms"))
        dire("« %s » mis à jour depuis Aryadne (%.0f ms)" % (obj.name, (time.perf_counter() - t0) * 1000.0))
        for a in bpy.context.screen.areas if bpy.context.screen else []:
            if a.type == "VIEW_3D":
                a.tag_redraw()
        return True
    finally:
        try:
            os.remove(chemin)
        except OSError:
            pass


def verifier():
    """Timer : lit les messages des fenêtres de sculpture."""
    for j, s in list(SESSIONS.items()):
        while True:
            try:
                r = s.lignes.get_nowait()
            except queue.Empty:
                break
            p = r.get("pont")
            if p == "pret":
                # Aryadne a tout lu : le fichier envoyé ne sert plus
                try:
                    os.remove(s.donnees)
                except OSError:
                    pass
                DERNIER.update(aryadne_lecture_ms=r.get("lecture_ms"), aryadne_construction_ms=r.get("construction_ms"), aryadne_memoire=r.get("memoire"))
            elif p == "renvoi":
                appliquer(s, r)
            elif p == "erreur":
                dire("Aryadne : %s" % r.get("erreur"), "WARNING")
            elif p == "ferme":
                s.ferme = r
            elif p == "_fin":
                s.proc.wait()
                s.fini = True
                f = getattr(s, "ferme", None) or {}
                if s.renvois == 0:
                    dire("Aryadne fermé sans renvoi : « %s » n'a pas changé" % s.nom)
                elif f.get("modifie"):
                    dire("Aryadne fermé : les derniers changements n'ont pas été renvoyés")
                if s.proc.returncode not in (0, None) and not f:
                    dire("Aryadne s'est arrêté (code %s) : %s" % (s.proc.returncode, " ".join(s.erreurs[-3:])), "WARNING")
                s.nettoyer()
                del SESSIONS[j]
                break
    return 0.1 if SESSIONS else None


def fermer_tout():
    for s in list(SESSIONS.values()):
        try:
            if s.proc.poll() is None:
                s.proc.terminate()
        except Exception:
            pass
        s.nettoyer()
    SESSIONS.clear()
    if bpy.app.timers.is_registered(verifier):
        bpy.app.timers.unregister(verifier)
