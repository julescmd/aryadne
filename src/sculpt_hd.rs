//! Sculpture haute densité : un cœur fait pour des maillages de dizaines de millions de points.
//!
//! - **Maillage compact.** Positions `f32 × 3` à plat, normales en octaèdre (`i16 × 2`, 4 octets),
//!   voisins de chaque sommet en CSR (un tableau de débuts, un tableau de voisins), construits une fois.
//!   Pas une allocation par polygone.
//! - **Blocs.** Les triangles sont rangés par code de Morton (le centre de chaque triangle) puis
//!   coupés en blocs de `FEUILLE` triangles. Chaque bloc garde ses sommets (numéros globaux, les
//!   sommets « propres » d'abord : chaque sommet a un seul bloc propriétaire) et ses triangles en
//!   indices locaux `u16`. C'est aussi ce que la carte graphique reçoit, bloc par bloc.
//! - **Arbre.** Un arbre binaire de boîtes au-dessus des blocs. Le pinceau et le rayon de la souris
//!   ne visitent que les blocs touchés. Après une touche, seules les boîtes des blocs touchés sont
//!   refaites (puis les nœuds, quelques milliers), et seules les normales de la zone.
//! - **Annuler.** Pendant un trait, on garde les positions d'origine des sommets propres de chaque
//!   bloc touché, rien d'autre.
//!
//! Le cœur ne connaît ni l'écran ni la carte : `crate::pont` dessine et gère la fenêtre.

use crate::sculpt::Brush;
use rayon::prelude::*;
use std::collections::HashMap;
use std::sync::atomic::{AtomicU32, Ordering};

pub type V3 = [f32; 3];

/// Triangles par bloc : assez pour que l'arbre reste petit, assez peu pour qu'une touche ne
/// renvoie pas trop de sommets à la carte.
pub const FEUILLE: usize = 4096;

fn sub(a: V3, b: V3) -> V3 {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}
fn add(a: V3, b: V3) -> V3 {
    [a[0] + b[0], a[1] + b[1], a[2] + b[2]]
}
fn mulv(a: V3, s: f32) -> V3 {
    [a[0] * s, a[1] * s, a[2] * s]
}
fn dot(a: V3, b: V3) -> f32 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}
fn cross(a: V3, b: V3) -> V3 {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}
fn len2(a: V3) -> f32 {
    dot(a, a)
}
fn norm(a: V3) -> V3 {
    let l = dot(a, a).sqrt();
    if l > 1e-30 { mulv(a, 1.0 / l) } else { [0.0, 0.0, 1.0] }
}

/// Normale en octaèdre sur deux `i16` : 4 octets au lieu de 12, erreur sous 0,01°.
pub fn oct(n: V3) -> [i16; 2] {
    let l1 = n[0].abs() + n[1].abs() + n[2].abs();
    if l1 < 1e-30 {
        return [0, 0];
    }
    let (mut x, mut y) = (n[0] / l1, n[1] / l1);
    if n[2] < 0.0 {
        let sx = if x >= 0.0 { 1.0 } else { -1.0 };
        let sy = if y >= 0.0 { 1.0 } else { -1.0 };
        let (ox, oy) = ((1.0 - y.abs()) * sx, (1.0 - x.abs()) * sy);
        x = ox;
        y = oy;
    }
    [(x.clamp(-1.0, 1.0) * 32767.0).round() as i16, (y.clamp(-1.0, 1.0) * 32767.0).round() as i16]
}

/// L'inverse de `oct` (le même calcul que le nuanceur)
pub fn deoct(e: [i16; 2]) -> V3 {
    let (x, y) = (e[0] as f32 / 32767.0, e[1] as f32 / 32767.0);
    let z = 1.0 - x.abs() - y.abs();
    let t = (-z).max(0.0);
    let x2 = x + if x >= 0.0 { -t } else { t };
    let y2 = y + if y >= 0.0 { -t } else { t };
    norm([x2, y2, z])
}

/// Atténuation au bord du pinceau : 1 au centre, 0 au bord (`t` = distance / rayon).
pub fn falloff(t: f32) -> f32 {
    let u = (1.0 - t * t).clamp(0.0, 1.0);
    u * u
}

// ---------- boîtes ----------

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Boite {
    pub min: V3,
    pub max: V3,
}

impl Boite {
    pub const VIDE: Boite = Boite { min: [f32::INFINITY; 3], max: [f32::NEG_INFINITY; 3] };

    pub fn point(&mut self, p: V3) {
        for k in 0..3 {
            self.min[k] = self.min[k].min(p[k]);
            self.max[k] = self.max[k].max(p[k]);
        }
    }
    pub fn union(a: Boite, b: Boite) -> Boite {
        // Une boîte vide (infinis) ne change rien
        Boite { min: [0, 1, 2].map(|k| a.min[k].min(b.min[k])), max: [0, 1, 2].map(|k| a.max[k].max(b.max[k])) }
    }
    pub fn est_vide(&self) -> bool {
        self.min[0] > self.max[0]
    }
    pub fn grossir(&self, e: f32) -> Boite {
        Boite { min: self.min.map(|x| x - e), max: self.max.map(|x| x + e) }
    }
    pub fn centre(&self) -> V3 {
        [(self.min[0] + self.max[0]) * 0.5, (self.min[1] + self.max[1]) * 0.5, (self.min[2] + self.max[2]) * 0.5]
    }
    pub fn contient(&self, p: V3) -> bool {
        (0..3).all(|k| p[k] >= self.min[k] && p[k] <= self.max[k])
    }
    pub fn touche(&self, o: &Boite) -> bool {
        (0..3).all(|k| self.min[k] <= o.max[k] && self.max[k] >= o.min[k])
    }
    /// Carré de la distance d'un point à la boîte (0 dedans)
    pub fn dist2(&self, p: V3) -> f32 {
        let mut d = 0.0;
        for k in 0..3 {
            let v = (self.min[k] - p[k]).max(0.0).max(p[k] - self.max[k]);
            d += v * v;
        }
        d
    }
    /// Entrée et sortie d'un rayon (o + t d), s'il la traverse avant `tmax`
    pub fn rayon(&self, o: V3, inv: V3, tmax: f32) -> Option<f32> {
        let (mut t0, mut t1) = (0.0f32, tmax);
        for k in 0..3 {
            let a = (self.min[k] - o[k]) * inv[k];
            let b = (self.max[k] - o[k]) * inv[k];
            let (a, b) = if a <= b { (a, b) } else { (b, a) };
            t0 = t0.max(a);
            t1 = t1.min(b);
            if t0 > t1 {
                return None;
            }
        }
        Some(t0)
    }
}

// ---------- maillage ----------

/// Polygones d'entrée, à plat : `coins[debuts[f]..debuts[f + 1]]` sont les sommets de la face f
pub struct Faces<'a> {
    pub coins: &'a [u32],
    pub debuts: &'a [u32],
}

/// Un bloc : quelques milliers de triangles voisins dans l'espace
pub struct Bloc {
    /// Sommets du bloc (numéros globaux). Les `propres` premiers appartiennent à ce bloc : chacun
    /// n'est déplacé que par son bloc propriétaire.
    pub sommets: Vec<u32>,
    pub propres: u32,
    /// Triangles, en indices dans `sommets`
    pub tris: Vec<[u16; 3]>,
    pub boite: Boite,
    /// Cône des normales des triangles : axe et cosinus du demi-angle (pour ne pas dessiner un bloc
    /// tout entier tourné vers l'arrière)
    pub cone: [f32; 4],
}

#[derive(Clone, Copy)]
struct Noeud {
    boite: Boite,
    /// Feuille : numéro du bloc ; sinon u32::MAX
    bloc: u32,
    gauche: u32,
    droite: u32,
}

