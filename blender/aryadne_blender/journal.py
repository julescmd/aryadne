# Journal de débogage (préférence « Journal de débogage ») : une ligne par événement dans la
# console de Blender, avec l'heure en millisecondes. Par image : demande de la vue, attente et
# rendu dans le moteur, réception, copie, téléversement de la texture, premier dessin.
import time

actif = [False]


def maintenant():
    return time.perf_counter() * 1000.0


def log(evt, **kw):
    if not actif[0]:
        return
    champs = " ".join("%s=%s" % (k, ("%.1f" % v) if isinstance(v, float) else v) for k, v in kw.items())
    print("[aryadne %10.1f] %s %s" % (maintenant(), evt, champs), flush=True)


def image(meta, r, t_tex, t_dessin):
    """Une ligne par image montrée : les étapes de la chaîne, en millisecondes."""
    if not actif[0]:
        return
    t0 = meta["t_demande"]
    log(
        "image",
        n=r.get("n"),
        vue=meta["flux"],
        taille="%dx%d" % (r.get("largeur", 0), r.get("hauteur", 0)),
        plein=meta["plein"],
        attente_moteur=float(r.get("attente_ms", 0.0)),
        rendu=float(r.get("rendu_ms", 0.0)),
        reponse=r["_t_recu"] - t0,
        copie=r.get("_t_copie", r["_t_recu"]) - r["_t_recu"],
        prise=meta["t_pris"] - r["_t_recu"],
        texture=t_tex - meta["t_pris"],
        dessin=t_dessin - t0,
    )
