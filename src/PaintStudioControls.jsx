import React from 'react';
import { Blend, Brush, Circle, Eraser, Lasso, Layers, Minus, Move, PaintBucket, Plus, Redo2, Scaling, ScanLine, Square, SquareDashed, Undo2, Wand, Wrench } from 'lucide-react';
import PaintColorDrop from './PaintColorDrop.jsx';
import './paint-workspace.css';

const PAINT_TOOLS = [
  ['brush', '画笔', 'B', Brush],
  ['smudge', '涂抹', 'S', Blend],
  ['eraser', '橡皮', 'E', Eraser],
];

const SELECTION_TOOLS = [
  ['select-rect', '矩形选区', 'M', Square],
  ['select-ellipse', '椭圆选区', '', Circle],
  ['select-lasso', '套索', 'L', Lasso],
  ['select-wand', '魔棒', 'W', Wand],
];

const SHORTCUTS = [
  ['平移', '空格 + 拖动'],
  ['缩放', 'Ctrl + ＋ / －'],
  ['适合屏幕 / 100%', 'Ctrl + 0 / 1'],
  ['前景色 / 背景色填充', 'Alt / Ctrl + Backspace'],
  ['填色时保留透明像素', '填充快捷键 + Shift'],
  ['取消选区', 'Ctrl + D'],
  ['新建图层', 'Ctrl + Alt + Shift + N'],
  ['撤销 / 重做', 'Ctrl + Z / Ctrl + Shift + Z'],
  ['合并所选 / 向下合并', 'Ctrl + E'],
  ['合并可见层', 'Ctrl + Shift + E'],
  ['盖印可见层', 'Ctrl + Alt + Shift + E'],
  ['复制图层 / 选区 / 图层组', 'Ctrl + J'],
  ['删除所选组（焦点在图层列表）', 'Delete / Backspace'],
  ['分组 / 取消分组', 'Ctrl + G / Ctrl + Shift + G'],
  ['全选图层', 'Ctrl + Alt + A'],
  ['图层上移 / 下移', 'Ctrl + ] / ['],
  ['剪贴蒙版', 'Ctrl + Alt + G'],
  ['画笔大小', '[ / ]'],
];