pub struct Maillage {
    pub pos: Vec<V3>,
    pub nrm: Vec<[i16; 2]>,
    /// Voisins par les arêtes des polygones (CSR) : `voisins[debut_voisins[v]..debut_voisins[v + 1]]`
    pub debut_voisins: Vec<u32>,
    pub voisins: Vec<u32>,
    pub blocs: Vec<Bloc>,
    noeuds: Vec<Noeud>,
    /// La plus longue arête : de combien une normale peut dépendre d'un sommet déplacé
    pub arete_max: f32,
    /// Masque par sommet (0 libre, 255 figé) ; vide tant qu'on n'a pas peint
    pub masque: Vec<u8>,
    pub triangles: usize,
    /// Chaque arête a deux faces : une surface fermée, dont on ne voit jamais l'arrière
    pub ferme: bool,
}

fn morton10(x: u32) -> u32 {
    let mut x = x & 0x3ff;
    x = (x | (x << 16)) & 0x030000ff;
    x = (x | (x << 8)) & 0x0300f00f;
    x = (x | (x << 4)) & 0x030c30c3;
    x = (x | (x << 2)) & 0x09249249;
    x
}

/// Pour écrire en parallèle dans un tableau à des places qui ne se recouvrent pas
#[derive(Clone, Copy)]
struct Ptr<T>(*mut T);
unsafe impl<T> Send for Ptr<T> {}
unsafe impl<T> Sync for Ptr<T> {}
impl<T> Ptr<T> {
    /// # Safety
    /// `i` dans le tableau, et personne d'autre n'écrit à cette place en même temps.
    unsafe fn put(self, i: usize, v: T) {
        unsafe { *self.0.add(i) = v };
    }
    fn at(self, i: usize) -> *mut T {
        unsafe { self.0.add(i) }
    }
}

fn atomic_add_f32(a: &AtomicU32, v: f32) {
    let mut cur = a.load(Ordering::Relaxed);
    loop {
        let new = (f32::from_bits(cur) + v).to_bits();
        match a.compare_exchange_weak(cur, new, Ordering::Relaxed, Ordering::Relaxed) {
            Ok(_) => return,
            Err(c) => cur = c,
        }
    }
}

impl Maillage {
    /// Construit le maillage : `pos` (gardé dans l'ordre d'origine), les polygones (pour les
    /// voisins) et les triangles (`tri(i)`, i < `nt`, pour l'affichage, le rayon et les normales).
    pub fn new(pos: Vec<V3>, faces: &Faces, nt: usize, tri: &(dyn Fn(usize) -> [u32; 3] + Sync)) -> Maillage {
        let nv = pos.len();
        // Triangles valides seulement (sommets existants)
        let ok = |t: [u32; 3]| t.iter().all(|&v| (v as usize) < nv);
        let global = pos.par_iter().fold(|| Boite::VIDE, |mut b, p| {
            b.point(*p);
            b
        });
        let global = global.reduce(|| Boite::VIDE, Boite::union);
        let ext = sub(global.max, global.min).map(|x| x.max(1e-20));
        // Rangement par code de Morton du centre de chaque triangle
        let mut cles: Vec<u64> = (0..nt)
            .into_par_iter()
            .filter_map(|i| {
                let t = tri(i);
                if !ok(t) {
                    return None;
                }
                let c = mulv(add(add(pos[t[0] as usize], pos[t[1] as usize]), pos[t[2] as usize]), 1.0 / 3.0);
                let q = |k: usize| (((c[k] - global.min[k]) / ext[k]) * 1023.0).clamp(0.0, 1023.0) as u32;
                let m = morton10(q(0)) | (morton10(q(1)) << 1) | (morton10(q(2)) << 2);
                Some(((m as u64) << 32) | i as u64)
            })
            .collect();
        cles.par_sort_unstable();
        let triangles = cles.len();
        // Blocs : des tranches consécutives
        let mut blocs: Vec<Bloc> = cles
            .par_chunks(FEUILLE)
            .map(|ch| {
                let tg: Vec<[u32; 3]> = ch.iter().map(|&k| tri((k & 0xffff_ffff) as usize)).collect();
                let mut s: Vec<u32> = tg.iter().flatten().copied().collect();
                s.sort_unstable();
                s.dedup();
                let loc = |v: u32| s.binary_search(&v).unwrap() as u16;
                let tris = tg.iter().map(|t| [loc(t[0]), loc(t[1]), loc(t[2])]).collect();
                let mut boite = Boite::VIDE;
                for &v in &s {
                    boite.point(pos[v as usize]);
                }
                Bloc { sommets: s, propres: 0, tris, boite, cone: [0.0, 0.0, 1.0, -1.0] }
            })
            .collect();
        drop(cles);
        // Propriétaire de chaque sommet : le premier bloc qui le contient
        {
            let owner: Vec<AtomicU32> = (0..nv).into_par_iter().map(|_| AtomicU32::new(u32::MAX)).collect();
            blocs.par_iter().enumerate().for_each(|(b, bl)| {
                for &v in &bl.sommets {
                    owner[v as usize].fetch_min(b as u32, Ordering::Relaxed);
                }
            });
            blocs.par_iter_mut().enumerate().for_each(|(b, bl)| {
                // Sommets propres d'abord, puis renumérotation des triangles
                let n = bl.sommets.len();
                let mut ordre: Vec<u16> = (0..n as u16).collect();
                ordre.sort_by_key(|&i| (owner[bl.sommets[i as usize] as usize].load(Ordering::Relaxed) != b as u32) as u8);
                let mut nouveau = vec![0u16; n];
                for (k, &i) in ordre.iter().enumerate() {
                    nouveau[i as usize] = k as u16;
                }
                bl.propres = ordre.iter().take_while(|&&i| owner[bl.sommets[i as usize] as usize].load(Ordering::Relaxed) == b as u32).count() as u32;
                bl.sommets = ordre.iter().map(|&i| bl.sommets[i as usize]).collect();
                for t in &mut bl.tris {
                    *t = t.map(|i| nouveau[i as usize]);
                }
            });
        }
        let (debut_voisins, voisins, ferme) = voisins_csr(nv, faces);
        let arete_max = blocs
            .par_iter()
            .map(|b| {
                let mut m = 0.0f32;
                for t in &b.tris {
                    let p = t.map(|i| pos[b.sommets[i as usize] as usize]);
                    m = m.max(len2(sub(p[0], p[1]))).max(len2(sub(p[1], p[2]))).max(len2(sub(p[2], p[0])));
                }
                m
            })
            .reduce(|| 0.0, f32::max)
            .sqrt();
        let mut m = Maillage { pos, nrm: vec![], debut_voisins, voisins, blocs, noeuds: vec![], arete_max, masque: vec![], triangles, ferme };
        let tous: Vec<u32> = (0..m.blocs.len() as u32).collect();
        m.cones(&tous);
        m.noeuds.reserve(m.blocs.len() * 2);
        if !m.blocs.is_empty() {
            let n = m.blocs.len() as u32;
            m.batir(0, n);
        }
        m.normales_tout();
        m
    }

    fn batir(&mut self, lo: u32, hi: u32) -> u32 {
        let i = self.noeuds.len() as u32;
        self.noeuds.push(Noeud { boite: Boite::VIDE, bloc: u32::MAX, gauche: 0, droite: 0 });
        if hi - lo == 1 {
            self.noeuds[i as usize].bloc = lo;
            self.noeuds[i as usize].boite = self.blocs[lo as usize].boite;
        } else {
            let mid = (lo + hi) / 2;
            let g = self.batir(lo, mid);
            let d = self.batir(mid, hi);
            let boite = Boite::union(self.noeuds[g as usize].boite, self.noeuds[d as usize].boite);
            let n = &mut self.noeuds[i as usize];
            n.gauche = g;
            n.droite = d;
            n.boite = boite;
        }
        i
    }

