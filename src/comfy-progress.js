export function comfyErrorPresentation(data, fallback = '生成执行失败') {
  const status = data?.status_code ?? data?.status;
  const body = data?.response && typeof data.response === 'object' ? data.response : data;
  const message = typeof data?.exception_message === 'string' ? data.exception_message.trimEnd() : '';
  if (status === 402 && body?.error_type === 'budget_exceeded') {
    const text = [body.detail, body.message].find(value => typeof value === 'string' && value);
    return { error: text || 'Payment Required: a workspace budget has been reached.', stage: '生成失败' };
  }
  if (status === 402) return { error: 'Payment Required: Please add credits to your account to use this node.', stage: '生成失败' };
  const kind = data?.exception_type?.split?.('.').at(-1);
  if (status === 429 || (['ApiServerError', 'Exception'].includes(kind) && message.startsWith('Rate Limit Exceeded: '))) {
    return { error: message || 'Comfy API 请求过于频繁。', stage: '请求限流' };
  }
  return { error: message || fallback, stage: '生成失败' };
}

export function comfyHistoryInterrupted(status) {
  return Array.isArray(status?.messages) && status.messages.findLast(
    item => Array.isArray(item) && item[1] && ['execution_interrupted', 'execution_error'].includes(item[0]),
  )?.[0] === 'execution_interrupted';
}

export function decodeComfyText(frame) {
  if (!(frame instanceof ArrayBuffer) || frame.byteLength < 9) return null;
  const header = new DataView(frame);
  if (header.getUint32(0) !== 3) return null;
  const length = header.getUint32(4);
  if (!length || length > frame.byteLength - 8) return null;
  const decode = new TextDecoder();
  return {
    node: decode.decode(new Uint8Array(frame, 8, length)),
    text: decode.decode(new Uint8Array(frame, 8 + length)),
  };
}

// Binary text names a graph node only. Its prompt comes from the preceding
// executing event on this client connection. Each frame is a full replacement.
export function createComfyProgress(handlers) {
  let current = null;
  let active = null;
  return (message) => {
    if (typeof message !== 'string') {
      const text = decodeComfyText(message);
      if (text && current?.node === text.node && current.prompt_id) {
        handlers.onTextPreview?.({ ...text, prompt_id: current.prompt_id });
      }
      return;
    }
    let event;
    try { event = JSON.parse(message); } catch { return; }
    if (!event?.data) return;
    const { data, type } = event;
    if (type === 'feature_flags') handlers.onFeatures?.(data);
    if (type === 'execution_start') { current = null; active = null; }
    if (type === 'executing') {
      current = data.node && data.prompt_id ? data : null;
      active = current;
      handlers.onExecuting?.(data);
    }
    if (type === 'progress_state' && data.prompt_id && data.nodes && active?.prompt_id === data.prompt_id) {
      const running = Object.values(data.nodes).filter(node => node?.state === 'running');
      if (!Object.hasOwn(data.nodes, active.node)) {
        const next = running.at(-1);
        handlers.onInputWait?.(next ? { prompt_id: data.prompt_id, node: next.node_id } : { prompt_id: data.prompt_id });
        if (!next && current?.node === active.node) current = null;
        active = next ? { node: next.node_id, prompt_id: data.prompt_id } : null;
      }
    }
    if (type === 'progress') handlers.onProgress?.(data);
    if (type === 'execution_success' || type === 'execution_error' || type === 'execution_interrupted') {
      if (current?.prompt_id === data.prompt_id) current = null;
      if (active?.prompt_id === data.prompt_id) active = null;
    }
    if (type === 'execution_error') handlers.onExecutionError?.(data);
    if (type === 'execution_interrupted') handlers.onInterrupted?.(data);
    handlers.onMessage?.(event);
  };
}
