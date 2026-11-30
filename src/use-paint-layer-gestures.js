import { useEffect, useRef } from 'react';

function layerId({ target }) {
  if (target?.closest?.('input, textarea, select, [contenteditable]')) return undefined;
  const button = target?.closest?.('button');
  if (button) return button.dataset.layerSelect;
  return target?.closest?.('[data-layer-drop]')?.dataset.layerDrop;
}
const distance = (a, b) => Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);

export function usePaintLayerGestures(listRef, enabled, onToggle, onMergeRange, drag) {
  const handlers = useRef({ onToggle, onMergeRange, drag });
  handlers.current = { onToggle, onMergeRange, drag };

  useEffect(() => {
    const list = listRef.current;
    if (!enabled || !list) return;
    let gesture = null;
    let hold;
    let pointer = null;
    let suppressClick = false;
    const clearHold = () => clearTimeout(hold);
    const beginPointer = event => {
      if (event.pointerType === 'touch') return;
      suppressClick = false;
      const id = layerId(event);
      if (id && event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey)
        pointer = { id, pointerId: event.pointerId, x: event.clientX, y: event.clientY };
    };
    const movePointer = event => {
      if (pointer?.pointerId !== event.pointerId) return;
      if (!pointer.dragging) {
        if (Math.hypot(event.clientX - pointer.x, event.clientY - pointer.y) < 6) return;
        pointer.dragging = handlers.current.drag.start(pointer.id);
        if (!pointer.dragging) { pointer = null; return; }
      }
      event.preventDefault();
      handlers.current.drag.move(event.clientX, event.clientY);
    };
    const finishPointer = event => {
      if (pointer?.pointerId !== event.pointerId) return;
      const { dragging } = pointer;
      pointer = null;
      if (!dragging) return;
      if (event.type === 'pointercancel') handlers.current.drag.cancel();
      else {
        suppressClick = true;
        handlers.current.drag.end(event.clientX, event.clientY);
      }
    };
    const contextMenu = event => {
      if (gesture?.swipe) {
        event.preventDefault();
        event.stopPropagation();
      }
    };
    const click = event => {
      if (!suppressClick || !event.detail) return;
      suppressClick = false;
      event.preventDefault();
      event.stopImmediatePropagation();
    };
    const localTouches = event => Array.from(event.touches).filter(touch => list.contains(touch.target));
    const suppress = event => { if (event.cancelable) event.preventDefault(); };
    const start = event => {
      if (gesture?.released) { suppress(event); return; }
      clearHold();
      suppressClick = false;
      if (gesture?.dragging) handlers.current.drag.cancel();
      const touches = localTouches(event);
      const [first, second] = touches;
      const firstId = first && layerId(first);
      if (touches.length === 1) {
        gesture = firstId && list.contains(first.target)
          ? { swipe: true, id: firstId, touchId: first.identifier, x: first.clientX, y: first.clientY } : null;
        const current = gesture;
        if (current) hold = setTimeout(() => {
          if (gesture === current) current.dragging = handlers.current.drag.start(current.id);
        }, 380);
        return;
      }
      const secondId = second && layerId(second);
      const spread = second ? distance(first, second) : 0;
      if (touches.length === 2 && firstId && secondId && firstId !== secondId && spread >= 32 &&
          list.contains(first.target) && list.contains(second.target)) {
        gesture = { firstId, secondId, firstTouch: first.identifier, secondTouch: second.identifier, spread, ready: false };
        suppress(event);
      } else gesture = null;
    };
    const move = event => {
      if (gesture?.released) { suppress(event); return; }
      if (!gesture) return;
      if (gesture.swipe) {
        const finger = localTouches(event).find(t => t.identifier === gesture.touchId);
        if (!finger) return;
        if (gesture.dragging) {
          suppress(event);
          handlers.current.drag.move(finger.clientX, finger.clientY);
          return;
        }
        const dx = finger.clientX - gesture.x, dy = Math.abs(finger.clientY - gesture.y);
        if (Math.hypot(dx, dy) > 8) clearHold();
        if (dy > 12 && dy > Math.abs(dx)) gesture = null;
        else if (Math.abs(dx) > 13 && dy < Math.abs(dx) * 0.6) suppress(event);
        return;
      }
      const touches = localTouches(event);
      const a = touches.find(t => t.identifier === gesture.firstTouch);
      const b = touches.find(t => t.identifier === gesture.secondTouch);
      if (!a || !b || touches.length !== 2) { gesture = null; return; }
      const next = distance(a, b);
      gesture.ready = next <= gesture.spread * 0.7 && gesture.spread - next >= Math.max(14, Math.min(24, gesture.spread * 0.3));
      suppress(event);
    };
    const end = event => {
      clearHold();
      const current = gesture;
      if (!current) return;
      if (!current.swipe) {
        suppress(event);
        if (localTouches(event).length) {
          current.released = true;
          return;
        }
        gesture = null;
        if (current.ready) handlers.current.onMergeRange(current.firstId, current.secondId);
        return;
      }
      gesture = null;
      const finger = Array.from(event.changedTouches).find(t => t.identifier === current.touchId);
      if (current.dragging) {
        suppress(event);
        if (finger && !localTouches(event).length) handlers.current.drag.end(finger.clientX, finger.clientY);
        else handlers.current.drag.cancel();
        return;
      }
      if (!finger || localTouches(event).length) return;
      const dx = finger.clientX - current.x, dy = Math.abs(finger.clientY - current.y);
      if (Math.abs(dx) < 34 || dy >= Math.abs(dx) * 0.6) return;
      if (dx > 0) {
        suppress(event);
        handlers.current.onToggle(current.id);
      } else if (handlers.current.drag.swipeLeft?.(current.id)) suppress(event);
    };
    const cancel = () => {
      clearHold();
      if (gesture?.dragging) handlers.current.drag.cancel();
      gesture = null;
    };
    const cancelAll = () => {
      if (pointer?.dragging) {
        suppressClick = true;
        handlers.current.drag.cancel();
      }
      pointer = null;
      cancel();
    };
    const escape = event => {
      if (event.key !== 'Escape' || (!pointer?.dragging && !gesture?.dragging)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      cancelAll();
    };
    const events = { touchstart: start, touchmove: move, touchend: end, touchcancel: cancel };
    for (const [name, handler] of Object.entries(events)) list.addEventListener(name, handler, { passive: false });
    list.addEventListener('pointerdown', beginPointer);
    list.addEventListener('click', click, true);
    list.addEventListener('contextmenu', contextMenu);
    window.addEventListener('pointermove', movePointer);
    window.addEventListener('pointerup', finishPointer);
    window.addEventListener('pointercancel', finishPointer);
    window.addEventListener('blur', cancelAll);
    window.addEventListener('keydown', escape, true);
    return () => {
      cancelAll();
      list.removeEventListener('pointerdown', beginPointer);
      list.removeEventListener('click', click, true);
      list.removeEventListener('contextmenu', contextMenu);
      window.removeEventListener('pointermove', movePointer);
      window.removeEventListener('pointerup', finishPointer);
      window.removeEventListener('pointercancel', finishPointer);
      window.removeEventListener('blur', cancelAll);
      window.removeEventListener('keydown', escape, true);
      for (const [name, handler] of Object.entries(events)) list.removeEventListener(name, handler);
    };
  }, [listRef, enabled]);
}
