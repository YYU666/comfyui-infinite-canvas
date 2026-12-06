import React from 'react';

export default function ImageComparisonControls({ comparison, side, onChange }) {
  return <div className="image-comparison-controls nodrag nopan" role="group" aria-label="二采原图与结果对照">
    <button type="button" aria-pressed={side === 'source'} onClick={() => onChange('source')}>原图</button>
    <button type="button" aria-pressed={side === 'result'} onClick={() => onChange('result')}>二采结果</button>
    <span className="image-comparison-scale" title="二采配方倍率">{comparison.scale}×</span>
    <span className="image-comparison-size" aria-live="polite">{comparison[side].size.join(' × ')}</span>
  </div>;
}