    /// Refait les boîtes des nœuds (après celles des blocs) : les enfants viennent après leur parent
    fn reajuster(&mut self) {
        for i in (0..self.noeuds.len()).rev() {
            let n = self.noeuds[i];
            self.noeuds[i].boite = if n.bloc != u32::MAX {
                self.blocs[n.bloc as usize].boite
            } else {
                Boite::union(self.noeuds[n.gauche as usize].boite, self.noeuds[n.droite as usize].boite)
            };
        }
    }

    fn normales_tout(&mut self) {
        let nv = self.pos.len();
        let acc: Vec<[AtomicU32; 3]> = (0..nv).into_par_iter().map(|_| [AtomicU32::new(0), AtomicU32::new(0), AtomicU32::new(0)]).collect();
        let pos = &self.pos;
        self.blocs.par_iter().for_each(|b| {
            // D'abord dans le bloc, puis une seule addition atomique par sommet du bloc
            let mut loc = vec![[0.0f32; 3]; b.sommets.len()];
            for t in &b.tris {
                let p = t.map(|i| pos[b.sommets[i as usize] as usize]);
                let f = cross(sub(p[1], p[0]), sub(p[2], p[0]));
                for &i in t {
                    loc[i as usize] = add(loc[i as usize], f);
                }
            }
            for (i, &v) in b.sommets.iter().enumerate() {
                for k in 0..3 {
                    atomic_add_f32(&acc[v as usize][k], loc[i][k]);
                }
            }
        });
        self.nrm = acc.par_iter().map(|a| oct(norm(a.each_ref().map(|x| f32::from_bits(x.load(Ordering::Relaxed)))))).collect();
    }

    pub fn boite(&self) -> Boite {
        self.noeuds.first().map(|n| n.boite).unwrap_or(Boite::VIDE)
    }

    /// Blocs dont la boîte touche la sphère
    pub fn requete(&self, c: V3, r: f32) -> Vec<u32> {
        self.parcourir(|b| b.dist2(c) <= r * r)
    }

    /// Blocs dont la boîte touche la boîte donnée
    pub fn requete_boite(&self, z: &Boite) -> Vec<u32> {
        self.parcourir(|b| b.touche(z))
    }

    fn parcourir(&self, garde: impl Fn(&Boite) -> bool) -> Vec<u32> {
        let mut out = vec![];
        if self.noeuds.is_empty() {
            return out;
        }
        let mut pile = vec![0u32];
        while let Some(i) = pile.pop() {
            let n = &self.noeuds[i as usize];
            if !garde(&n.boite) {
                continue;
            }
            if n.bloc != u32::MAX {
                out.push(n.bloc);
            } else {
                pile.push(n.droite);
                pile.push(n.gauche);
            }
        }
        out
    }

    /// Sommets à moins de `r` de `c` (chacun une fois), par l'arbre
    pub fn sommets_dans(&self, c: V3, r: f32) -> Vec<u32> {
        let r2 = r * r;
        let blocs = self.requete(c, r);
        let mut v: Vec<u32> = blocs
            .par_iter()
            .flat_map_iter(|&b| {
                let b = &self.blocs[b as usize];
                b.sommets[..b.propres as usize].iter().copied().filter(move |&v| len2(sub(self.pos[v as usize], c)) <= r2)
            })
            .collect();
        v.sort_unstable();
        v
    }

    /// Premier point du maillage sur le rayon `o + t d` : (t, point)
    pub fn lancer(&self, o: V3, d: V3) -> Option<(f32, V3)> {
        if self.noeuds.is_empty() {
            return None;
        }
        let inv = d.map(|x| if x.abs() > 1e-30 { 1.0 / x } else { 1e30f32.copysign(x) });
        let mut best = f32::INFINITY;
        let mut pile = vec![0u32];
        while let Some(i) = pile.pop() {
            let n = &self.noeuds[i as usize];
            if n.boite.rayon(o, inv, best).is_none() {
                continue;
            }
            if n.bloc != u32::MAX {
                let b = &self.blocs[n.bloc as usize];
                for t in &b.tris {
                    let p = t.map(|i| self.pos[b.sommets[i as usize] as usize]);
                    if let Some(tt) = tri_rayon(o, d, p) {
                        if tt < best {
                            best = tt;
                        }
                    }
                }
            } else {
                // Le plus proche d'abord : les branches plus loin seront coupées
                let (g, dr) = (n.gauche, n.droite);
                let tg = self.noeuds[g as usize].boite.rayon(o, inv, best);
                let td = self.noeuds[dr as usize].boite.rayon(o, inv, best);
                match (tg, td) {
                    (Some(a), Some(b)) => {
                        if a < b {
                            pile.push(dr);
                            pile.push(g);
                        } else {
                            pile.push(g);
                            pile.push(dr);
                        }
                    }
                    (Some(_), None) => pile.push(g),
                    (None, Some(_)) => pile.push(dr),
                    _ => {}
                }
            }
        }
        best.is_finite().then(|| (best, add(o, mulv(d, best))))
    }

    /// Recalcule les normales des sommets dans la zone. Tous les triangles d'un sommet de la zone
    /// sont dans des blocs dont la boîte touche la zone : on les a tous. Rend les blocs lus.
    fn renormaliser(&mut self, zones: &[Boite]) -> Vec<u32> {
        let mut blocs: Vec<u32> = zones.iter().flat_map(|z| self.requete_boite(z)).collect();
        blocs.sort_unstable();
        blocs.dedup();
        let pos = &self.pos;
        let mut ent: Vec<(u32, V3)> = blocs
            .par_iter()
            .flat_map_iter(|&b| {
                let b = &self.blocs[b as usize];
                let mut loc = vec![[0.0f32; 3]; b.sommets.len()];
                for t in &b.tris {
                    let p = t.map(|i| pos[b.sommets[i as usize] as usize]);
                    let f = cross(sub(p[1], p[0]), sub(p[2], p[0]));
                    for &i in t {
                        loc[i as usize] = add(loc[i as usize], f);
                    }
                }
                // Seules les zones qui touchent ce bloc
                let ici: Vec<&Boite> = zones.iter().filter(|z| z.touche(&b.boite)).collect();
                b.sommets.iter().zip(loc).filter(|(v, _)| ici.iter().any(|z| z.contient(pos[**v as usize]))).map(|(v, n)| (*v, n)).collect::<Vec<_>>()
            })
            .collect();
        ent.par_sort_unstable_by_key(|e| e.0);
        let mut i = 0;
        while i < ent.len() {
            let v = ent[i].0;
            let mut s = ent[i].1;
            i += 1;
            while i < ent.len() && ent[i].0 == v {
                s = add(s, ent[i].1);
                i += 1;
            }
            self.nrm[v as usize] = oct(norm(s));
        }
        blocs
    }

    fn cones(&mut self, blocs: &[u32]) {
        let pos = &self.pos;
        let res: Vec<(u32, [f32; 4])> = blocs.par_iter().map(|&bi| (bi, cone_du_bloc(pos, &self.blocs[bi as usize]))).collect();
        for (b, c) in res {
            self.blocs[b as usize].cone = c;
        }
    }

    /// Le bloc est-il entièrement tourné vers l'arrière, vu de `oeil` ? Seulement pour une surface
    /// fermée : une surface ouverte se voit des deux côtés.
    pub fn bloc_de_dos(&self, b: usize, oeil: V3) -> bool {
        if !self.ferme {
            return false;
        }
        let bl = &self.blocs[b];
        let c = bl.cone;
        if c[3] <= 0.0 {
            return false;
        }
        let centre = bl.boite.centre();
        let r = len2(sub(bl.boite.max, bl.boite.min)).sqrt() * 0.5;
        let v = sub(centre, oeil);
        let d = len2(v).sqrt();
        if d <= r {
            return false;
        }
        // Le triangle le moins tourné du bloc fait un angle θ + α avec la direction de vue
        let theta = (dot([c[0], c[1], c[2]], v) / d).clamp(-1.0, 1.0).acos();
        let alpha = c[3].clamp(-1.0, 1.0).acos();
        theta + alpha < std::f32::consts::FRAC_PI_2 && (theta + alpha).cos() > r / d
    }

