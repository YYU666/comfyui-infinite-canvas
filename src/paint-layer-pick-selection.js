import { useEffect, useRef, useState } from 'react';

const EMPTY_PICK = { points: [], mask: null, error: '' };

export function usePaintLayerPick({ active, projectId, nodeId, width, height, pickLayer }) {
  const [state, setState] = useState(EMPTY_PICK);
  const current = useRef(state);

  const update = (next) => {
    current.current = next;
    setState(next);
  };
  const cancel = () => update(EMPTY_PICK);
  useEffect(() => {
    current.current = EMPTY_PICK;
    setState(EMPTY_PICK);
  }, [projectId, nodeId, width, height]);

  const run = (points) => {
    const mask = pickLayer(points);
    if (!mask) {
      update({ ...current.current, error: '这里没有可拾选的分层内容，请使用矩形、套索或魔棒选区' });
      return;
    }
    update({ points, mask, error: mask.bounds ? '' : '已减去所选图层，可撤回上一点或继续加选' });
  };

  return {
    ...state,
    addPoint(x, y, mode) {
      if (!active || !Number.isFinite(x) || !Number.isFinite(y) || x < 0 || y < 0 || x >= width || y >= height) return false;
      const { points } = current.current;
      if (points.length >= 64) {
        update({ ...current.current, error: '最多保留 64 个标记，可先撤回上一点' });
        return true;
      }
      const polarity = points.length && mode === 'subtract' ? 'negative' : 'positive';
      run([...points, { x: Math.floor(x), y: Math.floor(y), polarity, id: points.length }]);
      return true;
    },
    undoPoint() {
      const points = current.current.points.slice(0, -1);
      if (points.length) run(points);
      else cancel();
    },
    accept() {
      const { mask } = current.current;
      if (!mask?.bounds) return null;
      cancel();
      return mask;
    },
    cancel,
    invalidateSource() {
      const error = current.current.points.length ? '画面已变化，请重新点选' : '';
      update({ ...EMPTY_PICK, error });
    },
  };
}
