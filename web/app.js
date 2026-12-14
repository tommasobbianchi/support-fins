/**
 * Support Fins: the page's entry point. Every feature lives in web/ui/ (one
 * module each: part, pose, settings, finbuild, walls, readout, remove, strength,
 * suggest, history, io, volume, export, scene). What stays here is the wiring:
 * the pointer and keyboard dispatch between the modes, startup, and window.__sf.
 *
 * COORDINATES: Z up, millimetres, bed plane at z = 0, plate centred on the
 * origin in XY. This is the printer's frame and the same one the Python
 * generators use (tools/support/breakaway.py) -- three.js defaults to Y up, so
 * that is overridden here rather than converting at every later step.
 */
import * as THREE from 'three';
import { analyze } from './overhangs.js';
import { buildFins } from './fins.js';
import { findWallPatches } from './planes.js';
import { drawnWall } from './draw.js';
import { el } from './ui/dom.js';
import {
  renderer, scene, camera, controls, frame, resize,
} from './ui/scene.js';
import {
  removeActive, cancelRemove, clearFinHover, hoverRemove, clickRemove,
} from './ui/remove.js';
import { undo, redo } from './ui/history.js';
import { loadURL, parseModel } from './ui/io.js';
import { writeBinarySTL } from './stl.js';
import { applyVolume, setVolume } from './ui/volume.js';
import { buildExportGeometry } from './ui/export.js';
import './ui/plugins.js';
import { updateReadout } from './ui/readout.js';
import {
  drawnWalls, drawnTris, drawStart, selectedWall, drawActive, sizeMarkers, clearPreview,
  selectWall, removeSelected, drawHover, drawClick,
} from './ui/walls.js';
import { finTris, padTris, lastBuilt } from './ui/finbuild.js';
import { initSettings, applyMaterial } from './ui/settings.js';
import { part, setPart, topology, rotM3, lastResult, threshold } from './ui/part.js';
import { gizmo, hoverFace, layActive, cancelLay, layHover, layClick } from './ui/pose.js';

// ------------------------------------------------------------------ keyboard

// Ctrl/Cmd+Z undoes, Ctrl/Cmd+Shift+Z (or Ctrl+Y) redoes. Ignored while typing
// in a field so it never eats a text-edit undo.
addEventListener('keydown', (e) => {
  if (!part) return;
  const tag = e.target.tagName;
  if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
  if (selectedWall && (e.key === 'Delete' || e.key === 'Backspace')) {
    e.preventDefault();
    removeSelected();
    return;
  }
  if (!(e.metaKey || e.ctrlKey)) return;
  const k = e.key.toLowerCase();
  if (k === 'z') { e.preventDefault(); e.shiftKey ? redo() : undo(); }
  else if (k === 'y') { e.preventDefault(); redo(); }
});

// ---------------------------------------------------------- pointer dispatch
// One set of viewport listeners, routed by mode: remove, then draw, then lay flat.

let pressAt = null;
renderer.domElement.addEventListener('pointermove', (ev) => {
  // Remove-fins mode: hover lights the fin a click would drop, in red.
  if (removeActive()) {
    hoverFace.visible = false;
    hoverRemove(ev);
    return;
  }
  // Draw / Suggest "+ Add": the pointer places wall endpoints ON the overhang, so
  // face-lay hover is off and the cursor / band / ghost track the surface instead.
  // Draw picks ANY surface point the user aims at -- including the red overhang
  // faces themselves -- because a drawn breakaway wall sweeps under the line you
  // draw, wherever you draw it; there is no "grippable face" gate to fight.
  if (drawActive()) {
    hoverFace.visible = false;
    drawHover(ev);
    return;
  }
  // Face-lay hover ONLY while armed: otherwise a highlighted, clickable-looking
  // face invites the stray click that silently re-lays the part. Off by default,
  // clicks just orbit.
  if (!layActive() || !part || gizmo.dragging || gizmo.axis || pressAt) {
    hoverFace.visible = false;
    return;
  }
  layHover(ev);
});

renderer.domElement.addEventListener('pointerleave', () => {
  hoverFace.visible = false;
  clearFinHover();
});

renderer.domElement.addEventListener('pointerdown', (e) => {
  pressAt = { x: e.clientX, y: e.clientY };
});