    /// Refait les boîtes des blocs donnés (et l'arbre), et la plus longue arête
    fn apres_deplacement(&mut self, blocs: &[u32]) {
        let pos = &self.pos;
        let res: Vec<(u32, Boite, f32)> = blocs
            .par_iter()
            .map(|&bi| {
                let b = &self.blocs[bi as usize];
                let mut bx = Boite::VIDE;
                for &v in &b.sommets {
                    bx.point(pos[v as usize]);
                }
                let mut m = 0.0f32;
                for t in &b.tris {
                    let p = t.map(|i| pos[b.sommets[i as usize] as usize]);
                    m = m.max(len2(sub(p[0], p[1]))).max(len2(sub(p[1], p[2]))).max(len2(sub(p[2], p[0])));
                }
                (bi, bx, m)
            })
            .collect();
        for (bi, bx, m) in res {
            self.blocs[bi as usize].boite = bx;
            self.arete_max = self.arete_max.max(m.sqrt());
        }
        self.cones(blocs);
        self.reajuster();
    }

    /// Octets en mémoire, par poste
    pub fn memoire(&self) -> Vec<(&'static str, usize)> {
        let blocs_s: usize = self.blocs.iter().map(|b| b.sommets.capacity() * 4).sum();
        let blocs_t: usize = self.blocs.iter().map(|b| b.tris.capacity() * 6).sum();
        vec![
            ("positions", self.pos.capacity() * 12),
            ("normales", self.nrm.capacity() * 4),
            ("voisins", (self.debut_voisins.capacity() + self.voisins.capacity()) * 4),
            ("sommets des blocs", blocs_s + self.blocs.capacity() * std::mem::size_of::<Bloc>()),
            ("triangles des blocs", blocs_t),
            ("arbre", self.noeuds.capacity() * std::mem::size_of::<Noeud>()),
            ("masque", self.masque.capacity()),
        ]
    }

    pub fn octets(&self) -> usize {
        self.memoire().iter().map(|m| m.1).sum()
    }

    fn masque_de(&self, v: u32) -> f32 {
        self.masque.get(v as usize).map(|&m| 1.0 - m as f32 / 255.0).unwrap_or(1.0)
    }

    // ---------- pinceaux ----------

    /// Une touche du pinceau en `c` (repère du maillage), et son reflet si la symétrie est choisie.
    /// Rend les blocs à renvoyer à la carte.
    pub fn toucher(&mut self, t: &mut Trait, c: V3, r: &Reglage) -> Vec<u32> {
        if r.pinceau == Pinceau::Brosse(Brush::Grab) {
            return vec![];
        }
        let mut sales = self.toucher_un(t, c, r);
        if r.sym_x {
            let m = [-c[0], c[1], c[2]];
            sales.extend(self.toucher_un(t, m, r));
            sales.sort_unstable();
            sales.dedup();
        }
        sales
    }

    fn sauver(&self, t: &mut Trait, blocs: &[u32], masque: bool) {
        for &b in blocs {
            let bl = &self.blocs[b as usize];
            let pr = &bl.sommets[..bl.propres as usize];
            t.origines.entry(b).or_insert_with(|| pr.iter().map(|&v| self.pos[v as usize]).collect());
            if masque {
                t.masques.entry(b).or_insert_with(|| pr.iter().map(|&v| self.masque[v as usize]).collect());
            }
        }
    }

    fn toucher_un(&mut self, t: &mut Trait, c: V3, r: &Reglage) -> Vec<u32> {
        let rad = r.rayon.max(1e-12);
        let r2 = rad * rad;
        let blocs = self.requete(c, rad);
        if blocs.is_empty() {
            return vec![];
        }
        let signe = if r.inverse { -1.0 } else { 1.0 };
        if r.pinceau == Pinceau::Masque {
            if self.masque.is_empty() {
                self.masque = vec![0; self.pos.len()];
            }
            self.sauver(t, &blocs, true);
            let pos = &self.pos;
            let mq = &self.masque;
            let ch: Vec<(u32, u8)> = blocs
                .par_iter()
                .flat_map_iter(|&b| {
                    let b = &self.blocs[b as usize];
                    b.sommets[..b.propres as usize].iter().filter_map(move |&v| {
                        let d2 = len2(sub(pos[v as usize], c));
                        (d2 <= r2).then(|| {
                            let w = falloff(d2.sqrt() / rad) * r.force;
                            let m = mq[v as usize] as f32 + signe * w * 255.0;
                            (v, m.clamp(0.0, 255.0).round() as u8)
                        })
                    })
                })
                .collect();
            for (v, m) in ch {
                self.masque[v as usize] = m;
            }
            return blocs;
        }
        let Pinceau::Brosse(brosse) = r.pinceau else { return vec![] };
        self.sauver(t, &blocs, false);
        let Some(depl) = self.deplacements(&blocs, c, r, brosse, signe) else { return vec![] };
        self.appliquer(t, &blocs, depl)
    }

    /// Nouvelles positions des sommets sous le pinceau (lues sur le maillage intact)
    fn deplacements(&self, blocs: &[u32], c: V3, r: &Reglage, brosse: Brush, signe: f32) -> Option<Vec<(u32, V3)>> {
        let rad = r.rayon.max(1e-12);
        let r2 = rad * rad;
        let pos = &self.pos;
        // Normale et centre moyens de la zone
        let (an, ac, ws) = blocs
            .par_iter()
            .map(|&b| {
                let b = &self.blocs[b as usize];
                let mut an = [0.0f32; 3];
                let mut ac = [0.0f32; 3];
                let mut ws = 0.0f32;
                for &v in &b.sommets[..b.propres as usize] {
                    let p = pos[v as usize];
                    let d2 = len2(sub(p, c));
                    if d2 <= r2 {
                        let w = falloff(d2.sqrt() / rad);
                        an = add(an, mulv(deoct(self.nrm[v as usize]), w));
                        ac = add(ac, mulv(p, w));
                        ws += w;
                    }
                }
                (an, ac, ws)
            })
            .reduce(|| ([0.0; 3], [0.0; 3], 0.0), |a, b| (add(a.0, b.0), add(a.1, b.1), a.2 + b.2));
        if ws <= 0.0 {
            return None;
        }
        let an = norm(an);
        let ac = mulv(ac, 1.0 / ws);
        let pas = rad * 0.12;
        let (debut_v, vois) = (&self.debut_voisins, &self.voisins);
        let moyenne = |v: u32| -> V3 {
            let (a, b) = (debut_v[v as usize] as usize, debut_v[v as usize + 1] as usize);
            if a == b {
                return pos[v as usize];
            }
            let mut s = [0.0f32; 3];
            for &u in &vois[a..b] {
                s = add(s, pos[u as usize]);
            }
            mulv(s, 1.0 / (b - a) as f32)
        };
        // Plan de l'argile : un peu au-dessus de la zone
        let plan = dot(ac, an) + signe * pas;
        // Tous les déplacements d'abord (lus sur le maillage intact), appliqués ensuite
        let depl: Vec<(u32, V3)> = blocs
            .par_iter()
            .flat_map_iter(|&b| {
                let b = &self.blocs[b as usize];
                let moyenne = &moyenne;
                b.sommets[..b.propres as usize].iter().filter_map(move |&v| {
                    let p = pos[v as usize];
                    let d2 = len2(sub(p, c));
                    if d2 > r2 {
                        return None;
                    }
                    let w = falloff(d2.sqrt() / rad) * r.force * self.masque_de(v);
                    if w <= 0.0 {
                        return None;
                    }
                    let d: V3 = match brosse {
                        Brush::Draw => mulv(an, pas * w * signe),
                        Brush::Inflate => mulv(deoct(self.nrm[v as usize]), pas * w * signe),
                        Brush::Smooth => mulv(sub(moyenne(v), p), w.min(1.0)),
                        Brush::Clay => {
                            let h = dot(p, an) - plan;
                            // Monte (ou creuse) vers le plan sans le dépasser, avec un peu de lissage
                            let push = if h * signe < 0.0 { -h * w * 0.5 } else { 0.0 };
                            add(mulv(an, push), mulv(sub(moyenne(v), p), 0.2 * w))
                        }
                        Brush::Flatten => mulv(an, -dot(sub(p, ac), an) * (w * 0.5).min(1.0)),
                        Brush::Pinch => {
                            let to = sub(c, p);
                            let flat = sub(to, mulv(an, dot(to, an)));
                            mulv(flat, 0.2 * w * signe)
                        }
                        Brush::Grab => [0.0; 3],
                    };
                    let q = add(p, d);
                    q.iter().all(|x| x.is_finite()).then_some((v, q))
                })
            })
            .collect();
        Some(depl)
    }