export default function PaintStudioControls({
  title,
  status,
  size,
  opacity,
  color,
  tool,
  selectionMode,
  hasSelection,
  transformActive,
  brushExpanded,
  layersExpanded,
  colorExpanded,
  actionsExpanded,
  onSize,
  onOpacity,
  onColor,
  locateDrop,
  onDrop,
  colorDropMode,
  tolerance,
  onColorActivate,
  onQuickPaint,
  quickPaintExpanded,
  onPaintTool,
  onUtilityTool,
  onToggleSelection,
  onToggleTransform,
  onToggleLayers,
  onToggleActions,
  onUndo,
  onRedo,
  onSelectionMode,
  layerPickActive = false,
  layerPickError = '',
  layerPickStatus = '',
  layerPickCanAccept = false,
  onLayerPickUndo, layerPickPointCount,
  onLayerPick,
  onLayerPickAccept, onLayerPickFill, layerPickFillDisabled,
  onLayerPickCancel,
  onFill,
  fillDisabled,
  fillLabel,
  onSave,
  onClose,
  saveDisabled = false,
  saveTitle = '保存 (Ctrl+S)',
  saveLabel = '保存',
  closeLabel = '返回画布',
  children,
}) {
  const selectionActive = String(tool || '').startsWith('select-');
  return (
    <div className="paint-workspace" data-testid="paint-studio-dock">
      <header className="paint-editor-bar paint-workspace-top">
        <div className="paint-workspace-cluster is-left">
          <h2>{title}</h2>
          {status}
          <button type="button" className="paint-workspace-tool" data-testid="paint-actions" aria-expanded={actionsExpanded} aria-controls="paint-actions-panel" aria-haspopup="dialog" aria-label="操作" title="操作" onClick={onToggleActions}>
            <Wrench size={18} />
            <span className="paint-tool-name">操作</span>
          </button>
          <button type="button" className="paint-workspace-tool" data-testid="paint-tool-selection" aria-pressed={selectionActive || hasSelection} aria-label="选区" title="切换工具以保留选区，再点选区按钮可取消选区" onClick={onToggleSelection}>
            <SquareDashed size={18} />
            <span className="paint-tool-name">选区</span>
          </button>
          <button type="button" className="paint-workspace-tool" data-testid="paint-tool-transform" aria-pressed={transformActive} aria-keyshortcuts="Control+T" aria-label="变换" title="变换（Ctrl+T）。再点一次或离开时确认" onClick={onToggleTransform}>
            <Scaling size={18} />
            <span className="paint-tool-name">变换</span>
          </button>
        </div>
        <div className="paint-workspace-cluster is-right" role="toolbar" aria-label="绘画工具">
          {PAINT_TOOLS.map(([id, label, shortcut, Icon]) => (
            <button
              type="button"
              key={id}
              className="paint-workspace-tool"
              data-testid={id === 'brush' ? 'paint-brush-panel-toggle' : `paint-tool-${id}`}
              aria-pressed={tool === id}
              aria-expanded={id === 'brush' ? brushExpanded : undefined}
              aria-controls={id === 'brush' ? 'paint-brush-panel' : undefined}
              aria-label={label}
              title={shortcut ? `${label}（${shortcut}）。再点一次打开笔刷库` : `${label}。再点一次打开笔刷库`}
              onClick={() => onPaintTool(id)}
            >
              <Icon size={18} />
              <span className="paint-tool-name" data-testid={id === 'brush' ? 'paint-tool-brush' : undefined}>{label}</span>
            </button>
          ))}
          <button type="button" className="paint-workspace-tool paint-layers-toggle" data-testid="paint-layers-panel-toggle" aria-expanded={layersExpanded} aria-controls="paint-layers-panel" aria-label="图层" title="图层" onClick={onToggleLayers}>
            <Layers size={18} />
            <span className="paint-tool-name">图层</span>
          </button>
          <PaintColorDrop color={color} onColor={onColor} locate={locateDrop} onDrop={onDrop} fillMode={colorDropMode} tolerance={tolerance} onActivate={onColorActivate} native={false} expanded={colorExpanded} />
        </div>
      </header>
      <aside className="paint-workspace-side" aria-label="笔刷大小、不透明度和撤销">
        <label className="paint-side-slider">
          <span>大小</span>
          <output data-testid="paint-quick-size-value">{size}</output>
          <input data-testid="paint-quick-size" type="range" min="1" max="500" aria-label="笔刷大小" aria-valuemin={1} aria-valuemax={500} aria-valuenow={size} aria-orientation="vertical" value={size} onChange={(event) => onSize(Number(event.target.value))} />
        </label>
        <label className="paint-side-slider">
          <span>不透明度</span>
          <output data-testid="paint-quick-opacity-value">{opacity}</output>
          <input data-testid="paint-quick-opacity" type="range" min="1" max="100" aria-label="笔刷不透明度" aria-valuemin={1} aria-valuemax={100} aria-valuenow={opacity} aria-orientation="vertical" value={opacity} onChange={(event) => onOpacity(Number(event.target.value))} />
        </label>
        <button type="button" className="paint-workspace-tool paint-quick-open" data-testid="paint-quick-open"
          aria-expanded={quickPaintExpanded} title="快选颜色和笔刷" onClick={onQuickPaint}>快选</button>
        <div className="paint-side-history">
          <button type="button" className="paint-workspace-tool" aria-label="撤销" title="撤销" onClick={onUndo}><Undo2 size={18} /><span className="paint-tool-name">撤销</span></button>
          <button type="button" className="paint-workspace-tool" aria-label="重做" title="重做" onClick={onRedo}><Redo2 size={18} /><span className="paint-tool-name">重做</span></button>
        </div>
      </aside>
      {(selectionActive || tool === 'move' || layerPickActive) && !transformActive && <div className="paint-workspace-bottom" data-testid="paint-selection-toolbar" role="toolbar" aria-label="选区方式" data-active={selectionActive || layerPickActive ? 'true' : 'false'}>
        {!layerPickActive && SELECTION_TOOLS.map(([id, label, shortcut, Icon]) => (
          <button type="button" key={id} className="paint-workspace-tool" data-testid={`paint-tool-${id}`} aria-pressed={tool === id} aria-label={label} title={shortcut ? `${label}（${shortcut}）` : label} onClick={() => onUtilityTool(id)}>
            <Icon size={18} />
            <span className="paint-tool-name">{label}</span>
          </button>
        ))}
        <button type="button" className="paint-workspace-tool" data-testid="paint-layer-pick" aria-pressed={layerPickActive} aria-label="图层拾选" title="点选可见图层，用加选和减选调整选区" onClick={onLayerPick}>
          <ScanLine size={18} />
          <span className="paint-tool-name">图层拾选</span>
        </button>
        {!layerPickActive && <button type="button" className="paint-workspace-tool" data-testid="paint-tool-move" aria-pressed={tool === 'move'} aria-label="移动" title="移动（V）" onClick={() => onUtilityTool('move')}>
          <Move size={18} />
          <span className="paint-tool-name">移动</span>
        </button>}
        <button type="button" className="paint-workspace-tool" aria-pressed={selectionMode === 'add'} aria-label="加选" title="加选" onClick={() => onSelectionMode(selectionMode === 'add' ? 'new' : 'add')}>
          <Plus size={18} />
          <span className="paint-tool-name">加选</span>
        </button>
        <button type="button" className="paint-workspace-tool" aria-pressed={selectionMode === 'subtract'} aria-label="减选" title="减选" onClick={() => onSelectionMode(selectionMode === 'subtract' ? 'new' : 'subtract')}>
          <Minus size={18} />
          <span className="paint-tool-name">减选</span>
        </button>
        {layerPickActive && <>
          <button type="button" className="paint-workspace-tool" data-testid="paint-layer-pick-undo" disabled={!layerPickPointCount} onClick={onLayerPickUndo}>撤回上一点</button>
          <button type="button" className="paint-workspace-tool" data-testid="paint-layer-pick-accept" disabled={!layerPickCanAccept} aria-label="确认图层拾选" title="确认图层拾选并只用画笔在选区内绘制" onClick={onLayerPickAccept}>
            <span className="paint-tool-name">确认</span>
          </button>
          <button type="button" className="paint-workspace-tool" data-testid="paint-layer-pick-fill" disabled={layerPickFillDisabled} title="用当前颜色填充预览范围，可撤销" onClick={onLayerPickFill}>确认并填色</button>
          <button type="button" className="paint-workspace-tool" data-testid="paint-layer-pick-cancel" aria-label="取消图层拾选" title="取消图层拾选，保留原来的选区和像素" onClick={onLayerPickCancel}>
            <span className="paint-tool-name">取消</span>
          </button>
          <p className="paint-layer-pick-status" data-testid="paint-layer-pick-status" role={layerPickError ? 'alert' : 'status'} aria-live="polite">{layerPickError || layerPickStatus}</p>
        </>}
        {!layerPickActive && <button type="button" className="paint-workspace-tool" data-testid="paint-fill-solid" disabled={fillDisabled} aria-label={fillLabel} title={fillLabel} onClick={onFill}>
          <PaintBucket size={18} />
          <span className="paint-tool-name">{fillLabel}</span>
        </button>}
      </div>}
      <div id="paint-actions-panel" data-testid="paint-actions-menu" className="paint-actions-panel" role="region" aria-label="操作" hidden={!actionsExpanded}>
        {children}
        <details className="paint-shortcut-guide">
          <summary>键盘快捷键</summary>
          <dl>
            {SHORTCUTS.map(([name, keys]) => <div key={name}><dt>{name}</dt><dd><kbd>{keys}</kbd></dd></div>)}
          </dl>
        </details>
      </div>
      <div className="paint-session-actions" role="group" aria-label="保存与返回">
        <button type="button" data-testid="paint-save" disabled={saveDisabled} title={saveTitle} onClick={onSave}>{saveLabel}</button>
        <button type="button" data-testid="paint-close" title={closeLabel} onClick={onClose}>{closeLabel}</button>
      </div>
    </div>
  );
}
