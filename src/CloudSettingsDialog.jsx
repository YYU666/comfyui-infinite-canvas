import React, { useEffect, useState } from 'react';
import { Settings2, X } from 'lucide-react';
import { CLOUD_PROVIDERS, cloudRequest } from './cloud-image.js';

const SOURCES = { saved: '本机保存', env: '环境变量', none: '未配置' };

function ProviderSettings({ provider, initial, setBusy }) {
  const [status, setStatus] = useState(initial);
  const [baseUrl, setBaseUrl] = useState(initial.customBaseUrl ? initial.baseUrl : '');
  const [busy, setLocalBusy] = useState(false);
  const [notice, setNotice] = useState(null);

  async function change(action, form) {
    if (busy) return;
    const input = form?.elements.apiKey;
    const key = input?.value.trim();
    if (input) input.value = '';
    setLocalBusy(true);
    setBusy(provider, true);
    setNotice(null);
    try {
      const result = await cloudRequest('/api/cloud/settings/' + action, {
        provider, ...(action === 'save' ? { baseUrl: baseUrl.trim(), ...(key ? { apiKey: key } : {}) } : {}),
      });
      setStatus(result);
      if (action !== 'test') setBaseUrl(result.customBaseUrl ? result.baseUrl : '');
      setNotice({ text: { save: '设置已保存。', clear: '本机配置已清除。', test: '服务商模型列表验证通过。' }[action] });
    } catch (error) {
      setNotice({ error: true, text: error.message });
    } finally {
      setLocalBusy(false);
      setBusy(provider, false);
    }
  }

  return <form className="settings-section" onSubmit={event => { event.preventDefault(); void change('save', event.currentTarget); }}>
    <h3>{CLOUD_PROVIDERS[provider]}</h3>
    <p className="settings-key-status">{SOURCES[status.source]} {status.masked}</p>
    <label>API Key<input type="password" name="apiKey" autoComplete="new-password" disabled={busy} placeholder="留空保留当前 Key" /></label>
    <label>Base URL<input value={baseUrl} onChange={event => setBaseUrl(event.target.value)} disabled={busy} placeholder={status.customBaseUrl ? '自定义服务地址' : status.baseUrl} /></label>
    <div className="modal-actions">
      <button type="button" disabled={busy} onClick={() => void change('clear')}>清除本机配置</button>
      <button type="button" disabled={busy || !status.configured} onClick={() => void change('test')}>测试连接</button>
      <button className="primary" type="submit" disabled={busy}>保存</button>
    </div>
    {notice && <p className={notice.error ? 'settings-error' : 'modal-help'} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
  </form>;
}

export default function CloudSettingsDialog({ onClose }) {
  const [settings, setSettings] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState({});
  const locked = Object.values(busy).some(Boolean);
  useEffect(() => {
    let active = true;
    cloudRequest('/api/cloud/settings').then(value => { if (active) setSettings(value); })
      .catch(reason => { if (active) setError(reason.message); });
    return () => { active = false; };
  }, []);

  return <div className="launcher-modal-backdrop" onMouseDown={event => { if (event.target === event.currentTarget && !locked) onClose(); }}>
    <div className="launcher-modal settings-modal cloud-settings-modal" role="dialog" aria-modal="true" aria-label="云服务设置">
      <button type="button" className="modal-close" aria-label="关闭设置" disabled={locked} onClick={onClose}><X size={17} /></button>
      <span className="modal-icon"><Settings2 size={22} /></span><h2>云服务设置</h2>
      <p className="modal-help">生成和审图会将提示词及选中的图片发送给所选服务商，按服务商账户计费。</p>
      {settings && <div className="settings-content">{Object.keys(CLOUD_PROVIDERS).map(provider =>
        <ProviderSettings key={provider} provider={provider} initial={settings[provider]}
          setBusy={(id, value) => setBusy(previous => ({ ...previous, [id]: value }))} />)}</div>}
      {!settings && !error && <p role="status">正在读取云服务设置…</p>}
      {error && <p className="settings-error" role="alert">{error}</p>}
    </div>
  </div>;
}