    /// Pose les nouvelles positions, refait boîtes et normales ; rend les blocs à renvoyer
    fn appliquer(&mut self, t: &mut Trait, blocs: &[u32], depl: Vec<(u32, V3)>) -> Vec<u32> {
        let mut zone = Boite::VIDE;
        for &(v, q) in &depl {
            zone.point(self.pos[v as usize]);
            zone.point(q);
        }
        let ptr = Ptr(self.pos.as_mut_ptr());
        depl.par_iter().for_each(|&(v, q)| unsafe { ptr.put(v as usize, q) });
        self.apres_deplacement(blocs);
        if zone.est_vide() {
            return vec![];
        }
        t.zones.push(zone);
        t.refaits.extend_from_slice(blocs);
        let zone = zone.grossir(self.arete_max * 1.001);
        let mut sales = self.renormaliser(&[zone]);
        sales.extend_from_slice(blocs);
        sales.sort_unstable();
        sales.dedup();
        sales
    }

    /// « Saisir » : au premier appel du trait, prend les sommets sous le pinceau (et leurs reflets) ;
    /// ensuite, ils suivent `delta` (déplacement depuis le début du trait), atténués au bord.
    pub fn saisir(&mut self, t: &mut Trait, c: V3, delta: V3, r: &Reglage) -> Vec<u32> {
        if t.saisis.is_none() {
            let rad = r.rayon.max(1e-12);
            let mut pris: HashMap<u32, (V3, f32, f32)> = HashMap::new();
            let mut blocs = self.requete(c, rad);
            let mut centres = vec![(c, 1.0f32)];
            if r.sym_x {
                centres.push(([-c[0], c[1], c[2]], -1.0));
                blocs.extend(self.requete([-c[0], c[1], c[2]], rad));
            }
            for (cc, sx) in centres {
                for v in self.sommets_dans(cc, rad) {
                    let w = falloff(len2(sub(self.pos[v as usize], cc)).sqrt() / rad) * r.force.max(0.05).min(1.0).sqrt() * self.masque_de(v);
                    let e = pris.entry(v).or_insert((self.pos[v as usize], 0.0, 0.0));
                    if sx > 0.0 { e.1 += w } else { e.2 += w }
                }
            }
            blocs.sort_unstable();
            blocs.dedup();
            self.sauver(t, &blocs, false);
            t.saisis = Some((pris.into_iter().map(|(v, (p, w, wm))| (v, p, w, wm)).collect(), blocs));
        }
        let (pris, blocs) = t.saisis.as_ref().unwrap();
        let dm = [-delta[0], delta[1], delta[2]];
        let depl: Vec<(u32, V3)> = pris.iter().map(|&(v, p, w, wm)| (v, add(add(p, mulv(delta, w)), mulv(dm, wm)))).collect();
        let blocs = blocs.clone();
        // Seule la dernière position compte : une zone par trait suffit (départ et arrivée)
        if let Some(z) = t.zones.pop() {
            let mut z2 = Boite::VIDE;
            for &(v, p, _, _) in &t.saisis.as_ref().unwrap().0 {
                z2.point(p);
                z2.point(self.pos[v as usize]);
            }
            t.zones.push(Boite::union(z, z2));
        }
        self.appliquer(t, &blocs, depl)
    }

    /// Fin du trait : l'étape à garder pour annuler
    pub fn finir(&self, t: Trait) -> Option<Etape> {
        if t.origines.is_empty() && t.masques.is_empty() {
            return None;
        }
        let mut refaits = t.refaits;
        refaits.sort_unstable();
        refaits.dedup();
        let mut pos: Vec<(u32, Vec<V3>)> = t.origines.into_iter().collect();
        pos.sort_by_key(|e| e.0);
        let mut mq: Vec<(u32, Vec<u8>)> = t.masques.into_iter().collect();
        mq.sort_by_key(|e| e.0);
        Some(Etape { pos, masques: mq, zones: t.zones, refaits })
    }

    /// Échange les positions (et le masque) des blocs de l'étape avec celles du maillage :
    /// annuler, puis rétablir avec la même étape. Rend les blocs à renvoyer.
    pub fn echanger(&mut self, e: &mut Etape) -> Vec<u32> {
        let mut blocs = vec![];
        for (b, sauve) in &mut e.pos {
            let bl = &self.blocs[*b as usize];
            for (k, &v) in bl.sommets[..bl.propres as usize].iter().enumerate() {
                std::mem::swap(&mut self.pos[v as usize], &mut sauve[k]);
            }
            blocs.push(*b);
        }
        for (b, sauve) in &mut e.masques {
            let bl = &self.blocs[*b as usize];
            for (k, &v) in bl.sommets[..bl.propres as usize].iter().enumerate() {
                std::mem::swap(&mut self.masque[v as usize], &mut sauve[k]);
            }
            blocs.push(*b);
        }
        // Les blocs refaits pendant le trait contiennent tous les sommets déplacés ; les zones du
        // trait couvrent les positions d'avant et d'après
        let mut touches = e.refaits.clone();
        touches.extend_from_slice(&blocs);
        touches.sort_unstable();
        touches.dedup();
        self.apres_deplacement(&touches);
        let g = self.arete_max * 1.001;
        let zones: Vec<Boite> = e.zones.iter().map(|z| z.grossir(g)).collect();
        if !zones.is_empty() {
            touches.extend(self.renormaliser(&zones));
            touches.sort_unstable();
            touches.dedup();
        }
        touches
    }

    /// Efface le masque. Rend les blocs à renvoyer.
    pub fn effacer_masque(&mut self) -> Vec<u32> {
        if self.masque.is_empty() {
            return vec![];
        }
        self.masque = vec![];
        (0..self.blocs.len() as u32).collect()
    }
}

/// Cône des normales d'un bloc : (axe, cosinus du demi-angle) ; demi-angle de 180° s'il est vide
fn cone_du_bloc(pos: &[V3], b: &Bloc) -> [f32; 4] {
    let n: Vec<V3> = b.tris.iter().map(|t| {
        let p = t.map(|i| pos[b.sommets[i as usize] as usize]);
        cross(sub(p[1], p[0]), sub(p[2], p[0]))
    }).collect();
    let s = n.iter().fold([0.0f32; 3], |a, &x| add(a, x));
    if len2(s) < 1e-30 {
        return [0.0, 0.0, 1.0, -1.0];
    }
    let a = norm(s);
    let mut c = 1.0f32;
    for x in &n {
        if len2(*x) > 1e-30 {
            c = c.min(dot(a, norm(*x)));
        }
    }
    // Une marge pour l'arrondi des normales
    [a[0], a[1], a[2], c - 1e-3]
}

