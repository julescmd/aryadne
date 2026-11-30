//! Le pont de sculpture avec Blender (comme GoZ entre ZBrush et Blender).
//!
//! `aryadne --pont <description.json>` ouvre une fenêtre de sculpture sur le maillage décrit, sans
//! rien d'autre d'Aryadne. Le maillage arrive dans le format de l'add-on (forme de Blender :
//! positions, sommet de chaque coin, coins de chaque triangle, face de chaque triangle). Le bouton
//! « Renvoyer à Blender » écrit les positions dans le fichier de retour, puis le dit sur la sortie
//! standard en une ligne JSON. La topologie ne change pas : seules les positions repartent.
//!
//! L'affichage passe par la carte : un tampon de sommets par bloc du cœur (`sculpt_hd`), et seuls
//! les blocs touchés repartent vers la carte pendant un trait. Tant que la vue ne bouge pas, seul le
//! rectangle de l'écran touché par le trait est redessiné.
//!
//! `--essai "<commandes>"` joue des touches sans fenêtre (essais de l'add-on, mesures).

use crate::sculpt::Brush;
use crate::sculpt_hd::{self as hd, Boite, Historique, Maillage, Pinceau, Reglage, Trait, V3};
use eframe::{egui, egui_wgpu};
use egui::{Color32, Pos2, Rect, Vec2, pos2, vec2};
use serde_json::{Value, json};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::Instant;

// ---------- le fichier d'entrée et le retour ----------

/// Ce que Blender envoie
pub struct Source {
    pub mesh: Maillage,
    pub nom: String,
    pub retour: PathBuf,
    pub lecture_ms: f64,
    pub construction_ms: f64,
}

fn champ(v: &Value, k: &str) -> Result<usize, String> {
    v.get(k).and_then(|x| x.as_u64()).map(|x| x as usize).ok_or_else(|| format!("champ « {k} » manquant"))
}

/// Lit la description et le maillage (projeté en mémoire, lu une fois)
pub fn charger(desc: &Path) -> Result<Source, String> {
    let t0 = Instant::now();
    let v: Value = serde_json::from_str(&std::fs::read_to_string(desc).map_err(|e| format!("{}: {e}", desc.display()))?).map_err(|e| e.to_string())?;
    let donnees = v.get("donnees").and_then(|x| x.as_str()).ok_or("champ « donnees » manquant")?;
    let retour = v.get("retour").and_then(|x| x.as_str()).ok_or("champ « retour » manquant")?;
    let nom = v.get("nom").and_then(|x| x.as_str()).unwrap_or("").to_string();
    let (nv, nc, nt) = (champ(&v, "sommets")?, champ(&v, "coins")?, champ(&v, "triangles")?);
    let nf = champ(&v, "faces")?;
    let (dc, dtc, dtf) = (champ(&v, "decalage_coins")?, champ(&v, "decalage_tri_coins")?, champ(&v, "decalage_tri_faces")?);
    let f = std::fs::File::open(donnees).map_err(|e| format!("{donnees}: {e}"))?;
    let map = unsafe { memmap2::Mmap::map(&f) }.map_err(|e| e.to_string())?;
    let besoin = [nv * 12, dc + nc * 4, dtc + nt * 12, dtf + nt * 4].into_iter().max().unwrap_or(0);
    if map.len() < besoin {
        return Err(format!("fichier trop court ({} octets, {besoin} attendus)", map.len()));
    }
    // Coins et triangles lus en place dans le fichier projeté (pas de copie : à 100 M de sommets,
    // une copie coûterait plusieurs Go de plus pendant la construction)
    let u32s = |o: usize, n: usize| -> std::borrow::Cow<'_, [u32]> {
        let b = &map[o..o + n * 4];
        let (pre, mid, post) = unsafe { b.align_to::<u32>() };
        if cfg!(target_endian = "little") && pre.is_empty() && post.is_empty() {
            std::borrow::Cow::Borrowed(mid)
        } else {
            std::borrow::Cow::Owned(b.chunks_exact(4).map(|c| u32::from_le_bytes([c[0], c[1], c[2], c[3]])).collect())
        }
    };
    let pos: Vec<V3> = map[..nv * 12].chunks_exact(12).map(|c| [0, 4, 8].map(|k| f32::from_le_bytes([c[k], c[k + 1], c[k + 2], c[k + 3]]))).collect();
    let coins = u32s(dc, nc);
    let tri_coins = u32s(dtc, nt * 3);
    // Les faces de Blender : leurs coins se suivent, une face de n coins a n - 2 triangles qui se suivent
    let debuts = debuts_des_faces(&u32s(dtf, nt), nf, nc)?;
    let lecture_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let t1 = Instant::now();
    let faces = hd::Faces { coins: &coins, debuts: &debuts };
    let cv = |c: u32| coins.get(c as usize).copied().unwrap_or(u32::MAX);
    let mesh = Maillage::new(pos, &faces, nt, &|i| [cv(tri_coins[3 * i]), cv(tri_coins[3 * i + 1]), cv(tri_coins[3 * i + 2])]);
    drop(faces);
    drop((coins, tri_coins));
    drop(map);
    Ok(Source { mesh, nom, retour: PathBuf::from(retour), lecture_ms, construction_ms: t1.elapsed().as_secs_f64() * 1000.0 })
}

/// Débuts des faces (nf + 1 valeurs) d'après la face de chaque triangle
pub fn debuts_des_faces(tri_faces: &[u32], nf: usize, nc: usize) -> Result<Vec<u32>, String> {
    let mut n = vec![0u32; nf];
    for &f in tri_faces {
        *n.get_mut(f as usize).ok_or("face de triangle hors limites")? += 1;
    }
    let mut d = Vec::with_capacity(nf + 1);
    let mut s = 0u64;
    for k in n {
        d.push(s as u32);
        // Une face sans triangle (moins de 3 coins) ne se voit pas ici : elle est rare et sans aire
        s += k as u64 + 2;
    }
    d.push(s as u32);
    if s as usize != nc {
        return Err(format!("faces incohérentes : {s} coins déduits, {nc} reçus"));
    }
    Ok(d)
}

/// Écrit les positions dans le fichier de retour (d'un coup : fichier à côté, puis renommé)
pub fn ecrire_retour(mesh: &Maillage, retour: &Path) -> Result<(), String> {
    let tmp = retour.with_extension("ecriture");
    {
        let mut f = std::io::BufWriter::with_capacity(1 << 22, std::fs::File::create(&tmp).map_err(|e| e.to_string())?);
        // Les positions sont déjà des f32 petit-boutistes à plat
        let octets = unsafe { std::slice::from_raw_parts(mesh.pos.as_ptr() as *const u8, mesh.pos.len() * 12) };
        f.write_all(octets).map_err(|e| e.to_string())?;
        f.flush().map_err(|e| e.to_string())?;
    }
    std::fs::rename(&tmp, retour).map_err(|e| e.to_string())
}

/// Une ligne JSON pour Blender, sur la sortie standard
fn dire(v: Value) {
    let mut o = std::io::stdout().lock();
    let _ = writeln!(o, "{v}");
    let _ = o.flush();
}

/// Un fichier par renvoi (`retour-1.bin`, `retour-2.bin`…) : Blender efface chacun après l'avoir lu,
/// et on n'écrit jamais sur un fichier qu'il tient encore ouvert
fn renvoyer(mesh: &Maillage, retour: &Path, n: &mut u32) -> Result<f64, String> {
    let t = Instant::now();
    let stem = retour.file_stem().map(|s| s.to_string_lossy().to_string()).unwrap_or_else(|| "retour".into());
    let retour = &retour.with_file_name(format!("{stem}-{}.bin", *n + 1));
    ecrire_retour(mesh, retour)?;
    *n += 1;
    let ms = t.elapsed().as_secs_f64() * 1000.0;
    dire(json!({"pont": "renvoi", "retour": retour.to_string_lossy(), "sommets": mesh.pos.len(), "n": *n, "ecriture_ms": (ms * 10.0).round() / 10.0}));
    Ok(ms)
}

