// Estante 3D (three.js) — carregada sob demanda pela visão "Estante 3D".
// O 3D é só visual: se o WebGL falhar, op.onFalha() devolve o app para a prateleira em CSS.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/OrbitControls.js';

const REDUZ = matchMedia('(prefers-reduced-motion: reduce)').matches;
const ROWH = 1.75, DEPTH = 1.05, PLANK = 0.09;

const hash = s => { let h = 2166136261; for (const c of s) { h ^= c.codePointAt(0); h = Math.imul(h, 16777619); } return (h >>> 0) / 4294967295; };
const escuro = () => (document.documentElement.getAttribute('data-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light')) === 'dark';

function texto(g, s, x, y, larg, tam, minimo) {
  let t = tam;
  g.font = `600 ${t}px "Segoe UI", system-ui, sans-serif`;
  while (g.measureText(s).width > larg && t > minimo) { t -= 2; g.font = `600 ${t}px "Segoe UI", system-ui, sans-serif`; }
  if (g.measureText(s).width > larg) { while (s.length > 1 && g.measureText(s + '…').width > larg) s = s.slice(0, -1); s += '…'; }
  g.fillText(s, x, y);
}
const tex = c => { const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; t.anisotropy = 4; return t; };

function texLombada(titulo, hue, larg, alt) {
  const c = document.createElement('canvas'); c.height = 512; c.width = Math.max(40, Math.round(512 * larg / alt));
  const g = c.getContext('2d');
  const gr = g.createLinearGradient(0, 0, c.width, 0);
  gr.addColorStop(0, `hsl(${hue} 38% 36%)`); gr.addColorStop(1, `hsl(${(hue + 40) % 360} 42% 22%)`);
  g.fillStyle = gr; g.fillRect(0, 0, c.width, 512);
  g.fillStyle = 'rgba(255,255,255,.22)'; g.fillRect(0, 30, c.width, 3); g.fillRect(0, 479, c.width, 3);
  g.save(); g.translate(c.width / 2, 256); g.rotate(Math.PI / 2);
  g.fillStyle = '#fff'; g.textAlign = 'center'; g.textBaseline = 'middle';
  texto(g, titulo, 0, 0, 400, Math.min(c.width * 0.46, 44), 16);
  g.restore();
  return tex(c);
}
function texCapa(titulo, autor, hue) {
  const c = document.createElement('canvas'); c.width = 320; c.height = 480;
  const g = c.getContext('2d');
  const gr = g.createLinearGradient(0, 0, 320, 480);
  gr.addColorStop(0, `hsl(${hue} 38% 38%)`); gr.addColorStop(1, `hsl(${(hue + 40) % 360} 42% 20%)`);
  g.fillStyle = gr; g.fillRect(0, 0, 320, 480);
  g.fillStyle = 'rgba(255,255,255,.2)'; g.fillRect(28, 60, 264, 3);
  g.fillStyle = '#fff'; g.textAlign = 'center'; g.textBaseline = 'middle';
  // quebra o titulo em ate 4 linhas
  const pal = titulo.split(/\s+/), linhas = []; let atual = '';
  g.font = '700 34px "Segoe UI", system-ui, sans-serif';
  for (const p of pal) { const t = atual ? atual + ' ' + p : p; if (g.measureText(t).width > 250 && atual) { linhas.push(atual); atual = p; } else atual = t; }
  if (atual) linhas.push(atual);
  linhas.slice(0, 4).forEach((l, i) => texto(g, l, 160, 150 + i * 44, 250, 34, 20));
  g.fillStyle = 'rgba(255,255,255,.75)'; texto(g, autor || '', 160, 420, 250, 22, 14);
  return tex(c);
}