/// Voisins de chaque sommet par les arêtes des polygones, en CSR, sans doublons ; et si chaque
/// arête a exactement deux faces (surface fermée)
fn voisins_csr(nv: usize, f: &Faces) -> (Vec<u32>, Vec<u32>, bool) {
    let nf = f.debuts.len().saturating_sub(1);
    let arete = |c: usize, fi: usize| -> (u32, u32) {
        let (a, b) = (f.debuts[fi] as usize, f.debuts[fi + 1] as usize);
        let n = if c + 1 < b { c + 1 } else { a };
        (f.coins[c], f.coins[n])
    };
    // Compte (avec doublons : une arête intérieure est vue par ses deux faces)
    let compte: Vec<AtomicU32> = (0..nv + 1).into_par_iter().map(|_| AtomicU32::new(0)).collect();
    (0..nf).into_par_iter().for_each(|fi| {
        let (a, b) = (f.debuts[fi] as usize, f.debuts[fi + 1] as usize);
        if b - a < 2 {
            return;
        }
        for c in a..b {
            let (u, v) = arete(c, fi);
            if (u as usize) < nv && (v as usize) < nv && u != v {
                compte[u as usize].fetch_add(1, Ordering::Relaxed);
                compte[v as usize].fetch_add(1, Ordering::Relaxed);
            }
        }
    });
    let mut debut: Vec<u32> = Vec::with_capacity(nv + 1);
    let mut s = 0u32;
    for c in &compte[..nv] {
        debut.push(s);
        s += c.load(Ordering::Relaxed);
    }
    debut.push(s);
    // Remplissage
    let cur: Vec<AtomicU32> = debut[..nv].par_iter().map(|&d| AtomicU32::new(d)).collect();
    drop(compte);
    let mut tout = vec![0u32; s as usize];
    {
        let ptr = Ptr(tout.as_mut_ptr());
        (0..nf).into_par_iter().for_each(|fi| {
            let (a, b) = (f.debuts[fi] as usize, f.debuts[fi + 1] as usize);
            if b - a < 2 {
                return;
            }
            for c in a..b {
                let (u, v) = arete(c, fi);
                if (u as usize) < nv && (v as usize) < nv && u != v {
                    let i = cur[u as usize].fetch_add(1, Ordering::Relaxed);
                    unsafe { ptr.put(i as usize, v) };
                    let j = cur[v as usize].fetch_add(1, Ordering::Relaxed);
                    unsafe { ptr.put(j as usize, u) };
                }
            }
        });
    }
    drop(cur);
    // Chaque rangée triée et sans doublons, puis compactage
    let mut tailles = vec![0u32; nv];
    let bord = std::sync::atomic::AtomicBool::new(false);
    {
        let ptr = Ptr(tout.as_mut_ptr());
        let debut = &debut;
        let bord = &bord;
        tailles.par_iter_mut().enumerate().for_each(|(v, t)| {
            let (a, b) = (debut[v] as usize, debut[v + 1] as usize);
            // Chaque rangée n'est touchée que par son sommet
            let row = unsafe { std::slice::from_raw_parts_mut(ptr.at(a), b - a) };
            row.sort_unstable();
            // Une arête vue par une seule face : bord ; par plus de deux : surface non manifold
            let mut i = 0;
            while i < row.len() {
                let mut j = i + 1;
                while j < row.len() && row[j] == row[i] {
                    j += 1;
                }
                if j - i != 2 {
                    bord.store(true, Ordering::Relaxed);
                }
                i = j;
            }
            let mut k = 0;
            for i in 0..row.len() {
                if i == 0 || row[i] != row[k - 1] {
                    row[k] = row[i];
                    k += 1;
                }
            }
            *t = k as u32;
        });
    }
    let mut w = 0usize;
    let mut nd = Vec::with_capacity(nv + 1);
    for v in 0..nv {
        let a = debut[v] as usize;
        nd.push(w as u32);
        for i in 0..tailles[v] as usize {
            tout[w + i] = tout[a + i];
        }
        w += tailles[v] as usize;
    }
    nd.push(w as u32);
    tout.truncate(w);
    tout.shrink_to_fit();
    (nd, tout, !bord.load(Ordering::Relaxed) && nv > 0)
}

/// Rayon contre triangle (les deux faces) : t
fn tri_rayon(o: V3, d: V3, p: [V3; 3]) -> Option<f32> {
    let e1 = sub(p[1], p[0]);
    let e2 = sub(p[2], p[0]);
    let h = cross(d, e2);
    let a = dot(e1, h);
    if a.abs() < 1e-20 {
        return None;
    }
    let f = 1.0 / a;
    let s = sub(o, p[0]);
    let u = f * dot(s, h);
    if !(0.0..=1.0).contains(&u) {
        return None;
    }
    let q = cross(s, e1);
    let v = f * dot(d, q);
    if v < 0.0 || u + v > 1.0 {
        return None;
    }
    let t = f * dot(e2, q);
    (t > 0.0).then_some(t)
}

// ---------- traits, réglages, annuler ----------

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Pinceau {
    Brosse(Brush),
    Masque,
}

#[derive(Clone, Copy, Debug)]
pub struct Reglage {
    pub pinceau: Pinceau,
    /// Rayon dans le repère du maillage
    pub rayon: f32,
    pub force: f32,
    pub inverse: bool,
    pub sym_x: bool,
}

/// Un trait en cours : positions d'origine des sommets propres de chaque bloc touché
#[derive(Default)]
pub struct Trait {
    origines: HashMap<u32, Vec<V3>>,
    masques: HashMap<u32, Vec<u8>>,
    /// Zones déplacées par chaque touche (avant et après), et blocs dont la boîte a été refaite
    zones: Vec<Boite>,
    refaits: Vec<u32>,
    /// « Saisir » : (sommet, position au départ, poids, poids du reflet), et les blocs touchés
    #[allow(clippy::type_complexity)]
    saisis: Option<(Vec<(u32, V3, f32, f32)>, Vec<u32>)>,
}

/// Ce qu'il faut pour annuler un trait (et le rétablir)
pub struct Etape {
    pos: Vec<(u32, Vec<V3>)>,
    masques: Vec<(u32, Vec<u8>)>,
    zones: Vec<Boite>,
    refaits: Vec<u32>,
}

impl Etape {
    pub fn octets(&self) -> usize {
        self.pos.iter().map(|p| p.1.len() * 12 + 4).sum::<usize>() + self.masques.iter().map(|p| p.1.len() + 4).sum::<usize>() + self.zones.len() * 24 + self.refaits.len() * 4
    }
}

/// Piles annuler / rétablir, avec un plafond de mémoire
#[derive(Default)]
pub struct Historique {
    pub annuler: Vec<Etape>,
    pub retablir: Vec<Etape>,
}

impl Historique {
    pub const PLAFOND: usize = 1 << 30;

    pub fn pousser(&mut self, e: Etape) {
        self.retablir.clear();
        self.annuler.push(e);
        let mut tot: usize = self.annuler.iter().map(|e| e.octets()).sum();
        while tot > Self::PLAFOND && self.annuler.len() > 1 {
            tot -= self.annuler.remove(0).octets();
        }
    }

    pub fn annuler(&mut self, m: &mut Maillage) -> Option<Vec<u32>> {
        let mut e = self.annuler.pop()?;
        let s = m.echanger(&mut e);
        self.retablir.push(e);
        Some(s)
    }

    pub fn retablir(&mut self, m: &mut Maillage) -> Option<Vec<u32>> {
        let mut e = self.retablir.pop()?;
        let s = m.echanger(&mut e);
        self.annuler.push(e);
        Some(s)
    }
}

// ---------- maillages d'essai ----------