// ---------- point d'entrée ----------

pub fn run() -> eframe::Result {
    let args: Vec<String> = std::env::args().collect();
    let arg = |k: &str| args.iter().position(|a| a == k).and_then(|i| args.get(i + 1)).cloned();
    let Some(desc) = arg("--pont") else {
        eprintln!("usage : aryadne --pont <description.json> [--essai \"commandes\"]");
        return Ok(());
    };
    let src = match charger(Path::new(&desc)) {
        Ok(s) => s,
        Err(e) => {
            dire(json!({"pont": "erreur", "erreur": e}));
            eprintln!("pont : {e}");
            return Ok(());
        }
    };
    dire(json!({"pont": "pret", "sommets": src.mesh.pos.len(), "triangles": src.mesh.triangles, "lecture_ms": src.lecture_ms.round(), "construction_ms": src.construction_ms.round(), "memoire": src.mesh.octets()}));
    if let Some(cmds) = arg("--essai") {
        essai(src, &cmds);
        return Ok(());
    }
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title(format!("Aryadne : {}", if src.nom.is_empty() { crate::i18n::t("sculpture") } else { src.nom.clone() }))
            .with_app_id("aryadne-pont")
            .with_inner_size([1280.0, 820.0])
            .with_min_inner_size([640.0, 420.0])
            .with_icon(std::sync::Arc::new(crate::theme::window_icon().unwrap_or_default())),
        renderer: eframe::Renderer::Wgpu,
        ..Default::default()
    };
    let mut options = options;
    options.wgpu_options.wgpu_setup = crate::gfx::wgpu_setup();
    let mut src = Some(src);
    eframe::run_native(
        "aryadne-pont",
        options,
        Box::new(move |cc| {
            crate::theme::install_fonts(&cc.egui_ctx, &crate::theme::Fonts::default());
            crate::theme::apply(&cc.egui_ctx, true);
            Ok(Box::new(PontApp::new(src.take().unwrap())))
        }),
    )
}

/// Joue des commandes sans fenêtre, séparées par des points-virgules :
/// `<pinceau> x y z rayon force` (dessiner, argile, gonfler, lisser, aplatir, pincer, masque),
/// `saisir x y z rayon dx dy dz`, `sym 0|1`, `annuler`, `retablir`, `renvoyer`.
pub fn essai(mut src: Source, cmds: &str) {
    let mut hist = Historique::default();
    let mut n = 0u32;
    let mut sym = false;
    for c in cmds.split(';').map(str::trim).filter(|c| !c.is_empty()) {
        let mots: Vec<&str> = c.split_whitespace().collect();
        let nb = |i: usize| mots.get(i).and_then(|x| x.parse::<f32>().ok()).unwrap_or(0.0);
        let t = Instant::now();
        let mut info = json!({});
        match mots[0] {
            "sym" => sym = nb(1) != 0.0,
            "annuler" => {
                hist.annuler(&mut src.mesh);
            }
            "retablir" => {
                hist.retablir(&mut src.mesh);
            }
            "renvoyer" => {
                if let Err(e) = renvoyer(&src.mesh, &src.retour, &mut n) {
                    dire(json!({"pont": "erreur", "erreur": e}));
                }
                continue;
            }
            "saisir" => {
                let reg = Reglage { pinceau: Pinceau::Brosse(Brush::Grab), rayon: nb(4), force: 1.0, inverse: false, sym_x: sym };
                let mut tr = Trait::default();
                let b = src.mesh.saisir(&mut tr, [nb(1), nb(2), nb(3)], [nb(5), nb(6), nb(7)], &reg);
                info = json!({"blocs": b.len()});
                if let Some(e) = src.mesh.finir(tr) {
                    hist.pousser(e);
                }
            }
            nom => {
                let Some(p) = pinceau_de(nom) else {
                    dire(json!({"pont": "erreur", "erreur": format!("commande inconnue : {nom}")}));
                    continue;
                };
                let reg = Reglage { pinceau: p, rayon: nb(4), force: nb(5), inverse: false, sym_x: sym };
                let mut tr = Trait::default();
                let b = src.mesh.toucher(&mut tr, [nb(1), nb(2), nb(3)], &reg);
                info = json!({"blocs": b.len()});
                if let Some(e) = src.mesh.finir(tr) {
                    hist.pousser(e);
                }
            }
        }
        dire(json!({"pont": "essai", "commande": c, "ms": (t.elapsed().as_secs_f64() * 1e4).round() / 10.0, "info": info}));
    }
    dire(json!({"pont": "ferme", "renvois": n}));
}

fn pinceau_de(nom: &str) -> Option<Pinceau> {
    Some(match nom {
        "dessiner" => Pinceau::Brosse(Brush::Draw),
        "argile" => Pinceau::Brosse(Brush::Clay),
        "gonfler" => Pinceau::Brosse(Brush::Inflate),
        "lisser" => Pinceau::Brosse(Brush::Smooth),
        "aplatir" => Pinceau::Brosse(Brush::Flatten),
        "pincer" => Pinceau::Brosse(Brush::Pinch),
        "masque" => Pinceau::Masque,
        _ => return None,
    })
}

// ---------- caméra ----------

type M4 = [[f32; 4]; 4];

fn mul(a: &M4, b: &M4) -> M4 {
    let mut r = [[0.0; 4]; 4];
    for c in 0..4 {
        for row in 0..4 {
            r[c][row] = (0..4).map(|k| a[k][row] * b[c][k]).sum();
        }
    }
    r
}
fn vsub(a: V3, b: V3) -> V3 {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}
fn vadd(a: V3, b: V3) -> V3 {
    [a[0] + b[0], a[1] + b[1], a[2] + b[2]]
}
fn vmul(a: V3, s: f32) -> V3 {
    a.map(|x| x * s)
}
fn vdot(a: V3, b: V3) -> f32 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}
fn vcross(a: V3, b: V3) -> V3 {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}
fn vnorm(a: V3) -> V3 {
    let l = vdot(a, a).sqrt().max(1e-30);
    vmul(a, 1.0 / l)
}

/// Caméra qui tourne autour d'un point, Z en haut (comme Blender)
#[derive(Clone, Copy, PartialEq)]
struct Cam {
    cible: V3,
    lacet: f32,
    tangage: f32,
    dist: f32,
    fov: f32,
}

