# Aryadne dans Blender : l'affichage lourd

Une extension pour Blender 4.2 à 5.0. Elle fait dessiner les maillages très lourds (des millions de triangles) par le moteur d'Aryadne. L'objet reste un vrai objet Blender : modificateurs, annuler, sauvegarde, sélection, gizmos, tout marche comme d'habitude. Seul son dessin dans la vue 3D change, et va plus vite.

## 1. Avoir Aryadne

- **Télécharger** : prendre `aryadne-windows-x64.exe` (ou `aryadne-linux-x64`) dans les Releases du dépôt GitHub.
- **Ou construire** : `cargo build --release`, le programme est dans `target/release/`.

Le même exécutable sert d'application et de moteur (`aryadne --moteur`). Rien d'autre à installer.

## 2. Installer l'extension

1. Prendre `aryadne_blender-x.y.z.zip` dans les Releases (ou les artefacts de la CI), ou le construire : `blender --command extension build` dans `blender/aryadne_blender/`.
2. Dans Blender : Édition > Préférences > Get Extensions > menu en haut à droite > **Install from Disk…**, choisir le .zip.
3. Dans les préférences de l'extension, **Exécutable Aryadne** : le chemin du .exe (par exemple `C:\Outils\aryadne-windows-x64.exe`). Si `aryadne` est dans le PATH, il est trouvé tout seul.

## 3. Essayer

1. Vue 3D, barre latérale (N), onglet **Aryadne**.
2. **Tester avec une scène lourde** : ajoute une sphère bruitée de 5 millions de triangles (le nombre se change dans le panneau de l'opération, en bas à gauche).
3. Ou, sur n'importe quel maillage : cocher **Affichage lourd (Aryadne)**.

Le moteur démarre tout seul. Le panneau montre le nombre de triangles, le temps d'envoi et le temps d'une image.

Décocher la case, arrêter le moteur ou désactiver l'extension rend la main à Blender : l'objet est redessiné par Blender, sans rien perdre. Le fichier enregistré ne garde aucune trace de l'extension.

## Bon à savoir

- Blender continue de dessiner l'objet jusqu'à ce que la première image du moteur soit là : rien ne disparaît en l'activant.
- Pendant que la vue bouge, l'image arrive d'abord en petit (plus vite), puis en grand dès que la vue s'arrête. En attendant, la dernière image suit la caméra et les objets déplacés.
- En mode édition, sculpture ou peinture, Blender dessine l'objet lui-même. En sortant du mode édition, l'objet est renvoyé au moteur seulement s'il a changé, sans bloquer Blender.
- Si le moteur s'arrête, il redémarre tout seul et un message le dit.
- En Material Preview et Rendered, l'objet lourd garde l'ombrage Solid du moteur pour l'instant. Le rendu final (F12) n'est pas touché.
- **Journal de débogage** (préférences de l'extension) : chaque étape de chaque image et chaque envoi, avec leurs temps, dans la console de Blender (Fenêtre > Afficher la console système sous Windows ; lancer Blender depuis un terminal sous Linux et macOS).
- Ce qui est pareil que Blender, ce qui ne l'est pas encore, les mesures et le fonctionnement : `docs/technique/blender.md`.

## Pont de sculpture

Pour sculpter un maillage très dense (des dizaines de millions de points), là où le mode Sculpture ou Édition de Blender devient lent ou manque de mémoire. Comme GoZ entre ZBrush et Blender.

**Installation** : rien de plus. Le même exécutable et la même extension servent (préférences de l'extension, **Exécutable Aryadne**).

**Utilisation**

1. Choisir un objet maillage.
2. Cliquer l'icône de sculpture dans l'en-tête de la vue 3D, à droite (ou **Sculpter dans Aryadne** dans la barre latérale N, onglet Aryadne, panneau **Pont de sculpture**).
3. Une fenêtre Aryadne s'ouvre sur l'objet. Sculpter.
4. Cliquer l'icône d'avion en haut à droite (**Renvoyer à Blender**, ou Ctrl+S). Le maillage se met à jour dans Blender. On peut renvoyer autant de fois qu'on veut, la fenêtre reste ouverte.
5. Dans Blender, Ctrl+Z revient à l'état d'avant le renvoi.

Ce qui part : le maillage de base de l'objet (sans les modificateurs). Ce qui revient : seulement les positions des sommets. UV, matériaux, modificateurs, attributs, groupes de sommets restent ceux de Blender. L'icône reste allumée tant que la fenêtre est ouverte.

**Dans la fenêtre de sculpture**

- Pinceaux à gauche : Dessiner (X), Argile (C), Gonfler (I), Lisser (S), Saisir (G), Aplatir (T), Pincer (P), Masque (M). Ctrl creuse au lieu d'ajouter (ou efface le masque). Maj lisse.
- Rayon et force en haut. `[` et `]` changent le rayon.
- Symétrie sur X : l'icône en haut, allumée par défaut.
- Tourner la vue : bouton du milieu, bouton droit, ou glisser à côté de l'objet. Maj pour glisser la vue. Molette pour approcher. F pour cadrer.
- Ctrl+Z et Ctrl+Maj+Z : annuler, rétablir.

**Cas particuliers**

- L'objet est en mode Édition au moment du renvoi : Blender repasse en mode Objet, pose les positions, puis revient en mode Édition.
- L'objet a été supprimé, ou n'a plus le même nombre de sommets : le renvoi est ignoré, avec un message.
- La fenêtre est fermée sans renvoi : rien ne change dans Blender, un message le dit.
- Clés de forme : la forme de base suit les nouvelles positions.

**Mesures** (2 cœurs, 7 Go, sans carte graphique) : à 5 M de sommets, l'envoi occupe Blender 0,17 s et le retour 12 ms. Le détail est dans `docs/technique/blender.md`.