export function montar(cont, livros, op) {
  const cena = cont.querySelector('#e3d-cena'), elTit = cont.querySelector('#e3d-tit'), elSub = cont.querySelector('#e3d-sub'),
    btnAbrir = cont.querySelector('#e3d-abrir'), btnFechar = cont.querySelector('#e3d-fechar'), sr = cont.querySelector('#e3d-sr');
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  } catch (e) { op.onFalha && op.onFalha(e); return null; }

  const W0 = Math.max(280, cena.clientWidth);
  const total = livros.reduce((a, l) => a + (l.paginas ? Math.min(0.9, Math.max(0.24, 0.16 + l.paginas / 520)) : 0.34) + 0.025, 0);
  const CW = W0 < 620 ? 7.2 : Math.min(12, Math.max(8.5, total * 1.15));   // largura (unidades do mundo) do móvel
  // ---- layout: livros em fileiras
  const lay = [], fileiras = [];
  let fx = -CW / 2 + 0.15, fr = 0;
  for (const l of livros) {
    const r = hash(l.titulo || '?');
    const esp = l.paginas ? Math.min(0.9, Math.max(0.24, 0.16 + l.paginas / 520)) : 0.24 + 0.2 * r;
    const alt = 1.12 + 0.34 * hash((l.titulo || '') + 'h'), prof = 0.74 + 0.16 * hash((l.titulo || '') + 'p');
    if (fx + esp > CW / 2 - 0.15) { fr++; fx = -CW / 2 + 0.15; }
    lay.push({ l, esp, alt, prof, x: fx + esp / 2, fr });
    fx += esp + 0.025;
  }
  const nFil = Math.max(2, fr + 1);
  const Hmov = nFil * ROWH + PLANK, Wmov = CW + 0.5;

  const escura = escuro();
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(26, 1, 0.1, 100);
  const alvoCam = new THREE.Vector3(0, Hmov / 2, 0);

  renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 2));
  renderer.shadowMap.enabled = true; renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  renderer.domElement.setAttribute('role', 'img');
  renderer.domElement.setAttribute('aria-label', `Estante 3D com ${livros.length} livros. Use as outras visões para navegar pelo teclado.`);
  renderer.domElement.style.display = 'block'; renderer.domElement.style.touchAction = 'pan-y';
  cena.appendChild(renderer.domElement);

  // ---- luz
  const hemi = new THREE.HemisphereLight(0xffffff, 0x8a6a48, 1); scene.add(hemi);
  const sol = new THREE.DirectionalLight(0xfff1dc, 1); sol.castShadow = true;
  sol.position.set(-4, Hmov + 3, 9); sol.target.position.copy(alvoCam); scene.add(sol, sol.target);
  sol.shadow.mapSize.set(2048, 2048); sol.shadow.bias = -0.0004; sol.shadow.normalBias = 0.03;
  const sc = sol.shadow.camera; sc.left = -Wmov / 2 - 1; sc.right = Wmov / 2 + 1; sc.top = Hmov / 2 + 2; sc.bottom = -Hmov / 2 - 2; sc.near = 1; sc.far = 40;

  // ---- móvel
  const madeira = new THREE.MeshStandardMaterial({ roughness: 0.78 }), fundo = new THREE.MeshStandardMaterial({ roughness: 0.95 });
  const caixa = (w, h, d, x, y, z, mat) => { const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat); m.position.set(x, y, z); m.castShadow = m.receiveShadow = true; scene.add(m); return m; };
  caixa(Wmov, Hmov, 0.06, 0, Hmov / 2, -DEPTH / 2 - 0.03, fundo);
  caixa(0.22, Hmov, DEPTH, -(CW / 2 + 0.11), Hmov / 2, 0, madeira);
  caixa(0.22, Hmov, DEPTH, (CW / 2 + 0.11), Hmov / 2, 0, madeira);
  for (let i = 0; i <= nFil; i++) caixa(CW + 0.44, PLANK, DEPTH, 0, i * ROWH + PLANK / 2, 0, madeira);
  function tema() {
    const e = escuro();
    madeira.color.set(e ? 0x8a5f3c : 0xc89a68); fundo.color.set(e ? 0x4a3322 : 0x9a7450);
    hemi.intensity = e ? 1.9 : 1.6; hemi.groundColor.set(e ? 0x7a5a3c : 0x9a7a55);
    sol.intensity = e ? 2.6 : 2.2; dirty = true;
  }

  // ---- livros
  const paginas = new THREE.MeshStandardMaterial({ color: 0xe8e0cc, roughness: 0.95 });
  const loader = new THREE.TextureLoader();
  const itens = [], malhas = [];
  for (const it of lay) {
    const { l } = it, hue = op.hue(l);
    const capa = new THREE.MeshStandardMaterial({ map: texCapa(l.titulo || '', l.autor || '', hue), roughness: 0.6 });
    const verso = new THREE.MeshStandardMaterial({ color: new THREE.Color(`hsl(${hue}, 36%, 24%)`), roughness: 0.7 });
    const lomb = new THREE.MeshStandardMaterial({ map: texLombada(l.titulo || '', hue, it.esp, it.alt), roughness: 0.6 });
    const m = new THREE.Mesh(new THREE.BoxGeometry(it.esp, it.alt, it.prof), [capa, verso, paginas, paginas, lomb, paginas]);
    const y0 = (nFil - 1 - it.fr) * ROWH + PLANK;
    const z0 = DEPTH / 2 - 0.05 - it.prof / 2;
    m.position.set(it.x, y0 + it.alt / 2, z0);
    m.castShadow = m.receiveShadow = true; m.userData.i = itens.length;
    scene.add(m); malhas.push(m);
    itens.push({ l, m, capa, x0: it.x, y0: y0 + it.alt / 2, z0, dz: 0, ry: 0, s: 1, dx: 0, tdz: 0, tra: 0, ts: 1, tdx: 0, carregou: false });
  }
  // lista acessível por teclado (leitores de tela)
  sr.innerHTML = '';
  for (const it of itens) { const li = document.createElement('li'), b = document.createElement('button'); b.textContent = `Abrir ${it.l.titulo}`; b.onclick = () => op.onAbrir(it.l.id); li.appendChild(b); sr.appendChild(li); }

  // ---- câmera / tamanho
  let dirty = true, W = 0, H = 0;
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.target.copy(alvoCam); controls.enableZoom = false; controls.enablePan = false; controls.enableDamping = true; controls.dampingFactor = 0.08;
  controls.minAzimuthAngle = -0.4; controls.maxAzimuthAngle = 0.4; controls.minPolarAngle = 1.35; controls.maxPolarAngle = 1.7; controls.rotateSpeed = 0.5;
  function tamanho() {
    const w = cena.clientWidth; if (w < 50) return;
    W = w; H = Math.round(w * Hmov / Wmov * 0.97);
    renderer.setSize(W, H, false); renderer.domElement.style.width = W + 'px'; renderer.domElement.style.height = H + 'px';
    camera.aspect = W / H; camera.updateProjectionMatrix();
    const dist = (Hmov * 1.16) / (2 * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2))) + DEPTH / 2;
    const dir = camera.position.clone().sub(controls.target); if (dir.lengthSq() < 1e-6) dir.set(0, 0.02, 1);
    camera.position.copy(controls.target).add(dir.normalize().multiplyScalar(dist));
    controls.update(); dirty = true;
  }
  camera.position.set(0, Hmov / 2 + 0.2, 30);
  tamanho(); tema();
  const ro = new ResizeObserver(() => {
    const w = cena.clientWidth; if (w < 50) return;
    if ((w < 620) !== (W0 < 620)) { op.onRelayout && op.onRelayout(); return; }
    tamanho();
  });
  ro.observe(cena);

  // ---- interação
  const ray = new THREE.Raycaster(), ptr = new THREE.Vector2();
  let sel = -1, hover = -1, down = null;
  const pick = e => {
    const r = renderer.domElement.getBoundingClientRect();
    ptr.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
    ray.setFromCamera(ptr, camera);
    const h = ray.intersectObjects(malhas, false)[0]; return h ? h.object.userData.i : -1;
  };
  function legenda() {
    const i = sel >= 0 ? sel : hover;
    if (i < 0) { elTit.textContent = 'Estante 3D'; elSub.textContent = 'Passe o mouse ou toque num livro. Arraste para girar a estante.'; }
    else { elTit.textContent = itens[i].l.titulo; elSub.textContent = op.legenda(itens[i].l); }
    btnAbrir.classList.toggle('hidden', sel < 0); btnFechar.classList.toggle('hidden', sel < 0);
  }
  function selecionar(i) {
    if (sel >= 0) { const a = itens[sel]; a.tdz = 0; a.tra = 0; a.ts = 1; a.tdx = 0; }
    sel = i;
    if (i >= 0) {
      const it = itens[i]; it.tdz = 1.3; it.tra = -Math.PI / 2; it.ts = 1.3; it.tdx = Math.max(-(CW / 2 - 1.15), Math.min(CW / 2 - 1.15, it.x0)) - it.x0;
      if (!it.carregou && it.l.capa_url) {           // a capa real só é baixada quando o livro é escolhido
        it.carregou = true;
        loader.load(`/capa/${it.l.id}`, t => { t.colorSpace = THREE.SRGBColorSpace; t.anisotropy = 4; it.capa.map = t; it.capa.needsUpdate = true; dirty = true; }, undefined, () => { });
      }
    }
    legenda(); dirty = true;
  }
  const ed = renderer.domElement;
  ed.addEventListener('pointerdown', e => { down = { x: e.clientX, y: e.clientY }; });
  ed.addEventListener('pointerup', e => {
    if (!down) return; const d = Math.hypot(e.clientX - down.x, e.clientY - down.y); down = null;
    if (d > 6) return;                                   // foi um arraste (girar), não um clique
    const i = pick(e);
    if (i >= 0 && i === sel) op.onAbrir(itens[i].l.id); else selecionar(i);
  });
  ed.addEventListener('pointermove', e => {
    if (e.pointerType !== 'mouse' || e.buttons) return;
    const i = pick(e); if (i === hover) return;
    if (hover >= 0 && hover !== sel) { itens[hover].tdz = 0; }
    hover = i; if (i >= 0 && i !== sel) itens[i].tdz = 0.28;
    ed.style.cursor = i >= 0 ? 'pointer' : 'grab'; legenda(); dirty = true;
  });
  ed.addEventListener('pointerleave', () => { if (hover >= 0 && hover !== sel) itens[hover].tdz = 0; hover = -1; legenda(); dirty = true; });
  btnAbrir.onclick = () => { if (sel >= 0) op.onAbrir(itens[sel].l.id); };
  btnFechar.onclick = () => selecionar(-1);
  const tecla = e => { if (e.key === 'Escape' && sel >= 0) selecionar(-1); };
  addEventListener('keydown', tecla);
  legenda();

  // ---- laço (só renderiza quando algo mudou)
  let raf = 0, ultimo = performance.now();
  function laco(t) {
    raf = requestAnimationFrame(laco);
    const dt = Math.min(0.05, (t - ultimo) / 1000); ultimo = t;
    const k = REDUZ ? 1 : 1 - Math.exp(-dt * 11);
    let mexeu = false;
    for (const it of itens) {
      const longe = () => Math.abs(it.tdz - it.dz) > 1e-3 || Math.abs(it.tra - it.ry) > 1e-3 || Math.abs(it.ts - it.s) > 1e-3 || Math.abs(it.tdx - it.dx) > 1e-3;
      if (longe()) {
        it.dz += (it.tdz - it.dz) * k; it.ry += (it.tra - it.ry) * k; it.s += (it.ts - it.s) * k; it.dx += (it.tdx - it.dx) * k;
        if (!longe()) { it.dz = it.tdz; it.ry = it.tra; it.s = it.ts; it.dx = it.tdx; }
        it.m.position.x = it.x0 + it.dx;
        it.m.position.z = it.z0 + it.dz; it.m.rotation.y = it.ry; it.m.scale.setScalar(it.s);
        it.m.position.y = it.y0 + (it.s - 1) * 0.5 * (it.m.geometry.parameters.height);   // cresce para cima, sem afundar na prateleira
        mexeu = true;
      }
    }
    if (controls.update()) mexeu = true;
    if (mexeu || dirty) { renderer.render(scene, camera); dirty = false; }
  }
  const visivel = () => { if (document.hidden) { cancelAnimationFrame(raf); raf = 0; } else if (!raf) { ultimo = performance.now(); raf = requestAnimationFrame(laco); } };
  document.addEventListener('visibilitychange', visivel);
  raf = requestAnimationFrame(laco);
  const mo = new MutationObserver(tema); mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });

  return {
    destruir() {
      cancelAnimationFrame(raf); raf = 0; ro.disconnect(); mo.disconnect();
      document.removeEventListener('visibilitychange', visivel); removeEventListener('keydown', tecla);
      controls.dispose();
      scene.traverse(o => {
        if (o.geometry) o.geometry.dispose();
        if (o.material) (Array.isArray(o.material) ? o.material : [o.material]).forEach(m => { if (m.map) m.map.dispose(); m.dispose(); });
      });
      renderer.dispose(); renderer.forceContextLoss && renderer.forceContextLoss();
      if (renderer.domElement.parentNode) renderer.domElement.parentNode.removeChild(renderer.domElement);
    }
  };
}