impl Cam {
    fn cadrer(b: &Boite) -> Cam {
        let c = b.centre();
        let r = vdot(vsub(b.max, b.min), vsub(b.max, b.min)).sqrt().max(1e-6) * 0.5;
        Cam { cible: c, lacet: -std::f32::consts::FRAC_PI_2, tangage: 0.15, dist: r / (0.4f32).tan() * 1.15, fov: 0.8 }
    }
    fn avant(&self) -> V3 {
        // De l'œil vers la cible
        let (cp, sp) = (self.tangage.cos(), self.tangage.sin());
        vmul([cp * self.lacet.cos(), cp * self.lacet.sin(), sp], -1.0)
    }
    fn oeil(&self) -> V3 {
        vsub(self.cible, vmul(self.avant(), self.dist))
    }
    fn base(&self) -> (V3, V3, V3) {
        let f = self.avant();
        let s = vnorm(vcross(f, [0.0, 0.0, 1.0]));
        let u = vcross(s, f);
        (s, u, f)
    }
    fn vue(&self) -> M4 {
        let (s, u, f) = self.base();
        let e = self.oeil();
        [[s[0], u[0], -f[0], 0.0], [s[1], u[1], -f[1], 0.0], [s[2], u[2], -f[2], 0.0], [-vdot(s, e), -vdot(u, e), vdot(f, e), 1.0]]
    }
    fn proj(&self, aspect: f32, rayon_scene: f32) -> M4 {
        let near = (self.dist - rayon_scene * 1.5).max(self.dist * 0.002);
        let far = self.dist + rayon_scene * 2.0;
        let f = 1.0 / (self.fov * 0.5).tan();
        [[f / aspect, 0.0, 0.0, 0.0], [0.0, f, 0.0, 0.0], [0.0, 0.0, far / (near - far), -1.0], [0.0, 0.0, near * far / (near - far), 0.0]]
    }
    /// Rayon sous le point (x, y) de l'image, en fractions (0..1, y vers le bas)
    fn rayon(&self, x: f32, y: f32, aspect: f32) -> (V3, V3) {
        let (s, u, f) = self.base();
        let t = (self.fov * 0.5).tan();
        let d = vadd(f, vadd(vmul(s, (x * 2.0 - 1.0) * t * aspect), vmul(u, (1.0 - y * 2.0) * t)));
        (self.oeil(), vnorm(d))
    }
    /// Taille d'un pixel à la profondeur du point p (image de `h` pixels de haut)
    fn pixel(&self, p: V3, h: f32) -> f32 {
        let prof = vdot(vsub(p, self.oeil()), self.avant()).max(1e-6);
        2.0 * prof * (self.fov * 0.5).tan() / h.max(1.0)
    }
}

// ---------- carte graphique ----------

/// Un sommet pour la carte : position, normale en octaèdre, masque
const STRIDE: u64 = 20;
const PAGE: u64 = 64 << 20;

const SHADER: &str = r#"
struct U { vp: mat4x4<f32>, view: mat4x4<f32>, base: vec4<f32>, fond_haut: vec4<f32>, fond_bas: vec4<f32> };
@group(0) @binding(0) var<uniform> u: U;
struct VO { @builtin(position) p: vec4<f32>, @location(0) n: vec3<f32>, @location(1) m: f32, @location(2) vp: vec3<f32> };
fn deoct(e: vec2<f32>) -> vec3<f32> {
    var n = vec3<f32>(e.x, e.y, 1.0 - abs(e.x) - abs(e.y));
    let t = max(-n.z, 0.0);
    n.x = n.x + select(t, -t, n.x >= 0.0);
    n.y = n.y + select(t, -t, n.y >= 0.0);
    return normalize(n);
}
@vertex fn vs(@location(0) p: vec3<f32>, @location(1) e: vec2<f32>, @location(2) m: vec4<f32>) -> VO {
    var o: VO;
    o.p = u.vp * vec4<f32>(p, 1.0);
    o.n = (u.view * vec4<f32>(deoct(e), 0.0)).xyz;
    o.m = m.x;
    o.vp = (u.view * vec4<f32>(p, 1.0)).xyz;
    return o;
}
@fragment fn fs(i: VO, @builtin(front_facing) ff: bool) -> @location(0) vec4<f32> {
    var n = normalize(i.n);
    if (!ff) { n = -n; }
    let v = normalize(-i.vp);
    let l1 = normalize(vec3<f32>(-0.45, 0.6, 0.65));
    let l2 = normalize(vec3<f32>(0.7, -0.25, 0.35));
    let d = max(dot(n, l1), 0.0) * 0.78 + max(dot(n, l2), 0.0) * 0.22 + 0.16 + 0.06 * n.y;
    let h = normalize(l1 + v);
    let s = pow(max(dot(n, h), 0.0), 28.0) * 0.10;
    let rim = pow(1.0 - max(dot(n, v), 0.0), 3.0) * 0.12;
    var c = u.base.rgb * d + vec3<f32>(s + rim);
    c = mix(c, c * vec3<f32>(0.22, 0.26, 0.34), i.m * 0.85);
    return vec4<f32>(pow(max(c, vec3<f32>(0.0)), vec3<f32>(1.0 / 2.2)), 1.0);
}
struct FO { @builtin(position) p: vec4<f32>, @location(0) y: f32 };
@vertex fn vs_fond(@builtin(vertex_index) k: u32) -> FO {
    let x = f32((k << 1u) & 2u) * 2.0 - 1.0;
    let y = f32(k & 2u) * 2.0 - 1.0;
    var o: FO;
    o.p = vec4<f32>(x, y, 1.0, 1.0);
    o.y = y * 0.5 + 0.5;
    return o;
}
@fragment fn fs_fond(i: FO) -> @location(0) vec4<f32> {
    return mix(u.fond_bas, u.fond_haut, i.y);
}
"#;

struct Page {
    vbuf: wgpu::Buffer,
    ibuf: wgpu::Buffer,
}

#[derive(Clone, Copy)]
struct BlocGpu {
    page: u32,
    voff: u64,
    vlen: u64,
    ioff: u64,
    nidx: u32,
}

struct Gpu {
    pipe: wgpu::RenderPipeline,
    fond: wgpu::RenderPipeline,
    ubuf: wgpu::Buffer,
    group: wgpu::BindGroup,
    pages: Vec<Page>,
    blocs: Vec<BlocGpu>,
    cible: Option<(wgpu::Texture, wgpu::TextureView, wgpu::Texture, wgpu::TextureView, [u32; 2])>,
    tex: Option<egui::TextureId>,
}

const COULEUR: wgpu::TextureFormat = wgpu::TextureFormat::Rgba8Unorm;
const PROF: wgpu::TextureFormat = wgpu::TextureFormat::Depth32Float;

fn sommets_du_bloc(mesh: &Maillage, b: usize, out: &mut Vec<u8>) {
    let bl = &mesh.blocs[b];
    out.clear();
    out.reserve(bl.sommets.len() * STRIDE as usize);
    for &v in &bl.sommets {
        let p = mesh.pos[v as usize];
        for x in p {
            out.extend_from_slice(&x.to_le_bytes());
        }
        let n = mesh.nrm[v as usize];
        out.extend_from_slice(&n[0].to_le_bytes());
        out.extend_from_slice(&n[1].to_le_bytes());
        let m = mesh.masque.get(v as usize).copied().unwrap_or(0);
        out.extend_from_slice(&[m, 0, 0, 0]);
    }
}

