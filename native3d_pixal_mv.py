"""Textured branch of the verified PR64 Pixal3D multiview adapter.

The official inference function, conditioning and material export remain unchanged.
"""
from contextlib import ExitStack
import importlib.util
import json
from pathlib import Path
import sys
from unittest.mock import patch

from native3d_pixal_glb import _checked_file, inspect_glb
from native3d_pixal_naf import naf_cutlass_compat

NAF_URL = 'https://github.com/valeoai/NAF/releases/download/model/naf_release.pth'

STAGES = {
    'verify': 8, 'foreground': 15, 'camera': 24, 'sparse': 33, 'coarse': 43,
    'refine': 53, 'texture': 64, 'decode': 69, 'cleanup': 72, 'uv': 74, 'bake': 77, 'export': 78, 'validate': 84, 'delivery': 91,
}
PREVIEWS = {
    'foreground': 'pixal-stage-foreground.png',
    'sparse': 'pixal-stage-sparse.png',
    'decode': 'pixal-stage-decode.png',
}


def emit(progress, step, state='running', **details):
    progress('pixal_' + step, STAGES[step], {'step': step, 'state': state, 'details': details})


def png(path, image):
    tmp = path.with_suffix('.tmp')
    image.save(tmp, format='PNG')
    tmp.replace(path)


