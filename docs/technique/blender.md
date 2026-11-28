# Aryadne dans Blender : l'affichage lourd

Le but : montrer dans la vue 3D de Blender des maillages de plusieurs millions de triangles, vite, sans que l'utilisateur voie autre chose que Blender. Tout le reste reste à Blender : outliner, modificateurs, annuler, sauvegarde, gizmos, outils, overlays.

Deux morceaux :

- **Le moteur** : l'exécutable Aryadne lancé en mode serveur, `aryadne --moteur`, sans interface (`src/moteur.rs`). Il garde les maillages et rend des images avec le rasteriseur « pixols » de `src/model3d.rs`.
- **L'add-on** : une extension Blender en Python (`blender/aryadne_blender/`), qui parle avec le moteur.

Les deux sont des programmes séparés. Ils ne partagent que le protocole décrit plus bas.

## Rien ne bloque Blender

Règle de base : Blender n'attend jamais le moteur.

- **Lecture du maillage** : quelques dizaines de millisecondes, même à 5 M triangles (voir « Lire un maillage vite »). Le moteur lit ensuite le fichier en arrière-plan, pendant que les images continuent.
- **Images** : chaque dessin de la vue envoie sa demande et montre la dernière image reçue. Une tâche Python lit les réponses du moteur et copie l'image dès qu'elle est prête. Le timer de l'add-on ne fait que la prendre et redessiner la vue concernée.
- **Mode édition** : en entrant, l'add-on ne fait rien. En sortant, il compare une empreinte (20 ms à 5 M) et ne renvoie la géométrie que si elle a changé.

## Le chemin d'une image

1. On coche « Affichage lourd (Aryadne) » sur un objet maillage.
2. L'add-on lit le maillage évalué (avec ses modificateurs) directement dans un fichier temporaire projeté en mémoire, et l'annonce au moteur. Le moteur le lit dans une tâche à part et répond quand l'objet est en place.
3. Pendant ce temps, **Blender continue de dessiner l'objet**. Il cesse seulement quand chaque vue qui le montre a reçu une image du moteur qui le contient : pas d'objet qui disparaît au démarrage.
4. À chaque dessin de la vue, le draw handler `POST_VIEW` envoie une demande : la vue, la projection, la taille, l'ombrage, et l'**état de chaque objet au même instant** (matrice, visibilité, couleurs). Un objet déplacé part donc avec la vue de la même image.
5. La demande est d'abord **réduite** (moitié par défaut, plus rapide), puis **pleine** dès que la réduite est arrivée sans que rien ait bougé. Une image pleine en cours est abandonnée si la vue repart ; une image du mouvement va au bout (sinon un mouvement continu n'en finirait aucune). Une demande dépassée qui attend encore est sautée.
6. L'image est posée sur la vue par un shader qui écrit la profondeur du moteur (`gl_FragDepth`). Le test de profondeur se fait contre celle de Blender : les objets de Blender et ceux du moteur se cachent correctement.

Chaque vue 3D a son flux (son numéro de région) : plusieurs vues, plusieurs fenêtres et la quad view reçoivent chacune leurs images, sans se voler la place.

## Pas d'image qui glisse : la reprojection