impl Gpu {
    fn new(rs: &egui_wgpu::RenderState, mesh: &Maillage) -> Gpu {
        let d = &rs.device;
        let module = d.create_shader_module(wgpu::ShaderModuleDescriptor { label: Some("pont"), source: wgpu::ShaderSource::Wgsl(SHADER.into()) });
        let layout = d.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("pont"),
            entries: &[wgpu::BindGroupLayoutEntry { binding: 0, visibility: wgpu::ShaderStages::VERTEX_FRAGMENT, ty: wgpu::BindingType::Buffer { ty: wgpu::BufferBindingType::Uniform, has_dynamic_offset: false, min_binding_size: None }, count: None }],
        });
        let pl = d.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor { label: Some("pont"), bind_group_layouts: &[Some(&layout)], immediate_size: 0 });
        let attrs = wgpu::vertex_attr_array![0 => Float32x3, 1 => Snorm16x2, 2 => Unorm8x4];
        let target = [Some(wgpu::ColorTargetState { format: COULEUR, blend: None, write_mask: wgpu::ColorWrites::ALL })];
        let pipe = d.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("pont-maillage"),
            layout: Some(&pl),
            vertex: wgpu::VertexState { module: &module, entry_point: Some("vs"), buffers: &[Some(wgpu::VertexBufferLayout { array_stride: STRIDE, step_mode: wgpu::VertexStepMode::Vertex, attributes: &attrs })], compilation_options: Default::default() },
            primitive: wgpu::PrimitiveState { topology: wgpu::PrimitiveTopology::TriangleList, cull_mode: None, ..Default::default() },
            depth_stencil: Some(wgpu::DepthStencilState { format: PROF, depth_write_enabled: Some(true), depth_compare: Some(wgpu::CompareFunction::Less), stencil: Default::default(), bias: Default::default() }),
            multisample: Default::default(),
            fragment: Some(wgpu::FragmentState { module: &module, entry_point: Some("fs"), targets: &target, compilation_options: Default::default() }),
            multiview_mask: None,
            cache: None,
        });
        // Le fond : efface couleur et profondeur, aussi dans un seul rectangle (découpe)
        let fond = d.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("pont-fond"),
            layout: Some(&pl),
            vertex: wgpu::VertexState { module: &module, entry_point: Some("vs_fond"), buffers: &[], compilation_options: Default::default() },
            primitive: Default::default(),
            depth_stencil: Some(wgpu::DepthStencilState { format: PROF, depth_write_enabled: Some(true), depth_compare: Some(wgpu::CompareFunction::Always), stencil: Default::default(), bias: Default::default() }),
            multisample: Default::default(),
            fragment: Some(wgpu::FragmentState { module: &module, entry_point: Some("fs_fond"), targets: &target, compilation_options: Default::default() }),
            multiview_mask: None,
            cache: None,
        });
        let ubuf = d.create_buffer(&wgpu::BufferDescriptor { label: Some("pont-reglages"), size: 256, usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST, mapped_at_creation: false });
        let group = d.create_bind_group(&wgpu::BindGroupDescriptor { label: None, layout: &layout, entries: &[wgpu::BindGroupEntry { binding: 0, resource: ubuf.as_entire_binding() }] });
        // Pages : les blocs à la suite, sommets et indices, jusqu'à PAGE octets de sommets
        let max = d.limits().max_buffer_size.min(PAGE * 4);
        let mut plan: Vec<(u64, u64)> = vec![];
        let mut blocs = Vec::with_capacity(mesh.blocs.len());
        let (mut vo, mut io) = (0u64, 0u64);
        for b in &mesh.blocs {
            let vl = b.sommets.len() as u64 * STRIDE;
            let il = ((b.tris.len() as u64 * 6) + 3) & !3;
            if vo + vl > PAGE.min(max) || io + il > max {
                plan.push((vo, io));
                vo = 0;
                io = 0;
            }
            blocs.push(BlocGpu { page: plan.len() as u32, voff: vo, vlen: vl, ioff: io, nidx: b.tris.len() as u32 * 3 });
            vo += vl;
            io += il;
        }
        plan.push((vo, io));
        let pages: Vec<Page> = plan
            .iter()
            .map(|&(v, i)| Page {
                vbuf: d.create_buffer(&wgpu::BufferDescriptor { label: Some("pont-sommets"), size: v.max(16), usage: wgpu::BufferUsages::VERTEX | wgpu::BufferUsages::COPY_DST, mapped_at_creation: false }),
                ibuf: d.create_buffer(&wgpu::BufferDescriptor { label: Some("pont-indices"), size: i.max(16), usage: wgpu::BufferUsages::INDEX | wgpu::BufferUsages::COPY_DST, mapped_at_creation: false }),
            })
            .collect();
        let g = Gpu { pipe, fond, ubuf, group, pages, blocs, cible: None, tex: None };
        // Indices une fois pour toutes ; sommets de tous les blocs
        let mut ib: Vec<u8> = vec![];
        for (k, b) in mesh.blocs.iter().enumerate() {
            ib.clear();
            for t in &b.tris {
                for i in t {
                    ib.extend_from_slice(&i.to_le_bytes());
                }
            }
            while ib.len() % 4 != 0 {
                ib.push(0);
            }
            let bg = g.blocs[k];
            rs.queue.write_buffer(&g.pages[bg.page as usize].ibuf, bg.ioff, &ib);
        }
        let tous: Vec<u32> = (0..mesh.blocs.len() as u32).collect();
        g.envoyer(rs, mesh, &tous);
        g
    }

    /// Renvoie les sommets des blocs donnés
    fn envoyer(&self, rs: &egui_wgpu::RenderState, mesh: &Maillage, blocs: &[u32]) -> usize {
        use rayon::prelude::*;
        let donnees: Vec<(u32, Vec<u8>)> = blocs
            .par_iter()
            .map(|&b| {
                let mut v = vec![];
                sommets_du_bloc(mesh, b as usize, &mut v);
                (b, v)
            })
            .collect();
        let mut n = 0;
        for (b, v) in donnees {
            let bg = self.blocs[b as usize];
            rs.queue.write_buffer(&self.pages[bg.page as usize].vbuf, bg.voff, &v);
            n += v.len();
        }
        n
    }

    fn cible(&mut self, rs: &egui_wgpu::RenderState, taille: [u32; 2]) -> bool {
        if self.cible.as_ref().is_some_and(|c| c.4 == taille) {
            return false;
        }
        let d = &rs.device;
        let ext = wgpu::Extent3d { width: taille[0], height: taille[1], depth_or_array_layers: 1 };
        let mk = |label, format, usage| d.create_texture(&wgpu::TextureDescriptor { label: Some(label), size: ext, mip_level_count: 1, sample_count: 1, dimension: wgpu::TextureDimension::D2, format, usage, view_formats: &[] });
        let c = mk("pont-image", COULEUR, wgpu::TextureUsages::RENDER_ATTACHMENT | wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_SRC);
        let z = mk("pont-profondeur", PROF, wgpu::TextureUsages::RENDER_ATTACHMENT);
        let cv = c.create_view(&Default::default());
        let zv = z.create_view(&Default::default());
        let mut r = rs.renderer.write();
        match self.tex {
            Some(id) => r.update_egui_texture_from_wgpu_texture(d, &cv, wgpu::FilterMode::Linear, id),
            None => self.tex = Some(r.register_native_texture(d, &cv, wgpu::FilterMode::Linear)),
        }
        self.cible = Some((c, cv, z, zv, taille));
        true
    }

    /// Dessine les blocs choisis ; `decoupe` : seul ce rectangle (en pixels) est effacé et redessiné
    fn dessiner(&self, rs: &egui_wgpu::RenderState, u: &[u8], blocs: &[u32], decoupe: Option<[u32; 4]>) {
        let Some((_, cv, _, zv, _)) = &self.cible else { return };
        rs.queue.write_buffer(&self.ubuf, 0, u);
        let mut enc = rs.device.create_command_encoder(&Default::default());
        {
            let load = if decoupe.is_some() { wgpu::LoadOp::Load } else { wgpu::LoadOp::Clear(wgpu::Color::BLACK) };
            let zload = if decoupe.is_some() { wgpu::LoadOp::Load } else { wgpu::LoadOp::Clear(1.0) };
            let mut pass = enc.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("pont"),
                color_attachments: &[Some(wgpu::RenderPassColorAttachment { view: cv, resolve_target: None, depth_slice: None, ops: wgpu::Operations { load, store: wgpu::StoreOp::Store } })],
                depth_stencil_attachment: Some(wgpu::RenderPassDepthStencilAttachment { view: zv, depth_ops: Some(wgpu::Operations { load: zload, store: wgpu::StoreOp::Store }), stencil_ops: None }),
                timestamp_writes: None,
                occlusion_query_set: None,
                multiview_mask: None,
            });
            if let Some([x, y, w, h]) = decoupe {
                pass.set_scissor_rect(x, y, w, h);
            }
            pass.set_bind_group(0, &self.group, &[]);
            pass.set_pipeline(&self.fond);
            pass.draw(0..3, 0..1);
            pass.set_pipeline(&self.pipe);
            for &b in blocs {
                let bg = self.blocs[b as usize];
                let p = &self.pages[bg.page as usize];
                pass.set_vertex_buffer(0, p.vbuf.slice(bg.voff..bg.voff + bg.vlen));
                pass.set_index_buffer(p.ibuf.slice(bg.ioff..bg.ioff + ((bg.nidx as u64 * 2 + 3) & !3)), wgpu::IndexFormat::Uint16);
                pass.draw_indexed(0..bg.nidx, 0, 0..1);
            }
        }
        rs.queue.submit([enc.finish()]);
    }
}

