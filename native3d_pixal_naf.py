"""Memory-bounded, dilated neighborhood attention for NAF's CUDA forward pass."""


def _window_indices(coordinates, length, kernel, dilation, torch):
    group = coordinates.remainder(dilation)
    group_index = coordinates // dilation
    group_length = (length - 1 - group) // dilation + 1
    first = torch.minimum((group_index - kernel // 2).clamp(min=0), group_length - kernel)
    offsets = torch.arange(kernel, device=coordinates.device)
    return (first[:, None] + offsets) * dilation + group[:, None]


def naf_cutlass_compat(query, key, value, *, kernel_size, dilation, stride, backend):
    """Compute NAF's non-causal NATTEN operation with the same windows in CUDA tiles."""
    import torch

    if backend != 'cutlass-fna' or stride != 1:
        raise ValueError('Expected NAF CUDA attention with stride 1.')
    batch, height, width, heads, q_dim = query.shape
    if (not query.is_cuda or key.shape != query.shape or value.shape[:-1] != query.shape[:-1] or
            query.device != key.device or query.device != value.device):
        raise ValueError('Expected aligned CUDA query, key and value grids.')
    kh, kw = kernel_size
    dh, dw = dilation
    if min(kh, kw, dh, dw) < 1 or kh * dh > height or kw * dw > width:
        raise ValueError('The dilated NAF neighborhood does not fit its input grid.')
    v_dim = value.shape[-1]
    positions = height * width
    q = query.reshape(batch, positions, heads, q_dim)
    k = key.reshape(batch, positions, heads, q_dim)
    v = value.reshape(batch, positions, heads, v_dim)
    result = value.new_empty((batch, positions, heads, v_dim))
    neighbors = kh * kw
    # At most 96 MiB of gathered values per tile, before contiguous layout copies.
    tile_size = max(1, min(2048, (96 * 1024**2) // (batch * heads * neighbors * max(
        q_dim * query.element_size(), v_dim * value.element_size()))))
    scale = q_dim ** -.5

    with torch.no_grad():
        for begin in range(0, positions, tile_size):
            end = min(begin + tile_size, positions)
            coords = torch.arange(begin, end, device=query.device)
            rows = _window_indices(coords // width, height, kh, dh, torch)
            cols = _window_indices(coords % width, width, kw, dw, torch)
            local = (rows[:, :, None] * width + cols[:, None, :]).reshape(end - begin, neighbors)
            query_tile = q[:, begin:end].reshape(-1, 1, q_dim)
            key_tile = k[:, local].transpose(2, 3).reshape(-1, neighbors, q_dim)
            logits = torch.bmm(query_tile, key_tile.transpose(1, 2))
            probabilities = (logits.float() * scale).softmax(-1).to(dtype=value.dtype)
            del key_tile, logits
            values = v[:, local].transpose(2, 3).reshape(-1, neighbors, v_dim)
            result[:, begin:end] = torch.bmm(probabilities, values).reshape(batch, end - begin, heads, v_dim)
            del values
    return result.reshape(batch, height, width, heads, v_dim)