renderer.domElement.addEventListener('pointerup', (e) => {
  const from = pressAt;
  pressAt = null;
  if (!from || !part || !topology) return;

  // a drag is an orbit, not a pick
  if (Math.hypot(e.clientX - from.x, e.clientY - from.y) > 4) return;

  // Remove-fins mode: one click drops just the fin under the pointer.
  if (removeActive()) {
    clickRemove(e);
    return;
  }

  // Draw / Suggest "+ Add": first click sets the start of a wall on the overhang,
  // second commits it. A breakaway wall sweeps under the line between the two
  // points, so the user draws it straight onto the red overhang -- no face gate.
  if (drawActive()) {
    drawClick(e);
    return;
  }

  if (gizmo.dragging || gizmo.axis) return;

  // Lay a face flat -- ONLY when armed via the button. Off by default so a stray
  // viewport click orbits instead of silently discarding a careful rotation.
  if (!layActive()) return;
  layClick(e);
});

// Cancel an armed mode / wall-in-progress: Escape, or a right-click in the viewport.
addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (removeActive()) { cancelRemove(); return; }
  if (layActive()) { cancelLay(); return; }
  if (drawActive() && drawStart) {
    clearPreview();
    updateReadout(lastBuilt);
  } else if (selectedWall) {
    selectWall(selectedWall);        // toggles it off
  }
});
renderer.domElement.addEventListener('contextmenu', (e) => {
  if (removeActive()) { e.preventDefault(); cancelRemove(); return; }
  if (layActive()) { e.preventDefault(); cancelLay(); return; }
  if (!drawActive()) return;
  e.preventDefault();
  if (drawStart) { clearPreview(); updateReadout(lastBuilt); }
});

// ----------------------------------------------------------------- main loop

const fpsEl = el('fps');
let frames = 0, last = performance.now();

function tick(now) {
  requestAnimationFrame(tick);
  controls.update();
  sizeMarkers();
  renderer.render(scene, camera);
  if (++frames >= 20) {
    fpsEl.textContent = `${Math.round((frames * 1000) / (now - last))} fps`;
    frames = 0;
    last = now;
  }
}

initSettings();
applyVolume();
resize();
frame(new THREE.Vector3(60, 60, 60));
requestAnimationFrame(tick);

// debug surface, used to cross-check against the Python probes
window.__sf = { get part() { return part; }, camera, get topo() { return topology; },
                analyze, get threshold() { return threshold; },
                get rot() { return rotM3.elements; },
                get result() { return lastResult; },
                get finTris() { return finTris; },
                get padTris() { return padTris; },
                get drawnTris() { return drawnTris; },
                get drawnWalls() { return drawnWalls; },
                buildFins, findWallPatches, drawnWall, buildExportGeometry };

const params = new URLSearchParams(location.search);
const wanted = params.get('stl');
if (wanted) loadURL(wanted).catch((err) => console.error('?stl=', err));

// ------------------------------------------------------------ OrcaSlicer mode
// Inside OrcaSlicer this same app runs in a dock panel: there is no URL and no
// network, only window.orca (orca.onMessage / orca.postMessage). The part comes
// from the plate as base64 binary STL, the slicer's layer height / filament /
// bed seed the controls, and "Send to OrcaSlicer" posts the finned STL back for
// the plugin to load. On the web (no window.orca) this whole block is inert.
if (window.orca && typeof window.orca.onMessage === 'function') {
  window.orca.onMessage((msg) => {
    if (msg.command === 'session') initOrca(msg.session, msg.objects)
      .catch((err) => alert(`OrcaSlicer: ${err.message}`));
    else if (msg.command === 'loaded') {
      const send = el('to-orca');
      send.disabled = false;               // the reply to "Send to OrcaSlicer"
      alert(msg.detail);
    }
  });
  // tell the plugin the listener is armed; it then posts the session (a race
  // would lose it if it had been sent before this).
  window.orca.postMessage({ command: 'ready' });
}