/// Rectangle d'une boîte à l'écran (pixels, origine en haut à gauche), ou None si elle sort de la
/// vue ; Some(None) si elle passe derrière l'œil (tout l'écran)
fn rect_ecran(vp: &M4, b: &Boite, w: f32, h: f32) -> Option<Option<[f32; 4]>> {
    let mut r = [f32::INFINITY, f32::INFINITY, f32::NEG_INFINITY, f32::NEG_INFINITY];
    let mut dehors = [true; 6];
    let mut derriere = false;
    for k in 0..8 {
        let p = [if k & 1 == 0 { b.min[0] } else { b.max[0] }, if k & 2 == 0 { b.min[1] } else { b.max[1] }, if k & 4 == 0 { b.min[2] } else { b.max[2] }];
        let c: [f32; 4] = std::array::from_fn(|row| vp[0][row] * p[0] + vp[1][row] * p[1] + vp[2][row] * p[2] + vp[3][row]);
        let tests = [c[0] < -c[3], c[0] > c[3], c[1] < -c[3], c[1] > c[3], c[2] < 0.0, c[2] > c[3]];
        for i in 0..6 {
            dehors[i] &= tests[i];
        }
        if c[3] <= 1e-6 {
            derriere = true;
            continue;
        }
        let x = (c[0] / c[3] * 0.5 + 0.5) * w;
        let y = (0.5 - c[1] / c[3] * 0.5) * h;
        r = [r[0].min(x), r[1].min(y), r[2].max(x), r[3].max(y)];
    }
    if dehors.iter().any(|&d| d) {
        return None;
    }
    Some(if derriere { None } else { Some(r) })
}

// ---------- la fenêtre ----------

struct TraitUi {
    t: Trait,
    /// Dernière touche à l'écran (pixels de l'image)
    dernier: Pos2,
    /// Saisir : point de départ sur la surface, souris au départ, taille d'un pixel là
    saisie: Option<(V3, Pos2, f32)>,
    rayon: f32,
    /// Saisir : zone de l'écran touchée depuis le début du trait
    cumul: Option<[f32; 4]>,
}

struct PontApp {
    mesh: Maillage,
    nom: String,
    retour: PathBuf,
    hist: Historique,
    renvois: u32,
    /// Positions changées depuis le dernier renvoi
    modifie: bool,
    cam: Cam,
    rayon_scene: f32,
    pinceau: Pinceau,
    rayon_px: f32,
    force: f32,
    sym: bool,
    trait_: Option<TraitUi>,
    gpu: Option<Gpu>,
    erreur: Option<String>,
    /// Blocs à renvoyer à la carte, et zone de l'écran à redessiner
    sales: Vec<u32>,
    decoupe: Option<[f32; 4]>,
    tout: bool,
    dernier_dessin: Option<(Cam, [u32; 2])>,
    mesures: Mesures,
    message: Option<(String, Instant)>,
    dbg: bool,
}

#[derive(Default)]
struct Mesures {
    touche_ms: f64,
    envoi_ms: f64,
    image_ms: f64,
    image_partielle_ms: f64,
    blocs_dessines: usize,
    octets_envoyes: usize,
}

impl PontApp {
    fn new(src: Source) -> PontApp {
        let b = src.mesh.boite();
        let rayon_scene = (vdot(vsub(b.max, b.min), vsub(b.max, b.min)).sqrt() * 0.5).max(1e-6);
        PontApp {
            cam: Cam::cadrer(&b),
            rayon_scene,
            mesh: src.mesh,
            nom: src.nom,
            retour: src.retour,
            hist: Historique::default(),
            renvois: 0,
            modifie: false,
            pinceau: Pinceau::Brosse(Brush::Draw),
            rayon_px: 50.0,
            force: 0.5,
            sym: true,
            trait_: None,
            gpu: None,
            erreur: None,
            sales: vec![],
            decoupe: None,
            tout: true,
            dernier_dessin: None,
            mesures: Mesures::default(),
            message: None,
            dbg: std::env::var_os("ARY_DBG").is_some(),
        }
    }

    fn noter(&mut self, sales: Vec<u32>, avant: &[Boite]) {
        // Zone de l'écran : boîtes des blocs après la touche, et la zone d'avant
        if let Some((cam, t)) = self.dernier_dessin {
            let vp = mul(&cam.proj(t[0] as f32 / t[1] as f32, self.rayon_scene), &cam.vue());
            let boites: Vec<Boite> = sales.iter().map(|&b| self.mesh.blocs[b as usize].boite).chain(avant.iter().copied()).collect();
            {
                for bx in boites {
                    match rect_ecran(&vp, &bx, t[0] as f32, t[1] as f32) {
                        None => {}
                        Some(None) => self.tout = true,
                        Some(Some(r)) => {
                            self.decoupe = Some(match self.decoupe {
                                None => r,
                                Some(d) => [d[0].min(r[0]), d[1].min(r[1]), d[2].max(r[2]), d[3].max(r[3])],
                            })
                        }
                    }
                }
            }
        } else {
            self.tout = true;
        }
        self.sales.extend(sales);
        self.modifie = true;
    }

    fn renvoyer(&mut self) {
        match renvoyer(&self.mesh, &self.retour, &mut self.renvois) {
            Ok(ms) => {
                self.modifie = false;
                self.message = Some((format!("{} ({ms:.0} ms)", crate::i18n::t("renvoyé à Blender")), Instant::now()));
            }
            Err(e) => self.erreur = Some(e),
        }
    }

    fn annuler(&mut self, retablir: bool) {
        let s = if retablir { self.hist.retablir(&mut self.mesh) } else { self.hist.annuler(&mut self.mesh) };
        if let Some(s) = s {
            self.tout = true;
            self.sales.extend(s);
            self.modifie = true;
        }
    }

    /// Une touche du pinceau au point (x, y) de l'image (pixels)
    fn touche(&mut self, at: Pos2, taille: Vec2, inverse: bool, lisser: bool) -> bool {
        let aspect = taille.x / taille.y.max(1.0);
        let (o, d) = self.cam.rayon(at.x / taille.x, at.y / taille.y, aspect);
        let Some((_, p)) = self.mesh.lancer(o, d) else { return false };
        let rayon = self.rayon_px * self.cam.pixel(p, taille.y);
        let pinceau = if lisser { Pinceau::Brosse(Brush::Smooth) } else { self.pinceau };
        let reg = Reglage { pinceau, rayon, force: self.force, inverse, sym_x: self.sym };
        let Some(tu) = self.trait_.as_mut() else { return false };
        tu.rayon = rayon;
        let t0 = Instant::now();
        let s = self.mesh.toucher(&mut tu.t, p, &reg);
        self.mesures.touche_ms = t0.elapsed().as_secs_f64() * 1000.0;
        // Les anciennes positions sont dans la sphère du pinceau (et son reflet)
        let sphere = |c: V3| Boite { min: c.map(|x| x - rayon), max: c.map(|x| x + rayon) };
        self.noter(s, &[sphere(p), sphere([-p[0], p[1], p[2]])]);
        true
    }