def point_preview(output, tensor):
    import numpy as np
    from PIL import Image, ImageDraw
    if tensor is None or not len(tensor):
        return
    stride = max(1, (len(tensor) + 18000 - 1) // 18000)
    pts = tensor[::stride, -3:].detach().float().cpu().numpy()
    pts = pts[np.isfinite(pts).all(axis=1)]
    if not len(pts):
        return
    xy = np.stack([(pts[:, 0] - pts[:, 2]) * .7071,
                   (pts[:, 0] + pts[:, 2]) * .24 - pts[:, 1] * .94], axis=1)
    extent = np.ptp(xy, axis=0).max()
    if extent <= 0:
        return
    xy = (xy - (xy.min(axis=0) + xy.max(axis=0)) / 2) / extent * 436 + 256
    image = Image.new('RGB', (512, 512), '#151b24')
    draw = ImageDraw.Draw(image)
    for x, y in xy:
        draw.point((int(x), int(y)), fill='#a9c8ec')
    png(output, image)




def generate(views_dir, output, common, config, params, progress):
    from PIL import Image

    output = Path(output)
    views_dir = Path(views_dir)
    root = Path(common['sourceDirectory'])
    model_dir = Path(config['modelDirectory'])
    entry = root / 'inference_mv.py'
    emit(progress, 'verify')
    entry_sha = _checked_file(entry, config['inferenceSha256'])
    _checked_file(model_dir / 'pipeline_mv.json', config['pipelineSha256'])
    texture_weight = config['textureWeight']
    for row in [*config['weights'], texture_weight, *config['decoderWeights']]:
        _checked_file(model_dir / row['path'], row['sha256'])
    checkpoint = Path(common['nafCheckpoint'])
    _checked_file(checkpoint, common['nafCheckpointSha256'])
    if Path(common['dinoRef']).read_text(encoding='ascii').strip() != common['dinoRevision']:
        raise ValueError('DINOv3 本地缓存版本已改变。')
    _checked_file(Path(common['dinoCheckpoint']), common['dinoCheckpointSha256'])
    meta = json.loads((views_dir / 'transforms.json').read_text(encoding='utf-8'))
    frames = meta['frames']
    for frame in frames:
        local = views_dir / frame['file_path']
        _checked_file(local, frame['sourceSha256'])
        with Image.open(local) as image:
            if image.format != 'PNG' or image.mode != 'RGBA' or image.getchannel('A').getextrema() != (0, 255):
                raise ValueError('校准视角需为有前景与透明背景的 RGBA PNG。')
    emit(progress, 'verify', 'completed', views=len(frames))
    with Image.open(views_dir / frames[0]['file_path']) as main:
        main.convert('RGB').save(output.parent / 'pixal-conditioned-rgb.png')
        main.thumbnail((768, 768))
        main.save(output.parent / PREVIEWS['foreground'])
    import torch
    import natten

    torch.cuda.reset_peak_memory_stats()
    sys.path.insert(0, str(root))
    try:
        spec = importlib.util.spec_from_file_location('refmuse_official_pixal_multi', entry)
        official = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(official)
        model_type = official.Pixal3DMVImageTo3DPipeline
        hub_load = torch.hub.load
        resolution = params['resolution']
        calls = 0
        camera = {'mode': 'calibrated-six-view', 'numViews': len(frames),
                  'fovRadians': meta['camera_angle_x'], 'meshScale': meta['mesh_scale']}
        with ExitStack() as stack:
            def local_naf(repository, model, *args, **kwargs):
                if (repository, model) != ('valeoai/NAF', 'naf'):
                    raise ValueError('Multi-view requested an unexpected Torch Hub dependency.')
                options = {key: val for key, val in kwargs.items() if key != 'trust_repo'}
                loaded = hub_load(common['nafDirectory'], model, *args, source='local', **options)
                if not natten.HAS_LIBNATTEN:
                    attention = sys.modules['src.layers.attentions']
                    if attention.na2d is natten.na2d:
                        stack.enter_context(patch.object(attention, 'na2d', naf_cutlass_compat))
                return loaded

            def naf_weights(url, *args, **kwargs):
                if url != NAF_URL:
                    raise ValueError('Multi-view requested an unexpected NAF checkpoint.')
                return torch.load(checkpoint, map_location=kwargs.get('map_location', 'cpu'), weights_only=True)

            original_init = official.init_pipeline
            original_sparse = model_type.sample_sparse_structure
            original_condition = model_type.get_proj_cond_shape
            original_texture = model_type.sample_tex_slat
            original_decode = model_type.decode_latent
            official_export = official.o_voxel.postprocess.to_glb
            def initialize(*args, **kwargs):
                emit(progress, 'foreground', loading='加载多视角形体权重')
                model = original_init(*args, **kwargs)
                emit(progress, 'foreground', 'completed', views=len(frames))
                emit(progress, 'camera', 'completed', **camera)
                return model

            def sample_sparse(self, *args, **kwargs):
                emit(progress, 'sparse')
                coords = original_sparse(self, *args, **kwargs)
                point_preview(output.parent / PREVIEWS['sparse'], coords)
                emit(progress, 'sparse', 'completed', count=len(coords))
                return coords

            def shape_condition(self, feature_model, *args, **kwargs):
                nonlocal calls, resolution
                calls += 1
                if calls == 1:
                    emit(progress, 'coarse')
                elif calls == 2:
                    emit(progress, 'coarse', 'completed')
                    resolution = kwargs.get('grid_resolution_override', resolution // 16) * 16
                    emit(progress, 'refine')
                elif feature_model is self.image_cond_model_tex_1024:
                    emit(progress, 'refine', 'completed', resolution=resolution)
                    emit(progress, 'texture')
                return original_condition(self, feature_model, *args, **kwargs)

            def texture(self, cond, flow_model, shape_slat, sampler_params=None):
                result = original_texture(self, cond, flow_model, shape_slat, sampler_params)
                emit(progress, 'texture', 'completed')
                return result

            def decode(self, *args, **kwargs):
                emit(progress, 'decode')
                meshes = original_decode(self, *args, **kwargs)
                point_preview(output.parent / PREVIEWS['decode'], meshes[0].vertices)
                emit(progress, 'decode', 'completed', triangles=len(meshes[0].faces))
                return meshes

            def export(*args, **kwargs):
                emit(progress, 'export', textureSize=kwargs['texture_size'])
                return official_export(*args, **kwargs)

            from pixal3d.pipelines import rembg
            for obj, attr, value in (
                (torch.hub, 'load', local_naf), (torch.hub, 'load_state_dict_from_url', naf_weights),
                (rembg, 'BiRefNet', lambda **_: None),
                (official, 'init_pipeline', initialize),
                (model_type, 'decode_latent', decode), (official.o_voxel.postprocess, 'to_glb', export),
                (model_type, 'sample_sparse_structure', sample_sparse),
                (model_type, 'get_proj_cond_shape', shape_condition), (model_type, 'sample_tex_slat', texture),
            ):
                stack.enter_context(patch.object(obj, attr, value))
            official.run_inference(str(views_dir), str(output), num_views=6, model_path=str(model_dir),
                                   seed=params['seed'], low_vram=True, resolution=params['resolution'])
            emit(progress, 'export', 'completed')
            emit(progress, 'validate')
            geometry = inspect_glb(output)
            geometry.update(kind='textured-multiview', textureSampled=True, textureCheckpointSha256=texture_weight['sha256'])
            emit(progress, 'validate', 'completed', triangles=geometry['triangles'])
    finally:
        sys.path.remove(str(root))
    return {**geometry, 'provider': 'pixal3d-multiview', 'numViews': len(frames), 'inferenceSha256': entry_sha,
            'modelRevision': config['modelRevision'], 'inputViewSha256': [f['sourceSha256'] for f in frames],
            'materialCount': geometry.get('materialCount', 0), 'peakCudaBytes': torch.cuda.max_memory_allocated()}