async function chooseFinMaterial(session){
 const label=(session.materials||[]).join(' / ')||'Unknown material';
 let note=document.getElementById('fin-material-note');
 if(!note){
   note=document.createElement('div');note.id='fin-material-note';
   note.style.cssText='margin:5px 0;font-size:12px;line-height:1.45;overflow-wrap:anywhere';
   document.getElementById('material-fld').after(note);
 }
 note.textContent='OrcaSlicer · '+label;
 if(session.material==='pla'||session.material==='petg')return session.material;
 note.textContent+=' · Check support gaps manually.';
 return new Promise(resolve=>{
   const box=document.createElement('dialog');
   box.id='fin-material-choice';
   box.style.cssText='width:min(330px,88vw);padding:18px;border:1px solid #7894a0;border-radius:12px;background:Canvas;color:CanvasText;line-height:1.5;margin:auto;box-sizing:border-box;font:14px/1.5 system-ui;overflow-wrap:anywhere';
   const heading=document.createElement('strong');heading.textContent='Choose support settings';
   const msg=document.createElement('p');msg.textContent='Detected '+label+'. No single built-in preset matches. Choose a starting point for this part and review the support gap. Your filament in OrcaSlicer stays unchanged.';
   box.append(heading,msg);
   for(const [value,title] of [['pla','PLA baseline'],['petg','PETG baseline']]){
     const button=document.createElement('button');button.type='button';button.textContent=title;
     button.style.cssText='display:block;width:100%;margin:8px 0;padding:10px;white-space:normal;height:auto;background:#096b60;color:white;border:0;border-radius:6px;cursor:pointer';
     button.onclick=()=>{box.close();box.remove();resolve(value)};
     box.append(button);
   }
   const cancel=document.createElement('button');cancel.type='button';cancel.textContent='Cancel';
   cancel.onclick=()=>box.close();box.append(cancel);box.onclose=()=>{box.remove();resolve(null)};
   document.body.append(box);box.showModal();
 });
}


async function initOrca(session, objects) {
  session.material = await chooseFinMaterial(session);
  if (!session.material) return;
  if (session.layer_height) el('layer-height').value = session.layer_height;
  if (session.material) {
    el('material').value = session.material;
    applyMaterial(session.material);
  }
  if (session.volume) setVolume(session.volume[0], session.volume[1], session.volume[2]);
  if (!objects.length) throw new Error('the plate is empty -- add a part first');

  const pick = el('orca-object');
  pick.replaceChildren();
  objects.forEach((o, i) => pick.add(new Option(o.name, String(i))));
  pick.hidden = objects.length < 2;
  // decode the object's base64 and parse it straight -- no fetch, no File.
  const load = async () => {
    const o = objects[Number(pick.value)];
    const geometry = await parseModel(b64Bytes(o.stl).buffer);
    if (!geometry) throw new Error(`could not read "${o.name}"`);
    setPart(geometry, o.name);
  };
  pick.onchange = load;                    // a re-run overwrites the previous handler
  await load();

  // the part comes from the plate and goes back to it: no file open, no 3MF export
  el('file').closest('label').hidden = true;
  el('plugins').closest('.plugins-wrap').hidden = true;
  el('export-3mf').hidden = true;
  // "runs entirely in your browser" isn't true here: the badge carries the credit instead
  const badge = document.querySelector('#topbar .badge');
  badge.textContent = 'by Matthew Trahan · fin technique: Slant 3D';
  badge.title = 'Support Fins by Matthew Trahan (github.com/gittrahan/support-fins). '
    + 'Designed-in support fins are Slant 3D\'s technique. OrcaSlicer port by Tommaso Bianchi.';
  const send = el('to-orca');
  if (send.__orcaBound) { send.hidden = false; return; }   // a re-run: listener already armed
  send.__orcaBound = true;
  send.hidden = false;
  send.addEventListener('click', async () => {
    const g = buildExportGeometry();
    if (!g) return;
    send.disabled = true;
    try {
      const blob = writeBinarySTL([...g.partTris, ...g.finTris], g.base);
      const buf = await blob.arrayBuffer();
      orca.postMessage({ command: 'result', name: g.base, b64: bytesB64(new Uint8Array(buf)) });
    } catch (err) {
      alert(`Could not send to OrcaSlicer: ${err.message}`);
      send.disabled = false;
    }
    // the button re-enables on {command:"loaded"} -- the reply to the send.
  });
}

// base64 <-> bytes the message schema wants. Chunked: spreading or joining a
// multi-MB buffer as one string would overflow.
function b64Bytes(s) {
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}
function bytesB64(bytes) {
  let out = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    out += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(out);
}
const orca = window.orca;   // the bridge handle for the dock-panel host
