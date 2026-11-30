import React, { useEffect, useRef, useState } from 'react';
import PaintEditor from './PaintEditor.jsx';
import { exportPairedMask } from './paint-mask-handoff.js';
import { lanJson } from './paint-lan-document.js';

export default function PaintCompanionApp() {
  const [code, setCode] = useState(() => new URLSearchParams(location.search).get('code') || '');
  const [session, setSession] = useState(null);
  const [paired, setPaired] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const opening = useRef(false);
  async function open() {
    if (opening.current) return;
    opening.current = true;
    setLoading(true);
    setError('');
    try {
      let info;
      try { info = await lanJson('/api/lan/session'); }
      catch (e) {
        if (![401, 403].includes(e.status)) throw e;
        if (!code) { setPaired(false); return; }
        info = (await lanJson('/api/lan/pair', { code })).session;
      }
      setPaired(true);
      const snapshot = await lanJson('/api/lan/document');
      const wire = snapshot.document;
      const data = { ...wire, touched: true, layers: wire.layers.map(({ pngBase64, ...layer }) =>
        ({ ...layer, url: 'data:image/png;base64,' + pngBase64 })) };
      const brushes = (info.brushes || []).filter(item => item.stampPngBase64).map(item =>
        ({ ...item, stampUrl: 'data:image/png;base64,' + item.stampPngBase64 }));
      const base = await fetch('/api/lan/base-image', { credentials: 'same-origin', cache: 'no-store' });
      if (!base.ok && base.status !== 404) throw new Error('参考底图读取失败，请重新连接。');
      setSession({ node: { id: info.nodeId, data }, baseImage: base.ok ? { url: '/api/lan/base-image' } : null,
        peer: { ...snapshot, brushes } });
    } catch (e) { setError(e.message); }
    finally { opening.current = false; setLoading(false); }
  }
  useEffect(() => { open(); }, []);
  if (session) return <PaintEditor {...session} onMaskExport={payload => exportPairedMask(session.peer.sessionId, session.node.id, payload)} onClose={() => setSession(null)} />;
  return <main className="companion-shell" data-testid="companion-app">
    <form className="companion-bar" onSubmit={e => { e.preventDefault(); open(); }}>
      <strong>Refmuse 画板</strong>
      {!paired && <label>配对码 <input data-testid="companion-code" autoComplete="one-time-code" inputMode="numeric" value={code} onChange={e => setCode(e.target.value)} /></label>}
      <button disabled={loading} type="submit">{loading ? '正在连接…' : paired ? '重新打开画板' : '配对'}</button>
      <span role="alert">{error}</span>
    </form>
  </main>;
}
