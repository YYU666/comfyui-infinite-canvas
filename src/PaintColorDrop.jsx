import React, { useEffect, useRef, useState } from 'react';
import './paint-color-drop.css';

// Capture on the well so pen, mouse and touch use the same drag and cancellation rules.
const FILL_LABEL = { region: '按边界填色', selection: '填充选区', layer: '整层填色' };

export default function PaintColorDrop({ color, onColor, locate, onDrop, tolerance, prefix = 'paint', onActivate = null, native = null, expanded = undefined, fillMode = 'region' }) {
  const mode = FILL_LABEL[fillMode] ? fillMode : 'region';
  const fillLabel = FILL_LABEL[mode];
  const region = mode === 'region';
  const picker = useRef(null);
  const pointer = useRef(null);
  const timer = useRef(null);
  const suppressClick = useRef(false);
  const [ghost, setGhost] = useState(null);
  const useNative = native == null ? onActivate == null : native;
  function cancel(event) {
    if (event?.pointerId != null && pointer.current?.id !== event.pointerId) return;
    clearTimeout(timer.current);
    pointer.current = null;
    setGhost(null);
  }
  useEffect(() => {
    const interrupt = event => {
      if (!pointer.current || event.pointerId === pointer.current.id) return;
      suppressClick.current = true;
      cancel();
      event.preventDefault();
      event.stopPropagation();
    };
    const escape = event => {
      if (event.key !== 'Escape' || !pointer.current) return;
      suppressClick.current = true;
      cancel();
      event.preventDefault();
      event.stopImmediatePropagation();
    };
    window.addEventListener('blur', cancel);
    window.addEventListener('pointerdown', interrupt, true);
    window.addEventListener('keydown', escape, true);
    return () => {
      clearTimeout(timer.current);
      window.removeEventListener('blur', cancel);
      window.removeEventListener('pointerdown', interrupt, true);
      window.removeEventListener('keydown', escape, true);
    };
  }, []);
  function move(event) {
    const drag = pointer.current;
    if (!drag || event.pointerId !== drag.id) return;
    const x = event.clientX, y = event.clientY;
    if (!drag.started && Math.hypot(x - drag.x, y - drag.y) < 5) return;
    drag.started = true;
    suppressClick.current = true;
    const point = locate(x, y);
    if (!point || !region) {
      clearTimeout(timer.current);
      drag.anchor = null;
      drag.hold = null;
      if (!point) drag.threshold = tolerance;
    } else if (drag.anchor) {
      drag.threshold = Math.max(0, Math.min(100, Math.round(tolerance + (x - drag.anchor.x) / 3)));
    } else if (!drag.hold || Math.hypot(x - drag.hold.x, y - drag.hold.y) > 5) {
      clearTimeout(timer.current);
      drag.hold = { x, y, point };
      timer.current = setTimeout(() => {
        if (pointer.current !== drag) return;
        drag.anchor = drag.hold;
        setGhost({ x, y, onPaper: true, threshold: drag.threshold });
      }, 420);
    }
    setGhost({ x, y, onPaper: !!point, threshold: region && drag.anchor ? drag.threshold : null });
  }
  function up(event) {
    const drag = pointer.current;
    if (!drag || drag.id !== event.pointerId) return;
    const point = locate(event.clientX, event.clientY);
    cancel();
    if (drag.started && point) onDrop(drag.anchor?.point || point, drag.threshold);
  }
  return <div className="paint-color-well" data-dragging={ghost ? 'true' : undefined}>
    <button type="button" className="paint-drop-well" data-testid={prefix + '-drop-well'} aria-label={'前景色，点按打开色板，拖到画纸' + fillLabel} title={'点按打开色板 · 拖到画纸' + fillLabel + (region ? ' · 停留后左右调容差' : '')} aria-expanded={expanded}
      style={{ backgroundColor: color, touchAction: 'none' }}
      onPointerDown={event => {
        if (event.button !== 0 || pointer.current) return;
        suppressClick.current = false;
        pointer.current = { id: event.pointerId, x: event.clientX, y: event.clientY, threshold: tolerance };
        try { event.currentTarget.setPointerCapture(event.pointerId); }
        catch { cancel(); }
      }}
      onPointerMove={move} onPointerUp={up} onPointerCancel={cancel} onLostPointerCapture={cancel}
      onClick={event => {
        const tap = !suppressClick.current || event.detail === 0;
        suppressClick.current = false;
        if (!tap) return;
        if (onActivate) onActivate(event);
        if (useNative) picker.current?.click();
      }} />
    <input ref={picker} type="color" tabIndex={-1} aria-label="选择前景色" data-testid={prefix + '-color'} value={color} onChange={event => onColor(event.target.value)} />
    {ghost && <span className="paint-color-ghost" aria-hidden="true" style={{ left: ghost.x, top: ghost.y, backgroundColor: color }}>
      {ghost.onPaper && <b data-adjusting={ghost.threshold != null || undefined}>{fillLabel}{ghost.threshold != null ? ' · 容差 ' + ghost.threshold + '%' : ''}</b>}
    </span>}
  </div>;
}
