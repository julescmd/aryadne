# Essai du client du moteur (moteur.py), sans Blender : python essai_client.py /chemin/aryadne
#
# Vérifie la copie des images (case relue avant et après), l'envoi d'un maillage sans attendre,
# l'abandon des images dépassées d'une même vue, et l'arrêt du moteur.
import importlib.util
import mmap
import os
import struct
import sys
import tempfile
import time

import numpy as np

ICI = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("moteur_client", os.path.join(os.path.dirname(ICI), "aryadne_blender", "moteur.py"))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

echecs = []


def verifier(nom, ok, *details):
    print(("OK    " if ok else "ÉCHEC ") + nom, *details, flush=True)
    if not ok:
        echecs.append(nom)


# ---------- copie d'une case : refusée si le moteur l'a réécrite pendant ce temps ----------
w, h = 4, 2
cap = w * h
taille = 64 + 3 * cap * 12
fd, chemin = tempfile.mkstemp()
os.ftruncate(fd, taille)
m = mmap.mmap(fd, taille)
m[0:4] = b"ARYI"
struct.pack_into("<Q", m, 16 + 16 * 1, 7)
r = {"largeur": w, "hauteur": h, "case": 1, "image": 7, "decalage_rgba": 64 + cap * 12, "decalage_profondeur": 64 + cap * 12 + cap * 4, "decalage_ids": 64 + cap * 12 + cap * 8}
img = M.copier_case(m, r)
verifier("copie_case", img is not None and img[0].shape == (h, w, 4))
struct.pack_into("<Q", m, 16 + 16 * 1, 0)  # le moteur réécrit la case
verifier("case_reecrite_refusee", M.copier_case(m, r) is None)
m.close()
os.close(fd)
os.remove(chemin)

# ---------- avec le vrai moteur ----------
moteur = M.Moteur(sys.argv[1])
moteur.demarrer()
verifier("bonjour", moteur.version is not None, moteur.version)
# Un quadrilatère au format de Blender (coins), envoyé sans attendre
pos = np.array([[-1, -1, 0], [1, -1, 0], [1, 1, 0], [-1, 1, 0]], np.float32)


def remplir(v):
    v["sommets_pos"][:] = pos.ravel()
    v["coins"][:] = [0, 1, 2, 3]
    v["tri_coins"][:] = [0, 1, 2, 0, 2, 3]
    v["tri_faces"][:] = [0, 0]


tailles = [("sommets_pos", np.float32, 12), ("coins", np.int32, 4), ("tri_coins", np.int32, 6), ("tri_faces", np.int32, 2)]
t0 = time.perf_counter()
n = moteur.envoyer_maillage("1", remplir, tailles, {"sommets": 4, "triangles": 2, "coins": 4, "faces": 1, "num": 1, "version": 5})
attente_envoi = (time.perf_counter() - t0) * 1000
fichier = moteur.fichiers.get(n)
r = None
t0 = time.time()
while r is None and time.time() - t0 < 10:
    for x in moteur.reponses():
        if x.get("n") == n:
            r = x
    time.sleep(0.001)
verifier("objet_sans_attendre", r is not None and r["ok"] and r["version"] == 5 and attente_envoi < 50, "%.1f ms" % attente_envoi)
verifier("fichier_efface_a_la_reponse", fichier is not None and not os.path.exists(fichier))


def persp(f=1.0, a=1.0, n_=0.1, fa=10.0):
    return [f / a, 0, 0, 0, 0, f, 0, 0, 0, 0, (fa + n_) / (n_ - fa), 2 * fa * n_ / (n_ - fa), 0, 0, -1, 0]


vue = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, -3, 0, 0, 0, 1]
ns = []
for k in range(8):
    ns.append(moteur.envoyer({"cmd": "image", "flux": "a", "vue": vue, "projection": persp(), "largeur": 64, "hauteur": 64, "objets": {"1": {"visible": True}}})[0])
recues = {}
t0 = time.time()
while len(recues) < len(ns) and time.time() - t0 < 20:
    for x in moteur.reponses():
        recues[x.get("n")] = x
    time.sleep(0.001)
dern = recues.get(ns[-1], {})
verifier("derniere_image_rendue", dern.get("ok") and not dern.get("annule") and dern.get("_image") is not None and dern["versions"] == {"1": 5})
verifier("images_depassees_abandonnees", sum(1 for x in recues.values() if x.get("annule")) >= 1, "%d sur %d" % (sum(1 for x in recues.values() if x.get("annule")), len(ns)))
img = dern.get("_image")
verifier("image_copiee_par_la_tache_de_lecture", img is not None and int(img[2][32, 32]) == 1 and img[0][32, 32, 3] == 255)
moteur.proc.kill()
moteur.proc.wait()
verifier("arret_detecte", not moteur.vivant() and moteur.code is not None, moteur.code)
print("échecs :", echecs or "aucun")
sys.exit(1 if echecs else 0)
