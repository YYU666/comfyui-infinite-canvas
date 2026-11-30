import { useEffect, useRef } from 'react';
import { navigatePaintView, touchPair } from './paint-viewport.js';

export function usePaintNavigation(canvasRef, drawRef, view, setPan, setZoom, setRotation, palmReject, directTouch, cancelTool, historyTap, sampleHeld) {
  const latest = useRef(null);
  latest.current = { view, palmReject, directTouch, cancelTool, historyTap, sampleHeld };
  useEffect(() => {
    const viewport = canvasRef.current?.closest('.paint-stage-wrap');
    if (!viewport) return;
    const touches = new Map();
    let start = null;
    let toolPointer = null;
    const local = event => {
      const rect = viewport.getBoundingClientRect();
      return { x: event.clientX - rect.left, y: event.clientY - rect.top };
    };
    const apply = next => {
      latest.current.view = next;
      setPan(next.pan);
      setZoom(next.zoom);
      setRotation(next.rotation);
    };
    const control = target => target.closest('button, input, select, label, .paint-stage-hud, .paint-transform');
    const wheel = event => {
      if (control(event.target) || drawRef.current) return;
      event.preventDefault();
      const point = local(event);
      const current = latest.current.view;
      const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? viewport.clientHeight : 1);
      apply(navigatePaintView(current, point, point, current.zoom * Math.exp(-delta * 0.0015)));
    };
    const origins = new Map();
    let peak = 0, time = 0, moved = false, maxTravel = 0, heldTimer = null;
    const cancelHeld = () => { clearTimeout(heldTimer); heldTimer = null; };
    const clear = () => {
      cancelHeld(); touches.clear(); origins.clear(); start = null; toolPointer = null; peak = 0; moved = false; maxTravel = 0;
    };
    const down = event => {
      if (event.pointerType === 'pen') {
        if (toolPointer != null) latest.current.cancelTool();
        clear();
        return;
      }
      if (event.pointerType !== 'touch' || control(event.target)) return;
      if (drawRef.current && toolPointer == null) { event.stopPropagation(); return; }
      if (toolPointer != null && !latest.current.palmReject && maxTravel > 14 &&
          ['brush', 'smudge', 'eraser'].includes(drawRef.current?.kind)) {
        event.stopPropagation();
        return;
      }
      const point = local(event);
      if (!touches.size) { clear(); time = performance.now(); }
      touches.set(event.pointerId, point);
      origins.set(event.pointerId, point);
      peak = Math.max(peak, touches.size);
      cancelHeld();
      const canvas = event.target === canvasRef.current;
      if (peak === 1 && canvas && !latest.current.directTouch) {
        heldTimer = setTimeout(() => {
          if (toolPointer != null) latest.current.cancelTool();
          toolPointer = null;
          latest.current.sampleHeld(event);
          moved = true;
        }, 480);
      }
      if (peak === 1 && canvas && (latest.current.directTouch || !latest.current.palmReject)) {
        toolPointer = event.pointerId;
        return;
      }
      event.stopPropagation();
      if (toolPointer != null) { latest.current.cancelTool(); toolPointer = null; }
      try { viewport.setPointerCapture(event.pointerId); } catch { /* synthetic input */ }
      start = peak === 2 ? { pair: touchPair(touches.values()), view: latest.current.view } : null;
    };
    const move = event => {
      if (!touches.has(event.pointerId)) return;
      const point = local(event);
      touches.set(event.pointerId, point);
      const origin = origins.get(event.pointerId);
      maxTravel = Math.max(maxTravel, Math.hypot(point.x - origin.x, point.y - origin.y));
      if (maxTravel > 7) cancelHeld();
      if (maxTravel > 14) moved = true;
      if (event.pointerId === toolPointer) return;
      event.stopPropagation();
      if (!start || !moved || drawRef.current) return;
      const pair = touchPair(touches.values());
      apply(navigatePaintView(start.view, start.pair.center, pair.center,
        start.view.zoom * pair.distance / start.pair.distance, pair.angle - start.pair.angle));
    };
    const up = event => {
      if (!touches.delete(event.pointerId)) return;
      cancelHeld();
      if (event.type !== 'pointerup') moved = true;
      if (event.pointerId === toolPointer) toolPointer = null;
      else event.stopPropagation();
      start = null;
      if (!touches.size) {
        if (!moved && performance.now() - time < 350 && (peak === 2 || peak === 3)) latest.current.historyTap(peak);
        clear();
      }
    };
    viewport.addEventListener('wheel', wheel, { passive: false });
    const handlers = { pointerdown: down, pointermove: move, pointerup: up, pointercancel: up, lostpointercapture: up };
    for (const [name, handle] of Object.entries(handlers)) viewport.addEventListener(name, handle, true);
    window.addEventListener('blur', clear);
    return () => {
      clear();
      viewport.removeEventListener('wheel', wheel);
      for (const [name, handle] of Object.entries(handlers)) viewport.removeEventListener(name, handle, true);
      window.removeEventListener('blur', clear);
    };
  }, [canvasRef, drawRef, setPan, setZoom, setRotation]);
}