Si la caméra **ou un objet** a bougé depuis la dernière image, on ne pose pas cette image telle quelle. On la reprojette : une grille d'un sommet par pixel, chaque sommet remis dans le monde avec sa profondeur et l'ancienne caméra, déplacé comme son objet (matrice actuelle × inverse de celle de l'image), puis projeté avec la nouvelle caméra. Les mailles qui enjambent un bord (saut de profondeur, fond, deux objets qui bougent différemment) sont jetées. Le fond voisin d'un objet prend la profondeur et le mouvement de son voisin, pour que le bord adouci et le contour suivent.

Mesuré dans l'essai :

| Cas | Écart moyen avec la vraie nouvelle image (sur 255) |
|---|---|
| Caméra tournée de 3,4° | 0,25 |
| Objet déplacé de 0,25 et tourné de 6°, avec le déplacement par objet | 0,49 |
| Le même, image figée (avant) | 5,3 |
| Fenêtre rétrécie de 20 % | 0,11 |

## Le contour de sélection et le bord des objets

Blender adoucit le bord des objets (anticrénelage) et dessine un contour de 2 pixels, adouci aussi. Pour faire pareil, même quand l'image du moteur est réduite pendant le mouvement :

- Une **passe de distances** (une fois par image, et à chaque changement de sélection) calcule, pour chaque pixel de l'image du moteur, la distance signée au sous-pixel près au bord des objets choisis et au bord de tous les objets. Le masque des objets est d'abord adouci (flou 3 × 3), puis on mesure la distance à sa ligne de niveau 0,5. Elle se dessine dans une texture à part (`GPUFrameBuffer`, qui rend bien la main à la vue ; un `GPUOffScreen` imbriqué ne le fait pas).
- La composition lit ces distances par interpolation, les convertit en pixels d'écran, et dessine le contour comme une bande de largeur fixe centrée sur le bord. Le bord est donc lisse et de la même épaisseur à toute résolution.
- Épaisseur : 2 pixels (3 à partir d'une épaisseur de contour de 3 dans le thème, `outline_width`), multipliés par la taille de l'interface (`pixel_size`). Mesuré : 2,1 pixels chez nous, 1,8 à 2,1 chez Blender.
- Couleurs du thème (`object_selected`, `object_active`). Derrière un objet de Blender, le contour est dessiné plus pâle (deuxième passe, test de profondeur `GREATER`), comme Blender.
- Le bord des objets est adouci de la même façon (préférence anticrénelage de la vue de Blender).

Les triangles plus petits qu'un pixel étaient posés au pixel de leur centre : la silhouette avait de petites bosses et la profondeur différait d'un pixel par endroits. Le moteur teste maintenant le centre du pixel, comme une carte graphique (`visibility_pass(..., exact = true)`) : silhouette et profondeur sont celles de Blender.

## La profondeur

La profondeur du moteur est la profondeur de fenêtre OpenGL de Blender (0 au plan proche, 1 au plan lointain), interpolée linéairement à l'écran (le z NDC l'est, en perspective comme en orthographique). Vérifié contre la profondeur de Blender lue hors écran : écart de 1e-7 sur une sphère simple, et à l'intersection sphère / cube de l'essai, **0 pixel différent** (2 848 pixels où la sphère passe devant le cube, chez Blender comme chez nous). Le « décalage » vu sur l'ancienne capture venait du bord non adouci, pas de la profondeur. L'essai `profondeur` le vérifie à chaque passage (image `profondeur-intersection.png`).

## Lire un maillage vite

`foreach_get` sur les collections de Blender (`vertices`, `loops`, `loop_triangles`) passe par chaque élément ; sur les attributs, c'est une copie d'un bloc. Mesuré à 5 M triangles :

| Donnée | Avant | Maintenant |
|---|---|---|
| Positions | `vertices.co` 104 ms | `attributes["position"]` 6 ms |
| Sommet de chaque coin | `loops.vertex_index` 432 ms | `attributes[".corner_vert"]` 6 ms |
| Triangles | `loop_triangles.vertices` 503 ms | copie directe du tableau 20 ms |
| Face de chaque triangle | `loop_triangles.polygon_index` 267 ms | `loop_triangle_polygons` 3 ms |
| Arêtes réelles (numpy) | environ 300 ms | calculées par le moteur |

Le tableau des triangles de Blender est d'un seul bloc en mémoire : l'add-on le copie directement à partir de l'adresse du premier triangle, après avoir vérifié l'écart entre deux triangles et une trentaine de triangles pris un peu partout. Si quelque chose ne colle pas (autre version de Blender), il repasse par `foreach_get`.

Le moteur reçoit la forme de Blender telle quelle (coins, coins des triangles, face des triangles, matériau des faces) et en tire lui-même, en parallèle, les triangles, les arêtes réelles et les matériaux. La triangulation est celle de Blender (ses diagonales des quadrilatères ne suivent pas une règle simple : on ne la refait pas).

L'empreinte (taille, CRC des positions et des coins, matériaux) coûte 20 ms à 5 M : elle évite de renvoyer une géométrie identique (sortie du mode édition sans changement, annuler, nos propres changements de modificateur, enregistrement).

## Masquer l'objet dans Blender

Méthode par défaut : un modificateur Geometry Nodes « Aryadne (affichage lourd) », ajouté en dernier quand le moteur montre l'objet, visible seulement dans la vue (pas au rendu, **pas en mode édition**). Il remplace la géométrie par les 8 coins de sa boîte, en points de rayon nul. Blender ne dessine donc rien, mais garde l'origine et les gizmos.

En mode édition, le modificateur ne s'applique pas : Blender dessine le maillage d'édition, et la composition cache l'objet tout de suite. L'add-on ne touche plus au modificateur en entrant ni en sortant (avant, il le coupait et le remettait : deux réévaluations complètes, et un dessin complet de l'objet à la sortie). En sculpture et en peinture, où le modificateur s'appliquerait, Blender reprend le dessin jusqu'au retour en mode Objet.

Le modificateur est retiré juste avant chaque enregistrement et remis après : le fichier `.blend` n'en garde aucune trace. Désactiver l'add-on le retire aussi. La case cochée reste dans le fichier, sans effet sans l'add-on.

Méthode « Boîte » (préférences) : `display_type = 'BOUNDS'`. Blender dessine alors la boîte de l'objet, mais le maillage évalué reste complet pour les autres objets qui le visent.

## Le moteur qui plante, l'add-on qu'on désactive

- Si le moteur s'arrête, l'add-on le relance (au plus trois fois par minute) et renvoie les objets. La dernière image reste affichée pendant ce temps ; un message le dit dans le panneau, la console et la barre d'état. S'il s'arrête sans cesse, Blender reprend le dessin des objets lourds, avec un message.
- Désactiver puis réactiver l'extension repart d'un état neuf : le moteur redémarre seul si le fichier ouvert a des objets lourds.
- Ouvrir un autre fichier vide le moteur ; les objets lourds du nouveau fichier sont envoyés.
- Annuler et rétablir revérifient tout par l'empreinte : pas de renvoi si la géométrie n'a pas changé.

## Journal de débogage

Préférence « Journal de débogage ». Une ligne par événement dans la console de Blender, l'heure en millisecondes :

```
[aryadne    12034.5] image n=812 vue=140223 taille=640x360 plein=False attente_moteur=0.1 rendu=19.3 reponse=21.0 copie=1.2 prise=3.4 texture=0.9 dessin=27.5
[aryadne    12051.2] annulée n=813 vue=140223
[aryadne    12300.0] envoi objet=Sphère lourde version=3 chemin_triangles=direct lecture_ms=49.0 fichier_ms=10.7 triangles=4995224 blender_ms=59.8
```

Par image : `attente_moteur` (la demande attendait dans le moteur), `rendu`, `reponse` (de la demande à la réponse lue), `copie` (copie de l'image par la tâche de lecture), `prise` (jusqu'au timer), `texture` (téléversement), `dessin` (de la demande au premier dessin).

## Ce qui est pareil que Blender

- **Ombrage Solid** lu à chaque dessin dans `space_data.shading` : Studio (les lumières du studio choisi, lues dans les préférences, y compris « éclairage dans le monde » et sa rotation), MatCap (le fichier EXR du matcap, passes diffuse et spéculaire, avec le miroir), Flat.
- **Couleurs** : Material (couleur d'affichage `diffuse_color`, rugosité et métal de chaque emplacement, par triangle), Object, Single. Texture, Attribute et Vertex prennent la couleur des matériaux.
- **Faces arrière** (backface culling), **rayons X** avec leur opacité, **reflets spéculaires** on/off.
- **Overlay Wireframe et ombrage Fil de fer** : arêtes réelles du maillage (pas les diagonales de triangulation), couleurs du thème (noir, orange si choisi, jaune si actif), avec l'opacité de l'overlay. En fil de fer, les lignes restent pleines avec les rayons X (avant, elles prenaient l'opacité des faces et disparaissaient).
- **Profondeur** : identique à celle de Blender, au pixel près (essai `profondeur`).
- **Silhouette** : triangles testés au centre du pixel, bord adouci comme l'anticrénelage de la vue.
- **Contour** de sélection : épaisseur selon le thème et la taille de l'interface, adouci, couleurs du thème, pâle derrière les objets de Blender, lisse même pendant le mouvement.
- **Origine** des objets lourds choisis : disque adouci cerclé de sombre, de la taille réglée dans les préférences (« Object Origin Size »), redessiné par-dessus.
- **Sélection** : les clics passent par Blender (ses raccourcis, gauche ou droite). Après coup, si le clic tombait sur un objet lourd, l'add-on le choisit (clic, Maj+clic). Si un objet de Blender est devant, c'est lui qui gagne. La sélection au cadre marche aussi.
- **Objet déplacé** (G, R, S, animation) : la matrice part avec la vue, et l'ancienne image suit l'objet tout de suite par reprojection.
- **Caméra active** (pavé numérique 0), **vue orthographique**, **quad view**, **plusieurs vues et fenêtres**, **fenêtre qui change de taille** : chaque vue a ses images, reprojetées en attendant la suivante.
- **Mode édition** : Blender dessine l'objet lui-même, l'add-on ne fait rien en entrant. Au retour, l'objet est là tout de suite ; s'il a changé, l'ancienne image reste le temps de l'envoi (moins de 0,1 s de Blender à 5 M).
- **Sculpture, peinture** : Blender dessine l'objet ; au retour, il est renvoyé seulement s'il a changé.
- **Annuler, rétablir, enregistrer, ouvrir un fichier, désactiver l'extension** : tout revient comme il faut, sans renvoi inutile.

## Ce qui ne l'est pas encore

- **Cavity** (cavité) : pas encore rendue.
- **Couleur Random** : la teinte de chaque objet vient d'un hachage de son nom, pas du même que Blender. Les couleurs diffèrent.
- **Seuil du fil de fer** (`wireframe_threshold`) : toutes les arêtes réelles sont dessinées. En overlay Wireframe et en ombrage Fil de fer, les 8 points de la boîte de l'objet se voient (petits carrés). En ombrage Fil de fer avec rayons X, seules les arêtes de la surface la plus proche sont dessinées (Blender montre aussi celles de derrière).
- **Rayons X** : seule la surface la plus proche est rendue, posée en transparence. Blender superpose toutes les surfaces.
- **Material Preview et Rendered** (Eevee, Cycles) : l'objet est montré avec l'ombrage Solid Studio du moteur, pas avec ses matériaux. Le rendu final (F12) n'est pas concerné : il voit l'objet complet.
- **Une seule source d'éclairage** : le studio de la vue. Pas d'ombres portées, pas les lampes de la scène.
- **Contour d'un objet choisi caché par un autre objet lourd** : Blender dessine la silhouette entière de l'objet, pâle derrière ; nous, le bord de la partie visible.
- **Contour d'un objet de Blender choisi devant un objet lourd** : Blender dessine ses overlays avant l'appel `POST_VIEW` ; là où l'objet lourd est devant le fond, il recouvre la moitié extérieure de ce contour (1 pixel au lieu de 2 de ce côté).
- **Pendant un déplacement**, la partie de l'objet qui n'était pas visible dans l'ancienne image (le côté qui tourne vers la caméra) manque le temps d'une image.
- **Autres objets qui visent l'objet lourd** (Shrinkwrap, Booléen, accrochage à la surface) : avec la méthode par modificateur, ils voient la boîte en points. Prendre la méthode « Boîte » pour ces objets.
- **Objets avec d'autres modificateurs** : l'add-on coupe son modificateur le temps de lire le maillage évalué (une réévaluation par Blender), et renvoie à chaque changement signalé (pas d'empreinte possible sans réévaluer).
- **Sélection au lasso et au cercle** : pas encore prises en charge pour les objets lourds.
- **Couleurs** : la vue 3D de Blender attend des couleurs linéaires (elle encode elle-même en sRGB). L'add-on convertit. Si l'objet paraît délavé ou trop sombre, décocher « Couleurs linéaires vers la vue » dans les préférences.
- **Vitesse d'image** : le moteur rend encore sur le processeur (prochaine étape : la carte graphique).

## Le protocole

Version 2. Une commande JSON par ligne sur l'entrée standard du moteur, une réponse JSON par ligne sur sa sortie standard. Les messages de diagnostic vont sur la sortie d'erreur. Le moteur s'arrête sur `quitter` ou quand son entrée se ferme (Blender parti).

Une tâche du moteur lit l'entrée pendant qu'il rend. Chaque commande peut porter `"n"` (un numéro) : la réponse le reprend. Chaque réponse a `"ok"` (vrai ou faux), `"cmd"`, `"ms"`, et `"erreur"` en cas d'échec. Les réponses arrivent dans l'ordre des commandes, sauf celles de `objet`, qui arrivent quand le maillage est lu.

Les matrices sont 16 nombres rangés par lignes (`m[ligne][colonne]`, vecteurs colonnes, comme mathutils). Les nombres binaires sont petit-boutistes.

| Commande | Champs | Réponse |
|---|---|---|
| `bonjour` | | `moteur`, `version`, `protocole` |
| `objet` | `id`, `fichier`, `sommets`, `triangles`, `version`, `matrice`, `num`, `couleur` ou `couleurs`, `fil_couleur`, et la forme du maillage (plus bas) | `id`, `num`, `triangles`, `version`, `lecture_ms`, `preparation_ms` (quand l'objet est en place) |
| `modifier` | `id`, et au choix `matrice`, `couleur`, `couleurs`, `fil_couleur`, `visible` | `id` |
| `retirer` | `id` | `id` |
| `vider` | | |
| `vue` | `vue`, `projection`, `largeur`, `hauteur`, `perspective` (sinon déduit de la projection) | |
| `eclairage` | `mode` (`studio`, `matcap`, `plat`, `fil`), `lampes`, `ambiante`, `speculaire`, `matcap`, `matcap_miroir`, `culling`, `fil`, `fil_opacite` | |
| `image` | rien, ou les champs de `vue`, `eclairage` (objet), `objets` (plus bas), `flux`, `annulable` | voir plus bas |
| `scene` | | `objets`, `triangles`, `sommets` |
| `quitter` | | |

**`objet` en arrière-plan** : le moteur lit le fichier dans une autre tâche ; les commandes suivantes (images comprises, avec l'ancienne géométrie) continuent. Un `objet` remplacé par un autre `objet` du même `id` avant la fin de sa lecture, ou suivi d'un `retirer`, répond `"ok": false, "remplace": true`. Le client efface le fichier à la réponse.

**Forme du maillage** (écrit par le client, champs `decalage_*` en octets) :

- Forme de Blender (`coins` présent) : sommets en `f32 × 3` à partir de 0 ; `coins` sommets des coins (`u32`, à `decalage_coins`) ; coins de chaque triangle (`u32 × 3`, à `decalage_tri_coins`) ; face de chaque triangle (`u32`, à `decalage_tri_faces`) ; en option, matériau de chaque face (`u32`, `faces` valeurs à `decalage_materiaux_faces`). Les triangles d'une face se suivent ; une face de n coins donne n - 2 triangles et ses coins se suivent. Les arêtes réelles sont les côtés qui joignent deux coins voisins de leur face.
- Forme simple (protocole 1) : sommets, puis triangles en `u32 × 3` (à `12 × sommets`, ou `decalage_triangles`) ; en option matériau par triangle (`decalage_materiaux`) et arêtes réelles par triangle en `u8` (`decalage_aretes` : bit 0 v0-v1, bit 1 v1-v2, bit 2 v2-v0).

`couleurs` : une liste de matériaux `[r, g, b, a, rugosité, métal]`, couleurs linéaires. `lampes` : `{direction, diffuse, speculaire, douceur}`, direction vers la lumière dans le repère de la vue (x à droite, y en haut, z vers l'œil).

**`objets` dans `image`** : `{id: {matrice, visible, couleurs, fil_couleur}}`, pris par le client au même instant que la vue. Seuls les objets de la liste avec `visible` vrai sont rendus. Les valeurs restent (comme `modifier`).

**`flux` et `annulable`** : le flux nomme une vue de Blender. Une demande dont le flux a reçu une demande plus récente est sautée (réponse `"annule": true`). Si elle est marquée `annulable`, elle est aussi abandonnée en cours de rendu.

**Fichier d'images** (créé par le moteur, dans le dossier temporaire) :

| Position | Contenu |
|---|---|
| 0 | `ARYI` |
| 4 | version du protocole (`u32`) |
| 8 | pixels par case (`u32`) |
| 12 | nombre de cases (`u32`, 3) |
| 16 + 16 k | case k : numéro de la dernière image écrite (`u64`), largeur, hauteur (`u32`) |
| 64 + k × cap × 12 | case k : RGBA8 (cap × 4 octets), profondeur `f32` (cap × 4), numéro d'objet `u32` (cap × 4) |

Réponse à `image` : `image` (numéro), `case`, `largeur`, `hauteur`, `fichier`, `decalage_rgba`, `decalage_profondeur`, `decalage_ids`, `triangles`, `trace_ms`, `rendu_ms`, `attente_ms`, `versions` (`{id: version}` des objets rendus), ou `"annule": true`.

L'image n va dans la case n % 3. Avant d'écrire une case, le moteur met son numéro à 0 ; il écrit le numéro de l'image en dernier. Le client relit le numéro avant et après sa copie : si l'un des deux n'est pas celui annoncé, la copie est jetée. Si la fenêtre grandit au-delà de la capacité, le moteur crée un nouveau fichier et l'annonce dans `fichier`.

**L'image** : lignes de bas en haut, comme OpenGL. Couleurs sRGB. Fond transparent. **Profondeur** : la profondeur de fenêtre de Blender (OpenGL), 0 au plan proche, 1 au plan lointain et pour le fond. **Identifiants** : le `num` de l'objet visible, 0 pour le fond.

## La projection par matrices

`moteur::projeter` prend la matrice vue-projection de Blender telle quelle. Un sommet donne x et y en pixels (origine en bas à gauche), le z NDC (pour la profondeur), et une clé pour le buffer de visibilité : `-w` en perspective (le buffer compare `1/w`, linéaire à l'écran), `-z NDC` en orthographique. Un sommet derrière la caméra ou devant le plan proche écarte ses triangles.

Le buffer de visibilité atomique (`model3d::visibility_pass`) est le même que celui de la visionneuse d'Aryadne. Plusieurs objets y écrivent l'un après l'autre, chacun avec son premier numéro de triangle, par morceaux de 512 K triangles (entre deux morceaux, le moteur regarde si l'image est encore voulue). La visionneuse garde le mode rapide (un triangle plus petit qu'un pixel est posé au pixel de son centre) ; le moteur prend le mode exact.

Le mode serveur ne simplifie rien : la limite de 2 M triangles de l'import (`MAX_TRIS`) ne s'applique pas.

## Mesures

Machine de test : 2 cœurs, sans carte graphique (rendu logiciel llvmpipe pour Blender), moteur en release, image 1280 × 720. « Blender » : le temps où Blender est occupé (le fil principal). Le reste se fait en arrière-plan.

**Activer l'affichage lourd et envoyer un maillage**

| Triangles | Blender occupé, avant | Blender occupé, maintenant | dont lecture | Moteur (arrière-plan) | Jusqu'à l'objet montré |
|---|---|---|---|---|---|
| 1 M | 333 ms | 52 ms | 12 ms | 58 ms | 0,18 s |
| 5 M | 2,1 s | 60 ms | 50 ms | 280 ms | 0,73 s |

**Images**

| Triangles | Pleine, avant | Pleine, maintenant (dont tracé) | Réduite (640 × 360) |
|---|---|---|---|
| 1 M | 62 ms | 40 ms (26 ms) | 18 ms |
| 5 M | 93 ms | 100 ms (68 ms) | 76 ms |

À 5 M, le tracé exact des petits triangles coûte environ 7 % de plus. Le temps ressenti ne dépend plus de ces chiffres pendant le mouvement : la dernière image est reprojetée à chaque dessin de la vue, et l'objet déplacé suit tout de suite.

**Mode édition à 5 M triangles** (dessin hors écran llvmpipe, donc lent ; sur une carte graphique, les dessins vont beaucoup plus vite, mais les proportions restent)

| | Blender seul | Ancien add-on | Add-on maintenant |
|---|---|---|---|
| Entrer (Blender convertit en BMesh) | 2,2 s | 2,0 s | 1,4 s |
| Premier dessin en édition (Blender) | 9,5 s | 8,8 s | 9,9 s |
| Add-on en entrant | | coupe son modificateur : une réévaluation de plus | 0,2 ms |
| Sortir (Blender réécrit le maillage) | 0,38 s | 0,36 s | 0,35 s |
| Premier dessin en mode Objet | 6,1 s (Blender dessine 5 M triangles) | 5,5 s (son modificateur était coupé) | 0,57 s |
| Add-on en sortant, sans changement | | 97 ms, puis 82 ms à chaque tour du timer | 29 ms, une fois |
| Add-on en sortant, avec un changement | | 2,2 s bloqué | 0,25 s, dont 60 ms de lecture ; le moteur lit en arrière-plan |

Ce qui reste en entrant est à Blender lui-même : la conversion en BMesh (2,2 s ici) et le dessin du maillage d'édition. L'add-on n'y ajoute plus rien. En sortant, il est maintenant plus rapide que Blender seul, puisque Blender n'a plus à dessiner l'objet. L'ancien add-on recalculait en plus l'empreinte du maillage à chaque tour du timer (prévu 60 fois par seconde) : 82 ms à chaque fois, Blender y passait l'essentiel de son temps, d'où une bonne part des saccades.

## Essais

- `blender/tests/essai_sans_interface.py` : avec le module `bpy` (roue Python de Blender). Après un premier rendu Workbench, le module `gpu` marche en arrière-plan (EGL) : l'essai rend la vue 3D de Blender hors écran (`GPUOffScreen.draw_view3d`), y compose l'image du moteur avec le vrai code de l'add-on, écrit des PNG côte à côte (Blender seul à gauche, Blender et moteur à droite) et vérifie : pas de vue vide à l'activation, comparaisons d'ombrage, contour (épaisseur, agrandissement ×4, image réduite), profondeur à l'intersection (image différence), reprojection de la caméra, objet déplacé, orthographique, taille de la vue, plusieurs vues, ordre des images, mode édition (aucun renvoi en entrant, un seul en sortant après un changement), sélection, annuler, enregistrement et rechargement, moteur qui plante, désactivation et réactivation. Il sort en erreur si une vérification échoue.
- `blender/tests/essai_client.py` : le client du moteur sans Blender (copie vérifiée des images, envoi sans attendre, images dépassées abandonnées, arrêt détecté).
- `cargo test` : le format « coins », l'état des objets avec l'image, les trois cases, le serveur avec sa tâche de lecture (annulation, chargement en arrière-plan, objet remplacé).

```
uv venv -p 3.11 venv && VIRTUAL_ENV=venv uv pip install bpy==5.0.1 pillow
python blender/tests/essai_sans_interface.py --moteur target/release/aryadne --sortie sortie --millions 1,5 --taille 1280x720
python blender/tests/essai_client.py target/release/aryadne
```

`--seulement contour,profondeur` ne fait que les cas cités. `ARYADNE_JOURNAL=1` allume le journal de débogage.

Le zip se construit avec `blender --command extension build` dans `blender/aryadne_blender`, ou par la CI (simple zip du dossier).