    fn saisir(&mut self, at: Pos2) {
        let Some(tu) = self.trait_.as_mut() else { return };
        let Some((p0, m0, px)) = tu.saisie else { return };
        let (s, u, _) = self.cam.base();
        let dx = (at.x - m0.x) * px;
        let dy = (at.y - m0.y) * px;
        let delta = vadd(vmul(s, dx), vmul(u, -dy));
        let reg = Reglage { pinceau: Pinceau::Brosse(Brush::Grab), rayon: tu.rayon, force: self.force.max(0.6), inverse: false, sym_x: self.sym };
        let t0 = Instant::now();
        let sales = self.mesh.saisir(&mut tu.t, p0, delta, &reg);
        self.mesures.touche_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let r = tu.rayon;
        let sphere = |c: V3| Boite { min: c.map(|x| x - r), max: c.map(|x| x + r) };
        self.noter(sales, &[sphere(p0), sphere([-p0[0], p0[1], p0[2]])]);
        // L'image précédente montrait les sommets ailleurs : tout ce que le trait a touché est redessiné
        if let (Some(tu), Some(d)) = (self.trait_.as_mut(), self.decoupe) {
            let c = tu.cumul.get_or_insert(d);
            *c = [c[0].min(d[0]), c[1].min(d[1]), c[2].max(d[2]), c[3].max(d[3])];
            self.decoupe = Some(*c);
        }
    }

    fn vue_3d(&mut self, ui: &mut egui::Ui, frame: &eframe::Frame) {
        let rect = ui.available_rect_before_wrap();
        let resp = ui.allocate_rect(rect, egui::Sense::click_and_drag());
        let ppp = ui.ctx().pixels_per_point();
        let taille = [(rect.width() * ppp).round().max(1.0) as u32, (rect.height() * ppp).round().max(1.0) as u32];
        let tv = vec2(taille[0] as f32, taille[1] as f32);
        let vers_image = |p: Pos2| pos2((p.x - rect.left()) * ppp, (p.y - rect.top()) * ppp);
        let (mods, molette, primaire) = ui.input(|i| (i.modifiers, i.smooth_scroll_delta.y, i.pointer.primary_down()));
        let souris = ui.input(|i| i.pointer.hover_pos());
        // Le pinceau : un trait commence sur la surface ; ailleurs, le glisser tourne la vue
        if resp.drag_started_by(egui::PointerButton::Primary) && !mods.alt {
            if let Some(m) = ui.input(|i| i.pointer.press_origin()) {
                let at = vers_image(m);
                let (o, d) = self.cam.rayon(at.x / tv.x, at.y / tv.y, tv.x / tv.y);
                if let Some((_, p)) = self.mesh.lancer(o, d) {
                    let px = self.cam.pixel(p, tv.y);
                    let saisie = (self.pinceau == Pinceau::Brosse(Brush::Grab) && !mods.shift).then_some((p, at, px));
                    self.trait_ = Some(TraitUi { t: Trait::default(), dernier: at, saisie, rayon: self.rayon_px * px, cumul: None });
                    if saisie.is_none() {
                        self.touche(at, tv, mods.command, mods.shift);
                    }
                }
            }
        }
        // Caméra : bouton du milieu ou droit pour tourner, Maj pour glisser, molette pour approcher
        // Le bouton gauche tourne aussi la vue quand le trait n'a pas commencé sur la surface
        let tourner = resp.dragged_by(egui::PointerButton::Middle) || resp.dragged_by(egui::PointerButton::Secondary) || (resp.dragged_by(egui::PointerButton::Primary) && self.trait_.is_none());
        if tourner {
            let dl = resp.drag_delta();
            if mods.shift {
                let (s, u, _) = self.cam.base();
                let px = self.cam.pixel(self.cam.cible, rect.height());
                self.cam.cible = vadd(self.cam.cible, vadd(vmul(s, -dl.x * px), vmul(u, dl.y * px)));
            } else {
                self.cam.lacet -= dl.x * 0.008;
                self.cam.tangage = (self.cam.tangage + dl.y * 0.008).clamp(-1.55, 1.55);
            }
        }
        if resp.hovered() && molette != 0.0 {
            self.cam.dist *= (-molette * 0.0015).exp();
        }
        if self.trait_.is_some() && primaire {
            if let Some(m) = souris {
                let at = vers_image(m);
                if self.trait_.as_ref().unwrap().saisie.is_some() {
                    if at != self.trait_.as_ref().unwrap().dernier {
                        self.saisir(at);
                        self.trait_.as_mut().unwrap().dernier = at;
                    }
                } else {
                    // Touches espacées le long du chemin de la souris
                    let pas = (self.rayon_px * ppp * 0.2).max(2.0);
                    let mut de = self.trait_.as_ref().unwrap().dernier;
                    let l = (at - de).length();
                    if l >= pas {
                        let n = (l / pas).floor() as usize;
                        let dir = (at - de) / l;
                        for _ in 0..n.min(64) {
                            de += dir * pas;
                            self.touche(de, tv, mods.command, mods.shift);
                        }
                        self.trait_.as_mut().unwrap().dernier = de;
                    }
                }
            }
        }
        if self.trait_.is_some() && !primaire {
            let tu = self.trait_.take().unwrap();
            if let Some(e) = self.mesh.finir(tu.t) {
                self.hist.pousser(e);
            }
        }
        // Dessin sur la carte
        let Some(rs) = frame.wgpu_render_state() else {
            ui.painter().text(rect.center(), egui::Align2::CENTER_CENTER, crate::i18n::t("la sculpture demande l'affichage sur carte (wgpu)"), egui::FontId::proportional(14.0), crate::theme::pal().muted);
            return;
        };
        if self.gpu.is_none() {
            let t = Instant::now();
            self.gpu = Some(Gpu::new(rs, &self.mesh));
            if self.dbg {
                eprintln!("pont : envoi initial à la carte {:.0} ms", t.elapsed().as_secs_f64() * 1000.0);
            }
        }
        let gpu = self.gpu.as_mut().unwrap();
        if gpu.cible(rs, taille) {
            self.tout = true;
        }
        if self.dernier_dessin.is_none_or(|(c, t)| c != self.cam || t != taille) {
            self.tout = true;
        }
        if !self.sales.is_empty() {
            self.sales.sort_unstable();
            self.sales.dedup();
            let t = Instant::now();
            self.mesures.octets_envoyes = gpu.envoyer(rs, &self.mesh, &self.sales);
            self.mesures.envoi_ms = t.elapsed().as_secs_f64() * 1000.0;
            self.sales.clear();
        }
        if self.tout || self.decoupe.is_some() {
            let vp = mul(&self.cam.proj(tv.x / tv.y, self.rayon_scene), &self.cam.vue());
            let decoupe = if self.tout {
                None
            } else {
                self.decoupe.map(|d| {
                    let x0 = (d[0] - 2.0).floor().clamp(0.0, tv.x) as u32;
                    let y0 = (d[1] - 2.0).floor().clamp(0.0, tv.y) as u32;
                    let x1 = (d[2] + 2.0).ceil().clamp(0.0, tv.x) as u32;
                    let y1 = (d[3] + 2.0).ceil().clamp(0.0, tv.y) as u32;
                    [x0, y0, x1.saturating_sub(x0).max(1), y1.saturating_sub(y0).max(1)]
                })
            };
            // Blocs visibles (et, pour une découpe, ceux qui la touchent), sans ceux qui sont de dos
            let oeil = self.cam.oeil();
            let blocs: Vec<u32> = (0..self.mesh.blocs.len() as u32)
                .filter(|&b| !self.mesh.bloc_de_dos(b as usize, oeil))
                .filter(|&b| match rect_ecran(&vp, &self.mesh.blocs[b as usize].boite, tv.x, tv.y) {
                    None => false,
                    Some(None) => true,
                    Some(Some(r)) => match decoupe {
                        None => true,
                        Some([x, y, w, h]) => r[2] >= x as f32 && r[0] <= (x + w) as f32 && r[3] >= y as f32 && r[1] <= (y + h) as f32,
                    },
                })
                .collect();
            let mut u = Vec::with_capacity(256);
            for m in [vp, self.cam.vue()] {
                for c in m {
                    for x in c {
                        u.extend_from_slice(&x.to_le_bytes());
                    }
                }
            }
            let p = crate::theme::pal();
            let lin = |c: Color32| [c.r(), c.g(), c.b()].map(|x| x as f32 / 255.0);
            let haut = lin(p.bg);
            let bas = lin(crate::theme::gutter());
            for v in [[0.74, 0.70, 0.66, 1.0], [haut[0] * 1.25 + 0.03, haut[1] * 1.25 + 0.03, haut[2] * 1.25 + 0.04, 1.0], [bas[0], bas[1], bas[2], 1.0]] {
                for x in v {
                    u.extend_from_slice(&(x as f32).to_le_bytes());
                }
            }
            u.resize(256, 0);
            let t = Instant::now();
            gpu.dessiner(rs, &u, &blocs, decoupe);
            if self.dbg {
                // Mesure : on attend que la carte ait fini
                let _ = rs.device.poll(wgpu::PollType::wait_indefinitely());
                let ms = t.elapsed().as_secs_f64() * 1000.0;
                if decoupe.is_some() {
                    self.mesures.image_partielle_ms = ms;
                } else {
                    self.mesures.image_ms = ms;
                }
                eprintln!(
                    "pont : image {} {:.1} ms, {} blocs, touche {:.1} ms, envoi {:.1} ms ({} Ko)",
                    if decoupe.is_some() { "partielle" } else { "complète" },
                    ms,
                    blocs.len(),
                    self.mesures.touche_ms,
                    self.mesures.envoi_ms,
                    self.mesures.octets_envoyes / 1024
                );
            }
            self.mesures.blocs_dessines = blocs.len();
            self.tout = false;
            self.decoupe = None;
            self.dernier_dessin = Some((self.cam, taille));
        }
        if let Some(id) = gpu.tex {
            ui.painter().image(id, rect, Rect::from_min_max(pos2(0.0, 0.0), pos2(1.0, 1.0)), Color32::WHITE);
        }
        // Le cercle du pinceau
        if let Some(m) = souris.filter(|m| rect.contains(*m)) {
            let p = crate::theme::pal();
            let col = if mods.command { p.info } else if self.pinceau == Pinceau::Masque { p.warning } else { Color32::from_white_alpha(200) };
            ui.painter().circle_stroke(m, self.rayon_px, egui::Stroke::new(1.2, col));
            ui.painter().circle_filled(m, 1.5, col);
        }
    }

