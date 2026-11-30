import { useEffect, useRef } from 'react';
import { lanJson } from './paint-lan-document.js';

function encode(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('无法读取遮罩图像。'));
    reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.readAsDataURL(blob);
  });
}

export async function exportPairedMask(session, nodeId, { blob, sourceBlob, isCurrent }) {
  if (!sourceBlob || !blob) throw new Error('缺少选区对应的画面或遮罩。');
  const [sourcePng, maskPng] = await Promise.all([encode(sourceBlob), encode(blob)]);
  if (isCurrent?.() === false) throw new Error('画面或选区已变化，请重新导出');
  const post = body => lanJson('/api/lan/mask-export', { sessionId: session, nodeId, ...body });
  let receipt = await post({ action: 'submit', sourcePng, maskPng });
  const end = Date.now() + 90000;
  while (receipt.status === 'pending' && Date.now() < end) {
    await new Promise(resolve => setTimeout(resolve, 500));
    receipt = await post({ action: 'status', id: receipt.id });
  }
  if (receipt.status !== 'done') throw new Error('电脑尚未确认保存，请保持电脑画板打开后重试。');
}

function pngBlob(encoded) {
  const raw = atob(encoded);
  return new Blob([Uint8Array.from(raw, char => char.charCodeAt(0))], { type: 'image/png' });
}

// The paired tablet owns its preview; only the desktop editor writes project assets.
export function usePaintMaskHandoff(sessionId, nodeId, onExport) {
  const handler = useRef(onExport);
  handler.current = onExport;
  useEffect(() => {
    if (!sessionId || !handler.current) return;
    let stopped = false, busy = false;
    const post = body => lanJson('/api/paint/lan/mask-export', { sessionId, nodeId, ...body });
    async function poll() {
      if (stopped || busy) return;
      busy = true;
      try {
        const { job } = await post({ action: 'take' });
        if (!job) return;
        let ok = false;
        try {
          if (stopped) return;
          await handler.current({ blob: pngBlob(job.maskPng), sourceBlob: pngBlob(job.sourcePng), isCurrent: () => !stopped });
          ok = true;
        } finally {
          await post({ action: 'finish', id: job.id, ok });
        }
      } catch { /* A missing receipt is retried on the next poll. */ }
      finally { busy = false; }
    }
    const timer = setInterval(poll, 800);
    return () => { stopped = true; clearInterval(timer); };
  }, [sessionId, nodeId]);
}