/// Sphère en quadrilatères (latitudes × longitudes), triangles aux pôles : (positions, coins, débuts)
pub fn sphere(lat: usize, lon: usize) -> (Vec<V3>, Vec<u32>, Vec<u32>) {
    let lat = lat.max(3);
    let lon = lon.max(3);
    let mut pos = Vec::with_capacity((lat - 1) * lon + 2);
    pos.push([0.0, 0.0, 1.0]);
    for i in 1..lat {
        let th = std::f32::consts::PI * i as f32 / lat as f32;
        for j in 0..lon {
            let ph = std::f32::consts::TAU * j as f32 / lon as f32;
            pos.push([th.sin() * ph.cos(), th.sin() * ph.sin(), th.cos()]);
        }
    }
    let sud = pos.len() as u32;
    pos.push([0.0, 0.0, -1.0]);
    let id = |i: usize, j: usize| (1 + (i - 1) * lon + j % lon) as u32;
    let mut coins = Vec::with_capacity(lon * lat * 4);
    let mut debuts = vec![0u32];
    for j in 0..lon {
        coins.extend([0, id(1, j), id(1, j + 1)]);
        debuts.push(coins.len() as u32);
    }
    for i in 1..lat - 1 {
        for j in 0..lon {
            coins.extend([id(i, j), id(i + 1, j), id(i + 1, j + 1), id(i, j + 1)]);
            debuts.push(coins.len() as u32);
        }
    }
    for j in 0..lon {
        coins.extend([id(lat - 1, j), sud, id(lat - 1, j + 1)]);
        debuts.push(coins.len() as u32);
    }
    (pos, coins, debuts)
}

/// Triangles en éventail de chaque polygone : (face, premier coin) de chaque triangle, à plat
pub fn eventail(f: &Faces) -> Vec<u32> {
    let mut out = vec![];
    for fi in 0..f.debuts.len().saturating_sub(1) {
        let (a, b) = (f.debuts[fi], f.debuts[fi + 1]);
        for k in a + 1..b.saturating_sub(1) {
            out.extend([f.coins[a as usize], f.coins[k as usize], f.coins[k as usize + 1]]);
        }
    }
    out
}

/// Construit le maillage d'une sphère d'essai d'environ `tris` triangles
#[cfg(test)]
pub fn sphere_maillage(tris: usize) -> Maillage {
    let lat = ((tris as f64 / 4.0).sqrt().max(3.0)) as usize;
    let lon = 2 * lat;
    let (pos, coins, debuts) = sphere(lat, lon);
    let f = Faces { coins: &coins, debuts: &debuts };
    let t = eventail(&f);
    Maillage::new(pos, &f, t.len() / 3, &|i| [t[3 * i], t[3 * i + 1], t[3 * i + 2]])
}

