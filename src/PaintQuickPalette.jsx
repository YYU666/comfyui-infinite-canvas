import React from 'react';
import { Pin, X } from 'lucide-react';

export default function PaintQuickPalette({
  anchor, pinned, color, colors, brushId, brushes, onColor, onBrush, onPin, onClose,
}) {
  const position = !pinned && anchor
    ? { top: 'clamp(56px, ' + anchor.y + 'px, calc(100% - 216px))', left: 'clamp(8px, ' + anchor.x + 'px, calc(100% - 247px))' }
    : undefined;
  return (
    <aside className="paint-quick-palette" style={position} aria-label="绘画快选" data-testid="paint-quick-palette">
      <header>
        <span>快选</span>
        <button type="button" title="固定快选" aria-label="固定快选" aria-pressed={pinned} onClick={onPin}><Pin size={16} /></button>
        <button type="button" aria-label="关闭快选" onClick={onClose}><X size={16} /></button>
      </header>
      <div className="paint-quick-colors" role="group" aria-label="最近颜色">
        {colors.map(swatch => (
          <button key={swatch} type="button" aria-label={swatch} title={swatch} aria-pressed={color === swatch}
            style={{ backgroundColor: swatch }} onClick={() => onColor(swatch)} />
        ))}
      </div>
      <div className="paint-quick-brushes" role="group" aria-label="常用笔刷">
        {brushes.map(brush => (
          <button key={brush.id} type="button" data-testid={'paint-quick-brush-' + brush.id}
            aria-pressed={brushId === brush.id} onClick={() => onBrush(brush)}>{brush.name}</button>
        ))}
      </div>
    </aside>
  );
}
