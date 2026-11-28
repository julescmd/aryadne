# Client du moteur Aryadne (`aryadne --moteur`) : processus enfant, commandes en lignes JSON,
# images lues dans un fichier projeté en mémoire. Ce module n'importe pas bpy : il se teste
# aussi hors de Blender.
#
# Une tâche lit les réponses du moteur. Quand une image est annoncée, c'est elle qui la copie
# tout de suite (le moteur peut réécrire la case peu après) et vérifie que la case n'a pas
# changé pendant la copie. Blender n'attend donc jamais le moteur.
import json
import mmap
import os
import queue
import struct
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np

MAGIE = b"ARYI"
PROTOCOLE = 2


class ErreurMoteur(RuntimeError):
    pass


def maintenant():
    """Horloge des journaux, en millisecondes."""
    return time.perf_counter() * 1000.0


class Moteur:
    """Le processus du moteur et ses échanges."""

    def __init__(self, exe):
        self.exe = exe
        self.proc = None
        self.n = 0
        self.attente = {}  # n -> [Event, réponse]
        self.libres = queue.Queue()  # réponses que personne n'attend (images, objets)
        self.journal = []  # dernières lignes d'erreur du moteur
        self.verrou = threading.Lock()
        self.verrou_ecriture = threading.Lock()
        self.cartes = {}  # chemin -> (mmap, fichier), tenus par la tâche de lecture
        self.version = None
        self.fichiers = {}  # n -> fichier de maillage à effacer à la réponse
        self.code = None  # code de sortie quand le moteur s'est arrêté

    # ---------- processus ----------

    def demarrer(self):
        if self.vivant():
            return
        if not self.exe or not os.path.isfile(self.exe):
            raise ErreurMoteur("Exécutable Aryadne introuvable : %r" % (self.exe,))
        flags = 0
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        self.code = None
        self.proc = subprocess.Popen(
            [self.exe, "--moteur"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=flags,
        )
        threading.Thread(target=self._lire, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._lire_erreurs, args=(self.proc,), daemon=True).start()
        r = self.appeler({"cmd": "bonjour"}, delai=15.0)
        if r.get("protocole") != PROTOCOLE:
            self.arreter()
            raise ErreurMoteur("Version du moteur différente (protocole %s, l'extension attend %s) : mets à jour Aryadne ou l'extension" % (r.get("protocole"), PROTOCOLE))
        self.version = r.get("version")

    def vivant(self):
        if self.proc is None:
            return False
        c = self.proc.poll()
        if c is not None and self.code is None:
            self.code = c
        return c is None

    def arreter(self):
        p = self.proc
        if p is None:
            return
        try:
            if p.poll() is None:
                self.envoyer({"cmd": "quitter"})
                try:
                    p.wait(2.0)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(2.0)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        self.proc = None
        for ev in list(self.attente.values()):
            ev[0].set()
        self.attente.clear()
        for chemin in list(self.fichiers.values()):
            _effacer(chemin)
        self.fichiers.clear()

    def _lire(self, proc):
        try:
            for ligne in proc.stdout:
                try:
                    r = json.loads(ligne)
                except ValueError:
                    continue
                r["_t_recu"] = maintenant()
                n = r.get("n")
                chemin = self.fichiers.pop(n, None)
                if chemin is not None:
                    _effacer(chemin)
                if r.get("cmd") == "image" and r.get("ok") and not r.get("annule"):
                    try:
                        r["_image"] = self._copier(r)
                    except Exception as e:  # fichier disparu, taille inattendue
                        r["_image"] = None
                        r["_erreur_copie"] = str(e)
                    r["_t_copie"] = maintenant()
                with self.verrou:
                    ev = self.attente.pop(n, None)
                if ev is not None:
                    ev[1] = r
                    ev[0].set()
                else:
                    self.libres.put(r)
        finally:
            for m, f in self.cartes.values():
                try:
                    m.close()
                    f.close()
                except Exception:
                    pass
            self.cartes.clear()
            self.libres.put({"cmd": "_fin"})

    def _lire_erreurs(self, proc):
        for ligne in proc.stderr:
            self.journal.append(ligne.decode("utf-8", "replace").rstrip())
            del self.journal[:-50]

    # ---------- échanges ----------

    def envoyer(self, cmd, attendre=False, fichier=None):
        """Envoie une commande ; rend son numéro (et un événement à attendre si demandé).
        `fichier` est effacé quand la réponse arrive."""
        if not self.vivant():
            raise ErreurMoteur("Le moteur n'est pas démarré")
        with self.verrou:
            self.n += 1
            n = self.n
            cmd = dict(cmd, n=n)
            ev = None
            if attendre:
                ev = [threading.Event(), None]
                self.attente[n] = ev
            if fichier is not None:
                self.fichiers[n] = fichier
        data = (json.dumps(cmd, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            with self.verrou_ecriture:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except (BrokenPipeError, OSError, AttributeError) as e:
            raise ErreurMoteur("Le moteur ne répond plus : %s" % e)
        return n, ev

    def appeler(self, cmd, delai=120.0):
        """Commande et réponse (bloquant : pour le démarrage et les essais, pas pour le dessin)."""
        _, ev = self.envoyer(cmd, attendre=True)
        if not ev[0].wait(delai) or ev[1] is None:
            raise ErreurMoteur("Pas de réponse du moteur à %s" % cmd.get("cmd"))
        if not ev[1].get("ok"):
            raise ErreurMoteur(ev[1].get("erreur", "erreur inconnue"))
        return ev[1]

    def reponses(self):
        """Réponses arrivées sans que personne ne les attende (images, objets chargés)."""
        out = []
        while True:
            try:
                out.append(self.libres.get_nowait())
            except queue.Empty:
                return out

    # ---------- images ----------

    def _carte(self, chemin):
        c = self.cartes.get(chemin)
        if c is None:
            # Un nouveau fichier remplace l'ancien quand la vue grandit : on lâche l'ancien
            for m, f in self.cartes.values():
                m.close()
                f.close()
            self.cartes.clear()
            f = open(chemin, "rb")
            m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            if m[0:4] != MAGIE:
                m.close()
                f.close()
                raise ErreurMoteur("Fichier d'images inattendu")
            c = self.cartes[chemin] = (m, f)
        return c[0]

    def _copier(self, r):
        """Copie l'image annoncée : (rgba uint8 h×w×4, profondeur float32 h×w, identifiants
        uint32 h×w), lignes de bas en haut. None si la case a été réécrite pendant la copie."""
        m = self._carte(r["fichier"])
        return copier_case(m, r)

    def lire_image(self, r):
        """L'image d'une réponse (déjà copiée par la tâche de lecture)."""
        return r.get("_image")

    # ---------- maillages ----------

    def envoyer_maillage(self, ident, remplir, tailles, champs, attendre=False):
        """Écrit un maillage dans un fichier temporaire projeté en mémoire, puis l'annonce au
        moteur, sans attendre : le moteur le lit en arrière-plan et répond quand l'objet est en
        place (le fichier est alors effacé). `tailles` : liste (nom, dtype, nombre) des tableaux
        dans l'ordre du fichier ; `remplir(vues)` remplit les vues numpy (dict nom -> tableau).
        Rend le numéro de la commande (ou la réponse si `attendre`)."""
        decalages = {}
        o = 0
        for nom, dt, nb in tailles:
            o = (o + 3) & ~3
            decalages[nom] = (o, dt, nb)
            o += nb * np.dtype(dt).itemsize
        fd, chemin = tempfile.mkstemp(prefix="aryadne-maillage-", suffix=".bin")
        envoye = False
        try:
            os.ftruncate(fd, max(o, 1))
            m = mmap.mmap(fd, max(o, 1))
            try:
                vues = {nom: np.frombuffer(m, dtype=dt, count=nb, offset=off) for nom, (off, dt, nb) in decalages.items()}
                remplir(vues)
                del vues
                # Pas de flush : le moteur projette le même fichier, il lit la mémoire, pas le disque
            finally:
                m.close()
            os.close(fd)
            fd = None
            cmd = {"cmd": "objet", "id": ident, "fichier": chemin}
            for nom, (off, _, _) in decalages.items():
                cmd["decalage_" + nom] = off
            cmd.update(champs)
            if attendre:
                _, ev = self.envoyer(cmd, attendre=True, fichier=chemin)
                envoye = True
                if not ev[0].wait(120.0) or ev[1] is None:
                    raise ErreurMoteur("Pas de réponse du moteur à « objet »")
                if not ev[1].get("ok"):
                    raise ErreurMoteur(ev[1].get("erreur", "erreur inconnue"))
                return ev[1]
            n, _ = self.envoyer(cmd, fichier=chemin)
            envoye = True
            return n
        finally:
            if fd is not None:
                os.close(fd)
            if not envoye:
                _effacer(chemin)


def _effacer(chemin):
    try:
        os.remove(chemin)
    except OSError:
        pass


def copier_case(m, r):
    """Copie d'une case d'image, vérifiée avant et après (le moteur met la case à 0 avant de la
    réécrire, puis y met le numéro de l'image en dernier)."""
    w, h, k = r["largeur"], r["hauteur"], r["case"]
    num = r["image"]
    if struct.unpack_from("<Q", m, 16 + k * 16)[0] != num:
        return None
    n = w * h
    rgba = np.frombuffer(m, dtype=np.uint8, count=n * 4, offset=r["decalage_rgba"]).reshape(h, w, 4).copy()
    prof = np.frombuffer(m, dtype="<f4", count=n, offset=r["decalage_profondeur"]).reshape(h, w).copy()
    ids = np.frombuffer(m, dtype="<u4", count=n, offset=r["decalage_ids"]).reshape(h, w).copy()
    if struct.unpack_from("<Q", m, 16 + k * 16)[0] != num:
        return None
    return rgba, prof, ids


def matrice(m):
    """Matrice mathutils (ou liste de lignes) en 16 nombres par lignes."""
    return [float(m[i][j]) for i in range(4) for j in range(4)]


def attendre_image(moteur, n, delai=60.0):
    """Attend la réponse d'image numéro `n` (pour les essais)."""
    t0 = time.time()
    while time.time() - t0 < delai:
        for r in moteur.reponses():
            if r.get("n") == n:
                return r
        time.sleep(0.001)
    raise ErreurMoteur("Pas d'image du moteur")