/// Banc d'essai dans le terminal (`aryadne --banc-sculpt 5,20`) : construction, mémoire, touches
pub fn banc(millions: &[f64]) {
    for &m in millions {
        let n = (m * 1e6) as usize;
        let t0 = std::time::Instant::now();
        let lat = ((n as f64 / 4.0).sqrt().max(3.0)) as usize;
        let (pos, coins, debuts) = sphere(lat, 2 * lat);
        let f = Faces { coins: &coins, debuts: &debuts };
        let t = eventail(&f);
        let generation = t0.elapsed().as_secs_f64();
        let t1 = std::time::Instant::now();
        let mut mesh = Maillage::new(pos, &f, t.len() / 3, &|i| [t[3 * i], t[3 * i + 1], t[3 * i + 2]]);
        let bati = t1.elapsed().as_secs_f64();
        drop(t);
        let nv = mesh.pos.len();
        println!("--- {:.1} M triangles, {:.2} M sommets, {} blocs (génération {:.2} s, construction {:.2} s)", mesh.triangles as f64 / 1e6, nv as f64 / 1e6, mesh.blocs.len(), generation, bati);
        for (k, o) in mesh.memoire() {
            println!("  {k:<22} {:>8.1} Mo  {:>6.2} o/sommet", o as f64 / 1e6, o as f64 / nv as f64);
        }
        println!("  total                  {:>8.1} Mo  {:>6.2} o/sommet  {:>6.2} o/triangle", mesh.octets() as f64 / 1e6, mesh.octets() as f64 / nv as f64, mesh.octets() as f64 / mesh.triangles as f64);
        // Rayon
        let t2 = std::time::Instant::now();
        let mut hits = 0;
        for k in 0..1000 {
            let a = k as f32 * 0.0063;
            let o = [3.0 * a.cos(), 3.0 * a.sin(), 0.3];
            if mesh.lancer(o, norm(mulv(o, -1.0))).is_some() {
                hits += 1;
            }
        }
        println!("  rayon de la souris     {:>8.3} ms par rayon ({hits}/1000 touchent)", t2.elapsed().as_secs_f64());
        for (nom, rayon) in [("petit (0,05)", 0.05f32), ("moyen (0,15)", 0.15), ("grand (0,4)", 0.4)] {
            for (bn, b) in [("dessiner", Brush::Draw), ("lisser", Brush::Smooth), ("argile", Brush::Clay)] {
                let reg = Reglage { pinceau: Pinceau::Brosse(b), rayon, force: 0.5, inverse: false, sym_x: true };
                let mut tr = Trait::default();
                let mut sales = 0;
                let mut ms = vec![];
                for k in 0..20 {
                    let a = 0.3 + k as f32 * 0.02;
                    let c = [a.cos() * 0.9, a.sin() * 0.3, 0.3];
                    let c = mulv(norm(c), 1.0);
                    let t = std::time::Instant::now();
                    sales += mesh.toucher(&mut tr, c, &reg).len();
                    ms.push(t.elapsed().as_secs_f64() * 1000.0);
                }
                ms.sort_by(|a, b| a.partial_cmp(b).unwrap());
                let somm = mesh.sommets_dans(mulv(norm([0.3f32.cos() * 0.9, 0.3f32.sin() * 0.3, 0.3]), 1.0), rayon).len() * 2;
                let e = mesh.finir(tr);
                println!(
                    "  {bn:<9} {nom:<13} {:>7.2} ms médiane, {:>7.2} ms max, ~{somm} sommets, {:.1} blocs renvoyés par touche, annuler : {:.1} Mo",
                    ms[ms.len() / 2],
                    ms[ms.len() - 1],
                    sales as f64 / 20.0,
                    e.as_ref().map(|e| e.octets()).unwrap_or(0) as f64 / 1e6
                );
                if let Some(mut e) = e {
                    let t = std::time::Instant::now();
                    mesh.echanger(&mut e);
                    if b == Brush::Draw && rayon > 0.3 {
                        println!("  annuler (grand)        {:>8.2} ms", t.elapsed().as_secs_f64() * 1000.0);
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn petite() -> Maillage {
        sphere_maillage(60_000)
    }

    #[test]
    fn octaedre() {
        for n in [[0.0, 0.0, 1.0], [0.0, 0.0, -1.0], [1.0, 0.0, 0.0], [0.3, -0.5, -0.8], [-0.7, 0.7, 0.1]] {
            let n = norm(n);
            let m = deoct(oct(n));
            assert!(dot(n, m) > 0.99999, "{n:?} {m:?}");
        }
    }

    #[test]
    fn blocs_et_proprietaires() {
        let m = petite();
        assert!(m.blocs.len() > 5);
        // Chaque sommet utilisé a un seul propriétaire
        let mut vu = vec![0u8; m.pos.len()];
        for b in &m.blocs {
            assert!(b.tris.len() <= FEUILLE);
            for &v in &b.sommets[..b.propres as usize] {
                vu[v as usize] += 1;
            }
        }
        assert!(vu.iter().all(|&x| x == 1));
        // Voisins : un sommet de quadrilatères en a 4, le pôle en a autant que de longitudes
        let deg = |v: usize| m.debut_voisins[v + 1] - m.debut_voisins[v];
        assert_eq!(deg(m.pos.len() / 2), 4);
        assert!(deg(0) > 50);
    }

    #[test]
    fn requete_egale_force_brute() {
        let m = petite();
        for (c, r) in [([0.9f32, 0.1, 0.2], 0.2f32), ([0.0, 0.0, 1.0], 0.05), ([-0.5, 0.5, -0.5], 0.6), ([3.0, 0.0, 0.0], 0.5)] {
            let arbre = m.sommets_dans(c, r);
            let brute: Vec<u32> = (0..m.pos.len() as u32).filter(|&v| len2(sub(m.pos[v as usize], c)) <= r * r).collect();
            assert_eq!(arbre, brute, "centre {c:?}");
        }
    }

    #[test]
    fn rayon_egal_force_brute() {
        let m = petite();
        for k in 0..40 {
            let a = k as f32 * 0.37;
            let o = [2.5 * a.cos(), 2.5 * a.sin(), (k as f32 * 0.21).sin()];
            let d = norm(sub([0.1 * a.sin(), 0.0, 0.2], o));
            let arbre = m.lancer(o, d).map(|h| h.0);
            let mut brute: Option<f32> = None;
            for b in &m.blocs {
                for t in &b.tris {
                    if let Some(tt) = tri_rayon(o, d, t.map(|i| m.pos[b.sommets[i as usize] as usize])) {
                        brute = Some(brute.map_or(tt, |x: f32| x.min(tt)));
                    }
                }
            }
            assert_eq!(arbre, brute);
        }
    }

    #[test]
    fn annuler_restaure_a_l_identique() {
        let mut m = petite();
        let pos0 = m.pos.clone();
        let nrm0 = m.nrm.clone();
        let mut h = Historique::default();
        for b in [Brush::Draw, Brush::Clay, Brush::Inflate, Brush::Smooth, Brush::Flatten, Brush::Pinch, Brush::Grab] {
            let reg = Reglage { pinceau: Pinceau::Brosse(b), rayon: 0.25, force: 0.8, inverse: false, sym_x: true };
            let mut t = Trait::default();
            for k in 0..5 {
                let c = norm([0.8, 0.1 * k as f32, 0.3]);
                if b == Brush::Grab {
                    m.saisir(&mut t, c, [0.0, 0.02 * k as f32, 0.05], &reg);
                } else {
                    m.toucher(&mut t, c, &reg);
                }
            }
            h.pousser(m.finir(t).unwrap());
        }
        let reg = Reglage { pinceau: Pinceau::Masque, rayon: 0.3, force: 1.0, inverse: false, sym_x: false };
        let mut t = Trait::default();
        m.toucher(&mut t, [0.0, 1.0, 0.0], &reg);
        h.pousser(m.finir(t).unwrap());
        assert!(m.masque.iter().any(|&x| x > 0));
        assert_ne!(m.pos, pos0);
        let apres = m.pos.clone();
        while h.annuler(&mut m).is_some() {}
        assert!(m.pos.iter().zip(&pos0).all(|(a, b)| a.map(f32::to_bits) == b.map(f32::to_bits)));
        assert!(m.masque.iter().all(|&x| x == 0));
        // Les normales recalculées dans la zone retombent (presque) sur celles du départ
        let pire = m.nrm.iter().zip(&nrm0).map(|(a, b)| dot(deoct(*a), deoct(*b))).fold(1.0f32, f32::min);
        assert!(pire > 0.9999, "{pire}");
        while h.retablir(&mut m).is_some() {}
        assert!(m.pos.iter().zip(&apres).all(|(a, b)| a.map(f32::to_bits) == b.map(f32::to_bits)));
    }

    #[test]
    fn normales_de_zone_egales_au_calcul_complet() {
        let mut m = petite();
        let reg = Reglage { pinceau: Pinceau::Brosse(Brush::Draw), rayon: 0.3, force: 1.0, inverse: false, sym_x: true };
        let mut t = Trait::default();
        for k in 0..6 {
            m.toucher(&mut t, norm([0.7, 0.05 * k as f32, 0.5]), &reg);
        }
        let mut g = Trait::default();
        let regg = Reglage { pinceau: Pinceau::Brosse(Brush::Grab), ..reg };
        m.saisir(&mut g, norm([0.0, 1.0, 0.2]), [0.0, 0.4, 0.0], &regg);
        let zone = m.nrm.clone();
        m.normales_tout();
        let pire = m.nrm.iter().zip(&zone).map(|(a, b)| dot(deoct(*a), deoct(*b))).fold(1.0f32, f32::min);
        assert!(pire > 0.9999, "{pire}");
        // Boîtes des blocs à jour
        for b in &m.blocs {
            for &v in &b.sommets {
                assert!(b.boite.contient(m.pos[v as usize]));
            }
        }
    }

    #[test]
    fn pinceaux_dans_le_bon_sens() {
        let mut m = petite();
        let c = [1.0f32, 0.0, 0.0];
        let v = m.sommets_dans(c, 0.02)[0] as usize;
        let x0 = m.pos[v][0];
        let w = m.sommets_dans([-1.0, 0.0, 0.0], 0.02)[0] as usize;
        let mut t = Trait::default();
        let reg = Reglage { pinceau: Pinceau::Brosse(Brush::Draw), rayon: 0.2, force: 1.0, inverse: false, sym_x: true };
        m.toucher(&mut t, c, &reg);
        assert!(m.pos[v][0] > x0 + 0.01);
        // Symétrie : le reflet sort aussi
        assert!(m.pos[w][0] < -1.01);
        // Creuser
        let x1 = m.pos[v][0];
        m.toucher(&mut t, c, &Reglage { inverse: true, ..reg });
        assert!(m.pos[v][0] < x1);
        // Masque : un sommet figé ne bouge plus
        let reg_m = Reglage { pinceau: Pinceau::Masque, rayon: 0.3, force: 1.0, inverse: false, sym_x: false };
        for _ in 0..3 {
            m.toucher(&mut t, c, &reg_m);
        }
        let p = m.pos[v];
        m.toucher(&mut t, c, &reg);
        assert_eq!(m.pos[v], p);
    }

    #[test]
    fn blocs_de_dos() {
        let m = sphere_maillage(400_000);
        assert!(m.ferme);
        // Vu de loin sur +X : les blocs du côté -X sont de dos, aucun du côté +X
        let oeil = [20.0, 0.0, 0.0];
        let dos: Vec<usize> = (0..m.blocs.len()).filter(|&b| m.bloc_de_dos(b, oeil)).collect();
        assert!(dos.len() > m.blocs.len() / 8, "{} / {}", dos.len(), m.blocs.len());
        for &b in &dos {
            // Aucun triangle d'un bloc de dos ne regarde l'œil
            let bl = &m.blocs[b];
            for t in &bl.tris {
                let p = t.map(|i| m.pos[bl.sommets[i as usize] as usize]);
                let n = cross(sub(p[1], p[0]), sub(p[2], p[0]));
                assert!(dot(n, sub(p[0], oeil)) >= -1e-9);
            }
        }
        // Une surface ouverte n'a pas de dos
        let (pos, coins, debuts) = sphere(20, 40);
        let n = debuts.len() - 2;
        let f = Faces { coins: &coins[..debuts[n] as usize], debuts: &debuts[..n + 1] };
        let t = eventail(&f);
        let o = Maillage::new(pos, &f, t.len() / 3, &|i| [t[3 * i], t[3 * i + 1], t[3 * i + 2]]);
        assert!(!o.ferme);
        assert!((0..o.blocs.len()).all(|b| !o.bloc_de_dos(b, oeil)));
    }

    #[test]
    fn memoire_par_sommet() {
        let m = sphere_maillage(400_000);
        let o = m.octets() as f64 / m.pos.len() as f64;
        eprintln!("mémoire : {o:.1} octets par sommet, {:.1} par triangle", m.octets() as f64 / m.triangles as f64);
        for (k, v) in m.memoire() {
            eprintln!("  {k} {:.2}", v as f64 / m.pos.len() as f64);
        }
        // Positions 12, normales 4, voisins ~20, blocs ~16 : sous 64 octets par sommet
        assert!(o < 64.0, "{o}");
    }
}