    fn barre_outils(&mut self, ui: &mut egui::Ui) {
        let p = crate::theme::pal();
        ui.spacing_mut().item_spacing.y = 4.0;
        let btn = |ui: &mut egui::Ui, icone: &str, on: bool, tip: String| -> bool {
            let (r, resp) = ui.allocate_exact_size(vec2(32.0, 32.0), egui::Sense::click());
            if on || resp.hovered() {
                ui.painter().rect_filled(r, 6.0, if on { p.accent } else { p.raised });
            }
            ui.painter().text(r.center(), egui::Align2::CENTER_CENTER, icone, egui::FontId::proportional(17.0), if on { p.on_accent } else { p.text });
            resp.on_hover_text(tip).clicked()
        };
        for (b, icone, nom, touche) in crate::sculpt::BRUSHES {
            let tip = format!("{}   {touche}", crate::i18n::t(nom));
            if btn(ui, icone, self.pinceau == Pinceau::Brosse(b), tip) {
                self.pinceau = Pinceau::Brosse(b);
            }
        }
        if btn(ui, crate::lucide::SPRAY_CAN, self.pinceau == Pinceau::Masque, format!("{}   M", crate::i18n::t("masque (Ctrl pour effacer)"))) {
            self.pinceau = Pinceau::Masque;
        }
        if !self.mesh.masque.is_empty() && btn(ui, crate::lucide::ERASER, false, crate::i18n::t("effacer le masque")) {
            let s = self.mesh.effacer_masque();
            self.sales.extend(s);
            self.tout = true;
        }
    }

    fn barre_haut(&mut self, ui: &mut egui::Ui) {
        let p = crate::theme::pal();
        ui.horizontal_centered(|ui| {
            ui.spacing_mut().item_spacing.x = 6.0;
            let icone = |ui: &mut egui::Ui, icone: &str, on: bool, actif: bool, tip: String| -> bool {
                let (r, resp) = ui.allocate_exact_size(vec2(28.0, 28.0), if actif { egui::Sense::click() } else { egui::Sense::hover() });
                if on || (actif && resp.hovered()) {
                    ui.painter().rect_filled(r, 6.0, if on { p.secondary } else { p.raised });
                }
                ui.painter().text(r.center(), egui::Align2::CENTER_CENTER, icone, egui::FontId::proportional(15.0), if actif { p.text } else { p.muted });
                actif && resp.on_hover_text(tip).clicked()
            };
            ui.label(egui::RichText::new(if self.nom.is_empty() { crate::i18n::t("sculpture") } else { self.nom.clone() }).family(crate::theme::bold()).color(p.text));
            ui.label(egui::RichText::new(format!("{:.1} M {}", self.mesh.triangles as f64 / 1e6, crate::i18n::t_mid("triangles"))).color(p.muted).size(11.5));
            ui.add_space(10.0);
            if icone(ui, crate::lucide::UNDO_2, false, !self.hist.annuler.is_empty() && self.trait_.is_none(), crate::i18n::t("annuler   Ctrl+Z")) {
                self.annuler(false);
            }
            if icone(ui, crate::lucide::REDO_2, false, !self.hist.retablir.is_empty() && self.trait_.is_none(), crate::i18n::t("rétablir   Ctrl+Maj+Z")) {
                self.annuler(true);
            }
            if icone(ui, crate::lucide::FLIP_HORIZONTAL_2, self.sym, true, crate::i18n::t("symétrie sur X")) {
                self.sym = !self.sym;
            }
            if icone(ui, crate::lucide::SCAN, false, true, crate::i18n::t("cadrer   F")) {
                self.cam = Cam::cadrer(&self.mesh.boite());
            }
            ui.add_space(10.0);
            ui.spacing_mut().slider_width = 110.0;
            ui.label(egui::RichText::new(crate::i18n::t("rayon")).color(p.muted).size(11.5));
            ui.add(egui::Slider::new(&mut self.rayon_px, 4.0..=400.0).logarithmic(true).show_value(false)).on_hover_text(crate::i18n::t("rayon du pinceau   [ et ]"));
            ui.label(egui::RichText::new(crate::i18n::t("force")).color(p.muted).size(11.5));
            ui.add(egui::Slider::new(&mut self.force, 0.0..=1.0).show_value(false)).on_hover_text(format!("{:.2}", self.force));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                // Renvoyer à Blender : l'action principale, en couleur
                let (r, resp) = ui.allocate_exact_size(vec2(34.0, 28.0), egui::Sense::click());
                let fill = if resp.hovered() { p.accent.gamma_multiply(1.15) } else { p.accent };
                ui.painter().rect_filled(r, 6.0, fill);
                ui.painter().text(r.center(), egui::Align2::CENTER_CENTER, crate::lucide::SEND, egui::FontId::proportional(15.0), p.on_accent);
                if self.modifie {
                    ui.painter().circle_filled(r.right_top() + vec2(-3.0, 3.0), 3.5, p.warning);
                }
                let tip = if self.modifie { crate::i18n::t("renvoyer à Blender   Ctrl+S (des changements attendent)") } else { crate::i18n::t("renvoyer à Blender   Ctrl+S") };
                if resp.on_hover_text(tip).clicked() {
                    self.renvoyer();
                }
                if let Some((m, t)) = &self.message {
                    if t.elapsed().as_secs_f32() < 4.0 {
                        ui.label(egui::RichText::new(m).color(p.muted).size(11.5));
                    }
                }
                if let Some(e) = &self.erreur {
                    ui.label(egui::RichText::new(e).color(p.warning).size(11.5));
                }
                if self.dbg {
                    let m = &self.mesures;
                    ui.label(egui::RichText::new(format!("touche {:.1} ms · image {:.0} ms · partielle {:.0} ms · {} blocs", m.touche_ms, m.image_ms, m.image_partielle_ms, m.blocs_dessines)).color(p.muted).size(10.5).family(egui::FontFamily::Monospace));
                }
            });
        });
    }

    fn raccourcis(&mut self, ctx: &egui::Context) {
        if ctx.egui_wants_keyboard_input() {
            return;
        }
        use egui::Key;
        let (cmd, shift) = ctx.input(|i| (i.modifiers.command, i.modifiers.shift));
        let k = |key: Key| ctx.input(|i| i.key_pressed(key));
        if cmd && k(Key::Z) && self.trait_.is_none() {
            self.annuler(shift);
        } else if cmd && k(Key::Y) && self.trait_.is_none() {
            self.annuler(true);
        } else if cmd && k(Key::S) {
            self.renvoyer();
        } else if !cmd {
            for (b, _, _, touche) in crate::sculpt::BRUSHES {
                if Key::from_name(touche).is_some_and(k) {
                    self.pinceau = Pinceau::Brosse(b);
                }
            }
            if k(Key::M) {
                self.pinceau = Pinceau::Masque;
            }
            if k(Key::F) {
                self.cam = Cam::cadrer(&self.mesh.boite());
            }
            if k(Key::OpenBracket) {
                self.rayon_px = (self.rayon_px / 1.15).max(4.0);
            }
            if k(Key::CloseBracket) {
                self.rayon_px = (self.rayon_px * 1.15).min(400.0);
            }
        }
    }
}

