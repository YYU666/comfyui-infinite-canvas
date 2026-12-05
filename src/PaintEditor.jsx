import React, { useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react';
import { createPortal, flushSync } from 'react-dom';
import {
  ArrowDown, ArrowUp, Blend, Brush, ChevronRight, Circle, Copy, Eraser, Eye, EyeOff, FlipHorizontal2, Folder, Image, Lasso, Layers, Locate, Lock, MoreHorizontal, Move,
  Paintbrush, PaintBucket, Pipette, RotateCw, Square, Stamp, Tablet, Trash2, Wand, ZoomIn,
} from 'lucide-react';
import {
  MAX_LAYERS, LAYER_LIMIT_MESSAGE, OUTPUT_MODES, OUTPUT_MODE_LABELS, LAYER_BLEND_MODES, LAYER_BLEND_MODE_LABELS,
  PAPER_PRESETS, BACKGROUNDS, BACKGROUND_LABELS, TEXTURES, TEXTURE_LABELS, GUIDES, GUIDE_LABELS,
  addLayer, deleteLayer, duplicateLayer, patchLayer, renameLayer, createHistory, pushHistory,
  undoHistory, redoHistory, initialPaperForBase, normalizePaintData, structurePatch,
} from './paint-document.js';
import {
  PaintBuffer, applyStroke, eraseStroke, fillPaintRegion, previewRect, scaleStamp,
  rectSelection, ellipseSelection, lassoSelection, magicWandSelection, combineSelection, invertSelection,
  fillColor, clearSelection, copySelection, moveSelectionPixels, translateBuffer,
  captureRect, restoreRect, resizeBuffers, createBuffers, toMask,
  stampVisible, tintBuffer, hsvToRgb, rgbToHsv, colorToHex, parseColor, constrainPoint, rasterShape, previewComposite,
  transformBuffer, renderTransformedPixels, sampleColor, featherSelection, growSelection, createStrokeSession, strokeTo, finishStroke,
  selectionContains, opaqueBounds, clearBuffer, countInk, offsetSelection,
} from './paint-engine.js';
import { capturePaintViewport, clientToCanvasPoint, navigatePaintView } from './paint-viewport.js';
import { createPaintChannel, lanJson, wirePaintDocument } from './paint-lan-document.js';
import { hasPaintAssets, loadPaintLayers } from './paint-load.js';
import { usePaintNavigation } from './use-paint-navigation.js';
import PaintSelectionOverlay from './PaintSelectionOverlay.jsx';
import { mergePaintLayers } from './paint-layer-merge.js';
import {
  buildPaintLayerTree, effectivePaintLayers, groupPaintLayers, isPaintGroupLocked, isPaintLayerLocked, isPaintLayerVisible, patchPaintLayerGroup,
  GROUP_BLEND_MODES, PAINT_GROUP_LOCKED, reorderPaintLayers, ungroupPaintLayers,
} from './paint-layer-groups.js';
import { deletePaintLayerGroup, duplicatePaintLayerGroup } from './paint-group-operations.js';
import { usePaintLayerGestures } from './use-paint-layer-gestures.js';
import PaintQuickPalette from './PaintQuickPalette.jsx';
import PaintBrushSample from './PaintBrushSample.jsx';
import { createPaintControls, runPaintGesture, validatePaintCommand } from './paint-command.js';
import PaintStudioControls from './PaintStudioControls.jsx';
import { usePaintMaskHandoff } from './paint-mask-handoff.js';
import { pickVisiblePaintLayers } from './paint-layer-pick.js';
import PaintLayerPickOverlay from './paint-layer-pick-overlay.jsx';
import { usePaintLayerPick } from './paint-layer-pick-selection.js';
import { paintPng } from './paint-png.js';
import { encodePaintForSave } from './paint-save-worker.js';
import { paintSelectionMaskBuffer } from './paint-qwen-export.js';
import { classifyPointerDown, coalescedPointerEvents, hoverShouldFinish, inputSourceLabel, isForeignPointer, isPalmTouch } from './paint-pointer.js';
import { parseAbr } from './paint-abr-parser.js';
import { qrSvg } from './paint-qr.js';
import { BRUSH_CATEGORIES, builtinBrushes, brushState, IMPORT_BRUSH_PARAMS } from './paint-brushes.js';
import {
  bindPaintClose, capturePaintSnapshot, createPaintLanSaveTimer, createPaintSaveController, isPaintPixelSession, reducePaintCloseGuard,
} from './paint-save.js';

const GROUP_BLEND_LABELS = { passthrough: '穿透', ...LAYER_BLEND_MODE_LABELS };
const GROUP_BLEND_SHORT = { passthrough: '通', normal: 'N', multiply: 'M', screen: 'S', add: '+', overlay: 'O', 'soft-light': 'L', darken: '暗', lighten: '亮', difference: '差', 'hard-light': '强' };

const TOOLS = [
  ['brush', '画笔', 'B', Brush], ['eraser', '橡皮', 'E', Eraser], ['picker', '吸管', 'I', Pipette], ['smudge', '涂抹', 'S', Blend],
  ['bucket', '油漆桶 · 按边界填色', 'G', PaintBucket], ['geometry', '几何', 'U', Square], ['select-rect', '矩形选区', 'M', Square],
  ['select-ellipse', '椭圆选区', '', Circle], ['select-lasso', '套索', 'L', Lasso], ['select-wand', '魔棒', 'W', Wand], ['move', '移动', 'V', Move],
];
const OVERFLOW_TOOLS = new Set(['picker', 'bucket', 'geometry']);

function loadImage(url, signal) {
  signal?.throwIfAborted();
  return new Promise((resolve, reject) => {
    const image = new window.Image();
    const cleanup = () => {
      image.onload = image.onerror = null;
      signal?.removeEventListener('abort', abort);
    };
    const abort = () => {
      cleanup();
      image.removeAttribute('src');
      reject(signal.reason);
    };
    image.crossOrigin = 'anonymous';
    image.onload = () => { cleanup(); resolve(image); };
    image.onerror = () => { cleanup(); reject(new Error('图片读取失败')); };
    signal?.addEventListener('abort', abort, { once: true });
    image.src = url;
  });
}

async function imageToBuffer(url, signal) {
  const image = await loadImage(url, signal);
  signal?.throwIfAborted();
  const canvas = document.createElement('canvas');
  canvas.width = image.naturalWidth;
  canvas.height = image.naturalHeight;
  const context = canvas.getContext('2d', { willReadFrequently: true });
  context.drawImage(image, 0, 0);
  const pixels = context.getImageData(0, 0, canvas.width, canvas.height);
  const buffer = Object.assign(Object.create(PaintBuffer.prototype), { width: pixels.width, height: pixels.height, data: pixels.data });
  canvas.width = canvas.height = 0;
  return buffer;
}

async function blobToBase64(blob) {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let text = '';
  const chunk = 0x8000;
  for (let index = 0; index < bytes.length; index += chunk) text += String.fromCharCode(...bytes.subarray(index, index + chunk));
  return btoa(text);
}

export function bufferToPngBlob(buffer) {
  return paintPng(buffer, document.createElement('canvas'));
}

const blobToBase64FromBuffer = buffer => bufferToPngBlob(buffer).then(blobToBase64);
const decodeLayer = base64 => imageToBuffer('data:image/png;base64,' + base64);
async function decodeSharedLayers(document, existing, cache) {
  const result = new Map();
  for (const layer of document.layers) {
    const current = existing.get(layer.id);
    const buffer = current && cache.get(current) === layer.pngBase64 ? current : await decodeLayer(layer.pngBase64);
    cache.set(buffer, layer.pngBase64);
    if (buffer.width !== document.paper.width || buffer.height !== document.paper.height) throw new Error('图层尺寸与画纸不符。');
    result.set(layer.id, buffer);
  }
  return result;
}
async function mergeSharedPixels(base, local, remote) {
  const [before, mine, result] = await Promise.all([base, local, remote].map(decodeLayer));
  for (let i = 0; i < before.data.length; i += 4) {
    const pixel = mine.data.subarray(i, i + 4);
    if (pixel.some((v, j) => v !== before.data[i + j])) result.data.set(pixel, i);
  }
  return blobToBase64FromBuffer(result);
}

function paintPoint(event, canvas, viewport, fallback) {
  const frame = canvas.closest('.paint-stage-frame') || canvas.parentElement;
  const local = clientToCanvasPoint(event.clientX, event.clientY, frame, viewport);
  const scaleX = canvas.width / (frame.offsetWidth || canvas.width);
  const scaleY = canvas.height / (frame.offsetHeight || canvas.height);
  const pointerType = event.pointerType || fallback?.pointerType || 'mouse';
  const pressure = pointerType === 'pen' ? (event.pressure || 0) : (event.pressure > 0 && event.pressure < 1 ? event.pressure : 1);
  return { x: local.x * scaleX, y: local.y * scaleY, pressure: pointerType === 'mouse' ? 1 : pressure, pointerType, timeStamp: event.timeStamp, tiltX: event.tiltX || 0, tiltY: event.tiltY || 0 };
}

function colorDropScope(tool, referenceMode, selection) {
  if (tool === 'bucket' || referenceMode === 'active' || referenceMode === 'layer') return 'region';
  return selection ? 'selection' : 'layer';
}

export default function PaintEditor({ commandRef, node, projectId, baseImage, swatches = [], onClose, onSave, onExtract, readOnly = false, lanRequest = false, peer = null, onMaskExport = null }) {
  const [initial] = useState(() => normalizePaintData(node.data));
  const [doc, setDoc] = useState(initial);
  const [tool, setActiveTool] = useState('brush');
  const brushMemories = useRef({});
  const lastBrushTool = useRef('brush');
  const [shape, setShape] = useState('line');
  const [brush, setBrush] = useState(() => brushState(builtinBrushes()[0]));
  const [library, setLibrary] = useState(() => builtinBrushes());
  const abrRef = useRef(null);
  const [lan, setLan] = useState(null);
  const [lanHost, setLanHost] = useState('');
  const channelRef = useRef(null);
  const syncErrorRef = useRef(null);
  const pngCache = useRef(new WeakMap());
  const editCounter = useRef(0);
  const maskSourceRevision = useRef(0);
  const layerPickActiveRef = useRef(false);
  const layerPickApi = useRef(null);
  const stopAfterSave = useRef(false);
  const startingLan = useRef(false);
  const lanStarted = useRef(false);
  const [color, setColor] = useState('#111111');
  const [background, setBackground] = useState('#ffffff');
  const [selection, setSelection] = useState(null);
  const [selectionGesture, setSelectionGesture] = useState(null);
  const [selectionMotion, setSelectionMotion] = useState(null);
  const [polygonCursor, setPolygonCursor] = useState(null);
  const [layerPickActive, setLayerPickActive] = useState(false);
  const directTouch = layerPickActive || tool.startsWith('select-') || tool === 'bucket' || tool === 'picker';
  const [selectionMode, setSelectionMode] = useState('new');
  const [message, setMessage] = useState('');
  const [palmReject, setPalmReject] = useState(true);
  const [pressureCurve, setPressureCurve] = useState('linear');
  const [sampleAll, setSampleAll] = useState(true);
  const [tolerance, setTolerance] = useState(12);
  const [expand, setExpand] = useState(0);
  const [feather, setFeather] = useState(0);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 40, y: 40 });
  const [rotation, setRotation] = useState(0);
  const [flip, setFlip] = useState(false);
  const [leftTab, setLeftTab] = useState('brush');
  const [rightTab, setRightTab] = useState('layers');
  const [extraLayers, setExtraLayers] = useState([]);
  const [selectedLayerGroups, setSelectedLayerGroups] = useState([]);
  const [groupMenuId, setGroupMenuId] = useState(null);
  const [groupRenameId, setGroupRenameId] = useState(null);
  const [groupOpacityDraft, setGroupOpacityDraft] = useState(null);
  const groupOpacityGesture = useRef(null);
  const groupOpacityPointer = useRef(null);
  const groupOpacityFrame = useRef(0);
  const groupOpacityCanvas = useRef(null);
  const groupAppearanceRef = useRef(null);
  const groupOpacityInputRef = useRef(null);
  const finishGroupOpacityRef = useRef(null);
  const [pendingGroupDelete, setPendingGroupDelete] = useState(null);
  const pendingGroupDeleteRef = useRef(null);
  const groupDeleteDialogRef = useRef(null);
  const groupDeleteKeysRef = useRef(null);
  const groupNameKeysRef = useRef(null);
  const groupNameEditRef = useRef(null);
  const layerAnchorRef = useRef(null);
  const layerListRef = useRef(null);
  const layerKeysRef = useRef(null);
  const layerDragRef = useRef(null);
  const layerScrollTimer = useRef(null);
  const [layerDrop, setLayerDrop] = useState(null);
  const [collapsedLayerGroups, setCollapsedLayerGroups] = useState(() => new Set());
  const [quickPaint, setQuickPaint] = useState(null);
  const [quickPinned, setQuickPinned] = useState(false);
  const [recentPaintColors, setRecentPaintColors] = useState([]);
  const [recentBrushIds, setRecentBrushIds] = useState([]);
  useEffect(() => {
    if (/^#[0-9a-f]{6}$/i.test(color)) {
      const hex = color.toLowerCase();
      setRecentPaintColors(last => last[0] === hex ? last : [hex, ...last.filter(item => item !== hex)].slice(0, 5));
    }
  }, [color]);
  useEffect(() => {
    if (brush.id) setRecentBrushIds(last => last[0] === brush.id ? last : [brush.id, ...last.filter(id => id !== brush.id)].slice(0, 4));
  }, [brush.id]);
  const [brushOpen, setBrushOpen] = useState(false);
  const [layersOpen, setLayersOpen] = useState(false);
  const [colorOpen, setColorOpen] = useState(false);
  const [actionsOpen, setActionsOpen] = useState(false);
  const [focusMode, setFocusMode] = useState(false);
  const [lassoMode, setLassoMode] = useState('free');
  const [eraserTip, setEraserTip] = useState(true);
  const [transform, setTransform] = useState(null);
  const [moveFrame, setMoveFrame] = useState(null);
  const [polygon, setPolygon] = useState([]);
  const [saving, setSaving] = useState(false);
  const [ink, setInk] = useState(0);
  const [thumbVersions, setThumbVersions] = useState({});
  const refreshThumb = id => setThumbVersions(versions => ({ ...versions, [id]: (versions[id] || 0) + 1 }));
  const [dirty, setDirty] = useState(false);
  const [closeGuard, setCloseGuard] = useState({ open: false, armed: false });
  const [closeError, setCloseError] = useState('');
  const assetsPending = Boolean(baseImage?.url) || hasPaintAssets(initial);
  const [loadingArt, setLoadingArt] = useState(assetsPending);
  const canvasRef = useRef(null);
  const dialogRef = useRef(null);
  const buffersRef = useRef(null);
  if (!buffersRef.current) buffersRef.current = assetsPending ? new Map() : createBuffers(initial);
  const historyRef = useRef(createHistory());
  const docRef = useRef(initial);
  const selectionRef = useRef(null);
  const drawRef = useRef(null);
  const viewportRef = useRef(null);
  const brushCursorRef = useRef(null);
  const userViewedRef = useRef(false);
  const fittingRef = useRef(false);
  const flipViewRef = useRef(null);
  const fitArtworkRef = useRef(() => false);
  const keyboardZoomRef = useRef(null);
  const createLayerRef = useRef(null);
  const clearSelectionRef = useRef(null);
  const focusToggleRef = useRef(() => {});
  const focusSnapshotRef = useRef({ brush: false, layers: false });
  const brushOpenRef = useRef(false);
  const layersOpenRef = useRef(false);
  const colorOpenRef = useRef(false);
  const focusModeRef = useRef(false);
  const paintToolRef = useRef('brush');
  const selectShapeRef = useRef('select-lasso');
  const setPanTracked = useCallback((value) => {
    if (!fittingRef.current) userViewedRef.current = true;
    setPan(value);
  }, [setPan]);
  const setZoomTracked = useCallback((value) => {
    if (!fittingRef.current) userViewedRef.current = true;
    setZoom(value);
  }, [setZoom]);
  const setRotationTracked = useCallback((value) => {
    if (!fittingRef.current) userViewedRef.current = true;
    setRotation(value);
  }, [setRotation]);
  function cancelPaintGesture() {
    const action = drawRef.current;
    try {
      if (action?.session) {
        const entry = finishStroke(action.session);
        if (entry) restoreRect(activeBuffer(), { ...entry, pixels: entry.before });
      } else if (action?.before) restoreRect(activeBuffer(), action.before);
    } finally {
      drawRef.current = null;
      pointersRef.current.clear();
      setSelectionGesture(null);
      setSelectionMotion(null);
      setMoveFrame(null);
      redraw();
    }
  }
  usePaintNavigation(canvasRef, drawRef, { pan, zoom, rotation }, setPanTracked, setZoomTracked, setRotationTracked, palmReject, directTouch, cancelPaintGesture, count => count === 2 ? undo() : redo(), event => {
    if (!readyRef.current || !['brush', 'smudge', 'eraser'].includes(toolRef.current)) return;
    const point = paintPoint(event, canvasRef.current, stageViewport(canvasRef.current), event);
    const pixel = previewRect({ ...docRef.current, outputMode: 'composite' }, buffersRef.current,
      { x: Math.round(point.x), y: Math.round(point.y), width: 1, height: 1 }, { base: baseRef.current }).pixels;
    if (pixel.length >= 4) setColor(colorToHex(Array.from(pixel)));
  });
  const spaceRef = useRef(false);
  const altRef = useRef(false);
  const clipRef = useRef(null);
  const baseRef = useRef(null);
  const pointersRef = useRef(new Map());
  const colorRef = useRef(color);
  const brushRef = useRef(brush);
  const toolRef = useRef(tool);
  function setTool(next) {
    if (['brush', 'smudge', 'eraser'].includes(next) && next !== lastBrushTool.current) {
      brushMemories.current[lastBrushTool.current] = brushRef.current;
      const remembered = brushMemories.current[next] || brushState(builtinBrushes()[0]);
      lastBrushTool.current = next;
      brushRef.current = remembered;
      setBrush(remembered);
    }
    toolRef.current = next;
    setActiveTool(next);
  }
  const layersLoadedRef = useRef(!assetsPending);
  const baseErrorRef = useRef('');
  const [loadError, setLoadError] = useState('');
  const [loadAttempt, setLoadAttempt] = useState(0);
  const paintRaf = useRef(0);
  const pendingRect = useRef(null);
  const transformRef = useRef(null);
  const polygonRef = useRef([]);
  const eraserTipRef = useRef(true);
  const lanRef = useRef(null);
  const palmRef = useRef(false);
  const inputSourceRef = useRef('鼠标');
  const inputBadgeRef = useRef(null);
  const inputFrameRef = useRef(0);
  const readyRef = useRef(!assetsPending);
  const loadPromiseRef = useRef(Promise.resolve());
  const saveRef = useRef(null);
  const onCloseRef = useRef(onClose);
  const onSaveRef = useRef(onSave);
  const readOnlyRef = useRef(readOnly);
  const directFillRef = useRef(() => {});
  const endDrawRef = useRef(null);
  const encodeAbortRef = useRef(null);
  const mountedRef = useRef(true);
  const closeGuardRef = useRef(closeGuard);
  const showModalDialog = useCallback((dialog) => {
    if (dialog && !dialog.open) dialog.showModal();
  }, []);
  const showGroupDeleteDialog = useCallback(dialog => {
    groupDeleteDialogRef.current = dialog;
    showModalDialog(dialog);
  }, [showModalDialog]);
  const onEscapeRef = useRef(null);
  const paintSaveRef = useRef(null);
  onCloseRef.current = onClose;
  onSaveRef.current = onSave;
  readOnlyRef.current = readOnly;

  if (!paintSaveRef.current) {
    const lanTimer = createPaintLanSaveTimer({
      delay: 700,
      save: () => { saveRef.current?.().catch(() => {}); },
      schedule: (callback, delay) => setTimeout(callback, delay),
      cancel: (timer) => clearTimeout(timer),
    });
    const showCloseFailure = (error) => {
      const next = reducePaintCloseGuard(closeGuardRef.current, 'failed');
      closeGuardRef.current = { open: next.open, armed: next.armed };
      setCloseGuard(closeGuardRef.current);
      setCloseError(error?.message || '保存失败');
      setMessage(error?.message || '保存失败');
    };
    const controller = createPaintSaveController({
      readOnly: () => readOnlyRef.current,
      prepare: async () => {
        await loadPromiseRef.current;
        if (!readyRef.current) throw new Error('图层尚未成功载入，请重试。');
        syncErrorRef.current = null;
        if (channelRef.current) {
          try { await channelRef.current.flush(); }
          catch (error) {
            if (peer) throw error;
            syncErrorRef.current = error;
          }
        }
        if (baseErrorRef.current && docRef.current.outputMode === 'composite' && docRef.current.baseOverlay.visible) throw new Error(baseErrorRef.current);
      },
      capture: revision => ({
        ...capturePaintSnapshot(docRef.current, buffersRef.current, revision, {
          base: docRef.current?.outputMode === 'composite' ? baseRef.current : null,
        }),
        channel: channelRef.current, sharedVersion: channelRef.current?.cleanVersion, syncError: syncErrorRef.current,
      }),
      persist: async (snapshot) => {
        if (peer) return snapshot.channel.checkpoint(snapshot.sharedVersion);
        const encode = new AbortController();
        encodeAbortRef.current = encode;
        let images;
        try {
          images = await encodePaintForSave(snapshot, encode.signal);
          encode.signal.throwIfAborted();
        } finally {
          encodeAbortRef.current = null;
        }
        await onSaveRef.current?.({
          revision: snapshot.revision,
          data: { ...snapshot.data, touched: true },
          ...images,
        });
        if (snapshot.channel) {
          try {
            if (snapshot.syncError) throw snapshot.syncError;
            await snapshot.channel.checkpoint(snapshot.sharedVersion);
          } catch (error) {
            throw new Error('已保存到此电脑，平板同步尚未确认。' + error.message);
          }
          if (stopAfterSave.current && snapshot.revision === paintSaveRef.current.controller.editRevision) {
            await lanJson('/api/paint/lan/stop', { sessionId: lanRef.current.shared.sessionId, savedVersion: snapshot.sharedVersion });
            snapshot.channel.stop();
            channelRef.current = null;
            lanRef.current = null;
            setLan(null);
          }
        }
      },
      endStroke: () => {
        lanTimer.flush();
        if (isPaintPixelSession(drawRef.current)) endDrawRef.current?.(null);
      },
      isStrokeOpen: () => isPaintPixelSession(drawRef.current),
      onAttemptStart: () => { if (mountedRef.current) setSaving(true); },
      onAttemptEnd: () => { if (mountedRef.current) setSaving(false); },
      onAwaitChoice: (error) => { if (mountedRef.current) showCloseFailure(error); },
      onChoiceResolved: () => {
        if (!mountedRef.current) return;
        closeGuardRef.current = { open: false, armed: false };
        setCloseGuard(closeGuardRef.current);
      },
    });
    paintSaveRef.current = {
      controller,
      lanTimer,
      requestClose: bindPaintClose(controller, () => { onCloseRef.current?.(); }),
    };
  }

  const markEdited = () => {
    editCounter.current++;
    maskSourceRevision.current += 1;
    channelRef.current?.noteEdit();
    paintSaveRef.current.controller.noteEdit();
    setDirty(true);
    if (layerPickActiveRef.current) layerPickApi.current?.invalidateSource();
  };
  const handleCloseGuard = (event) => {
    const next = reducePaintCloseGuard(closeGuardRef.current, event);
    if (next.decision && !paintSaveRef.current.controller.choose(next.decision)) return;
    closeGuardRef.current = { open: next.open, armed: next.armed };
    setCloseGuard(closeGuardRef.current);
  };

  useEffect(() => { docRef.current = doc; }, [doc]);
  useEffect(() => { selectionRef.current = selection; }, [selection]);
  useEffect(() => {
    if (!actionsOpen && !layersOpen) return;
    if (brushOpen) setBrushOpen(false);
    if (colorOpen) setColorOpen(false);
  }, [actionsOpen, layersOpen, brushOpen, colorOpen]);
  useEffect(() => { colorRef.current = color; }, [color]);
  useEffect(() => { brushRef.current = brush; }, [brush]);
  useEffect(() => { toolRef.current = tool; }, [tool]);
  useEffect(() => { transformRef.current = transform; }, [transform]);
  useEffect(() => { polygonRef.current = polygon; }, [polygon]);
  useEffect(() => { eraserTipRef.current = eraserTip; }, [eraserTip]);
  useEffect(() => { palmRef.current = palmReject; }, [palmReject]);
  useEffect(() => { lanRef.current = lan; }, [lan]);
  useEffect(() => { setPolygon([]); setPolygonCursor(null); }, [tool, lassoMode]);

  const previewBuffers = useRef(null);
  const layerPick = usePaintLayerPick({
    active: layerPickActive,
    projectId,
    nodeId: node.id,
    width: doc.paper.width,
    height: doc.paper.height,
    pickLayer: points => {
      const doc = docRef.current;
      const base = doc.baseOverlay;
      if (baseRef.current && base.visible && base.position === 'above' && base.opacity > 0) return null;
      return pickVisiblePaintLayers(doc, buffersRef.current, points);
    },
  });
  layerPickApi.current = layerPick;
  const paintFrame = useCallback((rect) => {
    const canvas = canvasRef.current;
    let current = docRef.current;
    if (!canvas || !current) return;
    const draft = groupOpacityGesture.current;
    if (draft?.value !== undefined) {
      current = patchPaintLayerGroup(current, draft.id, { opacity: draft.value }).doc;
    }
    if (current.localMask && current.localMask.layerId !== current.activeLayerId) {
      current = { ...current, layers: current.layers.map(layer =>
        layer.id === current.localMask.layerId ? { ...layer, visible: false } : layer) };
    }
    const sizeChanged = canvas.width !== current.paper.width || canvas.height !== current.paper.height;
    if (sizeChanged) {
      canvas.width = current.paper.width;
      canvas.height = current.paper.height;
    }
    const region = sizeChanged || !rect ? { x: 0, y: 0, width: current.paper.width, height: current.paper.height } : rect;
    // Sample fewer pixels during a whole-canvas slider preview. Commit redraws at full resolution.
    const sampleStep = draft && !rect
      ? Math.max(1, Math.ceil(Math.sqrt(region.width * region.height / 150000))) : 1;
    const patch = previewRect(current, previewBuffers.current || buffersRef.current, region,
      { base: baseRef.current, guides: true, sampleStep });
    if (!patch.width || !patch.height) return;
    const context = canvas.getContext('2d');
    const pixels = new ImageData(patch.pixels, patch.width, patch.height);
    if (sampleStep === 1) {
      context.putImageData(pixels, patch.x, patch.y);
      return;
    }
    const thumbnail = groupOpacityCanvas.current ??= document.createElement('canvas');
    if (thumbnail.width !== patch.width) thumbnail.width = patch.width;
    if (thumbnail.height !== patch.height) thumbnail.height = patch.height;
    thumbnail.getContext('2d').putImageData(pixels, 0, 0);
    context.clearRect(0, 0, canvas.width, canvas.height);
    context.drawImage(thumbnail, 0, 0, canvas.width, canvas.height);
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    return () => {
      cancelAnimationFrame(groupOpacityFrame.current);
      cancelAnimationFrame(paintRaf.current);
      cancelAnimationFrame(inputFrameRef.current);
      encodeAbortRef.current?.abort();
      if (canvas) canvas.width = canvas.height = 0;
      const thumbnail = groupOpacityCanvas.current;
      if (thumbnail) thumbnail.width = thumbnail.height = 0;
    };
  }, []);

  const updateInk = () => {
    const active = buffersRef.current.get(docRef.current.activeLayerId);
    setInk(active ? countInk(active) : 0);
  };

  const redraw = useCallback(() => {
    if (paintRaf.current) cancelAnimationFrame(paintRaf.current);
    paintRaf.current = 0;
    pendingRect.current = null;
    paintFrame(null);
  }, [paintFrame]);

  useEffect(() => {
    if (!transform) {
      if (previewBuffers.current) { previewBuffers.current = null; redraw(); }
      return;
    }
    const frame = requestAnimationFrame(() => {
      const buffers = buffersRef.current;
      const id = docRef.current.activeLayerId;
      const original = buffers.get(id);
      if (!original) return;
      const preview = original.clone();
      renderTransformedPixels(original, preview, selectionRef.current, transform);
      previewBuffers.current = new Map(buffers).set(id, preview);
      redraw();
    });
    return () => cancelAnimationFrame(frame);
  }, [transform, redraw]);

  const schedulePaint = (rect) => {
    if (!rect) { redraw(); return; }
    const current = pendingRect.current;
    pendingRect.current = current ? {
      x: Math.min(current.x, rect.x), y: Math.min(current.y, rect.y),
      width: Math.max(current.x + current.width, rect.x + rect.width) - Math.min(current.x, rect.x),
      height: Math.max(current.y + current.height, rect.y + rect.height) - Math.min(current.y, rect.y),
    } : rect;
    if (paintRaf.current) return;
    paintRaf.current = requestAnimationFrame(() => {
      paintRaf.current = 0;
      const region = pendingRect.current;
      pendingRect.current = null;
      paintFrame(region);
    });
  };

  useEffect(() => {
    let cancelled = false;
    const needLayers = !layersLoadedRef.current;
    if (needLayers) readyRef.current = false;
    setLoadError('');
    setLoadingArt(true);
    const load = new AbortController();
    const decode = url => imageToBuffer(url, load.signal);
    const job = (async () => {
      try {
        let baseError = '';
        const [layers, base] = await Promise.all([
          needLayers ? loadPaintLayers(initial, projectId, decode) : null,
          baseImage?.url ? decode(baseImage.url).catch(() => {
            baseError = '参考底图读取失败。';
            return null;
          }) : null,
        ]);
        if (cancelled) return;
        const current = docRef.current;
        if (layers) buffersRef.current = layers;
        if (base && !current.touched && !drawRef.current && !hasPaintAssets(initial)) {
          const paper = initialPaperForBase(current, base);
          if (paper.width !== current.paper.width || paper.height !== current.paper.height) {
            const next = { ...current, paper };
            buffersRef.current = resizeBuffers(buffersRef.current, next, paper.width, paper.height);
            docRef.current = next;
            setDoc(next);
          }
        }
        baseRef.current = base;
        maskSourceRevision.current += 1;
        if (layerPickActiveRef.current) layerPickApi.current?.invalidateSource();
        baseErrorRef.current = baseError;
        layersLoadedRef.current = true;
        readyRef.current = true;
        setLoadError(baseError);
        setMessage('');
        updateInk();
        redraw();
      } catch (error) {
        if (!cancelled) setLoadError(error.message || '图层读取失败。');
      } finally {
        if (!cancelled) setLoadingArt(false);
      }
    })();
    loadPromiseRef.current = job;
    return () => { cancelled = true; load.abort(); };
  }, [initial, projectId, baseImage?.url, loadAttempt, redraw]);

  useEffect(() => { redraw(); }, [doc.layers, doc.paper, doc.outputMode, doc.baseOverlay, doc.localMask?.layerId, doc.activeLayerId, redraw]);

  useEffect(() => {
    if (loadingArt) return undefined;
    const wrap = viewportRef.current;
    if (!wrap) return undefined;
    const fit = () => {
      if (!userViewedRef.current && !drawRef.current) fitArtworkRef.current(false);
    };
    const frame = requestAnimationFrame(fit);
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(fit);
    observer?.observe(wrap);
    return () => {
      cancelAnimationFrame(frame);
      observer?.disconnect();
    };
  }, [loadingArt, doc.paper.width, doc.paper.height]);

  useEffect(() => {
    const bar = dialogRef.current?.querySelector('.paint-editor-bar');
    const editor = dialogRef.current;
    if (!bar || !editor) return undefined;
    const apply = () => editor.style.setProperty('--paint-header-h', `${bar.offsetHeight}px`);
    apply();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(apply);
    observer.observe(bar);
    return () => observer.disconnect();
  }, []);

  const commitPixels = (entry, notifyCompanion = true, interactivePreview = false) => {
    if (!readyRef.current || !entry || !entry.width || !entry.height) return;
    pushHistory(historyRef.current, { ...entry, layerId: entry.layerId || docRef.current.activeLayerId });
    pngCache.current.delete(buffersRef.current.get(entry.layerId || docRef.current.activeLayerId));
    refreshThumb(entry.layerId || docRef.current.activeLayerId);
    if (!interactivePreview) paintFrame(entry);
    if (!docRef.current.touched) {
      const next = { ...docRef.current, touched: true };
      docRef.current = next;
      setDoc(next);
    }
    markEdited();
    if (!entry.layerId || entry.layerId === docRef.current.activeLayerId) {
      let delta = 0;
      for (let index = 3; index < entry.after.length; index += 4) {
        delta += Number(entry.after[index] > 0) - Number(entry.before[index] > 0);
      }
      setInk(value => value + delta);
    }
    if (notifyCompanion) publishLan({ type: 'stroke', clientId: 'desktop', layerId: entry.layerId || docRef.current.activeLayerId });
  };

  const commitDoc = (next) => {
    if (!readyRef.current || !next || next === docRef.current) return;
    replaceDoc(next);
  };
  const commitFillSettings = (patch) => {
    const current = docRef.current;
    commitDoc(normalizePaintData({ ...current, fillSettings: { ...current.fillSettings, ...patch } }));
  };
  const toggleFillReference = () => {
    const current = docRef.current;
    const id = current.activeLayerId;
    const marked = current.fillSettings.referenceMode === 'layer' && current.fillSettings.referenceLayerId === id;
    commitFillSettings(marked
      ? { referenceMode: 'visible', referenceLayerId: '' }
      : { referenceMode: 'layer', referenceLayerId: id });
  };

  const selectLayer = (id, keepSelection = false) => {
    if (!readyRef.current || !buffersRef.current.has(id)) return;
    if (!keepSelection) {
      setExtraLayers([]);
      setSelectedLayerGroups([]);
      setGroupMenuId(null);
      layerAnchorRef.current = id;
    }
    if (docRef.current.activeLayerId === id) return;
    const next = { ...docRef.current, activeLayerId: id };
    docRef.current = next;
    setDoc(next);
    markEdited();
    updateInk();
  };

  const replaceDoc = (next, bufferPatch) => {
    if (!readyRef.current) return;
    if (isPaintPixelSession(drawRef.current)) endDrawRef.current?.(null);
    const beforeDoc = docRef.current;
    if (next.localMask && !next.layers.some(layer => layer.id === next.localMask.layerId)) next = { ...next, localMask: null };
    if (next.layers.length !== beforeDoc.layers.length ||
        next.layers.some(layer => !beforeDoc.layers.some(previous => previous.id === layer.id))) {
      setExtraLayers([]);
      setSelectedLayerGroups([]);
      layerAnchorRef.current = next.activeLayerId;
    }
    const beforeBuffers = new Map();
    if (bufferPatch) for (const [id, buffer] of bufferPatch) beforeBuffers.set(id, buffersRef.current.get(id)?.clone() || null);
    pushHistory(historyRef.current, { type: 'doc', beforeDoc, afterDoc: next, bufferPatch, beforeBuffers });
    if (bufferPatch) for (const [id, buffer] of bufferPatch) {
      if (buffer) buffersRef.current.set(id, buffer);
      else buffersRef.current.delete(id);
    }
    docRef.current = next;
    setDoc(next);
    markEdited();
    updateInk();
    if (bufferPatch) {
      for (const id of bufferPatch.keys()) refreshThumb(id);
      redraw();
    }
  };

  const restoreHistoryGroupSelection = (next) => {
    const current = docRef.current;
    setSelectedLayerGroups(previous => previous.filter(id => {
      const before = current.layerGroups.find(group => group.id === id);
      const after = next.layerGroups.find(group => group.id === id);
      return before && after && before.parentId === after.parentId &&
        before.layerIds.length === after.layerIds.length &&
        before.layerIds.every((layerId, index) => layerId === after.layerIds[index]);
    }));
  };

  const undo = () => {
    if (!readyRef.current || readOnly) return;
    if (isPaintPixelSession(drawRef.current)) endDrawRef.current?.(null);
    if (transformRef.current) {
      transformRef.current = null;
      setTransform(null);
      return;
    }
    const entry = undoHistory(historyRef.current);
    if (!entry) return;
    if (entry.type === 'doc') {
      restoreHistoryGroupSelection(entry.beforeDoc);
      if (entry.bufferPatch) {
        for (const id of entry.bufferPatch.keys()) buffersRef.current.delete(id);
        for (const [id, buffer] of entry.beforeBuffers) {
          if (buffer) buffersRef.current.set(id, buffer);
          refreshThumb(id);
        }
      }
      docRef.current = entry.beforeDoc;
      setDoc(entry.beforeDoc);
    } else {
      const buffer = buffersRef.current.get(entry.layerId);
      if (buffer) restoreRect(buffer, { ...entry, pixels: entry.before });
      pngCache.current.delete(buffer);
      refreshThumb(entry.layerId);
    }
    markEdited();
    updateInk();
    redraw();
  };
  const redo = () => {
    if (!readyRef.current || readOnly) return;
    if (isPaintPixelSession(drawRef.current)) endDrawRef.current?.(null);
    if (transformRef.current) return;
    const entry = redoHistory(historyRef.current);
    if (!entry) return;
    if (entry.type === 'doc') {
      restoreHistoryGroupSelection(entry.afterDoc);
      if (entry.bufferPatch) for (const [id, buffer] of entry.bufferPatch) {
        if (buffer) buffersRef.current.set(id, buffer);
        else buffersRef.current.delete(id);
        refreshThumb(id);
      }
      docRef.current = entry.afterDoc;
      setDoc(entry.afterDoc);
    } else {
      const buffer = buffersRef.current.get(entry.layerId);
      if (buffer) restoreRect(buffer, { ...entry, pixels: entry.after });
      pngCache.current.delete(buffer);
      refreshThumb(entry.layerId);
    }
    markEdited();
    updateInk();
    redraw();
  };

  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);

  useEffect(() => {
    const previousOverflow = document.body.style.overflow;
    const previousFocus = document.activeElement;
    document.body.style.overflow = 'hidden';
    dialogRef.current?.focus();
    const onKeyDown = (event) => {
      event.stopPropagation();
      const typing = event.target instanceof Element && event.target.closest('input, textarea, select, [contenteditable="true"]');
      if (pendingGroupDeleteRef.current) {
        if (event.key === 'Escape') {
          event.preventDefault();
          cancelGroupDelete();
        }
        return;
      }
      if (groupNameKeysRef.current?.(event)) return;
      if (event.key === 'Escape' && groupOpacityGesture.current) {
        event.preventDefault();
        finishGroupOpacityRef.current?.(false);
        return;
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        onEscapeRef.current?.();
        return;
      }
      if (!readyRef.current) {
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') event.preventDefault();
        return;
      }
      if (closeGuardRef.current.open) {
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') event.preventDefault();
        return;
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
        event.preventDefault();
        saveRef.current?.().catch(() => {});
        return;
      }
      const groupStyleUndo = event.target?.closest?.('[data-paint-group-style]') &&
        (event.ctrlKey || event.metaKey) && ['z', 'y'].includes(event.key.toLowerCase());
      if (typing && !groupStyleUndo) return;
      if (event.code === 'Space') { spaceRef.current = true; event.preventDefault(); }
      if (event.key === 'Alt') altRef.current = true;
      if (!event.repeat && event.key === '\\' && !event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault();
        focusToggleRef.current();
        return;
      }
      const key = event.key.toLowerCase();
      const command = event.ctrlKey || event.metaKey;
      if (command && layerKeysRef.current(event)) return;
      if (command && event.altKey && event.shiftKey && event.code === 'KeyN') {
        event.preventDefault();
        if (!event.repeat) createLayerRef.current();
        return;
      }
      if (command && !event.altKey && ['+', '=', '-', '0', '1'].includes(key)) {
        event.preventDefault();
        if (drawRef.current) return;
        if (key === '0') fitArtworkRef.current(true);
        else keyboardZoomRef.current(key);
        return;
      }
      if ((event.altKey || command) && ['delete', 'backspace'].includes(key)) {
        event.preventDefault();
        if (!event.repeat) directFillRef.current(event.altKey ? undefined : background, undefined, event.shiftKey);
        return;
      }
      if (['delete', 'backspace'].includes(key)) {
        event.preventDefault();
        if (!event.shiftKey && groupDeleteKeysRef.current?.(event)) return;
        if (key === 'delete' && selectionRef.current && canClearWithKeyboard()) {
          commitPixels(clearSelection(activeBuffer(), selectionRef.current));
        }
        return;
      }
      if (command && key === 'z') { event.preventDefault(); finishGroupOpacityRef.current?.(); event.shiftKey ? redo() : undo(); return; }
      if (command && key === 'y') { event.preventDefault(); finishGroupOpacityRef.current?.(); redo(); return; }
      if (command && ['c', 'x', 'v', 'd', 'a', 't'].includes(key)) event.preventDefault();
      if (command && event.shiftKey && key === 'i') { event.preventDefault(); if (selectionRef.current) setSelection(invertSelection(selectionRef.current)); return; }
      if (command && key === 'a') { setSelection(rectSelection(docRef.current.paper.width, docRef.current.paper.height, 0, 0, docRef.current.paper.width - 1, docRef.current.paper.height - 1)); return; }
      if (command && key === 'd') { clearSelectionRef.current(); return; }
      if (command && key === 'c') { clipRef.current = copySelection(activeBuffer(), selectionRef.current); return; }
      if (command && key === 'x') {
        if (!canClearWithKeyboard()) return;
        clipRef.current = copySelection(activeBuffer(), selectionRef.current);
        commitPixels(clearSelection(activeBuffer(), selectionRef.current));
        return;
      }
      if (command && key === 'v') { pasteClipboard(); return; }
      if (command && key === 't') { onToggleTransform(); return; }
      if (event.key === 'Enter' && transformRef.current) {
        event.preventDefault();
        confirmTransform();
        return;
      }
      if (key === 'x' && !command) { const next = colorRef.current; setColor(background); setBackground(next); return; }
      if (key === 'd' && !command) { setColor('#000000'); setBackground('#ffffff'); return; }
      if (key === 'h' && !command) { flipViewRef.current?.(); return; }
      if (key === '[') setBrush((value) => ({ ...value, size: Math.max(1, value.size - 1) }));
      if (key === ']') setBrush((value) => ({ ...value, size: Math.min(500, value.size + 1) }));
      if (!command && !event.altKey && event.shiftKey && key === 'm') {
        event.preventDefault();
        onUtilityTool(toolRef.current === 'select-ellipse' ? 'select-rect' : 'select-ellipse');
        return;
      }
      const shortcut = { b: 'brush', e: 'eraser', i: 'picker', s: 'smudge', g: 'bucket', u: 'geometry', m: 'select-rect', l: 'select-lasso', w: 'select-wand', v: 'move' }[key];
      if (shortcut && !command) onUtilityTool(shortcut);
      if (['arrowup', 'arrowdown', 'arrowleft', 'arrowright'].includes(event.key.toLowerCase())) {
        event.preventDefault();
        const step = event.shiftKey ? 10 : 1;
        const dx = event.key === 'ArrowLeft' ? -step : event.key === 'ArrowRight' ? step : 0;
        const dy = event.key === 'ArrowUp' ? -step : event.key === 'ArrowDown' ? step : 0;
        nudge(dx, dy);
      }
    };
    const onKeyUp = (event) => {
      event.stopPropagation();
      if (event.code === 'Space') spaceRef.current = false;
      if (event.key === 'Alt') altRef.current = false;
    };
    window.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('keyup', onKeyUp, true);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('keyup', onKeyUp, true);
      previousFocus?.focus?.();
    };
  }, [background, onClose, redraw]);

  function canClearWithKeyboard() {
    const layer = activeLayer();
    return layerIsVisible() && !layer.alphaLock && !layerIsLocked() && !readOnlyRef.current &&
      !drawRef.current && !transformRef.current && !layerPickActiveRef.current;
  }

  function activeBuffer() {
    return buffersRef.current.get(docRef.current.activeLayerId);
  }
  function activeLayer() {
    return docRef.current.layers.find((layer) => layer.id === docRef.current.activeLayerId) || docRef.current.layers[0];
  }
  function layerIsLocked(id = docRef.current.activeLayerId) {
    return isPaintLayerLocked(docRef.current, id);
  }

  function layerIsVisible(id = docRef.current.activeLayerId) {
    return isPaintLayerVisible(docRef.current, id);
  }

  function rejectLockedLayer(id) {
    if (!layerIsLocked(id)) return false;
    setMessage(PAINT_GROUP_LOCKED);
    return true;
  }

  function beginTransform() {
    if (rejectLockedLayer()) return;
    const buffer = activeBuffer();
    if (!buffer) return;
    const bounds = selectionRef.current?.bounds || opaqueBounds(buffer) || { x: 0, y: 0, width: buffer.width, height: buffer.height };
    setTransform({ bounds, dx: 0, dy: 0, scaleX: 1, scaleY: 1, rotation: 0, flipH: false, flipV: false });
  }
  function confirmTransform() {
    if (!transformRef.current) return;
    const current = transformRef.current;
    transformRef.current = null;
    previewBuffers.current = null;
    setTransform(null);
    if (current.dx || current.dy || current.rotation || current.scaleX !== 1 || current.scaleY !== 1 || current.flipH || current.flipV) {
      commitPixels(transformBuffer(activeBuffer(), selectionRef.current, current));
      setSelection(null);
    }
    redraw();
  }
  function applyStructure(result) {
    if (result.error) { setMessage(result.error); return; }
    const next = normalizePaintData({ ...result.doc, touched: true });
    replaceDoc(next, structurePatch(buffersRef.current, result.buffers));
  }
  function publishLan(event) {
    if (!lanRef.current?.running || lanRef.current.shared) return;
    fetch('/api/paint/lan/publish', {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(event),
    }).catch(() => {});
  }
  function nudge(dx, dy) {
    if (rejectLockedLayer()) return;
    const buffer = activeBuffer();
    if (selectionRef.current?.bounds) {
      const moved = moveSelectionPixels(buffer, selectionRef.current, dx, dy);
      setSelection(moved.selection);
      commitPixels({ ...moved.entry, layerId: docRef.current.activeLayerId });
    } else {
      const before = captureRect(buffer, { x: 0, y: 0, width: buffer.width, height: buffer.height });
      translateBuffer(buffer, dx, dy);
      const after = captureRect(buffer, before);
      commitPixels({ type: 'pixels', ...before, before: before.pixels, after: after.pixels, layerId: docRef.current.activeLayerId });
    }
  }
  function pasteClipboard() {
    const clip = clipRef.current;
    if (!clip) return;
    const added = addLayer(docRef.current);
    if (added.error) { setMessage(added.error); return; }
    const buffer = new PaintBuffer(docRef.current.paper.width, docRef.current.paper.height);
    for (let y = 0; y < clip.height; y += 1) {
      const destination = ((clip.originY + y) * buffer.width + clip.originX) * 4;
      if (clip.originY + y >= buffer.height) break;
      buffer.data.set(clip.pixels.subarray(y * clip.width * 4, y * clip.width * 4 + Math.min(clip.width, buffer.width - clip.originX) * 4), destination);
    }
    replaceDoc(added.doc, new Map([[added.doc.activeLayerId, buffer]]));
  }

  const strokeOptions = () => ({
    selection: selectionRef.current, alphaLock: activeLayer().alphaLock, pressureCurve,
    smoothing: brushRef.current.smoothing, layerId: docRef.current.activeLayerId,
    blendMode: brushRef.current.blendMode || 'normal',
  });

  useEffect(() => {
    let cancel = false;
    (peer ? Promise.resolve({ ok: true, json: async () => ({ brushes: peer.brushes }) })
      : fetch('/api/paint/brushes', { credentials: 'same-origin' })).then(async (response) => {
      if (!response.ok) return;
      const payload = await response.json();
      const custom = [];
      for (const item of payload.brushes || []) {
        if (item.builtin || !item.stampUrl) continue;
        try {
          custom.push({ ...item, kind: 'stamp', stamp: scaleStamp(await pngStamp(item.stampUrl), 512), params: { ...IMPORT_BRUSH_PARAMS, ...(item.params || {}) } });
        } catch { /* keep the rest of the library */ }
      }
      if (!cancel) setLibrary([...builtinBrushes(), ...custom]);
    }).catch(() => {});
    return () => { cancel = true; };
  }, []);

  const decodeBrushFile = async file => {
    const url = URL.createObjectURL(file);
    try { return await pngStamp(url); }
    finally { URL.revokeObjectURL(url); }
  };

  const importBrushFile = async (file) => {
    if (!file) return;
    if (file.size > 50 * 1024 * 1024) { setMessage('笔刷文件超过 50 MiB，已拒绝解析。'); return; }
    try {
      const parsed = file.name.toLowerCase().endsWith('.png')
        ? { ok: true, stamps: [{ ...(await decodeBrushFile(file)), name: file.name.replace(/\.png$/i, '') || '导入笔尖' }], message: '成功导入 1 个笔尖图案，已接入统一压感笔刷引擎；PS 私有双重画笔/湿边参数已忽略' }
        : parseAbr(new Uint8Array(await file.arrayBuffer()));
      if (!parsed.ok) { setMessage(parsed.error); return; }
      const saved = [];
      for (const stamp of parsed.stamps) {
        if (peer) {
          saved.push({ id: 'br_local_' + Math.random().toString(36).slice(2), name: stamp.name || '导入笔尖', kind: 'stamp', stamp, params: { ...IMPORT_BRUSH_PARAMS } });
          continue;
        }
        const pngBase64 = await stampPngBase64(stamp);
        const response = await fetch('/api/paint/brushes', {
          method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: stamp.name || '导入笔尖', group: '导入', pngBase64, params: { ...IMPORT_BRUSH_PARAMS, size: Math.max(1, Math.min(500, Math.max(stamp.width, stamp.height))) } }),
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.message || '笔刷保存失败。');
        saved.push({ ...payload, kind: 'stamp', stamp, params: payload.params });
      }
      setLibrary((current) => [...current, ...saved]);
      if (saved[0]) setBrush(brushState({ ...saved[0], stamp: saved[0].stamp }));
      setMessage(parsed.message);
    } catch (error) {
      setMessage(error.message || '笔刷导入失败。');
    }
  };

  const stageViewport = (canvas) => capturePaintViewport(canvas?.closest?.('.paint-stage-frame') || canvas?.parentElement);
  function locateDrop(clientX, clientY) {
    const canvas = canvasRef.current;
    if (!canvas || document.elementFromPoint(clientX, clientY) !== canvas) return null;
    return paintPoint({ clientX, clientY }, canvas, stageViewport(canvas));
  }
  function fillAt(point, threshold = tolerance) {
    if (!point || !readyRef.current || readOnlyRef.current || closeGuardRef.current.open ||
        drawRef.current || transformRef.current || layerPickActiveRef.current) return;
    if (rejectLockedLayer()) return;
    if (!layerIsVisible()) { setMessage('请先显示要上色的图层'); return; }
    const entry = fillPaintRegion(docRef.current, buffersRef.current, docRef.current.activeLayerId,
      point.x, point.y, colorRef.current, {
        tolerance: threshold, expand, selection: selectionRef.current, base: baseRef.current,
      });
    if (entry) commitPixels(entry);
    setTolerance(threshold);
  }
  const noteInput = (event, eraserEnd = false) => {
    const label = inputSourceLabel(event, eraserEnd);
    if (label === inputSourceRef.current) return;
    inputSourceRef.current = label;
    if (inputFrameRef.current) return;
    inputFrameRef.current = requestAnimationFrame(() => {
      inputFrameRef.current = 0;
      if (inputBadgeRef.current) inputBadgeRef.current.textContent = inputSourceRef.current;
    });
  };
  const endPointer = (event) => {
    const action = drawRef.current;
    drawRef.current = null;
    if (event?.pointerId != null) pointersRef.current.delete(event.pointerId);
    if (!action || action.kind === 'pan' || String(action.kind || '').startsWith('transform')) return;
    const canvas = canvasRef.current;
    const point = event && canvas
      ? paintPoint(event, canvas, action.viewport, event)
      : (action.end || action.points?.at(-1) || action.last || action.start);
    if (!point) return;
    if (action.kind === 'layer-pick') {
      if (!event || event.type === 'pointercancel' || event.type === 'lostpointercapture') return;
      if (Math.hypot(point.x - action.start.x, point.y - action.start.y) > 12) return;
      if (!layerPickApi.current?.addPoint(point.x, point.y, selectionMode)) setMessage('请点在画面内');
      return;
    }
    if (action.kind.startsWith('select') || action.kind === 'tap-tool') {
      setSelectionGesture(null);
      setSelectionMotion(null);
      if (!event || event.type === 'pointercancel' || event.type === 'lostpointercapture') return;
    }
    if (action.kind === 'select-offset') {
      setSelection(offsetSelection(action.selection, point.x - action.start.x, point.y - action.start.y));
      return;
    }
    if (action.kind === 'tap-tool') {
      if (Math.hypot(event.clientX - action.x, event.clientY - action.y) <= 10) action.apply();
      return;
    }
    if (action.kind === 'brush' || action.kind === 'eraser' || action.kind === 'smudge') {
      if (action.session && event?.type === 'pointerup' && action.last &&
          Math.hypot(point.x - action.last.x, point.y - action.last.y) > 0.1) {
        const finalMove = strokeTo(action.session, { ...point, pressure: action.last.pressure });
        if (finalMove?.width && finalMove.height) schedulePaint(finalMove);
      }
      const entry = action.session ? finishStroke(action.session) : action.entry;
      if (entry) {
        if (action.session?.lastDirty?.width && action.session.lastDirty.height) schedulePaint(action.session.lastDirty);
        commitPixels(entry, true, Boolean(action.session));
      }
      else updateInk();
      return;
    }
    if (action.kind === 'geometry') {
      restoreRect(activeBuffer(), { ...action.before, pixels: action.before.pixels });
      const entry = rasterShape(activeBuffer(), shape, action.start, action.end || point, brushRef.current, colorRef.current, { ...strokeOptions(), shift: action.shift });
      commitPixels(entry);
      return;
    }
    if (action.kind === 'move') {
      setMoveFrame(null);
      restoreRect(activeBuffer(), { ...action.before, pixels: action.before.pixels });
      const dx = point.x - action.start.x, dy = point.y - action.start.y;
      if (action.selection?.bounds) {
        const moved = moveSelectionPixels(activeBuffer(), action.selection, dx, dy);
        setSelection(moved.selection);
        commitPixels(moved.entry);
      } else {
        translateBuffer(activeBuffer(), dx, dy);
        const after = captureRect(activeBuffer(), action.before);
        commitPixels({ type: 'pixels', ...action.before, before: action.before.pixels, after: after.pixels });
      }
      return;
    }
    if (action.kind === 'select-wand') {
      const sample = sampleAll ? previewComposite({ ...docRef.current, outputMode: 'composite' }, buffersRef.current, { base: baseRef.current }) : activeBuffer();
      const next = magicWandSelection(sample, point.x, point.y, tolerance);
      setSelection(combineSelection(selectionRef.current, next, action.mode));
      return;
    }
    if (action.kind === 'select-lasso') {
      const next = lassoSelection(docRef.current.paper.width, docRef.current.paper.height, action.points);
      setSelection(combineSelection(selectionRef.current, next, action.mode));
      return;
    }
    if (action.kind === 'select-rect' || action.kind === 'select-ellipse') {
      const end = constrainPoint(action.start, action.end || point, action.kind === 'select-ellipse' ? 'ellipse' : 'rect', Boolean(event?.shiftKey));
      const next = action.kind === 'select-ellipse'
        ? ellipseSelection(docRef.current.paper.width, docRef.current.paper.height, action.start.x, action.start.y, end.x, end.y)
        : rectSelection(docRef.current.paper.width, docRef.current.paper.height, action.start.x, action.start.y, end.x, end.y);
      setSelection(combineSelection(selectionRef.current, next, action.mode));
    }
  };
  endDrawRef.current = endPointer;
  useEffect(() => {
    const onBlur = () => {
      spaceRef.current = false;
      altRef.current = false;
      pointersRef.current.clear();
      if (drawRef.current) endDrawRef.current?.(null);
      drawRef.current = null;
      pointersRef.current.clear();
    };
    window.addEventListener('blur', onBlur);
    return () => window.removeEventListener('blur', onBlur);
  }, []);

  const onPointerDown = (event) => {
    if (readOnly || !readyRef.current) return;
    if (transformRef.current) { confirmTransform(); return; }
    const actionKind = classifyPointerDown(event);
    noteInput(event, actionKind === 'eraser');
    if (actionKind === 'ignore') {
      event.preventDefault?.();
      return;
    }
    const canvas = canvasRef.current;
    const viewport = stageViewport(canvas);
    const drawing = Boolean(drawRef.current && drawRef.current.kind !== 'pan');
    if (isPalmTouch(palmRef.current, event.pointerType, drawing)) return;
    if (layerPickActiveRef.current || !(palmRef.current && event.pointerType === 'touch')) pointersRef.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (actionKind === 'pan' || spaceRef.current || pointersRef.current.size >= 2) {
      if (drawRef.current?.session) {
        const entry = finishStroke(drawRef.current.session);
        if (entry) commitPixels(entry);
      }
      try { canvas?.setPointerCapture?.(event.pointerId); } catch { /* synthetic pointer events */ }
      drawRef.current = { kind: 'pan', pointerId: event.pointerId, x: event.clientX, y: event.clientY, pan: { ...pan }, viewport };
      return;
    }
    if (palmRef.current && event.pointerType === 'touch' && !directTouch && !layerPickActiveRef.current) return;
    if (isForeignPointer(drawRef.current?.pointerId, event.pointerId)) return;
    dismissPanels();
    try { canvas?.setPointerCapture?.(event.pointerId); } catch { /* synthetic pointer events */ }
    const point = paintPoint(event, canvas, viewport, event);
    if (layerPickActiveRef.current && actionKind !== 'eraser') {
      drawRef.current = { kind: 'layer-pick', pointerId: event.pointerId, viewport, start: point };
      return;
    }
    const currentTool = actionKind === 'eraser' ? 'eraser' : (altRef.current ? 'picker' : toolRef.current);
    if (!currentTool.startsWith('select') && currentTool !== 'picker') {
      if (rejectLockedLayer()) return;
      if (!layerIsVisible()) {
        setMessage('请先显示要编辑的图层');
        return;
      }
    }
    if (currentTool === 'eraser' && activeLayer().alphaLock) { setMessage('请先解除透明像素锁定再擦除'); return; }
    if (['select-rect', 'select-ellipse', 'select-lasso'].includes(currentTool) && selectionMode === 'new' && !event.shiftKey && !event.altKey && selectionContains(selectionRef.current, point.x, point.y) && !(currentTool === 'select-lasso' && lassoMode === 'polygon')) {
      drawRef.current = { kind: 'select-offset', pointerId: event.pointerId, viewport, start: point, selection: selectionRef.current };
      return;
    }
    function applyTap(callback) {
      if (event.pointerType !== 'touch') { callback(); return; }
      drawRef.current = { kind: 'tap-tool', pointerId: event.pointerId, viewport, start: point, x: event.clientX, y: event.clientY, apply: callback };
    }
    if (currentTool === 'select-lasso' && lassoMode === 'polygon') {
      applyTap(() => {
        const existing = polygonRef.current;
        if (existing.length >= 3 && Math.hypot(point.x - existing[0].x, point.y - existing[0].y) < 8) {
          const next = lassoSelection(docRef.current.paper.width, docRef.current.paper.height, existing);
          setSelection(combineSelection(selectionRef.current, next, event.shiftKey ? 'add' : event.altKey ? 'subtract' : selectionMode));
          setPolygon([]);
          return;
        }
        setPolygon([...existing, point]);
      });
      return;
    }
    if (currentTool === 'picker') {
      const pixel = sampleAll ? previewRect(docRef.current, buffersRef.current, { x: Math.round(point.x), y: Math.round(point.y), width: 1, height: 1 }, { base: baseRef.current }).pixels
        : sampleColor(activeBuffer(), point.x, point.y);
      applyTap(() => { if (pixel.length >= 4) setColor(colorToHex(Array.from(pixel))); });
      return;
    }
    if (currentTool === 'bucket') {
      applyTap(() => fillAt(point));
      return;
    }
    if (currentTool.startsWith('select')) {
      drawRef.current = { kind: currentTool, pointerId: event.pointerId, viewport, start: point, points: [point], mode: event.shiftKey ? 'add' : event.altKey ? 'subtract' : selectionMode };
      return;
    }
    if (currentTool === 'move') {
      const before = captureRect(activeBuffer(), { x: 0, y: 0, width: activeBuffer().width, height: activeBuffer().height });
      const bounds = selectionRef.current?.bounds || opaqueBounds(activeBuffer());
      drawRef.current = { kind: 'move', pointerId: event.pointerId, viewport, start: point, last: point, before, bounds, selection: selectionRef.current };
      return;
    }
    if (currentTool === 'geometry') {
      const before = captureRect(activeBuffer(), { x: 0, y: 0, width: activeBuffer().width, height: activeBuffer().height });
      drawRef.current = { kind: 'geometry', pointerId: event.pointerId, viewport, start: point, before };
      return;
    }
    const brushForStroke = currentTool === 'eraser' && !eraserTipRef.current ? { ...brushRef.current, stamp: null, kind: 'round' } : brushRef.current;
    const session = createStrokeSession(activeBuffer(), brushForStroke, colorRef.current, {
      ...strokeOptions(), smudge: currentTool === 'smudge', eraser: currentTool === 'eraser', eraserTip: eraserTipRef.current,
      roundSparseSamples: point.pointerType === 'touch' ||
        (point.pointerType === 'pen' && (Boolean(peer) || typeof event.nativeEvent?.getCoalescedEvents !== 'function')),
    });
    drawRef.current = { kind: currentTool, pointerId: event.pointerId, viewport, temporaryEraser: actionKind === 'eraser', last: point, session };
    if (session) {
      const firstDirty = strokeTo(session, point);
      if (firstDirty?.width && firstDirty?.height) paintFrame(firstDirty);
    }
  };

  const moveBrushCursor = (event) => {
    const node = brushCursorRef.current;
    const canvas = canvasRef.current;
    if (!node || !canvas) return;
    const pointerType = event.pointerType || 'mouse';
    const toolName = toolRef.current;
    const blocked = event.target instanceof Element && event.target.closest('.paint-stage-hud, .paint-transform-bar, .paint-transform');
    const show = (toolName === 'brush' || toolName === 'eraser' || toolName === 'smudge')
      && (pointerType === 'mouse' || pointerType === 'pen')
      && !blocked;
    if (!show) {
      node.classList.remove('is-on');
      canvas.style.cursor = '';
      return;
    }
    const frame = canvas.closest('.paint-stage-frame');
    const point = paintPoint(event, canvas, capturePaintViewport(frame), event);
    const size = Math.max(1, Number(brushRef.current?.size) || 1);
    node.classList.add('is-on');
    node.dataset.tool = toolName;
    node.style.width = `${size}px`;
    node.style.height = `${size}px`;
    node.style.transform = `translate(${point.x - size / 2}px, ${point.y - size / 2}px)`;
    canvas.style.cursor = 'none';
  };
  const hideBrushCursor = () => {
    brushCursorRef.current?.classList.remove('is-on');
    if (canvasRef.current) canvasRef.current.style.cursor = '';
  };

  const onPointerMove = (event) => {
    const canvas = canvasRef.current;
    const action = drawRef.current;
    if (!action || !canvas) {
      if (!action) noteInput(event, false);
      if (!action && canvas && polygonRef.current.length) setPolygonCursor(paintPoint(event, canvas, stageViewport(canvas), event));
      return;
    }
    if (isForeignPointer(action.pointerId, event.pointerId)) return;
    noteInput(event, action.temporaryEraser || action.kind === 'eraser');
    if (hoverShouldFinish(action.kind, event.buttons)) {
      endPointer(event);
      pointersRef.current.clear();
      return;
    }
    if (!action.viewport) action.viewport = stageViewport(canvas);
    if (action.kind === 'pan') {
      setPanTracked({ x: action.pan.x + event.clientX - action.x, y: action.pan.y + event.clientY - action.y });
      return;
    }
    const samples = coalescedPointerEvents(event);
    const point = paintPoint(samples[samples.length - 1], canvas, action.viewport, event);
    if (action.kind === 'move') {
      action.last = point;
      if (action.bounds) setMoveFrame({ ...action.bounds, x: action.bounds.x + Math.round(point.x - action.start.x), y: action.bounds.y + Math.round(point.y - action.start.y) });
      return;
    }
    if (action.kind === 'select-offset') {
      const dx = point.x - action.start.x;
      const dy = point.y - action.start.y;
      setSelectionMotion({ base: action.selection, dx: Math.round(dx), dy: Math.round(dy) });
      return;
    }
    if (action.kind === 'brush' || action.kind === 'eraser' || action.kind === 'smudge') {
      let batch = null;
      const absorb = (rect) => {
        if (!rect?.width || !rect?.height) return;
        batch = batch ? {
          x: Math.min(batch.x, rect.x),
          y: Math.min(batch.y, rect.y),
          width: Math.max(batch.x + batch.width, rect.x + rect.width) - Math.min(batch.x, rect.x),
          height: Math.max(batch.y + batch.height, rect.y + rect.height) - Math.min(batch.y, rect.y),
        } : rect;
      };
      for (const sample of samples) {
        const next = paintPoint(sample, canvas, action.viewport, event);
        action.last = next;
        absorb(strokeTo(action.session, next));
      }
      if (batch) schedulePaint(batch);
      return;
    }
    if (String(action.kind).startsWith('select') && action.kind !== 'select-wand') {
      action.points.push(point);
      action.end = point;
      const kind = action.kind === 'select-lasso' ? 'freehand' : action.kind.slice(7);
      setSelectionGesture({ kind, start: action.start, points: action.points, end: constrainPoint(action.start, point, kind, event.shiftKey) });
      return;
    }
    if (action.kind === 'geometry') {
      restoreRect(activeBuffer(), { ...action.before, pixels: action.before.pixels });
      rasterShape(activeBuffer(), shape, action.start, point, brushRef.current, colorRef.current, { ...strokeOptions(), shift: event.shiftKey });
      redraw();
      action.end = point;
      action.shift = event.shiftKey;
    }
  };

  const onPointerUp = (event) => {
    if (isForeignPointer(drawRef.current?.pointerId, event.pointerId)) {
      pointersRef.current.delete(event.pointerId);
      return;
    }
    endPointer(event);
  };

  const updatePaper = (patch) => {
    if (!readyRef.current) return;
    const paper = { ...doc.paper, ...patch };
    const next = { ...doc, paper };
    if (paper.width !== doc.paper.width || paper.height !== doc.paper.height) {
      buffersRef.current = resizeBuffers(buffersRef.current, next, paper.width, paper.height);
      setSelection(null); setPolygon([]);
    }
    docRef.current = next;
    setDoc(next);
    markEdited();
  };

  const save = () => {
    if (readOnlyRef.current || closeGuardRef.current.open) return Promise.resolve(false);
    finishGroupOpacityRef.current?.();
    if (transformRef.current) confirmTransform();
    return paintSaveRef.current.controller.save({ force: true }).then((result) => {
      if (!mountedRef.current) return true;
      setDirty(result.dirty);
      setMessage(result.dirty ? '已保存，仍有新的修改' : '已保存到项目素材');
      return true;
    }).catch((error) => {
      if (mountedRef.current) {
        setDirty(true);
        setMessage(error?.message || '保存失败');
      }
      throw error;
    });
  };
  saveRef.current = save;

  const requestClose = () => {
    finishGroupOpacityRef.current?.();
    if (transformRef.current) confirmTransform();
    if (channelRef.current && !paintSaveRef.current.controller.choosing) paintSaveRef.current.controller.noteEdit();
    if (!peer && channelRef.current) stopAfterSave.current = true;
    return paintSaveRef.current.requestClose().finally(() => { stopAfterSave.current = false; });
  };
  onEscapeRef.current = () => {
    if (dialogRef.current?.querySelector('.paint-color-well[data-dragging]')) return;
    if (closeGuardRef.current.open) {
      handleCloseGuard('escape');
      return;
    }
    if (quickPaintVisible) { closeQuickPaint(); return; }
    if (groupMenuId) { setGroupMenuId(null); return; }
    if (actionsOpen || brushOpenRef.current || layersOpenRef.current) { dismissPanels(); return; }
    if (transformRef.current) { setTransform(null); return; }
    if (polygonRef.current.length) { setPolygon([]); return; }
    if (layerPickActiveRef.current) {
      layerPickApi.current?.cancel();
      layerPickActiveRef.current = false;
      setLayerPickActive(false);
      return;
    }
    if (selectionRef.current) { setSelection(null); return; }
    requestClose();
  };

  const applyRemoteStroke = (stroke) => {
    if (!stroke || layerIsLocked(stroke.layerId) || !layerIsVisible(stroke.layerId)) return;
    if (stroke?.tool === 'bucket') {
      const point = stroke.points?.length === 1 ? stroke.points[0] : null;
      if (!point) return;
      const fill = stroke.fill && typeof stroke.fill === 'object' ? stroke.fill : {};
      const entry = fillPaintRegion(docRef.current, buffersRef.current, stroke.layerId, point.x, point.y, stroke.color || '#111111', {
        base: baseRef.current,
        sampleAll: fill.sampleAll !== false,
        tolerance: fill.tolerance ?? 12,
        expand: fill.expand ?? 0,
        selection: null,
      });
      if (!entry) return;
      commitPixels(entry, false);
      publishLan({
        type: 'stroke',
        clientId: stroke.clientId || 'tablet',
        layerId: stroke.layerId,
        tool: 'bucket',
        color: stroke.color || '#111111',
        points: [{ x: point.x, y: point.y, pressure: Number.isFinite(Number(point.pressure)) ? Number(point.pressure) : 1 }],
        fill: {
          sampleAll: fill.sampleAll !== false,
          tolerance: fill.tolerance ?? 12,
          expand: fill.expand ?? 0,
        },
      });
      return;
    }
    const buffer = buffersRef.current.get(stroke.layerId);
    if (!buffer || !stroke.points?.length) return;
    const preset = library.find((item) => item.id === stroke.brushId);
    const remoteBrush = { ...(preset ? brushState(preset) : brushRef.current), ...(stroke.params || {}), stamp: preset?.stamp || brushRef.current.stamp || null };
    const entry = stroke.tool === 'eraser'
      ? eraseStroke(buffer, stroke.points, remoteBrush, { layerId: stroke.layerId })
      : applyStroke(buffer, stroke.points, remoteBrush, stroke.color || '#111111', { layerId: stroke.layerId, blendMode: remoteBrush.blendMode || 'normal' });
    commitPixels(entry);
  };

  const encodeBuffer = async buffer => {
    const cache = pngCache.current;
    if (cache.has(buffer)) return cache.get(buffer);
    const pending = blobToBase64FromBuffer(buffer);
    cache.set(buffer, pending);
    try {
      const png = await pending;
      if (cache.get(buffer) === pending) cache.set(buffer, png);
      return png;
    } catch (error) {
      if (cache.get(buffer) === pending) cache.delete(buffer);
      throw error;
    }
  };
  const captureWire = () => wirePaintDocument(docRef.current, buffersRef.current, encodeBuffer);
  const syncInitial = peer || lan?.shared;
  usePaintMaskHandoff(lan?.shared?.sessionId, node.id, onMaskExport);
  useEffect(() => {
    if (!syncInitial) return;
    const channel = createPaintChannel({
      tablet: Boolean(peer), initial: syncInitial, capture: captureWire,
      busy: () => !readyRef.current || Boolean(drawRef.current || transformRef.current || polygonRef.current.length || layerDragRef.current),
      decode: wire => decodeSharedLayers(wire, buffersRef.current, pngCache.current), mergePixels: mergeSharedPixels,
      apply: (wire, buffers) => {
        const next = normalizePaintData({ ...docRef.current, ...wire, touched: true });
        const patch = structurePatch(buffersRef.current, buffers);
        const beforeBuffers = new Map();
        const bufferPatch = new Map();
        for (const [id, after] of patch) {
          beforeBuffers.set(id, buffersRef.current.get(id)?.clone() || null);
          bufferPatch.set(id, after?.clone() || null);
        }
        pushHistory(historyRef.current, { type: 'doc', beforeDoc: docRef.current, afterDoc: next, beforeBuffers, bufferPatch });
        buffersRef.current = buffers;
        const resized = docRef.current.paper.width !== next.paper.width || docRef.current.paper.height !== next.paper.height;
        if (resized) setSelection(null);
        maskSourceRevision.current += 1;
        if (layerPickActiveRef.current) layerPickApi.current?.invalidateSource();
        docRef.current = next;
        setDoc(next);
        paintSaveRef.current.controller.noteEdit();
        setDirty(true);
        updateInk();
        for (const layer of next.layers) refreshThumb(layer.id);
        redraw();
      },
      changed: () => paintSaveRef.current.lanTimer.kick(),
    });
    channelRef.current = channel;
    if (!peer) {
      if (editCounter.current !== syncInitial.editAtStart) channel.noteEdit();
      paintSaveRef.current.lanTimer.kick();
    }
    const timer = setInterval(() => channel.tick().catch(error => {
      if (channelRef.current === channel) setMessage(current => current.startsWith('已保存到此电脑') ? current : error.message);
    }), 500);
    return () => { clearInterval(timer); channel.stop(); channelRef.current = null; };
  }, [syncInitial]);

  const connectLan = async () => {
    if (peer || readOnly || !readyRef.current || startingLan.current) return;
    setRightTab('lan');
    setLayersOpen(true);
    setBrushOpen(false);
    setActionsOpen(false);
    setFocusMode(false);
    if (lanRef.current?.running) return;
    startingLan.current = true;
    try {
      const editAtStart = editCounter.current;
      const wire = await captureWire();
      const brushes = [];
      for (const item of library) {
        brushes.push({ id: item.id, name: item.name, kind: item.kind || '', params: item.params || {}, stampPngBase64: item.stamp ? await stampPngBase64(item.stamp) : '' });
      }
      const response = await fetch('/api/paint/lan/start', {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...wire, nodeId: node.id,
          basePngBase64: baseRef.current ? await encodeBuffer(baseRef.current) : '',
          brushes, bindHost: '0.0.0.0',
        }),
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.message || '无法开启局域网画板。');
      if (!mountedRef.current) {
        await lanJson('/api/paint/lan/stop', { sessionId: payload.sessionId });
        return;
      }
      const shared = { document: wire, version: 0, savedVersion: -1, sessionId: payload.sessionId, editAtStart };
      if (!shared.sessionId) throw new Error('局域网服务需要更新后重新启动。');
      const connected = { ...payload, shared };
      lanRef.current = connected;
      setLan(connected);
      setRightTab('lan');
      setLayersOpen(true);
      if (focusModeRef.current) {
        setBrushOpen(focusSnapshotRef.current.brush);
        setFocusMode(false);
      }
      setLanHost(payload.hosts?.[0]?.address || '127.0.0.1');
      setMessage('局域网画板已开启，等待平板配对。');
    } catch (error) { setMessage(error.message); }
    finally { startingLan.current = false; }
  };

  useEffect(() => () => {
    paintSaveRef.current?.lanTimer.flush();
    if (lanRef.current?.running) lanJson('/api/paint/lan/stop', { sessionId: lanRef.current.shared.sessionId }).catch(() => {});
  }, []);

  useEffect(() => {
    if (!lanRequest || lanStarted.current || !readyRef.current || loadingArt) return;
    lanStarted.current = true;
    setRightTab('lan');
    setLayersOpen(true);
    setFocusMode(false);
    connectLan();
  }, [lanRequest, loadingArt]);

  useEffect(() => {
    if (!lan?.running || lan.shared) return undefined;
    let stop = false;
    const timer = setInterval(async () => {
      try {
        const response = await fetch('/api/paint/lan/poll', { credentials: 'same-origin' });
        if (!response.ok || stop) return;
        const payload = await response.json();
        if (stop) return;
        for (const stroke of payload.strokes || []) applyRemoteStroke(stroke);
        for (const command of payload.commands || []) {
          if (command.type === 'undo') undo();
          else if (command.type === 'redo') redo();
          else if (command.type === 'switchLayer') selectLayer(command.layerId);
          else if (command.type === 'toggleVisible') commitDoc(patchLayer(docRef.current, command.layerId, { visible: command.visible !== false }).doc);
          else if (command.type === 'opacity') commitDoc(patchLayer(docRef.current, command.layerId, { opacity: Number(command.opacity) || 0 }).doc);
          else if (command.type === 'clearLayer') {
            const buffer = buffersRef.current.get(command.layerId);
            if (buffer && !layerIsLocked(command.layerId)) commitPixels({ ...clearBuffer(buffer), layerId: command.layerId });
          }
          publishLan({ ...command, clientId: command.clientId || 'tablet' });
        }
        if ((payload.strokes || []).length) paintSaveRef.current.lanTimer.kick();
      } catch { /* the companion can reconnect on the next poll */ }
    }, 400);
    return () => { stop = true; clearInterval(timer); paintSaveRef.current?.lanTimer.flush(); };
  }, [lan?.running]);

  const lanUrl = lan?.running ? `http://${lanHost || '127.0.0.1'}:${lan.port}/companion?code=${lan.code}` : '';

  const extract = async (mode) => {
    if (!readyRef.current) return;
    try {
      const layer = activeLayer();
      const buffer = buffersRef.current.get(layer.id);
      const blob = await bufferToPngBlob(mode === 'mask' ? toMask(buffer) : buffer);
      if (peer) {
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = layer.name + (mode === 'mask' ? '-遮罩.png' : '.png');
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        setMessage('已导出当前图层。');
        return;
      }
      await onExtract({ blob, mode, title: layer.name });
      setMessage(mode === 'mask' ? '已拆出黑白遮罩节点' : '已拆出透明图层节点');
    } catch (error) {
      setMessage(error.message || '拆出图层失败');
    }
  };

  const saveCustomBrush = async () => {
    if (!brush.id?.startsWith('br_')) { setMessage('内置笔刷不能覆盖，请先导入笔尖。'); return; }
    if (peer) {
      setLibrary(current => current.map(item => item.id === brush.id ? { ...item, params: { ...brush, stamp: undefined } } : item));
      setMessage('已保存到本次平板会话。');
      return;
    }
    const response = await fetch(`/api/paint/brushes/${brush.id}`, {
      method: 'PATCH', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: brush.name, params: { ...brush, stamp: undefined } }),
    });
    const payload = await response.json();
    if (!response.ok) { setMessage(payload.message || '笔刷参数保存失败。'); return; }
    setMessage('已保存笔刷参数预设。');
  };
  const deleteCustomBrush = async () => {
    if (!brush.id?.startsWith('br_')) { setMessage('内置笔刷不能删除。'); return; }
    if (peer) {
      setLibrary(current => current.filter(item => item.id !== brush.id));
      setBrush(brushState(builtinBrushes()[0]));
      return;
    }
    const response = await fetch(`/api/paint/brushes/${brush.id}`, { method: 'DELETE', credentials: 'same-origin' });
    const payload = await response.json();
    if (!response.ok) { setMessage(payload.message || '删除笔刷失败。'); return; }
    setLibrary((current) => current.filter((item) => item.id !== brush.id));
    setBrush(brushState(builtinBrushes()[0]));
    setMessage('已删除自定义笔刷。');
  };
  const hsv = rgbToHsv(...parseColor(color));
  const colorWell = /^#[0-9a-fA-F]{6}$/.test(color) ? color.toLowerCase() : '#111111';
  const brushOpacity = brush.opacity ?? 100;
  brushOpenRef.current = brushOpen;
  layersOpenRef.current = layersOpen;
  colorOpenRef.current = colorOpen;
  focusModeRef.current = focusMode;
  if (tool === 'brush' || tool === 'smudge' || tool === 'eraser') paintToolRef.current = tool;
  if (tool.startsWith('select-')) selectShapeRef.current = tool;
  const brushVisible = brushOpen && !layersOpen && !actionsOpen && !focusMode;
  const layersVisible = layersOpen && !actionsOpen && !focusMode;
  const colorVisible = colorOpen && brushVisible;
  fitArtworkRef.current = (manual) => {
    const wrap = viewportRef.current || canvasRef.current?.closest('.paint-stage-wrap');
    const paper = docRef.current?.paper;
    if (!wrap || !paper?.width || !paper?.height || wrap.clientWidth < 8 || wrap.clientHeight < 8) return false;
    const pad = 48;
    const nextZoom = Math.max(0.01, Math.min(8, Math.min((wrap.clientWidth - pad) / paper.width, (wrap.clientHeight - pad) / paper.height)));
    if (manual) userViewedRef.current = false;
    fittingRef.current = true;
    setZoom(nextZoom);
    setPan({
      x: (wrap.clientWidth - paper.width * nextZoom) / 2 + (flip ? paper.width * nextZoom : 0),
      y: (wrap.clientHeight - paper.height * nextZoom) / 2,
    });
    if (manual) setRotation(0);
    fittingRef.current = false;
    return true;
  };
  const centerViewChange = (nextZoom, nextRotation) => {
    const wrap = viewportRef.current;
    if (!wrap) return;
    const center = { x: wrap.clientWidth / 2, y: wrap.clientHeight / 2 };
    const next = navigatePaintView({ zoom, pan, rotation }, center, center, nextZoom, nextRotation - rotation);
    setPanTracked(next.pan);
    setZoomTracked(next.zoom);
    setRotationTracked(next.rotation);
  };
  keyboardZoomRef.current = key => {
    centerViewChange(key === '1' ? 1 : zoom * (key === '-' ? 1 / 1.25 : 1.25), rotation);
  };
  flipViewRef.current = () => {
    const angle = rotation * Math.PI / 180;
    const shift = (flip ? -1 : 1) * docRef.current.paper.width * zoom;
    setPanTracked({ x: pan.x + shift * Math.cos(angle), y: pan.y + shift * Math.sin(angle) });
    setFlip(!flip);
  };
  const toggleFocusMode = () => {
    if (focusModeRef.current) {
      setBrushOpen(focusSnapshotRef.current.brush);
      setLayersOpen(focusSnapshotRef.current.layers);
      setFocusMode(false);
      return;
    }
    focusSnapshotRef.current = { brush: brushOpenRef.current, layers: layersOpenRef.current };
    setFocusMode(true);
  };
  focusToggleRef.current = toggleFocusMode;
  const toggleBrushPanel = () => {
    if (focusModeRef.current) {
      setLeftTab('brush');
      setColorOpen(false);
      setActionsOpen(false);
      setBrushOpen(true);
      setLayersOpen(false);
      setFocusMode(false);
      return;
    }
    setBrushOpen((open) => {
      const showingLibrary = open && !colorOpenRef.current;
      if (showingLibrary) return false;
      setLeftTab('brush');
      setColorOpen(false);
      setLayersOpen(false);
      setActionsOpen(false);
      return true;
    });
  };
  const toggleLayersPanel = () => {
    const opening = focusModeRef.current || !layersOpenRef.current;
    setLayersOpen(opening);
    if (opening) {
      setRightTab('layers');
      setBrushOpen(false);
      setColorOpen(false);
      setActionsOpen(false);
      if (focusModeRef.current) setFocusMode(false);
    }
  };
  const toggleColorPanel = () => {
    if (focusModeRef.current) {
      setLeftTab('color');
      setColorOpen(true);
      setBrushOpen(true);
      setLayersOpen(false);
      setActionsOpen(false);
      setFocusMode(false);
      return;
    }
    if (colorOpenRef.current && brushOpenRef.current && !layersOpenRef.current && !actionsOpen) {
      setBrushOpen(false);
      setColorOpen(false);
      return;
    }
    setLeftTab('color');
    setColorOpen(true);
    setBrushOpen(true);
    setLayersOpen(false);
    setActionsOpen(false);
  };
  const toggleActionsPanel = () => {
    if (focusModeRef.current) {
      setActionsOpen(true);
      setBrushOpen(false);
      setLayersOpen(false);
      setColorOpen(false);
      setFocusMode(false);
      return;
    }
    setActionsOpen((open) => {
      const next = !open;
      if (next) {
        setBrushOpen(false);
        setLayersOpen(false);
        setColorOpen(false);
      }
      return next;
    });
  };
  const dismissPanels = () => {
    if (!quickPinned) setQuickPaint(null);
    setActionsOpen(false); setBrushOpen(false); setLayersOpen(false); setColorOpen(false);
  };
  const stopLayerPick = () => {
    if (!layerPickActiveRef.current) return;
    layerPickApi.current?.cancel();
    layerPickActiveRef.current = false;
    setLayerPickActive(false);
  };
  const clearPaintSelection = () => {
    stopLayerPick();
    selectionRef.current = null;
    setSelection(null);
    setPolygon([]);
    setSelectionMotion(null);
    setSelectionGesture(null);
  };
  clearSelectionRef.current = clearPaintSelection;
  const onPaintTool = (next) => {
    stopLayerPick();
    const same = toolRef.current === next;
    const editing = Boolean(transformRef.current);
    if (editing) confirmTransform();
    if (!same) {
      dismissPanels();
      setTool(next);
      return;
    }
    if (editing) return;
    toggleBrushPanel();
  };
  const onUtilityTool = (next) => {
    stopLayerPick();
    dismissPanels();
    if (transformRef.current) confirmTransform();
    if (next.startsWith('select-')) selectShapeRef.current = next;
    setTool(next);
  };
  const toggleLayerPick = () => {
    dismissPanels();
    if (transformRef.current) confirmTransform();
    if (layerPickActiveRef.current) {
      stopLayerPick();
      return;
    }
    if (readOnlyRef.current || !readyRef.current) return;
    setSelectionMode('add');
    layerPickActiveRef.current = true;
    setLayerPickActive(true);
    setMessage('点选画面预览选区');
  };
  const acceptLayerPick = (applyColor = false) => {
    const next = layerPickApi.current?.accept();
    if (!next?.bounds) return;
    layerPickActiveRef.current = false;
    setLayerPickActive(false);
    selectionRef.current = next;
    setSelection(next);
    setPolygon([]);
    setTool('brush');
    if (applyColor) {
      const filled = fillSolid(colorRef.current, next);
      setMessage(filled ? '已按选区填色，可撤销' : '选区已确认，当前图层没有可更改的像素');
    } else setMessage('已确认图层选区，笔刷只画在选区内');
  };
  const exportMask = async () => {
    const source = layerPickActiveRef.current ? layerPickApi.current.mask : selectionRef.current;
    if (!source?.bounds || !onMaskExport || !readyRef.current || readOnlyRef.current || drawRef.current || transformRef.current) return;
    const revision = maskSourceRevision.current;
    const isCurrent = () => mountedRef.current && !readOnlyRef.current &&
      maskSourceRevision.current === revision &&
      (layerPickActiveRef.current ? layerPickApi.current.mask : selectionRef.current) === source;
    try {
      const current = docRef.current;
      const artwork = current.localMask ? { ...current, layers: current.layers.map(layer =>
        layer.id === current.localMask.layerId ? { ...layer, visible: false } : layer) } : current;
      const composite = previewComposite(artwork, buffersRef.current, { base: baseRef.current, guides: false });
      const [blob, sourceBlob] = await Promise.all([
        bufferToPngBlob(paintSelectionMaskBuffer(source)),
        bufferToPngBlob(composite),
      ]);
      if (!isCurrent()) throw new Error('画面或选区已变化，请重新导出');
      await onMaskExport({ blob, sourceBlob, isCurrent, title: `${docRef.current.title || '画作'} Qwen遮罩` });
      if (mountedRef.current) setMessage('已连接 Qwen 局部重绘');
    } catch (error) {
      if (mountedRef.current) setMessage(error?.message || '遮罩导出失败');
    }
  };
  const onToggleSelection = () => {
    dismissPanels();
    if (layerPickActiveRef.current) {
      stopLayerPick();
      return;
    }
    if (transformRef.current) confirmTransform();
    if (toolRef.current.startsWith('select-') || selectionRef.current) {
      setSelection(null);
      setPolygon([]);
      if (toolRef.current.startsWith('select-')) setTool(paintToolRef.current || 'brush');
    } else setTool(selectShapeRef.current || 'select-lasso');
  };
  const onToggleTransform = () => {
    if (!transformRef.current && rejectLockedLayer()) return;
    stopLayerPick();
    dismissPanels();
    if (transformRef.current) confirmTransform();
    else beginTransform();
  };
  const fillSolid = (paint = colorRef.current, mask = selectionRef.current, preserveAlpha = false) => {
    if (!readyRef.current || readOnlyRef.current || drawRef.current || transformRef.current || layerPickActiveRef.current || closeGuardRef.current.open) return;
    const layer = activeLayer();
    const buffer = activeBuffer();
    if (rejectLockedLayer() || !layerIsVisible() || !buffer || (mask && !mask.bounds)) return;
    const change = fillColor(buffer, paint, mask, layer.alphaLock || preserveAlpha);
    commitPixels(change);
    return Boolean(change);
  };
  const commandControls = useRef(null);
  const commandSession = useRef({});
  useImperativeHandle(commandRef, () => ({
    nodeId: node.id, projectId, session:commandSession.current,
    ready: () => loadPromiseRef.current,
    hasUnsaved: () => paintSaveRef.current.controller.dirty(),
    async execute(request) {
      const current = docRef.current;
      validatePaintCommand(request, current.paper);
      const { action } = request;
      if (!mountedRef.current || !readyRef.current || !dialogRef.current) throw new Error('画板尚未就绪，请检查图层载入状态。');
      if (action === 'state' || action === 'open') {
        const b = brushRef.current;
        return { nodeId:node.id, paper:current.paper, activeLayerId:current.activeLayerId, tool:toolRef.current,
          color:colorRef.current, brush:{id:b.id, size:b.size, opacity:b.opacity, pressureSize:b.pressureSize, pressureOpacity:b.pressureOpacity},
          brushes:library.map(({id,name})=>({id,name})), dirty, selection:selectionRef.current?.bounds || null,
          fillSettings:current.fillSettings, layerGroups:current.layerGroups, layers:current.layers.map(({id,name,visible,alphaLock,opacity})=>({id,name,visible,alphaLock,opacity})),
          outputMode:current.outputMode };
      }
      if (!commandControls.current) commandControls.current = createPaintControls();
      if (action === 'controls') return {controls:commandControls.current.list(dialogRef.current)};
      if (action === 'sample') {
        const rgb = request.points.map(({x,y}) => Array.from(previewRect({...current, outputMode:'composite'}, buffersRef.current,
          {x:Math.round(x),y:Math.round(y),width:1,height:1},{base:baseRef.current}).pixels));
        return { rgba:rgb };
      }
      if (readOnlyRef.current || saving || closeGuardRef.current.open || pendingGroupDeleteRef.current || drawRef.current || pointersRef.current.size) {
        throw new Error('画板正在编辑、保存或等待关闭确认。');
      }
      if (action === 'save' || action === 'close') {
        if (!await save()) throw new Error('画稿尚未保存。');
        if (action === 'close' && !(await requestClose()).closed) throw new Error('画板仍在编辑。');
        return {saved:true, closed:action === 'close', nodeId:node.id};
      }
      if (action === 'control') {
        flushSync(()=>commandControls.current.use(dialogRef.current,request.controlId,request.value));
        return {applied:true};
      }
      if (transformRef.current || polygonRef.current.length && action !== 'gesture') throw new Error('请先完成当前变换或多边形选区。');
      if (action === 'undo' || action === 'redo') {
        const history = historyRef.current[action];
        if (!history.length) return {changed:false};
        flushSync(action === 'undo' ? undo : redo);
        return {changed:true};
      }
      if (action === 'configure') {
        const preset = library.find(item => item.id === request.brushId);
        if (request.brushId !== undefined && !preset) throw new Error('找不到指定笔刷。');
        if (request.layerId !== undefined && !current.layers.some(l => l.id === request.layerId)) throw new Error('找不到指定图层。');
        flushSync(()=>{
          if (request.layerId) selectLayer(request.layerId);
          if (request.tool) onUtilityTool(request.tool);
          if (request.color) setColor(request.color);
          const updated = preset ? brushState(preset) : {...brushRef.current};
          for (const key of ['size','opacity','pressureSize','pressureOpacity']) {
            if (request[key] !== undefined) updated[key] = request[key];
          }
          setBrush(updated);
        });
        return {configured:true, activeLayerId:docRef.current.activeLayerId};
      }
      if (request.layerId !== undefined && request.layerId !== current.activeLayerId) throw new Error('当前图层已变化，请重新确认写入目标。');
      const selected = toolRef.current;
      if (action === 'stroke' && !['brush','eraser','smudge'].includes(selected)) throw new Error('请先选择画笔、橡皮或涂抹。');
      if (!selected.startsWith('select-') && selected !== 'picker') {
        if (layerIsLocked()) throw new Error(PAINT_GROUP_LOCKED);
        if (!layerIsVisible()) throw new Error('当前图层不可见。');
      }
      if (selected === 'eraser' && activeLayer().alphaLock) throw new Error('图层已锁定透明像素。');
      const revision = editCounter.current;
      flushSync(()=>runPaintGesture(canvasRef.current,request.points,{down:onPointerDown,move:onPointerMove,up:onPointerUp,cancel:cancelPaintGesture}));
      return {changed:revision !== editCounter.current, tool:selected, layerId:current.activeLayerId, samples:request.points.length};
    },
  }));
  directFillRef.current = fillSolid;
  const wholeLayerFillDisabled = readOnly || !readyRef.current || !layerIsVisible() || layerIsLocked() || Boolean(transform) || layerPickActive;
  const solidFillDisabled = wholeLayerFillDisabled || Boolean(selection && !selection.bounds);
  const solidFillLabel = selection ? '填充选区' : '整层填色';
  const colorDropMode = colorDropScope(tool, doc.fillSettings.referenceMode, selection);
  const dropForegroundColor = (point, threshold) => {
    if (!point) return;
    const mask = selectionRef.current;
    const scope = colorDropScope(toolRef.current, docRef.current.fillSettings.referenceMode, mask);
    if (scope !== colorDropMode) {
      setMessage('填色范围已变化，请重新拖色');
      return;
    }
    if (scope === 'region') fillAt(point, threshold);
    else fillSolid(colorRef.current, mask);
  };
  const layerLimitReached = doc.layers.length >= MAX_LAYERS;
  const activeLayerIndex = doc.layers.findIndex(layer => layer.id === doc.activeLayerId);
  const layerIds = [doc.activeLayerId, ...extraLayers.filter(id =>
    id !== doc.activeLayerId && doc.layers.some(layer => layer.id === id))];
  const multipleLayers = layerIds.length > 1;
  const groupsByLayer = new Map(doc.layerGroups.flatMap(group => group.layerIds.map(id => [id, group])));
  const groupsById = new Map(doc.layerGroups.map(group => [group.id, group]));
  const layerRows = [];
  const addLayerRows = (nodes, depth) => {
    for (const item of [...nodes].reverse()) {
      layerRows.push({ ...item, depth });
      if (item.group && !collapsedLayerGroups.has(item.id)) addLayerRows(item.children, depth + 1);
    }
  };
  if (layersVisible && rightTab === 'layers') addLayerRows(buildPaintLayerTree(doc), 0);
  const activeLayerLocked = isPaintLayerLocked(doc, doc.activeLayerId);
  const groupActionsDisabled = readOnly || loadingArt || saving || Boolean(transform) || closeGuard.open;
  const selectionHasLock = layerIds.some(id => isPaintLayerLocked(doc, id));
  const canUngroup = layerIds.some(id => groupsByLayer.has(id));
  const fullSelectedGroups = doc.layerGroups.filter(group => group.layerIds.every(id => layerIds.includes(id)));
  const selectedGroupIds = selectedLayerGroups.filter(id => fullSelectedGroups.some(group => group.id === id));
  const pickedGroup = fullSelectedGroups.find(group =>
    selectedGroupIds.includes(group.id) && group.layerIds.length === layerIds.length);
  const groupStyleLocked = isPaintGroupLocked(doc, pickedGroup?.id);
  const canGroup = multipleLayers;
  const mergeLayerDisabled = activeLayerIndex <= 0 || activeLayerLocked ||
    isPaintLayerLocked(doc, doc.layers[activeLayerIndex - 1]?.id) || readOnly ||
    loadingArt || saving || Boolean(transform) || closeGuard.open;

  function canModifyLayers() {
    return readyRef.current && !readOnlyRef.current && !loadingArt && !saving && !drawRef.current &&
      !transformRef.current && !closeGuardRef.current.open && !layerDragRef.current && !pendingGroupDeleteRef.current;
  }

  const toggleLayerSelection = (id, leavePrimary = false) => {
    if (drawRef.current) return;
    const { activeLayerId, layers } = docRef.current;
    if (!layers.some(layer => layer.id === id)) return;
    setSelectedLayerGroups(previous => previous.filter(selected => !groupsById.get(selected)?.layerIds.includes(id)));
    setGroupMenuId(null);
    if (id === activeLayerId) {
      if (leavePrimary || layerIds.length < 2) return;
      const [, next, ...rest] = layerIds;
      selectLayer(next, true);
      setExtraLayers(rest);
      layerAnchorRef.current = next;
    } else {
      const selected = layerIds.slice(1);
      setExtraLayers(selected.includes(id) ? selected.filter(other => other !== id) : [...selected, id]);
    }
  };
  const clickLayerName = (event, id) => {
    if (drawRef.current) return;
    if (event.shiftKey) {
      setSelectedLayerGroups([]);
      setGroupMenuId(null);
      const current = docRef.current;
      const order = current.layers.map(layer => layer.id);
      const savedAnchor = order.indexOf(layerAnchorRef.current);
      const anchor = savedAnchor >= 0 ? savedAnchor : order.indexOf(current.activeLayerId);
      const index = order.indexOf(id);
      if (anchor < 0 || index < 0) return;
      layerAnchorRef.current = order[anchor];
      selectLayer(id, true);
      setExtraLayers(order.slice(Math.min(anchor, index), Math.max(anchor, index) + 1).filter(other => other !== id));
    } else if (event.ctrlKey || event.metaKey) toggleLayerSelection(id);
    else selectLayer(id);
  };

  const commitMergedLayers = (result) => {
    if (result.error) { setMessage(result.error); return; }
    applyStructure(result);
    setExtraLayers([]);
    layerAnchorRef.current = result.doc.activeLayerId;
  };
  const mergeActiveDown = () => {
    if (!canModifyLayers()) return;
    const current = docRef.current;
    const index = current.layers.findIndex(layer => layer.id === current.activeLayerId);
    if (index <= 0) { setMessage('下方没有图层'); return; }
    const upper = current.layers[index];
    const lower = current.layers[index - 1];
    commitMergedLayers(mergePaintLayers(current, buffersRef.current, [upper.id, lower.id], { targetId: lower.id }));
  };
  const mergeSelection = (ids = layerIds, visibleOnly = false) => {
    if (!canModifyLayers()) return;
    if (ids.length < 2 && !visibleOnly) { mergeActiveDown(); return; }
    commitMergedLayers(mergePaintLayers(docRef.current, buffersRef.current, ids, { visibleOnly }));
  };
  const mergeLayerRange = (first, last) => {
    const layers = effectivePaintLayers(docRef.current);
    const a = layers.findIndex(layer => layer.id === first);
    const b = layers.findIndex(layer => layer.id === last);
    if (a < 0 || b < 0 || a === b) return;
    const ids = layers.slice(Math.min(a, b), Math.max(a, b) + 1)
      .filter(layer => layer.visible !== false).map(layer => layer.id);
    if (ids.length >= 2) mergeSelection(ids);
  };
  const pickGroup = (group, extend = false) => {
    if (drawRef.current) return;
    const selected = new Set(extend ? layerIds : []);
    const removing = extend && group.layerIds.every(id => selected.has(id));
    for (const id of group.layerIds) {
      if (removing) selected.delete(id);
      else selected.add(id);
    }
    const active = selected.has(doc.activeLayerId) ? doc.activeLayerId : [...selected].at(-1) || group.layerIds.at(-1);
    selectLayer(active, true);
    layerAnchorRef.current = active;
    setSelectedLayerGroups(previous => {
      const groups = new Set(extend ? previous : []);
      if (removing) groups.delete(group.id);
      else groups.add(group.id);
      return [...groups];
    });
    setExtraLayers([...selected].filter(id => id !== active));
  };

  const editLayerGroups = (ungroup = false) => {
    if (!canModifyLayers()) return;
    const current = docRef.current;
    const { doc: next, error } = (ungroup ? ungroupPaintLayers : groupPaintLayers)(current, layerIds, {
      groupIds: selectedGroupIds,
    });
    if (error) { setMessage(error); return; }
    if (next !== current) {
      replaceDoc(next);
      setSelectedLayerGroups([]);
      setGroupMenuId(null);
      if (!ungroup) {
        const group = next.layerGroups.find(item => !groupsById.has(item.id));
        if (group) setCollapsedLayerGroups(previous => {
          const expanded = new Set(previous);
          expanded.delete(group.id);
          return expanded;
        });
      }
    }
  };

  const changeGroup = (id, patch) => {
    if (!canModifyLayers()) return;
    const current = docRef.current;
    const { doc: next, error } = patchPaintLayerGroup(current, id, patch);
    if (error) setMessage(error);
    else if (next !== current) {
      replaceDoc(next);
      return true;
    }
    return false;
  };

  finishGroupOpacityRef.current = (commit = true) => {
    const draft = groupOpacityGesture.current;
    groupOpacityPointer.current = null;
    if (!draft) return;
    groupOpacityGesture.current = null;
    cancelAnimationFrame(groupOpacityFrame.current);
    groupOpacityFrame.current = 0;
    setGroupOpacityDraft(null);
    if (draft.value !== undefined && (!commit || !changeGroup(draft.id, { opacity: draft.value }))) redraw();
  };

  const adjustGroupOpacity = (id, value) => {
    groupOpacityGesture.current = { id, value };
    setGroupOpacityDraft({ id, value });
    if (!groupOpacityFrame.current) groupOpacityFrame.current = requestAnimationFrame(() => {
      groupOpacityFrame.current = 0;
      paintFrame(null);
    });
  };

  const pickedGroupId = pickedGroup?.id;
  const pickedGroupOpacity = pickedGroup?.opacity ?? 100;
  useEffect(() => {
    const input = groupOpacityInputRef.current;
    if (!input) return;
    const commit = () => {
      if (groupOpacityPointer.current === null) finishGroupOpacityRef.current();
    };
    input.addEventListener('change', commit);
    return () => input.removeEventListener('change', commit);
  }, [pickedGroupId, layersVisible, rightTab]);
  useLayoutEffect(() => {
    const input = groupOpacityInputRef.current;
    if (input && groupOpacityGesture.current?.id !== pickedGroupId) input.value = pickedGroupOpacity;
  }, [pickedGroupId, pickedGroupOpacity, groupOpacityDraft, layersVisible, rightTab]);

  useEffect(() => {
    let frame = 0;
    const release = event => {
      if (groupOpacityPointer.current !== event.pointerId) return;
      groupOpacityPointer.current = null;
      // A native change can arrive after pointerup. Let it commit the final value.
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (groupOpacityPointer.current === null) finishGroupOpacityRef.current();
      });
    };
    const cancel = event => {
      if (groupOpacityPointer.current === event.pointerId) finishGroupOpacityRef.current(false);
    };
    const blur = () => {
      if (groupOpacityPointer.current !== null) finishGroupOpacityRef.current();
    };
    window.addEventListener('pointerup', release, true);
    window.addEventListener('pointercancel', cancel, true);
    window.addEventListener('blur', blur);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener('pointerup', release, true);
      window.removeEventListener('pointercancel', cancel, true);
      window.removeEventListener('blur', blur);
    };
  }, []);

  const openGroupAppearance = group => {
    pickGroup(group);
    setGroupMenuId(null);
    requestAnimationFrame(() => groupAppearanceRef.current?.scrollIntoView({ block: 'nearest' }));
  };

  const editGroupName = id => {
    if (!canModifyLayers()) return;
    groupNameEditRef.current = id;
    setGroupRenameId(id);
    setGroupMenuId(null);
  };

  const finishGroupName = (id, value, cancel = false) => {
    if (groupNameEditRef.current !== id) return;
    groupNameEditRef.current = null;
    setGroupRenameId(null);
    if (!cancel && value.trim()) changeGroup(id, { name: value });
  };

  groupNameKeysRef.current = event => {
    const id = groupNameEditRef.current;
    if (!id || event.target?.dataset.paintGroupName !== id || event.isComposing) return false;
    if ((event.ctrlKey || event.metaKey) && event.code === 'KeyS') {
      finishGroupName(id, event.target.value);
      return false;
    }
    if (!['Enter', 'Escape'].includes(event.key)) return false;
    event.preventDefault();
    finishGroupName(id, event.target.value, event.key === 'Escape');
    return true;
  };

  const groupTitleClick = (event, group) => {
    const extend = event.ctrlKey || event.metaKey;
    pickGroup(group, extend);
    if (!extend && (peer || event.nativeEvent.pointerType === 'touch')) {
      setGroupMenuId(previous => previous === group.id ? null : group.id);
    } else setGroupMenuId(null);
  };

  const dropTarget = (x, y) => {
    const list = layerListRef.current;
    const row = document.elementFromPoint(x, y)?.closest('[data-layer-drop]');
    const dragged = layerDragRef.current;
    if (!list?.contains(row) || !dragged || dragged.rows.includes(row.dataset.layerDrop)) return null;
    const bounds = row.getBoundingClientRect();
    const fraction = (y - bounds.top) / bounds.height;
    const edge = fraction < 0.5 ? 'above' : 'below';
    const rowId = row.dataset.layerDrop;
    const header = groupsById.get(rowId);
    const intoHeader = header && fraction >= 0.25 && fraction <= 0.75;
    if (intoHeader) {
      return { targetId: rowId, edge: 'above', showId: rowId, inside: true,
        marker: isPaintGroupLocked(doc, rowId) ? 'blocked' : 'inside' };
    }
    let showId = rowId;
    if (header && edge === 'below') {
      const index = layerRows.findIndex(item => item.id === rowId);
      const depth = layerRows[index]?.depth;
      for (let i = index + 1; layerRows[i]?.depth > depth; i++) showId = layerRows[i].id;
    }
    const parentId = header ? header.parentId : groupsByLayer.get(rowId)?.id;
    return { targetId: rowId, edge, showId, inside: !header,
      marker: isPaintGroupLocked(doc, parentId) ? 'blocked' : edge };
  };

  const cancelLayerDrag = () => {
    clearTimeout(layerScrollTimer.current);
    layerDragRef.current = null;
    setLayerDrop(null);
  };

  function updateLayerDrop(x, y) {
    clearTimeout(layerScrollTimer.current);
    const list = layerListRef.current;
    if (!list || !layerDragRef.current) return;
    const bounds = list.getBoundingClientRect();
    if (x >= bounds.left && x <= bounds.right && y >= bounds.top && y <= bounds.bottom) {
      const scroll = list.scrollTop;
      if (y < bounds.top + 16) list.scrollTop -= 12;
      else if (y > bounds.bottom - 16) list.scrollTop += 12;
      if (list.scrollTop !== scroll) layerScrollTimer.current = setTimeout(() => updateLayerDrop(x, y), 65);
    }
    const target = dropTarget(x, y);
    setLayerDrop(previous => previous?.showId === target?.showId && previous?.marker === target?.marker ? previous : target);
  }

  usePaintLayerGestures(layerListRef, rightTab === 'layers' && layersVisible && !readOnly,
    id => {
      const group = doc.layerGroups.find(item => item.id === id);
      if (group) pickGroup(group, true);
      else toggleLayerSelection(id, true);
    }, mergeLayerRange, {
      swipeLeft(id) {
        if (doc.layerGroups.some(item => item.id === id)) {
          setGroupMenuId(previous => previous === id ? null : id);
          return true;
        }
        return false;
      },
      start(id) {
        if (!canModifyLayers()) return false;
        const group = groupsById.get(id);
        let selectedAncestor = false;
        for (let parent = group?.parentId; parent; parent = groupsById.get(parent)?.parentId) {
          if (selectedGroupIds.includes(parent)) { selectedAncestor = true; break; }
        }
        const selected = group
          ? fullSelectedGroups.includes(group) && (!selectedAncestor || selectedGroupIds.includes(id))
          : layerIds.includes(id);
        const ids = selected ? layerIds : group?.layerIds || [id];
        const groupRows = doc.layerGroups.filter(item => (item.id === id || selected && selectedGroupIds.includes(item.id))
          && item.layerIds.every(layer => ids.includes(layer))).map(item => item.id);
        const groupBranch = new Set(groupRows);
        for (const item of doc.layerGroups) {
          if (groupBranch.has(item.parentId)) groupBranch.add(item.id);
        }
        if (ids.some(layer => layerIsLocked(layer))) {
          setMessage(PAINT_GROUP_LOCKED);
          return false;
        }
        layerDragRef.current = { ids, groupRows, rows: [...ids, ...groupBranch] };
        return true;
      },
      move: updateLayerDrop,
      end(x, y) {
        const target = dropTarget(x, y);
        const dragged = layerDragRef.current;
        cancelLayerDrag();
        if (!target || !canModifyLayers()) return;
        const current = docRef.current;
        const { doc: next, error } = reorderPaintLayers(current, dragged.ids, { ...target, wholeGroupIds: dragged.groupRows });
        if (error) { setMessage(error); return; }
        if (next === current) return;
        const active = dragged.ids.includes(next.activeLayerId) ? next.activeLayerId : dragged.ids.at(-1);
        replaceDoc({ ...next, activeLayerId: active });
        setExtraLayers(dragged.ids.filter(id => id !== active));
        setGroupMenuId(null);
        setSelectedLayerGroups(dragged.groupRows);
        layerAnchorRef.current = active;
      },
      cancel: cancelLayerDrag,
    });

  const stampVisibleLayers = () => {
    if (canModifyLayers()) applyStructure(stampVisible(docRef.current, buffersRef.current));
  };

  const copyGroup = (id) => {
    if (!canModifyLayers()) return;
    const current = docRef.current;
    const result = duplicatePaintLayerGroup(current, id);
    if (result.error) { setMessage(result.error); return; }
    const bufferPatch = new Map();
    try {
      for (const { sourceId, layerId } of result.copies) {
        const buffer = buffersRef.current.get(sourceId);
        if (!buffer) { setMessage('图层像素尚未载入，无法复制组'); return; }
        bufferPatch.set(layerId, buffer.clone());
      }
    } catch {
      setMessage('无法为副本分配图层内存');
      return;
    }
    replaceDoc(result.doc, bufferPatch);
    setGroupMenuId(null);
    setSelectedLayerGroups([result.groupId]);
    setExtraLayers(result.copies.map(copy => copy.layerId).filter(layer => layer !== result.doc.activeLayerId));
    if (collapsedLayerGroups.has(id)) {
      setCollapsedLayerGroups(previous => new Set([...previous, result.groupId]));
    }
    requestAnimationFrame(() => {
      layerListRef.current?.querySelector('[data-layer-drop="' + result.groupId + '"]')?.scrollIntoView({ block: 'nearest' });
    });
  };

  const requestGroupDelete = id => {
    if (!canModifyLayers()) return;
    const current = docRef.current;
    const result = deletePaintLayerGroup(current, id);
    if (result.error) { setMessage(result.error); return; }
    const group = current.layerGroups.find(item => item.id === id);
    pendingGroupDeleteRef.current = group;
    setPendingGroupDelete(group);
  };

  function cancelGroupDelete() {
    groupDeleteDialogRef.current?.close();
    pendingGroupDeleteRef.current = null;
    setPendingGroupDelete(null);
  }

  const confirmGroupDelete = () => {
    const pending = pendingGroupDeleteRef.current;
    cancelGroupDelete();
    if (!pending || !canModifyLayers()) return;
    const current = docRef.current;
    const group = current.layerGroups.find(item => item.id === pending.id);
    if (!group || group.name !== pending.name || group.layerIds.length !== pending.layerIds.length ||
        group.layerIds.some((id, index) => id !== pending.layerIds[index])) {
      setMessage('图层组已变化，请重新确认删除');
      return;
    }
    const result = deletePaintLayerGroup(current, group.id);
    if (result.error) { setMessage(result.error); return; }
    replaceDoc(result.doc, new Map(result.removedIds.map(id => [id, null])));
    setGroupMenuId(null);
  };

  groupDeleteKeysRef.current = event => {
    if (!pickedGroup || rightTab !== 'layers' || !layersVisible || !layerListRef.current?.contains(event.target)) return false;
    if (!event.repeat) requestGroupDelete(pickedGroup.id);
    return true;
  };

  const copyCurrentLayer = (includePixelSelection = true) => {
    if (!canModifyLayers()) return;
    const current = docRef.current;
    const ids = new Set(layerIds);
    if (current.layers.length + ids.size > MAX_LAYERS) { setMessage(LAYER_LIMIT_MESSAGE); return; }
    const copiedIds = [];
    const bufferPatch = new Map();
    let next = current;
    for (const layer of current.layers) {
      if (!ids.has(layer.id)) continue;
      const result = duplicateLayer(next, layer.id);
      if (result.error) { setMessage(result.error); return; }
      next = result.doc;
      const copy = new PaintBuffer(current.paper.width, current.paper.height);
      const source = buffersRef.current.get(layer.id);
      const patch = includePixelSelection && ids.size === 1 && selectionRef.current?.bounds && source
        ? copySelection(source, selectionRef.current) : null;
      if (patch) {
        for (let y = 0; y < patch.height; y++) {
          const start = y * patch.width * 4;
          copy.data.set(patch.pixels.subarray(start, start + patch.width * 4),
            ((patch.originY + y) * copy.width + patch.originX) * 4);
        }
      } else if (source) copy.data.set(source.data);
      copiedIds.push(next.activeLayerId);
      bufferPatch.set(next.activeLayerId, copy);
    }
    replaceDoc(next, bufferPatch);
    layerAnchorRef.current = next.activeLayerId;
    setExtraLayers(copiedIds.filter(id => id !== next.activeLayerId));
  };

  const moveChosenLayers = (up, edge = false) => {
    if (!canModifyLayers()) return;
    const current = docRef.current;
    const ids = new Set(layerIds);
    if (current.layerGroups.length) {
      const ordered = current.layers.map(layer => layer.id);
      const selected = ordered.filter(id => ids.has(id));
      const boundary = ordered.indexOf(up ? selected.at(-1) : selected[0]);
      const candidates = up ? ordered.slice(boundary + 1) : ordered.slice(0, boundary).reverse();
      const targetId = edge ? candidates.at(-1) : candidates[0];
      if (!targetId) return;
      const group = groupsByLayer.get(targetId);
      const sameGroup = group && selected.every(id => groupsByLayer.get(id) === group);
      const target = { targetId: group && !sameGroup ? group.id : targetId, edge: up ? 'above' : 'below',
        inside: Boolean(sameGroup), wholeGroupIds: selectedGroupIds };
      const { doc: next, error } = reorderPaintLayers(current, selected, target);
      if (error) setMessage(error);
      else if (next !== current) replaceDoc(next);
      return;
    }
    let layers = current.layers.slice();
    if (edge) {
      const selected = layers.filter(layer => ids.has(layer.id));
      const rest = layers.filter(layer => !ids.has(layer.id));
      layers = up ? [...rest, ...selected] : [...selected, ...rest];
    } else {
      const step = up ? 1 : -1;
      for (let i = up ? layers.length - 2 : 1; up ? i >= 0 : i < layers.length; i -= step) {
        const j = i + step;
        if (ids.has(layers[i].id) && !ids.has(layers[j].id)) [layers[i], layers[j]] = [layers[j], layers[i]];
      }
    }
    if (layers.some((layer, i) => layer !== current.layers[i])) replaceDoc({ ...current, layers });
  };

  layerKeysRef.current = event => {
    const { code, altKey, shiftKey } = event;
    let run;
    if (code === 'KeyE' && (!altKey || shiftKey)) {
      run = altKey ? stampVisibleLayers : () => mergeSelection(layerIds, shiftKey);
    } else if (code === 'KeyG' && !altKey) run = () => editLayerGroups(shiftKey);
    else if (code === 'KeyJ' && !altKey && !shiftKey) {
      run = pickedGroup && rightTab === 'layers' && layersVisible ? () => copyGroup(pickedGroup.id) : copyCurrentLayer;
    }
    else if (code === 'BracketLeft' || code === 'BracketRight') run = () => moveChosenLayers(code === 'BracketRight', altKey);
    else if (code === 'KeyA' && altKey && !shiftKey) {
      run = () => setExtraLayers(docRef.current.layers.map(layer => layer.id).filter(id => id !== docRef.current.activeLayerId));
    } else if (code === 'KeyG' && altKey && !shiftKey) {
      run = () => {
        if (!canModifyLayers()) return;
        const current = docRef.current;
        const active = activeLayer();
        if (current.layers[0]?.id !== active.id && !rejectLockedLayer(active.id)) replaceDoc(patchLayer(current, active.id, { clippingMask: !active.clippingMask }).doc);
      };
    } else return false;
    event.preventDefault();
    if (!event.repeat) run();
    return true;
  };
  const createLayerDisabled = readOnly || saving || loadingArt || !readyRef.current || closeGuard.open || layerLimitReached;
  const createLayer = () => {
    if (readOnlyRef.current || saving || closeGuardRef.current.open || !readyRef.current) return;
    const added = addLayer(docRef.current);
    if (added.error) {
      setMessage(added.error);
      return;
    }
    replaceDoc(added.doc, new Map([[added.doc.activeLayerId, new PaintBuffer(docRef.current.paper.width, docRef.current.paper.height)]]));
  };
  createLayerRef.current = createLayer;
  const pickSv = (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const saturation = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
    const value = 1 - Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height));
    setColor(colorToHex(hsvToRgb(hsv.h, saturation, value)));
  };

  const openQuickPaint = anchor => {
    if (closeGuardRef.current.open || transformRef.current || !readyRef.current || drawRef.current) return;
    dismissPanels();
    if (focusModeRef.current) setFocusMode(false);
    const colors = quickPaint?.colors ?? quickColors;
    const brushIds = quickPaint?.brushIds ?? quickBrushes.map(item => item.id);
    setQuickPaint({ anchor, colors, brushIds });
  };
  const quickPaintVisible = Boolean(quickPaint && !focusMode && !actionsOpen && !brushVisible && !layersVisible);
  const closeQuickPaint = () => { setQuickPaint(null); setQuickPinned(false); };
  const quickColors = [...new Set([...recentPaintColors, ...doc.swatches, ...swatches, '#111111', '#ffffff'])]
    .filter(hex => /^#[0-9a-f]{6}$/i.test(hex)).slice(0, 5);
  const brushIds = [...new Set([...recentBrushIds, ...library.map(item => item.id)])];
  const quickBrushes = brushIds.map(id => library.find(item => item.id === id)).filter(Boolean).slice(0, 4);
  const chooseQuick = (value, isBrush) => {
    if (isBrush) {
      stopLayerPick();
      if (!['brush', 'eraser', 'smudge'].includes(toolRef.current)) setTool('brush');
      setBrush(brushState(value));
    } else setColor(value);
    if (!quickPinned) setQuickPaint(null);
  };

  return createPortal(<div className="paint-editor" ref={dialogRef} tabIndex={-1} role="dialog" aria-label="手绘画板" data-testid="paint-editor" data-brush-open={brushVisible ? 'true' : 'false'} data-layers-open={layersVisible ? 'true' : 'false'} data-focus={focusMode ? 'true' : 'false'} onKeyDown={(event) => event.stopPropagation()}>
    {focusMode && <button type="button" className="paint-focus-return" data-testid="paint-focus" aria-pressed="true" aria-keyshortcuts={'\\'} title="退出专注（\）" onClick={toggleFocusMode}>退出专注</button>}
    <PaintStudioControls
      title={doc.title}
      status={<span className="paint-message" data-testid="paint-message" role="status">{loadingArt && !message ? '正在载入画作…' : message}</span>}
      size={brush.size}
      opacity={brushOpacity}
      color={colorWell}
      tool={tool}
      selectionMode={selectionMode}
      hasSelection={Boolean(selection?.bounds)}
      transformActive={Boolean(transform)}
      brushExpanded={brushVisible && leftTab === 'brush'}
      layersExpanded={layersVisible}
      colorExpanded={colorVisible}
      actionsExpanded={actionsOpen && !focusMode}
      onSize={(size) => setBrush({ ...brush, size })}
      onOpacity={(opacity) => setBrush({ ...brush, opacity })}
      onColor={setColor}
      locateDrop={locateDrop}
      onDrop={dropForegroundColor}
      colorDropMode={colorDropMode}
      tolerance={tolerance}
      onColorActivate={toggleColorPanel}
      quickPaintExpanded={quickPaintVisible}
      onQuickPaint={() => quickPaintVisible ? closeQuickPaint() : openQuickPaint(null)}
      onPaintTool={onPaintTool}
      onUtilityTool={onUtilityTool}
      onToggleSelection={onToggleSelection}
      onToggleTransform={onToggleTransform}
      onToggleLayers={toggleLayersPanel}
      onToggleActions={toggleActionsPanel}
      onUndo={undo}
      onRedo={redo}
      onSelectionMode={setSelectionMode}
      layerPickActive={layerPickActive}
      layerPickError={layerPick.error}
      layerPickStatus={layerPick.mask?.bounds ? '已选图层：' + layerPick.mask.layerNames.join('、') : '点选画面上的分层内容'}
      onLayerPickUndo={layerPick.undoPoint}
      layerPickPointCount={layerPick.points.length}
      layerPickCanAccept={Boolean(layerPick.mask?.bounds)}
      onLayerPick={toggleLayerPick}
      onLayerPickAccept={() => acceptLayerPick()}
      onLayerPickFill={() => acceptLayerPick(true)}
      layerPickFillDisabled={!layerPick.mask?.bounds || readOnly || !layerIsVisible() || activeLayerLocked}
      onLayerPickCancel={stopLayerPick}
      onFill={() => fillSolid()}
      fillDisabled={!selection?.bounds || solidFillDisabled}
      fillLabel="填充选区"
      onSave={() => { save().catch(() => {}); }}
      onClose={() => { requestClose(); }}
      saveDisabled={readOnly || saving || loadingArt || !readyRef.current}
      saveTitle={saving ? '保存中 (Ctrl+S)' : dirty ? '有未保存更改 (Ctrl+S)' : '保存 (Ctrl+S)'}
      saveLabel="保存"
      closeLabel={peer ? '返回配对' : '返回画布'}
    >
      <button
        type="button"
        data-testid="paint-action-whole-layer-fill"
        title="用前景色填满当前图层，可撤销"
        disabled={wholeLayerFillDisabled}
        onClick={() => { fillSolid(colorRef.current, null); setActionsOpen(false); }}
      >
        整层填色
      </button>
      {selection && <button
        type="button"
        data-testid="paint-action-solid-fill"
        title="用前景色填充当前选区（Alt + Backspace）"
        disabled={solidFillDisabled}
        onClick={() => { fillSolid(); setActionsOpen(false); }}
      >
        填充选区
      </button>}
      <div className="paint-actions-tools" role="group" aria-label="其他工具">
        {TOOLS.filter(([id]) => OVERFLOW_TOOLS.has(id)).map(([id, label, shortcut, Icon]) => (
          <button type="button" key={id} data-testid={`paint-tool-${id}`} aria-label={label} title={shortcut ? `${label}（${shortcut}）` : label} aria-pressed={tool === id} onClick={() => onUtilityTool(id)}><Icon size={16} /><span className="paint-tool-name">{label}</span></button>
        ))}
      </div>
      <button type="button" data-testid="paint-flip" title="水平镜像（H）" aria-pressed={flip} onClick={() => flipViewRef.current?.()}><FlipHorizontal2 size={16} />水平镜像</button>
      <button type="button" data-testid="paint-fit" title="适合屏幕并复位旋转（Ctrl + 0）" onClick={() => { fitArtworkRef.current(true); }}><Locate size={16} /><span>适配</span></button>
      {!focusMode && <button type="button" data-testid="paint-focus" aria-pressed={false} aria-keyshortcuts={'\\'} title="专注模式（\）" onClick={toggleFocusMode}>专注</button>}
      <div className="paint-modes" role="group" aria-label="输出模式">
        {OUTPUT_MODES.map((mode) => <button type="button" key={mode} aria-pressed={doc.outputMode === mode} onClick={() => commitDoc({ ...doc, outputMode: mode })}>{OUTPUT_MODE_LABELS[mode]}</button>)}
        <select data-testid="paint-output" value={doc.outputMode} onChange={(event) => commitDoc({ ...doc, outputMode: event.target.value })}>{OUTPUT_MODES.map((mode) => <option key={mode} value={mode}>{OUTPUT_MODE_LABELS[mode]}</option>)}</select>
      </div>
      {!peer && <button type="button" data-testid="paint-lan-open" disabled={!readyRef.current || readOnly} onClick={() => { setActionsOpen(false); connectLan(); }}><i />连接平板</button>}
    </PaintStudioControls>
    {quickPaintVisible &&
      <PaintQuickPalette anchor={quickPaint.anchor} pinned={quickPinned} color={colorWell} colors={quickPaint.colors}
        brushId={brush.id} brushes={quickPaint.brushIds.map(id => library.find(item => item.id === id)).filter(Boolean)} onColor={hex => chooseQuick(hex, false)}
        onBrush={preset => chooseQuick(preset, true)} onPin={() => setQuickPinned(value => !value)}
        onClose={closeQuickPaint} />}
    <aside id="paint-brush-panel" inert={!readyRef.current} className="paint-drawer left" hidden={!brushVisible} aria-label="画笔与颜色">
      <div className="paint-tabs">
        <button type="button" aria-pressed={leftTab === 'brush'} onClick={() => { setLeftTab('brush'); setColorOpen(false); }}>笔刷</button>
        <button type="button" aria-pressed={leftTab === 'color'} onClick={() => { setLeftTab('color'); setColorOpen(true); }}>颜色</button>
        <button type="button" aria-pressed={leftTab === 'select'} onClick={() => { setLeftTab('select'); setColorOpen(false); }}>选区与工具</button>
      </div>
      {(leftTab === 'brush' || leftTab === 'color') && <>
        <div className="paint-color-row">
          <div className="paint-sv" data-testid="paint-sv" style={{ background: `linear-gradient(to top, #000, transparent), linear-gradient(to right, #fff, hsl(${hsv.h} 100% 50%))` }} onPointerDown={pickSv} onPointerMove={(event) => { if (event.buttons) pickSv(event); }}>
            <i style={{ left: `${hsv.s * 100}%`, top: `${(1 - hsv.v) * 100}%` }} />
          </div>
          <input className="paint-hue" data-testid="paint-hue" type="range" min="0" max="360" aria-label="色相" value={Math.round(hsv.h)} onChange={(event) => setColor(colorToHex(hsvToRgb(Number(event.target.value), hsv.s || 1, hsv.v || 1)))} style={{ background: 'linear-gradient(#f00, #ff0, #0f0, #0ff, #00f, #f0f, #f00)' }} />
        </div>
        <label>HEX<input data-testid="paint-hex" type="text" value={color} onChange={(event) => setColor(event.target.value)} /></label>
        <div className="paint-swatches">{[...new Set([color, ...doc.swatches, ...swatches])].slice(0, 16).map((swatch) => <button type="button" key={swatch} className="paint-swatch" style={{ background: swatch }} aria-label={swatch} onClick={() => setColor(swatch)} />)}</div>
        <button type="button" onClick={() => commitDoc({ ...doc, swatches: [...new Set([color, ...doc.swatches])].slice(0, 24) })}>加入色板</button>
        <div className="paint-colors">
          <button type="button" className="paint-fg" data-testid="paint-foreground" style={{ background: color }} aria-label="交换前景色与背景色" title="交换前景色与背景色 (X)" onClick={() => { const next = color; setColor(background); setBackground(next); }} />
          <input type="color" className="paint-fg back" data-testid="paint-background" value={background} aria-label="背景色" title="设置背景色" onChange={event => setBackground(event.target.value)} />
        </div>
        <button type="button" title="使用系统颜色面板" onClick={() => dialogRef.current?.querySelector('[data-testid="paint-color"]')?.click()}>系统取色</button>
      </>}
      {leftTab === 'brush' && <>
        <div className="paint-brush-library" data-testid="paint-brush-library">
          <span data-testid="paint-brush-active">{brush.name || '笔刷'}</span>
          {BRUSH_CATEGORIES.map(([category, label]) => {
            const entries = library.filter((entry) => (entry.category || 'custom') === category);
            if (!entries.length) return null;
            return <section key={category} className="paint-brush-group" aria-label={label}>
              <h3>{label}</h3>
              <div className="paint-brush-grid">
                {entries.map((entry) => <button type="button" className="paint-preset" key={entry.id}
                  data-testid={`paint-brush-${entry.id}`} aria-pressed={brush.id === entry.id}
                  aria-label={entry.name} aria-description={entry.usage}
                  onClick={() => setBrush(brushState(entry))}>
                  <PaintBrushSample preset={entry} />
                  <strong>{entry.name}</strong>
                  {entry.usage && <small>{entry.usage}</small>}
                </button>)}
              </div>
            </section>;
          })}
          <input ref={abrRef} data-testid="paint-abr-file" type="file" accept=".abr,.png,image/png" hidden onChange={(event) => { importBrushFile(event.target.files?.[0]); event.target.value = ''; }} />
          <button type="button" data-testid="paint-import-abr" onClick={() => abrRef.current?.click()}>导入 ABR / PNG 笔尖</button>
          <button type="button" data-testid="paint-brush-save" onClick={saveCustomBrush}>保存参数预设</button>
          <button type="button" data-testid="paint-brush-delete" onClick={deleteCustomBrush}>删除笔刷</button>
        </div>
        <label><span>笔刷大小 <b>{brush.size}</b></span><input data-testid="paint-size" type="range" min="1" max="500" value={brush.size} onChange={(event) => setBrush({ ...brush, size: Number(event.target.value) })} /></label>
        <label>硬度<input type="range" min="0" max="100" value={brush.hardness} onChange={(event) => setBrush({ ...brush, hardness: Number(event.target.value) })} /></label>
        <label><span>不透明度 <b>{brushOpacity}</b></span><input type="range" min="1" max="100" value={brush.opacity} onChange={(event) => setBrush({ ...brush, opacity: Number(event.target.value) })} /></label>
        <label>流量<input type="range" min="1" max="100" value={brush.flow} onChange={(event) => setBrush({ ...brush, flow: Number(event.target.value) })} /></label>
        <label>间距<input type="range" min="1" max="200" value={brush.spacing} onChange={(event) => setBrush({ ...brush, spacing: Number(event.target.value) })} /></label>
        <label>平滑<input data-testid="paint-smoothing" type="range" min="0" max="100" value={brush.smoothing} onChange={(event) => setBrush({ ...brush, smoothing: Number(event.target.value) })} /></label>
        <label className="paint-check"><input data-testid="paint-eraser-tip" type="checkbox" checked={eraserTip} onChange={(event) => setEraserTip(event.target.checked)} />橡皮沿用笔尖纹理</label>
        <label className="paint-check"><input data-testid="paint-palm" type="checkbox" checked={palmReject} onChange={(event) => setPalmReject(event.target.checked)} />防手掌误触</label>
      </>}
      {leftTab === 'select' && <>
        <label>压感曲线<select data-testid="paint-pressure" value={pressureCurve} onChange={(event) => setPressureCurve(event.target.value)}><option value="linear">线性</option><option value="soft">软</option><option value="hard">硬</option></select></label>
        <label className="paint-check"><input type="checkbox" checked={brush.pressureSize} onChange={(event) => setBrush({ ...brush, pressureSize: event.target.checked })} />压感控制大小</label>
        <label>最小直径 %<input data-testid="paint-min-diameter" type="range" min="1" max="100" value={brush.minDiameter || 20} onChange={(event) => setBrush({ ...brush, minDiameter: Number(event.target.value) })} /></label>
        <label className="paint-check"><input data-testid="paint-pressure-opacity" type="checkbox" checked={Boolean(brush.pressureOpacity)} onChange={(event) => setBrush({ ...brush, pressureOpacity: event.target.checked })} />压感控制不透明度</label>
        <label className="paint-check"><input data-testid="paint-follow" type="checkbox" checked={Boolean(brush.followDirection)} onChange={(event) => setBrush({ ...brush, followDirection: event.target.checked })} />角度跟随运笔</label>
        <label>角度<input data-testid="paint-angle" type="range" min="0" max="360" value={brush.angle || 0} onChange={(event) => setBrush({ ...brush, angle: Number(event.target.value) })} /></label>
        <label>大小抖动<input data-testid="paint-size-jitter" type="range" min="0" max="100" value={brush.sizeJitter || 0} onChange={(event) => setBrush({ ...brush, sizeJitter: Number(event.target.value) })} /></label>
        <label>角度抖动<input data-testid="paint-angle-jitter" type="range" min="0" max="180" value={brush.angleJitter || 0} onChange={(event) => setBrush({ ...brush, angleJitter: Number(event.target.value) })} /></label>
        <label>散布<input data-testid="paint-scatter" type="range" min="0" max="100" value={Math.round((brush.scatter || 0) * 50)} onChange={(event) => setBrush({ ...brush, scatter: Number(event.target.value) / 50 })} /></label>
        <label>几何<select data-testid="paint-shape" value={shape} onChange={(event) => setShape(event.target.value)}><option value="line">直线</option><option value="arrow">箭头</option><option value="rect">空心矩形</option><option value="rect-fill">实心矩形</option><option value="ellipse">空心椭圆</option><option value="ellipse-fill">实心椭圆</option></select></label>
        <label>套索<select data-testid="paint-lasso-mode" value={lassoMode} onChange={(event) => setLassoMode(event.target.value)}><option value="free">自由套索</option><option value="polygon">多边形套索</option></select></label>
        <label>选区<select data-testid="paint-select-mode" value={selectionMode} onChange={(event) => setSelectionMode(event.target.value)}><option value="new">新建</option><option value="add">加选</option><option value="subtract">减选</option></select></label>
        <label>容差<input data-testid="paint-tolerance" type="range" min="0" max="100" value={tolerance} onChange={(event) => setTolerance(Number(event.target.value))} /></label>
        <label>填充扩边<input type="range" min="0" max="3" value={expand} onChange={(event) => setExpand(Number(event.target.value))} /></label>
        <label>羽化<input data-testid="paint-feather" type="range" min="0" max="20" value={feather} onChange={(event) => setFeather(Number(event.target.value))} /></label>
        <button type="button" data-testid="paint-apply-feather" onClick={() => selection && setSelection(featherSelection(selection, feather))}>应用羽化</button>
        <button type="button" data-testid="paint-grow" onClick={() => selection && setSelection(growSelection(selection, 1))}>扩展选区</button>
        <button type="button" data-testid="paint-shrink" onClick={() => selection && setSelection(growSelection(selection, -1))}>收缩选区</button>
        <label className="paint-check"><input type="checkbox" checked={sampleAll} onChange={(event) => setSampleAll(event.target.checked)} />参考全部可见层</label>
      </>}
    </aside>
    <div className="paint-stage-wrap" data-testid="paint-viewport" ref={viewportRef} onPointerMove={moveBrushCursor} onPointerLeave={hideBrushCursor}>
      {tool === 'bucket' && !transform && <div className="paint-fill-actions" role="group" aria-label="填色选项">
        <label>边界<select data-testid="paint-fill-reference" value={doc.fillSettings.referenceMode === 'layer' ? `layer:${doc.fillSettings.referenceLayerId}` : doc.fillSettings.referenceMode} onChange={(event) => {
          const value = event.target.value;
          if (value === 'visible' || value === 'active') commitFillSettings({ referenceMode: value, referenceLayerId: '' });
          else if (value.startsWith('layer:')) commitFillSettings({ referenceMode: 'layer', referenceLayerId: value.slice(6) });
        }}><option value="visible">可见图层与底图</option><option value="active">当前图层</option>{doc.layers.map((layer) => <option key={layer.id} value={`layer:${layer.id}`}>{layer.name}</option>)}</select></label>
        <label>闭合断口 {doc.fillSettings.closeGap === 0 ? '关闭' : `${doc.fillSettings.closeGap} px`}<input data-testid="paint-fill-gap" type="range" min="0" max="8" step="1" aria-label="闭合断口宽度" value={doc.fillSettings.closeGap} onChange={(event) => commitFillSettings({ closeGap: Number(event.target.value) })} /></label>
        <label>容差 {tolerance}%<input type="range" aria-label="填色容差" min="0" max="100" value={tolerance} onChange={event => setTolerance(Number(event.target.value))} /></label>

        <button type="button" data-testid="paint-fill-solid" disabled={solidFillDisabled} onClick={() => fillSolid()}>
          {solidFillLabel}
        </button>
      </div>}
      {tool === 'geometry' && !transform && <div className="paint-fill-actions">
        <label>几何<select aria-label="几何形状" value={shape} onChange={event => setShape(event.target.value)}>
          {Object.entries({ line: '直线', arrow: '箭头', rect: '空心矩形', 'rect-fill': '实心矩形', ellipse: '空心椭圆', 'ellipse-fill': '实心椭圆' }).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
      </div>}
      {loadError && <div role="alert" className="paint-load-error">
        <span>{loadError} {readyRef.current ? '图层仍可编辑。' : '已暂停编辑和保存。'}</span>
        <button type="button" data-testid="paint-load-retry" onClick={() => setLoadAttempt(value => value + 1)}>重新载入</button>
      </div>}
      {transform && <div className="paint-transform-bar" data-testid="paint-transform-bar">
        <label>缩放<input type="number" value={transform.scaleX} onChange={(event) => setTransform({ ...transform, scaleX: Number(event.target.value), scaleY: Number(event.target.value) })} /></label>
        <label>旋转<input type="number" value={transform.rotation} onChange={(event) => setTransform({ ...transform, rotation: Number(event.target.value) })} /></label>
        <button type="button" onClick={() => setTransform({ ...transform, flipH: !transform.flipH })}>水平翻转</button>
        <button type="button" onClick={() => setTransform({ ...transform, flipV: !transform.flipV })}>垂直翻转</button>
        <button type="button" data-testid="paint-transform-apply" onClick={confirmTransform}>确认</button>
        <button type="button" onClick={() => setTransform(null)}>取消</button>
      </div>}
      <div className="paint-stage-hud">
        {(selection || polygon.length > 0) && <button type="button" data-testid="paint-clear-selection" title="取消选区（Ctrl + D）" onClick={clearPaintSelection}>取消选区</button>}
        {onMaskExport && !readOnly && !transform && (layerPickActive ? layerPick.mask?.bounds : selection?.bounds) && <button type="button" data-testid="paint-qwen-mask-export" aria-label="导出 Qwen 遮罩" title="把选区导出为白选区、黑背景的不透明遮罩" onClick={exportMask}>导出 Qwen 遮罩</button>}
        <label className="paint-hud-zoom" title="缩放（Ctrl + ＋ / －，滚轮）">
          <ZoomIn size={14} />
          <span>{Math.round(zoom * 100)}%</span>
          <input data-testid="paint-zoom" type="range" min="1" max="800" value={Math.round(zoom * 100)} onChange={(event) => centerViewChange(Number(event.target.value) / 100, rotation)} />
        </label>
        <label className="paint-hud-rotate" title="旋转">
          <RotateCw size={14} />
          <input data-testid="paint-rotation" type="range" min="-180" max="180" value={rotation} onChange={(event) => centerViewChange(zoom, Number(event.target.value))} />
        </label>
        <span className="paint-ink" title="当前图层非透明像素数" data-testid="paint-ink">{ink}</span>
        <span className="paint-input-source" data-testid="paint-input-source" ref={inputBadgeRef}>鼠标</span>
      </div>
      <div className="paint-stage-frame" style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom}) rotate(${rotation}deg) scaleX(${flip ? -1 : 1})` }}>
        <div ref={brushCursorRef} className="paint-brush-cursor" data-testid="paint-brush-cursor" aria-hidden="true" />
        {moveFrame && <div className="paint-move-frame" aria-hidden="true" style={{ left: moveFrame.x, top: moveFrame.y, width: moveFrame.width, height: moveFrame.height }} />}
        <canvas ref={canvasRef} className={`paint-stage${doc.paper.background === 'transparent' ? ' is-transparent' : ''}`} data-testid="paint-stage" onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp} onPointerCancel={onPointerUp} onLostPointerCapture={onPointerUp} onContextMenu={(event) => {
          event.preventDefault();
          if (event.nativeEvent.pointerType !== 'touch') openQuickPaint({ x: event.clientX, y: event.clientY });
        }} onDoubleClick={() => {
          if (polygon.length < 3) return;
          const next = lassoSelection(doc.paper.width, doc.paper.height, polygon);
          setSelection(combineSelection(selectionRef.current, next, selectionMode));
          setPolygon([]);
        }} />
        <PaintSelectionOverlay committed={!tool.startsWith('select-') && !transform} width={doc.paper.width} height={doc.paper.height} selection={selection} motion={selectionMotion} gesture={selectionGesture} polygon={polygon} polygonCursor={polygonCursor} zoom={zoom} />
        {layerPickActive && <PaintLayerPickOverlay width={doc.paper.width} height={doc.paper.height} mask={layerPick.mask} points={layerPick.points} />}
        {transform && <div className="paint-transform" data-testid="paint-transform" style={{ left: transform.bounds.x + transform.dx + transform.bounds.width * (1 - transform.scaleX) / 2, top: transform.bounds.y + transform.dy + transform.bounds.height * (1 - transform.scaleY) / 2, width: Math.abs(transform.bounds.width * transform.scaleX), height: Math.abs(transform.bounds.height * transform.scaleY), transform: `rotate(${transform.rotation}deg) scaleX(${transform.flipH ? -1 : 1}) scaleY(${transform.flipV ? -1 : 1})` }}
          onPointerDown={(event) => { event.stopPropagation(); event.currentTarget.setPointerCapture?.(event.pointerId); const canvas = canvasRef.current; const viewport = stageViewport(canvas); const start = paintPoint(event, canvas, viewport, event); drawRef.current = { kind: 'transform-move', pointerId: event.pointerId, viewport, start, base: { ...transform } }; }}
          onPointerMove={(event) => {
            const action = drawRef.current;
            if (!action || !String(action.kind).startsWith('transform')) return;
            if (isForeignPointer(action.pointerId, event.pointerId)) return;
            if (event.buttons === 0) { drawRef.current = null; pointersRef.current.clear(); return; }
            const point = paintPoint(event, canvasRef.current, action.viewport, event);
            if (action.kind === 'transform-move') setTransform({ ...action.base, dx: action.base.dx + point.x - action.start.x, dy: action.base.dy + point.y - action.start.y });
            if (action.kind === 'transform-scale') {
              const width = Math.max(1, action.base.bounds.width);
              const height = Math.max(1, action.base.bounds.height);
              const dx = point.x - action.start.x;
              const dy = point.y - action.start.y;
              const handle = action.handle;
              let scaleX = action.base.scaleX;
              let scaleY = action.base.scaleY;
              if (handle.includes('e')) scaleX = Math.max(0.05, (width * action.base.scaleX + dx) / width);
              if (handle.includes('w')) scaleX = Math.max(0.05, (width * action.base.scaleX - dx) / width);
              if (handle.includes('s')) scaleY = Math.max(0.05, (height * action.base.scaleY + dy) / height);
              if (handle.includes('n')) scaleY = Math.max(0.05, (height * action.base.scaleY - dy) / height);
              setTransform({ ...action.base, scaleX, scaleY });
            }
            if (action.kind === 'transform-rotate') {
              const cx = action.base.bounds.x + action.base.bounds.width / 2;
              const cy = action.base.bounds.y + action.base.bounds.height / 2;
              setTransform({ ...action.base, rotation: Math.round(Math.atan2(point.y - cy, point.x - cx) * 180 / Math.PI) });
            }
          }}
          onPointerUp={() => { if (String(drawRef.current?.kind || '').startsWith('transform')) drawRef.current = null; }}>
          {['nw', 'n', 'ne', 'e', 'se', 's', 'sw', 'w'].map((handle) => <i key={handle} data-handle={handle} onPointerDown={(event) => { event.stopPropagation(); event.currentTarget.setPointerCapture?.(event.pointerId); const canvas = canvasRef.current; const viewport = stageViewport(canvas); drawRef.current = { kind: 'transform-scale', pointerId: event.pointerId, viewport, handle, start: paintPoint(event, canvas, viewport, event), base: { ...transform } }; }} />)}
          <b data-handle="rotate" onPointerDown={(event) => { event.stopPropagation(); const canvas = canvasRef.current; const viewport = stageViewport(canvas); drawRef.current = { kind: 'transform-rotate', pointerId: event.pointerId, viewport, start: paintPoint(event, canvas, viewport, event), base: { ...transform } }; }} />
        </div>}
      </div>
    </div>
    <aside id="paint-layers-panel" inert={!readyRef.current} className="paint-drawer right" data-testid="paint-layers" hidden={!layersVisible} aria-label="图层、纸张与平板">
      <div className="paint-tabs">
        <button type="button" data-testid="paint-tab-layers" aria-pressed={rightTab === 'layers'} onClick={() => setRightTab('layers')}>图层</button>
        <button type="button" data-testid="paint-tab-paper" aria-pressed={rightTab === 'paper'} onClick={() => setRightTab('paper')}>纸张</button>
        <button type="button" data-testid="paint-tab-lan" aria-pressed={rightTab === 'lan'} onClick={() => setRightTab('lan')}>平板</button>
      </div>
      {rightTab === 'paper' && <>
      <label>纸张<select data-testid="paint-preset" value="" onChange={(event) => { const preset = PAPER_PRESETS.find((item) => item.id === event.target.value); if (preset) updatePaper(preset); }}><option value="">预设</option>{PAPER_PRESETS.map((preset) => <option key={preset.id} value={preset.id}>{preset.label}</option>)}</select></label>
      <label>宽<input data-testid="paint-width" type="number" min="64" max="4096" value={doc.paper.width} onChange={(event) => updatePaper({ width: Number(event.target.value) })} /></label>
      <label>高<input data-testid="paint-height" type="number" min="64" max="4096" value={doc.paper.height} onChange={(event) => updatePaper({ height: Number(event.target.value) })} /></label>
      <button type="button" data-testid="paint-match-base" disabled={!baseImage} onClick={() => baseRef.current && updatePaper(initialPaperForBase({ ...doc, touched: false }, baseRef.current))}>一键匹配底图尺寸</button>
      <label>纸底<select data-testid="paint-paper-background" value={doc.paper.background} onChange={(event) => updatePaper({ background: event.target.value })}>{BACKGROUNDS.map((item) => <option key={item} value={item}>{BACKGROUND_LABELS[item]}</option>)}</select></label>
      <label>纸纹<select data-testid="paint-paper-texture" value={doc.paper.texture} onChange={(event) => updatePaper({ texture: event.target.value })}>{TEXTURES.map((item) => <option key={item} value={item}>{TEXTURE_LABELS[item]}</option>)}</select></label>
      <label>纸纹透明度<input type="range" min="0" max="100" value={doc.paper.textureOpacity} onChange={(event) => updatePaper({ textureOpacity: Number(event.target.value) })} /></label>
      <label className="paint-check"><input type="checkbox" checked={doc.paper.textureInOutput} onChange={(event) => updatePaper({ textureInOutput: event.target.checked })} />纸纹进入成图</label>
      <label>规划线<select data-testid="paint-guides" value={doc.paper.guideGrid} onChange={(event) => updatePaper({ guideGrid: event.target.value })}>{GUIDES.map((item) => <option key={item} value={item}>{GUIDE_LABELS[item]}</option>)}</select></label>
      <label>底图透明度<input type="range" min="0" max="100" value={doc.baseOverlay.opacity} onChange={(event) => commitDoc({ ...doc, baseOverlay: { ...doc.baseOverlay, opacity: Number(event.target.value) } })} /></label>
      <button type="button" onClick={() => commitDoc({ ...doc, baseOverlay: { ...doc.baseOverlay, position: doc.baseOverlay.position === 'above' ? 'below' : 'above', visible: true } })}>底图{doc.baseOverlay.position === 'above' ? '置顶' : '置底'}</button>
      </>}
      {rightTab === 'layers' && <>
      <div className="paint-layer-quick-actions">
      <button type="button" className="paint-add-layer" data-testid="paint-add-layer" aria-label="新建图层" title={layerLimitReached ? LAYER_LIMIT_MESSAGE : '新建图层（Ctrl + Alt + Shift + N）'} disabled={createLayerDisabled} onClick={createLayer}>+ 新建图层</button>
        <button type="button" data-testid="paint-layer-fill-all" disabled={wholeLayerFillDisabled}
          title="用前景色覆盖当前图层的整张画纸" onClick={() => fillSolid(colorRef.current, null)}>整层填色</button>

      </div>
      <div className="paint-layers" ref={layerListRef}>{layerRows.map(({ id, layer, group, depth }) => {
        const indent = { '--paint-layer-depth': Math.min(depth, 7) };
        const reference = layer && doc.fillSettings.referenceMode === 'layer' && doc.fillSettings.referenceLayerId === id;
        const collapsed = group && collapsedLayerGroups.has(id);
        const parentLocked = group && isPaintGroupLocked(doc, group.parentId);
        const groupHasLock = group && group.layerIds.some(id => isPaintLayerLocked(doc, id));
        return <React.Fragment key={id}>
          {group && <div className="paint-layer-group" style={indent} data-group-parent={group.parentId || ''} data-testid={'paint-layer-group-' + group.id}
            data-layer-drop={group.id} data-drop-edge={layerDrop?.showId === group.id ? layerDrop.marker : undefined}
            data-group-locked={Boolean(group.locked || parentLocked)} data-group-visible={group.visible !== false}
            onContextMenu={event => {
              if (readOnly || groupNameEditRef.current === group.id) return;
              event.preventDefault();
              pickGroup(group);
              setGroupMenuId(group.id);
            }}>
            <button type="button" className="paint-layer-group-toggle" aria-expanded={!collapsed}
              aria-label={collapsed ? '展开' + group.name : '折叠' + group.name}
              onClick={() => setCollapsedLayerGroups(previous => {
                const next = new Set(previous);
                if (!next.delete(group.id)) next.add(group.id);
                return next;
              })}><ChevronRight size={16} /></button>
            <button type="button" className="paint-eye" data-testid={'paint-group-visible-' + group.id}
              aria-label={group.name + '可见'} aria-pressed={group.visible !== false} disabled={groupActionsDisabled || parentLocked}
              onClick={() => changeGroup(group.id, { visible: group.visible === false })}>{group.visible !== false ? <Eye size={14} /> : <EyeOff size={14} />}</button>
            {group.locked || parentLocked ? <Lock size={15} aria-label="已锁定" /> : <Folder size={15} aria-hidden="true" />}
            {groupRenameId === group.id
              ? <input type="text" data-paint-group-name={group.id} aria-label="组名称" defaultValue={group.name}
                  ref={input => { if (input && document.activeElement !== input) { input.focus(); input.select(); } }}
                  onBlur={event => finishGroupName(group.id, event.currentTarget.value)} />
              : <button type="button" data-layer-select={group.id} aria-pressed={group.layerIds.every(id => layerIds.includes(id))}
                  onDoubleClick={() => { if (!parentLocked) editGroupName(group.id); }}
                  onClick={event => groupTitleClick(event, group)}>{group.name}</button>}
            <button type="button" className="paint-group-blend-chip" data-testid={'paint-group-style-' + group.id}
              title={GROUP_BLEND_LABELS[group.blendMode ?? 'passthrough'] + ' · ' + (group.opacity ?? 100) + '%'}
              aria-label={group.name + '混合和不透明度'} onClick={() => openGroupAppearance(group)}>
              {GROUP_BLEND_SHORT[group.blendMode ?? 'passthrough']}
            </button>
            <button type="button" aria-label={group.name + '组操作'} aria-expanded={groupMenuId === group.id} disabled={readOnly}
              onClick={() => setGroupMenuId(previous => previous === group.id ? null : group.id)}><MoreHorizontal size={16} /></button>
          </div>}
          {group && groupMenuId === group.id && !readOnly && <div className="paint-layer-group-menu" style={indent} role="group" aria-label={group.name + '操作'}>
            <button type="button" data-testid="paint-group-rename" disabled={groupActionsDisabled || parentLocked} onClick={() => editGroupName(group.id)}>重命名</button>
            <button type="button" data-testid="paint-group-lock" disabled={groupActionsDisabled || parentLocked} onClick={() => {
              changeGroup(group.id, { locked: !group.locked });
              setGroupMenuId(null);
            }}>{group.locked ? '解锁组' : '锁定组'}</button>
            <button type="button" data-testid="paint-group-copy" disabled={groupActionsDisabled || groupHasLock || doc.layers.length + group.layerIds.length > MAX_LAYERS}
              title={doc.layers.length + group.layerIds.length > MAX_LAYERS ? LAYER_LIMIT_MESSAGE : '复制图层组'}
              onClick={() => copyGroup(group.id)}>复制组</button>
            <button type="button" data-testid="paint-group-delete" disabled={groupActionsDisabled || groupHasLock || doc.layers.length === group.layerIds.length}
              title={doc.layers.length === group.layerIds.length ? '至少保留 1 个图层' : '删除组和子层'}
              onClick={() => requestGroupDelete(group.id)}>删除组</button>
          </div>}
          {layer && <div style={indent} className={`paint-layer${layer.id === doc.activeLayerId ? ' active' : layerIds.includes(layer.id) ? ' is-selected' : ''}${reference ? ' is-reference' : ''}${depth ? ' is-grouped' : ''}`} data-testid={`paint-layer-${layer.id}`} data-reference={reference ? 'true' : 'false'}
            data-layer-drop={layer.id} data-drop-edge={layerDrop?.showId === layer.id ? layerDrop.marker : undefined}
            data-group-hidden={depth > 0 && layer.visible && !isPaintLayerVisible(doc, id)}>
            <LayerThumb buffer={buffersRef.current.get(layer.id)} version={thumbVersions[layer.id]} loading={loadingArt} />
            <button type="button" className="paint-eye" aria-label={`${layer.name}可见`} aria-pressed={layer.visible} disabled={readOnly || isPaintLayerLocked(doc, id)} onClick={() => commitDoc(patchLayer(doc, layer.id, { visible: !layer.visible }).doc)}>{layer.visible ? <Eye size={14} /> : <EyeOff size={14} />}</button>
            <button type="button" data-layer-select={layer.id} aria-pressed={layerIds.includes(layer.id)} onClick={event => clickLayerName(event, layer.id)}>{layer.name}{reference ? ' · 参考' : ''}</button>
            <span>{layer.alphaLock ? <Lock size={12} /> : null}{layer.clippingMask ? <Layers size={12} /> : null}{layer.opacity}%</span>
          </div>}
        </React.Fragment>;
      })}</div>
      {(multipleLayers || canUngroup) && <div className="paint-layer-batch" role="group" aria-label="所选图层">
        {multipleLayers && <span data-testid="paint-layer-selection-count">已选 {layerIds.length} 层</span>}
        {multipleLayers && <button type="button" data-testid="paint-merge-selected" disabled={readOnly || selectionHasLock || Boolean(transform)}
          title="合并所选图层（Ctrl + E）" onClick={() => mergeSelection()}>合并所选</button>}
        {canGroup && <button type="button" data-testid="paint-group-selected" disabled={readOnly || selectionHasLock || Boolean(transform)}
          title="分组（Ctrl + G）" onClick={() => editLayerGroups()}>分组</button>}
        {canUngroup && <button type="button" data-testid="paint-ungroup-selected" disabled={readOnly || selectionHasLock || Boolean(transform)}
          title="取消分组（Ctrl + Shift + G）" onClick={() => editLayerGroups(true)}>取消分组</button>}
      </div>}
      <p>{doc.layers.length}/12</p>
      {doc.layers.length >= 12 && <p>{LAYER_LIMIT_MESSAGE}</p>}
      {pickedGroup ? <div ref={groupAppearanceRef} className="paint-group-appearance" data-paint-group-style>
        <label>组混合模式
          <select data-testid="paint-group-blend" disabled={groupActionsDisabled || groupStyleLocked}
            value={pickedGroup.blendMode ?? 'passthrough'}
            onChange={event => changeGroup(pickedGroup.id, { blendMode: event.currentTarget.value })}>
            {GROUP_BLEND_MODES.map(mode => <option key={mode} value={mode}>{GROUP_BLEND_LABELS[mode]}</option>)}
          </select>
        </label>
        <label>
          <span>组不透明度 <output data-testid="paint-group-opacity-value">
            {groupOpacityDraft?.id === pickedGroup.id ? groupOpacityDraft.value : pickedGroup.opacity ?? 100}%
          </output></span>
          <input ref={groupOpacityInputRef} data-testid="paint-group-opacity" type="range" min="0" max="100"
            disabled={groupActionsDisabled || groupStyleLocked} defaultValue={pickedGroupOpacity}
            onPointerDown={event => { groupOpacityPointer.current = event.pointerId; }}
            onInput={event => adjustGroupOpacity(pickedGroup.id, Number(event.currentTarget.value))}
            onBlur={() => {
              if (groupOpacityPointer.current === null) finishGroupOpacityRef.current();
            }} />
        </label>
      </div> : <>
      <label>图层名<input data-testid="paint-layer-name" disabled={readOnly || activeLayerLocked} type="text" value={activeLayer().name} onChange={(event) => commitDoc(renameLayer(doc, doc.activeLayerId, event.target.value).doc)} /></label>
      <label>图层不透明度<input data-testid="paint-layer-opacity" disabled={readOnly || activeLayerLocked} type="range" min="0" max="100" value={activeLayer().opacity} onChange={(event) => commitDoc(patchLayer(doc, doc.activeLayerId, { opacity: Number(event.target.value) }).doc)} /></label>
      <label>混合<select data-testid="paint-blend" disabled={readOnly || activeLayerLocked} value={activeLayer().blendMode} onChange={(event) => commitDoc(patchLayer(doc, doc.activeLayerId, { blendMode: event.target.value }).doc)}>{LAYER_BLEND_MODES.map((mode) => <option key={mode} value={mode}>{LAYER_BLEND_MODE_LABELS[mode]}</option>)}</select></label>
      <label className="paint-check"><input type="checkbox" disabled={readOnly || activeLayerLocked} checked={activeLayer().alphaLock} onChange={(event) => commitDoc(patchLayer(doc, doc.activeLayerId, { alphaLock: event.target.checked }).doc)} />锁定透明像素</label>
      <label className="paint-check"><input type="checkbox" disabled={readOnly || activeLayerLocked} checked={activeLayer().clippingMask} onChange={(event) => commitDoc(patchLayer(doc, doc.activeLayerId, { clippingMask: event.target.checked }).doc)} />剪贴蒙版</label>
      </>}
      {!pickedGroup && <div className="paint-local-mask">
        <button type="button" data-testid="paint-local-mask-layer" aria-pressed={doc.localMask?.layerId === doc.activeLayerId}
          disabled={readOnly || activeLayerLocked}
          onClick={() => commitDoc({ ...docRef.current, localMask: doc.localMask?.layerId === doc.activeLayerId ? null :
            { layerId: doc.activeLayerId, inverted: false, feather: 0, assetPath: '' } })}>
          {doc.localMask?.layerId === doc.activeLayerId ? '取消局部遮罩图层' : '设为局部遮罩图层'}
        </button>
        {doc.localMask?.layerId === doc.activeLayerId && <>
          <button type="button" data-testid="paint-local-mask-invert" aria-pressed={doc.localMask.inverted}
            disabled={readOnly || activeLayerLocked} onClick={() => {
              const current = docRef.current;
              commitDoc({ ...current, localMask: { ...current.localMask, inverted: !current.localMask.inverted } });
            }}>反转遮罩</button>
          <label>遮罩羽化（像素）<input type="number" min="0" max="20" data-testid="paint-local-mask-feather"
            disabled={readOnly || activeLayerLocked} value={doc.localMask.feather}
            onChange={event => {
              const current = docRef.current;
              const feather = Math.max(0, Math.min(20, Number(event.target.value) || 0));
              commitDoc({ ...current, localMask: { ...current.localMask, feather } });
            }} /></label>
          <button type="button" data-testid="paint-local-mask-clear" disabled={readOnly || activeLayerLocked}
            onClick={() => {
              const current = docRef.current;
              replaceDoc({ ...current, localMask: { ...current.localMask, inverted: false } },
                new Map([[current.activeLayerId, new PaintBuffer(current.paper.width, current.paper.height)]]));
            }}>清空遮罩</button>
        </>}
      </div>}
      <div className="paint-layer-ops" data-testid="paint-layer-ops">
        <button type="button" aria-label="向下合并" title={activeLayerIndex <= 0 ? '下方没有图层' : '向下合并（Ctrl + E）'}
          data-testid="paint-merge-down" disabled={mergeLayerDisabled} onClick={mergeActiveDown}><ArrowDown size={15} /></button>
        <button type="button" title="盖印可见层（Ctrl + Alt + Shift + E）" data-testid="paint-stamp" onClick={stampVisibleLayers}><Stamp size={15} /></button>
        <button type="button" title="清空当前图层" data-testid="paint-clear-layer" disabled={readOnly || activeLayerLocked} onClick={() => commitPixels({ ...clearBuffer(activeBuffer()), layerId: doc.activeLayerId })}><Eraser size={15} /></button>
        <button type="button" title="图层着色" data-testid="paint-tint" disabled={readOnly || activeLayerLocked} onClick={() => { const entry = tintBuffer(buffersRef.current.get(doc.activeLayerId), color); commitPixels({ ...entry, layerId: doc.activeLayerId }); }}><Paintbrush size={15} /></button>
      </div>
      <div className="paint-layer-actions">
        <button type="button" title="上移" disabled={readOnly || selectionHasLock} onClick={() => moveChosenLayers(true)}><ArrowUp size={13} />上移</button>
        <button type="button" title="下移" disabled={readOnly || selectionHasLock} onClick={() => moveChosenLayers(false)}><ArrowDown size={13} />下移</button>
        <button type="button" title="指定或取消当前图层作为线稿参考" data-testid="paint-set-reference" aria-pressed={doc.fillSettings.referenceMode === 'layer' && doc.fillSettings.referenceLayerId === doc.activeLayerId} onClick={toggleFillReference}>{doc.fillSettings.referenceMode === 'layer' && doc.fillSettings.referenceLayerId === doc.activeLayerId ? '取消参考' : '设为参考'}</button>
        <button type="button" title={pickedGroup ? '复制组（Ctrl + J）' : '复制图层（Ctrl + J）'}
          disabled={groupActionsDisabled || selectionHasLock || doc.layers.length + layerIds.length > MAX_LAYERS}
          data-testid="paint-duplicate-layer"
          onClick={() => pickedGroup ? copyGroup(pickedGroup.id) : copyCurrentLayer(false)}><Copy size={13} />{pickedGroup ? '复制组' : '复制'}</button>
        <button type="button" title={pickedGroup ? '删除组和子层' : '删除图层'}
          disabled={groupActionsDisabled || activeLayerLocked || (pickedGroup && doc.layers.length === pickedGroup.layerIds.length)}
          onClick={() => {
            if (pickedGroup) { requestGroupDelete(pickedGroup.id); return; }
            const removed = deleteLayer(doc);
            if (removed.error) setMessage(removed.error);
            else replaceDoc(removed.doc, new Map([[doc.activeLayerId, null]]));
          }}><Trash2 size={13} />{pickedGroup ? '删除组' : '删除'}</button>
        <button type="button" title="拆出为透明图" data-testid="paint-extract" onClick={() => extract('transparent')}><Image size={13} />透明图</button>
        <button type="button" title="拆出为黑白遮罩" data-testid="paint-extract-mask" onClick={() => extract('mask')}><Square size={13} />遮罩</button>
        <button type="button" title="当前选区一键填白生成遮罩" data-testid="paint-fill-mask" disabled={readOnly || activeLayerLocked} onClick={() => selection && commitPixels(fillColor(activeBuffer(), '#ffffff', selection, false))}>填白遮罩</button>
        <button type="button" title="水平翻转像素" data-testid="paint-transform-flip" disabled={readOnly || activeLayerLocked} onClick={() => commitPixels(transformBuffer(activeBuffer(), selectionRef.current, { flipH: true }))}>翻转像素</button>
      </div>
      </>}
      {rightTab === 'lan' && <>
      {peer ? <p>当前画板已连接电脑。保存时，电脑会把图层写入项目。</p>
        : <button type="button" onClick={connectLan}>连接平板（局域网）</button>}
      {lan?.running && <aside className="paint-lan" data-testid="paint-lan-card">
        <strong>局域网配对</strong>
        {selection && <span>当前选区只作用于电脑。平板按自己的落点和可见边界上色。</span>}
        <div data-testid="paint-lan-qr" dangerouslySetInnerHTML={{ __html: qrSvg(lanUrl, 3) }} />
        <b data-testid="paint-lan-code">{lan.code}</b>
        <a data-testid="paint-lan-link" href={lanUrl}>{lanUrl}</a>
        <label>网卡<select data-testid="paint-lan-host" value={lanHost} onChange={(event) => setLanHost(event.target.value)}>
          {(lan.hosts?.length ? lan.hosts : [{ name: '本机预览', address: '127.0.0.1' }]).map((item) => <option key={item.address} value={item.address}>{item.name} · {item.address}</option>)}
        </select></label>
        <p>若平板打不开，请在 Windows 防火墙允许这个本地端口，或把网络改成专用网络。主工作台仍然只监听 127.0.0.1。</p>
        <button type="button" data-testid="paint-lan-save" onClick={() => { save().catch(() => {}); }}>同步保存到画布</button>
        <button type="button" data-testid="paint-lan-stop" onClick={async () => {
          stopAfterSave.current = true;
          try { await save(); } catch { /* save displays the cause and keeps the session open */ }
          finally { stopAfterSave.current = false; }
        }}>断开平板连接</button>
      </aside>}
      </>}
    </aside>
    {pendingGroupDelete && <dialog ref={showGroupDeleteDialog} className="paint-close-guard" role="alertdialog"
      aria-labelledby="paint-delete-group-title" aria-describedby="paint-delete-group-description"
      data-testid="paint-delete-group-dialog" onCancel={event => { event.preventDefault(); cancelGroupDelete(); }}>
      <div className="paint-close-guard-card">
        <h3 id="paint-delete-group-title">删除图层组</h3>
        <p id="paint-delete-group-description">删除「{pendingGroupDelete.name}」及其中 {pendingGroupDelete.layerIds.length} 个图层？</p>
        <div>
          <button type="button" autoFocus onClick={cancelGroupDelete}>取消</button>
          <button type="button" data-testid="paint-delete-group-confirm" disabled={groupActionsDisabled}
            onClick={confirmGroupDelete}>删除组和子层</button>
        </div>
      </div>
    </dialog>}
    {closeGuard.open && <dialog ref={showModalDialog} className="paint-close-guard" role="alertdialog" aria-labelledby="paint-close-guard-title" data-testid="paint-close-guard" onCancel={(event) => { event.preventDefault(); handleCloseGuard('escape'); }}>
      <div className="paint-close-guard-card">
        <h3 id="paint-close-guard-title">关闭前没有保存成功</h3>
        <p data-testid="paint-close-error">{closeError || '保存失败'}</p>
        <p>画作还在画板上。可以重试保存，继续编辑，或确认放弃未保存的修改后再关闭。</p>
        <div>
          {channelRef.current && <button type="button" onClick={async () => {
            const data = await captureWire();
            const url = URL.createObjectURL(new Blob([JSON.stringify(data)], { type: 'application/json' }));
            const link = document.createElement('a');
            link.href = url; link.download = '画板图层备份.json'; link.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
          }}>下载分层备份</button>}
          <button type="button" data-testid="paint-close-retry" autoFocus onClick={() => handleCloseGuard('retry')}>重试保存并关闭</button>
          <button type="button" data-testid="paint-close-keep" onClick={() => handleCloseGuard('keep')}>继续编辑</button>
          {closeGuard.armed
            ? <button type="button" data-testid="paint-close-discard-confirm" onClick={() => handleCloseGuard('confirm-discard')}>确认放弃并关闭</button>
            : <button type="button" data-testid="paint-close-discard" onClick={() => handleCloseGuard('arm-discard')}>放弃修改并关闭</button>}
        </div>
      </div>
    </dialog>}
  </div>, document.body);
}

async function pngStamp(url) {
  const image = await loadImage(url);
  const canvas = document.createElement('canvas');
  canvas.width = image.width;
  canvas.height = image.height;
  const context = canvas.getContext('2d', { willReadFrequently: true });
  context.drawImage(image, 0, 0);
  const pixels = context.getImageData(0, 0, image.width, image.height).data;
  const alpha = new Uint8Array(image.width * image.height);
  for (let index = 0; index < alpha.length; index += 1) alpha[index] = pixels[index * 4 + 3];
  return { width: image.width, height: image.height, alpha };
}

function LayerThumb({ buffer, version, loading }) {
  const ref = useRef(null);
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas || !buffer || loading) return;
    const size = 36;
    const context = canvas.getContext('2d');
    const pixels = context.createImageData(size, size);
    for (let y = 0; y < size; y += 1) {
      const row = Math.floor((y + 0.5) * buffer.height / size) * buffer.width;
      for (let x = 0; x < size; x += 1) {
        const from = (row + Math.floor((x + 0.5) * buffer.width / size)) * 4;
        pixels.data.set(buffer.data.subarray(from, from + 4), (y * size + x) * 4);
      }
    }
    context.putImageData(pixels, 0, 0);
  }, [buffer, version, loading]);
  return <canvas ref={ref} className="paint-layer-thumb" width={36} height={36} aria-hidden="true" />;
}

function stampPngBase64(stamp) {
  const canvas = document.createElement('canvas');
  canvas.width = stamp.width;
  canvas.height = stamp.height;
  const context = canvas.getContext('2d');
  const image = context.createImageData(stamp.width, stamp.height);
  for (let index = 0; index < stamp.alpha.length; index += 1) {
    image.data[index * 4] = 255;
    image.data[index * 4 + 1] = 255;
    image.data[index * 4 + 2] = 255;
    image.data[index * 4 + 3] = stamp.alpha[index];
  }
  context.putImageData(image, 0, 0);
  return new Promise((resolve, reject) => canvas.toBlob(async (blob) => {
    if (!blob) { reject(new Error('笔尖图案无法编码。')); return; }
    const bytes = new Uint8Array(await blob.arrayBuffer());
    let text = '';
    for (const byte of bytes) text += String.fromCharCode(byte);
    resolve(btoa(text));
  }, 'image/png'));
}