impl eframe::App for PontApp {
    fn ui(&mut self, ui: &mut egui::Ui, frame: &mut eframe::Frame) {
        let ctx = ui.ctx().clone();
        self.raccourcis(&ctx);
        let p = crate::theme::pal();
        egui::Panel::top("pont-haut").exact_size(40.0).frame(egui::Frame::new().fill(p.panel).stroke(egui::Stroke::new(1.0, p.line)).inner_margin(egui::Margin { left: 10, right: 10, top: 4, bottom: 4 })).show(ui, |ui| self.barre_haut(ui));
        egui::Panel::left("pont-outils").exact_size(46.0).resizable(false).frame(egui::Frame::new().fill(p.panel).stroke(egui::Stroke::new(1.0, p.line)).inner_margin(egui::Margin { left: 7, right: 7, top: 8, bottom: 8 })).show(ui, |ui| {
            ui.vertical_centered(|ui| self.barre_outils(ui));
        });
        egui::CentralPanel::default().frame(egui::Frame::new().fill(p.bg).inner_margin(0)).show(ui, |ui| self.vue_3d(ui, frame));
        if self.trait_.is_some() || ctx.input(|i| i.pointer.is_moving()) || self.message.as_ref().is_some_and(|m| m.1.elapsed().as_secs_f32() < 4.0) {
            ctx.request_repaint();
        }
    }

    fn on_exit(&mut self, _gl: Option<&eframe::glow::Context>) {
        dire(json!({"pont": "ferme", "renvois": self.renvois, "modifie": self.modifie}));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn faces_depuis_les_triangles() {
        // Un quadrilatère (2 triangles), un triangle, un pentagone (3 triangles)
        let d = debuts_des_faces(&[0, 0, 1, 2, 2, 2], 3, 12).unwrap();
        assert_eq!(d, vec![0, 4, 7, 12]);
        assert!(debuts_des_faces(&[0, 0, 1], 2, 9).is_err());
    }

    #[test]
    fn aller_retour_par_fichier() {
        // Un cube de Blender : 8 sommets, 6 quadrilatères, 12 triangles
        let pos: Vec<V3> = (0..8).map(|i| [(i & 1) as f32, ((i >> 1) & 1) as f32, ((i >> 2) & 1) as f32]).collect();
        let quads = [[0u32, 1, 3, 2], [4, 6, 7, 5], [0, 4, 5, 1], [2, 3, 7, 6], [0, 2, 6, 4], [1, 5, 7, 3]];
        let coins: Vec<u32> = quads.iter().flatten().copied().collect();
        let mut tc = vec![];
        let mut tf = vec![];
        for f in 0..6u32 {
            tc.extend([4 * f, 4 * f + 1, 4 * f + 2, 4 * f, 4 * f + 2, 4 * f + 3]);
            tf.extend([f, f]);
        }
        let dir = std::env::temp_dir().join(format!("aryadne-pont-essai-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut b: Vec<u8> = vec![];
        for p in &pos {
            for x in p {
                b.extend(x.to_le_bytes());
            }
        }
        let dc = b.len();
        for c in &coins {
            b.extend(c.to_le_bytes());
        }
        let dtc = b.len();
        for c in &tc {
            b.extend(c.to_le_bytes());
        }
        let dtf = b.len();
        for c in &tf {
            b.extend(c.to_le_bytes());
        }
        std::fs::write(dir.join("m.bin"), &b).unwrap();
        let retour = dir.join("retour.bin");
        let desc = json!({"donnees": dir.join("m.bin"), "retour": retour, "nom": "Cube", "sommets": 8, "coins": 24, "faces": 6, "triangles": 12, "decalage_coins": dc, "decalage_tri_coins": dtc, "decalage_tri_faces": dtf});
        std::fs::write(dir.join("m.json"), desc.to_string()).unwrap();
        let mut src = charger(&dir.join("m.json")).unwrap();
        assert_eq!(src.mesh.triangles, 12);
        // Chaque coin du cube a 3 voisins
        assert!((0..8).all(|v| src.mesh.debut_voisins[v + 1] - src.mesh.debut_voisins[v] == 3));
        src.mesh.pos[3][2] += 0.5;
        ecrire_retour(&src.mesh, &retour).unwrap();
        let lu = std::fs::read(&retour).unwrap();
        assert_eq!(lu.len(), 96);
        assert_eq!(f32::from_le_bytes(lu[3 * 12 + 8..3 * 12 + 12].try_into().unwrap()), 0.5);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn camera_et_rayon() {
        let cam = Cam::cadrer(&Boite { min: [-1.0; 3], max: [1.0; 3] });
        let (o, d) = cam.rayon(0.5, 0.5, 1.5);
        // Le rayon du centre passe par la cible
        let t = vdot(vsub(cam.cible, o), d);
        let q = vadd(o, vmul(d, t));
        assert!(vdot(vsub(q, cam.cible), vsub(q, cam.cible)) < 1e-6);
        // La cible tombe au centre de l'image
        let vp = mul(&cam.proj(1.5, 1.7), &cam.vue());
        let r = rect_ecran(&vp, &Boite { min: cam.cible, max: cam.cible }, 300.0, 200.0).unwrap().unwrap();
        assert!((r[0] - 150.0).abs() < 0.01 && (r[1] - 100.0).abs() < 0.01);
    }
}
