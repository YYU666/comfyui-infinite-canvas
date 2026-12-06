"""Closed PCG v1 contracts, registry and project-scoped immutable asset broker."""
from __future__ import annotations

import hashlib
import json
import math
from os import fspath
import re
import stat


MAX_ITEMS = 1024
MAX_VALUE_BYTES = 1024 * 1024
TYPES = {'Geometry', 'Mesh', 'PointSet', 'Image', 'GeometryArtifact', 'InstanceSet', 'Field', 'Attribute', 'Selection', 'DiagnosticReport'}
MODULE_TYPES = {'Curve', 'ModuleSlots', 'ModulePrototype', 'InstanceBatch'}
SURFACE_TYPES = {'HeightField', 'SurfaceQueries'}
ROAD_TYPES = {'RoadPlan', 'RoadGrade'}
BUILDING_TYPES = {'BuildingUnit', 'BuildingLayout'}
TYPES |= MODULE_TYPES | SURFACE_TYPES | ROAD_TYPES | BUILDING_TYPES | {'HeightRaster', 'HeightPreviewInfo'}
MODULE_LIMIT = 128
MODULE_UNITS = {'unit': 'meter', 'up': 'Y', 'handedness': 'right'}
ROCK_INTERFACE = 'rock-wall-straight-v1'
HEIGHT_GRID = 129
HEIGHT_RASTER_MAX_AXIS = 505
HEIGHT_STEP = .5
HEIGHT_TILE_CELLS = 64
DOMAINS = {'Point', 'Face', 'Corner', 'Instance', 'Detail'}
VALUE_TYPES = {'float', 'integer', 'boolean', 'vector3'}


class PCGError(Exception):
    def __init__(self, code, message, status=400, details=None):
        super().__init__(message)
        self.code, self.message, self.status, self.details = code, message, status, details


def require(ok, message='PCG contract is invalid.', code='INVALID_CONTRACT', status=400):
    if not ok:
        raise PCGError(code, message, status)


def exact(value, required, optional=()):
    require(isinstance(value, dict), 'Expected an object.')
    require(set(required) <= set(value) <= set(required) | set(optional), 'Unknown or missing contract fields.')


def integer(value, low=0, high=MAX_ITEMS):
    require(type(value) is int and low <= value <= high, 'Integer is outside its bounds.')


def token(value, maximum=128):
    require(isinstance(value, str) and 1 <= len(value) <= maximum and re.fullmatch(r'[A-Za-z0-9_.:-]+', value), 'Invalid identity token.')


def digest(value):
    require(isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value), 'Invalid SHA256 identity.')


def canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, RecursionError) as exc:
        raise PCGError('INVALID_CONTRACT', 'Value is not finite JSON.') from exc


def parse_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'Duplicate JSON fields are forbidden.')
            result[key] = value
        return result
    def constant(_):
        raise PCGError('INVALID_CONTRACT', 'Non-finite JSON numbers are forbidden.')
    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise PCGError('INVALID_CONTRACT', 'Invalid finite JSON document.') from exc


def content_hash(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def finite(value):
    return type(value) in (int, float) and abs(value) <= 1e12 and math.isfinite(value)


def validate_scalar(value, kind):
    require(isinstance(kind, str) and kind in VALUE_TYPES, 'Unknown value type.')
    if kind == 'vector3':
        require(isinstance(value, list) and len(value) == 3 and all(finite(v) for v in value), 'Expected a finite vector3.')
    elif kind == 'boolean':
        require(type(value) is bool, 'Expected a boolean.')
    elif kind == 'integer':
        require(type(value) is int and abs(value) <= 2**31 - 1, 'Expected a bounded integer.')
    else:
        require(finite(value), 'Expected a bounded finite float.')


def validate_binding(value):
    exact(value, {'artifactId', 'sha256', 'topologyId'})
    token(value['artifactId']); digest(value['sha256']); token(value['topologyId'])


def validate_metadata(value):
    exact(value, {'uvSets', 'normalDomain', 'materials', 'quality'})
    require(isinstance(value['uvSets'], list) and len(value['uvSets']) <= 8, 'UV set limit exceeded.')
    require(isinstance(value['materials'], list) and len(value['materials']) <= 64, 'Material limit exceeded.')
    for name in value['uvSets'] + value['materials']: token(name, 64)
    require(len(set(value['uvSets'])) == len(value['uvSets']) and len(set(value['materials'])) == len(value['materials']), 'Duplicate metadata identifiers.')
    require(value['normalDomain'] in ('Point', 'Corner', None), 'Invalid normal domain.')
    exact(value['quality'], {'state', 'issues'})
    require(value['quality']['state'] == 'diagnostic-only' and isinstance(value['quality']['issues'], list) and len(value['quality']['issues']) <= 64, 'M1 quality metadata must remain diagnostic-only.')
    for issue in value['quality']['issues']: token(issue, 64)


def validate_provenance(value):
    exact(value, {'nodeId', 'jobId', 'runId', 'revision', 'recipeHash', 'inputHashes'})
    token(value['nodeId'], 128); token(value['jobId'], 40); token(value['runId'], 64)
    integer(value['revision'], 1, 2**53 - 1); digest(value['recipeHash'])
    require(isinstance(value['inputHashes'], list) and len(value['inputHashes']) <= 16, 'Input provenance limit exceeded.')
    for item in value['inputHashes']: digest(item)


def validate_artifact_metadata(value):
    exact(value['bounds'], {'min', 'max'})
    for point in value['bounds'].values(): validate_scalar(point, 'vector3')
    require(all(a <= b for a, b in zip(value['bounds']['min'], value['bounds']['max'])), 'Invalid bounds ordering.')
    exact(value['producer'], {'pluginId', 'pluginVersion', 'commit'})
    token(value['producer']['pluginId']); token(value['producer']['pluginVersion'], 32)
    require(isinstance(value['producer']['commit'], str) and re.fullmatch('[a-f0-9]{40}', value['producer']['commit']), 'Invalid producer commit.')
    validate_provenance(value['provenance']); validate_metadata(value['metadata'])
    require(value['artifactId'] == 'pcg_' + value['sha256'], 'Artifact identity must bind its immutable content hash.')


def validate_context(value):
    exact(value, {'binding', 'counts'}); validate_binding(value['binding'])
    require(isinstance(value['counts'], dict) and set(value['counts']) <= DOMAINS and value['counts'].get('Detail') == 1, 'Invalid geometry context domains.')
    for count in value['counts'].values(): integer(count)


def _base(value, kind, fields):
    exact(value, {'contractVersion', 'type', *fields})
    require(value['contractVersion'] == 1 and type(value['contractVersion']) is int, 'Unsupported contract version.', 'VERSION_UNSUPPORTED')
    require(value['type'] == kind, 'Port type differs from value contract.')


def validate_geometry(value, project_id):
    _base(value, 'GeometryArtifact', {'projectId', 'artifactId', 'sha256', 'assetPath', 'format', 'coordinates', 'topologyId', 'counts', 'bounds', 'producer', 'provenance', 'metadata'})
    require(value['projectId'] == project_id, 'Artifact belongs to a different project.', 'CROSS_PROJECT')
    require(isinstance(value['projectId'], str) and re.fullmatch(r'prj_[A-Za-z0-9_-]+', value['projectId']), 'Invalid artifact project identity.')
    token(value['artifactId']); digest(value['sha256']); token(value['topologyId'])
    require(value['assetPath'] == f"assets/{value['sha256']}.pcg.json", 'Asset path must be content addressed.')
    require(value['format'] == 'pcg.geometry.json', 'Unsupported geometry format.', 'FORMAT_UNSUPPORTED')
    require(value['coordinates'] == {'units': 'm', 'handedness': 'right', 'upAxis': 'Y'}, 'Coordinates must be metre, right-handed, Y-up.')
    exact(value['counts'], {'Point', 'Face', 'Corner'})
    for count in value['counts'].values(): integer(count)
    require(value['counts']['Corner'] >= value['counts']['Face'], 'Corner and Face counts are inconsistent.')
    validate_artifact_metadata(value)
    return value


def validate_instances(value, project_id):
    _base(value, 'InstanceSet', {'projectId', 'artifactId', 'sha256', 'assetPath', 'format', 'geometry', 'topologyId', 'count', 'instanceIds', 'transforms', 'coordinates', 'bounds', 'producer', 'provenance', 'metadata'})
    require(value['projectId'] == project_id, 'Instance set belongs to a different project.', 'CROSS_PROJECT')
    require(isinstance(value['projectId'], str) and re.fullmatch(r'prj_[A-Za-z0-9_-]+', value['projectId']), 'Invalid instance project identity.')
    token(value['artifactId']); digest(value['sha256'])
    require(value['assetPath'] == f"assets/{value['sha256']}.pcg.json", 'Asset path must be content addressed.')
    require(value['format'] == 'pcg.instances.json', 'Unsupported instance format.', 'FORMAT_UNSUPPORTED')
    validate_binding(value['geometry']); integer(value['count'])
    token(value['topologyId'])
    require(value['coordinates'] == {'units': 'm', 'handedness': 'right', 'upAxis': 'Y'}, 'Coordinates must be metre, right-handed, Y-up.')
    require(isinstance(value['instanceIds'], list) and len(value['instanceIds']) == value['count'], 'Instance identity count differs.')
    for identity in value['instanceIds']: token(identity, 64)
    require(len(set(value['instanceIds'])) == value['count'], 'Instance IDs must be unique and stable.')
    validate_artifact_metadata(value)
    require(isinstance(value['transforms'], list) and len(value['transforms']) == value['count'], 'Instance count mismatch.')
    for transform in value['transforms']:
        require(isinstance(transform, list) and len(transform) == 16 and all(finite(v) for v in transform), 'Invalid instance transform.')
        require(transform[12:] == [0, 0, 0, 1], 'Transform must be row-major affine.')
    return value


def validate_attribute(value, geometry):
    validate_context(geometry)
    kind = value.get('type') if isinstance(value, dict) else None
    require(isinstance(kind, str) and kind in {'Attribute', 'Selection'}, 'Expected Attribute or Selection.')
    _base(value, kind, {'geometry', 'domain', 'valueType', 'values'})
    validate_binding(value['geometry']); validate_binding(geometry['binding'])
    require(value['geometry'] == geometry['binding'], 'Attribute geometry/topology binding differs.', 'GEOMETRY_MISMATCH')
    require(isinstance(value['domain'], str) and value['domain'] in DOMAINS and value['domain'] in geometry['counts'], 'Invalid attribute domain.', 'DOMAIN_MISMATCH')
    require(isinstance(value['valueType'], str) and value['valueType'] in VALUE_TYPES, 'Unknown attribute value type.')
    if kind == 'Selection': require(value['valueType'] == 'boolean', 'Selection must be boolean.')
    values = value['values']
    require(isinstance(values, list) and len(values) <= MAX_ITEMS and len(values) == geometry['counts'][value['domain']], 'Attribute domain count mismatch.', 'DOMAIN_MISMATCH')
    for item in values: validate_scalar(item, value['valueType'])
    return value


def validate_field(value, geometry):
    validate_context(geometry)
    _base(value, 'Field', {'geometry', 'domain', 'valueType', 'nodes', 'output'})
    validate_binding(value['geometry'])
    require(value['geometry'] == geometry['binding'], 'Field geometry/topology binding differs.', 'GEOMETRY_MISMATCH')
    require(isinstance(value['domain'], str) and value['domain'] in DOMAINS and value['domain'] in geometry['counts'], 'Invalid field domain.', 'DOMAIN_MISMATCH')
    require(isinstance(value['valueType'], str) and value['valueType'] in VALUE_TYPES, 'Unknown field value type.')
    nodes = value['nodes']
    require(isinstance(nodes, list) and 1 <= len(nodes) <= 64, 'Field DAG must have 1 through 64 nodes.')
    seen = {}
    for node in nodes:
        require(isinstance(node, dict), 'Invalid field node.')
        op = node.get('op')
        require(isinstance(op, str) and op in {'constant', 'attribute', 'add', 'multiply'}, 'Unknown field operation; expressions are forbidden.')
        fields = {'id', 'op', 'valueType'} | ({'value'} if op == 'constant' else {'attribute'} if op == 'attribute' else {'inputs'})
        exact(node, fields); token(node['id'], 64)
        require(node['id'] not in seen, 'Duplicate field node.')
        require(isinstance(node['valueType'], str) and node['valueType'] in VALUE_TYPES, 'Unknown field value type.')
        if op == 'constant': validate_scalar(node['value'], node['valueType'])
        elif op == 'attribute':
            validate_attribute(node['attribute'], geometry)
            require(node['attribute']['domain'] == value['domain'] and node['attribute']['valueType'] == node['valueType'], 'Field attribute domain/type mismatch.', 'DOMAIN_MISMATCH')
        else:
            refs = node['inputs']
            require(isinstance(refs, list) and len(refs) == 2 and all(isinstance(r, str) and r in seen for r in refs), 'Field references must be earlier DAG nodes.')
            require(node['valueType'] in {'float', 'integer', 'vector3'} and all(seen[r] == node['valueType'] for r in refs), 'Field operand type mismatch.')
        seen[node['id']] = node['valueType']
    require(isinstance(value['output'], str) and seen.get(value['output']) == value['valueType'], 'Field output is missing or mistyped.')
    return value


def geometry_context(geometry):
    validate_geometry(geometry, geometry.get('projectId') if isinstance(geometry, dict) else None)
    return {'binding': {k: geometry[k] for k in ('artifactId', 'sha256', 'topologyId')}, 'counts': {**geometry['counts'], 'Detail': 1}}


def instance_context(instances):
    validate_instances(instances, instances.get('projectId') if isinstance(instances, dict) else None)
    return {'binding': {k: instances[k] for k in ('artifactId', 'sha256', 'topologyId')}, 'counts': {'Instance': instances['count'], 'Detail': 1}}


def validate_value(value, kind, project_id, geometry=None):
    require(len(canonical(value)) <= MAX_VALUE_BYTES, 'Contract value exceeds byte budget.', 'BUDGET_EXCEEDED')
    if kind == 'GeometryArtifact': return validate_geometry(value, project_id)
    if kind == 'InstanceSet': return validate_instances(value, project_id)
    require(geometry is not None, 'Field/attribute needs explicit geometry context.', 'GEOMETRY_MISMATCH')
    if kind in {'Attribute', 'Selection'}: return validate_attribute(value, geometry)
    if kind == 'Field': return validate_field(value, geometry)
    raise PCGError('INVALID_CONTRACT', 'Unknown or unsupported input type.')


def load_registry(path=None):
    if path is None:
        from pathlib import Path
        path = Path(__file__).resolve().parent / 'pcg' / 'registry.json'
    with open(fspath(path), encoding='utf-8') as registry:
        value = parse_json(registry.read())
    exact(value, {'descriptorVersion', 'namespace', 'pluginVersion', 'nodes'})
    require(type(value['descriptorVersion']) is int and value['descriptorVersion'] == 1, 'Unsupported descriptor version.', 'VERSION_UNSUPPORTED')
    require(value['namespace'] == 'refmuse.pcg' and value['pluginVersion'] == '1.0.0', 'Unsupported plugin version.', 'VERSION_UNSUPPORTED')
    require(isinstance(value['nodes'], list) and 1 <= len(value['nodes']) <= 64, 'Registry node limit exceeded.')
    ids = set()
    for descriptor in value['nodes']:
        exact(descriptor, {'id', 'descriptorVersion', 'pluginVersion', 'operationVersion', 'label', 'category', 'parameters', 'inputs', 'outputs', 'budget', 'permissions', 'readiness', 'examples', 'errors'}, {'description'})
        if 'description' in descriptor: require(isinstance(descriptor['description'], str) and 1 <= len(descriptor['description']) <= 500, 'Invalid descriptor description.')
        token(descriptor['id']); require(descriptor['id'] not in ids, 'Duplicate descriptor.')
        ids.add(descriptor['id'])
        require(type(descriptor['descriptorVersion']) is int and descriptor['descriptorVersion'] == 1 and type(descriptor['operationVersion']) is int and descriptor['operationVersion'] == 1 and descriptor['pluginVersion'] == value['pluginVersion'], 'Unsupported operation version.', 'VERSION_UNSUPPORTED')
        require(descriptor['permissions'] == [], 'Unknown permissions are forbidden.', 'PERMISSION_FORBIDDEN')
        exact(descriptor['readiness'], {'state', 'code'})
        require(descriptor['readiness'] in ({'state': 'ready', 'code': None}, {'state': 'unavailable', 'code': 'EXECUTOR_UNAVAILABLE'}) or (descriptor['id'] == 'refmuse.pcg.game_asset' and descriptor['readiness'] == {'state': 'unavailable', 'code': 'M3_BRIDGE_UNAVAILABLE'}), 'Unknown readiness state.')
        for direction in ('inputs', 'outputs'):
            ports = descriptor[direction]
            require(isinstance(ports, list) and len(ports) <= 16, 'Invalid ports.')
            names = set()
            for port in ports:
                exact(port, {'name', 'type', 'required'}); token(port['name'], 32)
                require(port['name'] not in names and valid_port_type(port['type']) and type(port['required']) is bool, 'Unknown or duplicate port type/name.')
                names.add(port['name'])
        exact(descriptor['budget'], {'timeoutMs', 'maxInputBytes', 'maxOutputBytes', 'maxItems'})
        integer(descriptor['budget']['timeoutMs'], 1, 30000); integer(descriptor['budget']['maxInputBytes'], 1, 32 * MAX_VALUE_BYTES)
        integer(descriptor['budget']['maxOutputBytes'], 1, 64 * MAX_VALUE_BYTES)
        raster_only = descriptor['id'] in {'refmuse.pcg.heightmap_source', 'refmuse.pcg.heightmap_blend',
                                            'refmuse.pcg.heightmap_region_mask'}
        integer(descriptor['budget']['maxItems'], 1, HEIGHT_RASTER_MAX_AXIS**2 if raster_only else 100000)
        validate_schema(descriptor['parameters'])
        require(isinstance(descriptor['label'], str) and len(descriptor['label']) <= 80 and isinstance(descriptor['category'], str) and len(descriptor['category']) <= 32, 'Invalid descriptor display text.')
        require(isinstance(descriptor['examples'], list) and len(descriptor['examples']) <= 8 and isinstance(descriptor['errors'], list) and len(descriptor['errors']) <= 32, 'Invalid examples/errors.')
        for code in descriptor['errors']: token(code, 64)
        for example in descriptor['examples']:
            exact(example, {'parameters'}); validate_parameters(descriptor, example['parameters'])
    return value


def find_descriptor(registry, descriptor_id, descriptor_version=1, operation_version=1):
    require(type(descriptor_version) is int and descriptor_version == 1 and type(operation_version) is int and operation_version == 1, 'Unsupported descriptor/operation version.', 'VERSION_UNSUPPORTED')
    match = next((n for n in registry['nodes'] if n['id'] == descriptor_id), None)
    require(match is not None, 'Unknown PCG descriptor.', 'DESCRIPTOR_UNKNOWN')
    return match


def valid_port_type(kind):
    return (isinstance(kind, str) and kind in TYPES) or (isinstance(kind, list) and 1 <= len(kind) <= len(TYPES) and all(isinstance(k, str) and k in TYPES for k in kind) and len(set(kind)) == len(kind))


def port_types(kind):
    values = set(kind if isinstance(kind, list) else [kind])
    if 'Geometry' in values:
        values.remove('Geometry'); values.update({'Mesh', 'PointSet', 'InstanceSet'})
    return values


def validate_schema(schema, depth=0):
    require(depth <= 8 and isinstance(schema, dict), 'Parameter schema exceeds nesting budget.')
    kind = schema.get('type')
    allowed = {'type', 'default', 'enum'}
    if kind == 'object': allowed |= {'properties', 'required', 'additionalProperties'}
    elif kind == 'array': allowed |= {'items', 'minItems', 'maxItems'}
    elif kind in ('number', 'integer'): allowed |= {'minimum', 'maximum'}
    elif kind == 'string': allowed |= {'minLength', 'maxLength'}
    else: require(kind == 'boolean', 'Unknown parameter type.')
    require(set(schema) <= allowed, 'Unsupported parameter schema keyword.')
    if kind == 'object':
        require(schema.get('additionalProperties') is False and isinstance(schema.get('properties'), dict) and isinstance(schema.get('required'), list), 'Expected closed object schema.')
        require(len(schema['properties']) <= 64 and len(set(schema['required'])) == len(schema['required']) and set(schema['required']) <= set(schema['properties']), 'Invalid required parameters.')
        for name, child in schema['properties'].items(): token(name, 32); validate_schema(child, depth + 1)
    elif kind == 'array':
        require('items' in schema and 'maxItems' in schema, 'Arrays need explicit limits.')
        integer(schema.get('minItems', 0), 0, 1024); integer(schema['maxItems'], schema.get('minItems', 0), 1024)
        validate_schema(schema['items'], depth + 1)
    elif kind == 'string':
        integer(schema.get('minLength', 0), 0, 1024); integer(schema.get('maxLength', 1024), schema.get('minLength', 0), 1024)
    elif kind in ('number', 'integer'):
        for name in ('minimum', 'maximum'):
            if name in schema: require(finite(schema[name]), 'Invalid numeric schema bound.')
        require(schema.get('minimum', -1e12) <= schema.get('maximum', 1e12), 'Reversed schema bounds.')
    if 'enum' in schema:
        require(isinstance(schema['enum'], list) and 1 <= len(schema['enum']) <= 64, 'Invalid enum.')
        for item in schema['enum']: _parameter(item, {k:v for k,v in schema.items() if k not in {'enum', 'default'}}, depth)
    if 'default' in schema: _parameter(schema['default'], schema, depth)


def _parameter(item, spec, depth=0):
    import copy
    require(depth <= 8, 'Parameter exceeds nesting budget.')
    kind = spec['type']
    if kind == 'object':
        exact(item, spec['required'], spec['properties']); result = {}
        for name, child in spec['properties'].items():
            if name in item: result[name] = _parameter(item[name], child, depth + 1)
            elif 'default' in child: result[name] = _parameter(copy.deepcopy(child['default']), child, depth + 1)
        item = result
    elif kind == 'array':
        require(isinstance(item, list) and spec.get('minItems', 0) <= len(item) <= spec['maxItems'], 'Invalid array parameter.')
        item = [_parameter(v, spec['items'], depth + 1) for v in item]
    elif kind == 'string': require(isinstance(item, str) and spec.get('minLength', 0) <= len(item) <= spec.get('maxLength', 1024) and '\x00' not in item, 'Invalid string parameter.')
    elif kind == 'boolean': require(type(item) is bool, 'Invalid boolean parameter.')
    else:
        require(finite(item) and (kind != 'integer' or type(item) is int) and spec.get('minimum', -1e12) <= item <= spec.get('maximum', 1e12), 'Invalid numeric parameter.')
    if 'enum' in spec: require(any(type(item) is type(v) and item == v for v in spec['enum']), 'Parameter is outside enum.')
    return item


def validate_parameters(descriptor, parameters):
    descriptor_id = descriptor.get('id')
    if descriptor_id == 'refmuse.pcg.sample_modules' and isinstance(parameters, dict) and 'spacing' in parameters:
        spacing = parameters['spacing']
        require(finite(spacing) and .05 <= spacing <= 100, 'spacing: expected .05–100 m.')
    result = _parameter(parameters, descriptor['parameters'])
    if descriptor_id == 'refmuse.pcg.heightmap_region_mask':
        require(result['minX'] < result['maxX'] and result['minZ'] < result['maxZ'],
                'Mask minimum must be below its maximum on both axes.', 'HEIGHTMAP_MASK_BOUNDS')
    if descriptor_id == 'refmuse.pcg.heightmap_source':
        path = result['assetPath']
        require(not path or re.fullmatch(r'assets/[a-f0-9]{64}\.png', path), 'Expected a managed height PNG path.')
    if descriptor_id == 'refmuse.pcg.linear_distribution':
        require(result['axis'] != 'y' or result.get('rise', 0) == 0,
                'rise: only X and Z distributions can add a Y height change.')
    if descriptor_id == 'refmuse.pcg.polyline':
        curve_controls(result['curveId'], result['points'], result['closed'])
    if descriptor_id == 'refmuse.pcg.module_array':
        unique_ids(result['overrides'], 'stableId', 'overrides')
    if descriptor_id == 'refmuse.pcg.surface_scatter':
        require(result['minHeight'] <= result['maxHeight'], 'minHeight: exceeds maxHeight.')
        require(all(rect[0] < rect[2] and rect[1] < rect[3] for rect in result['exclude']),
                'exclude: use [minX,minZ,maxX,maxZ] with positive area.')
    if descriptor_id == 'refmuse.pcg.road_plan':
        token(result['networkId'], 24)
        for field in ('anchors', 'lines', 'lots'):
            unique_ids(result[field], 'id', field)
        require(all(a < c and b < d for a,b,c,d in result['blocked']),
                'blocked: expected [minX,minZ,maxX,maxZ] with positive area.')
        require(all(lot['bounds'][0] < lot['bounds'][2] and lot['bounds'][1] < lot['bounds'][3]
                    for lot in result['lots']), 'lots: expected positive rectangular footprints.')
    if descriptor_id == 'refmuse.pcg.building_lot':
        token(result['lotId'], 24)
        token(result['edgeId'])
        a,b,c,d = result['bounds']
        require(a < c and b < d, 'bounds: expected a positive rectangular lot.')
    return result


def unique_ids(items, key, location):
    ids = set()
    for index, item in enumerate(items):
        ident = item[key]
        require(isinstance(ident, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', ident),
                f'{location}[{index}].{key}: invalid identity.')
        require(ident not in ids, f'{location}[{index}].{key}: duplicate identity {ident}.')
        ids.add(ident)
    return ids


def module_vector(value, size, field):
    require(isinstance(value, list) and len(value) == size and
            all(finite(n) and abs(n) <= 10000 for n in value), f'{field}: invalid finite vector.')


def curve_controls(curve_id, points, closed):
    token(curve_id, 40)
    require(type(closed) is bool and isinstance(points, list) and (3 if closed else 2) <= len(points) <= 32,
            'points: expected 2–32 controls (at least 3 for a closed curve).')
    for index, point in enumerate(points):
        exact(point, {'id', 'position'})
        module_vector(point['position'], 3, f'points[{index}].position')
        token(point['id'], 32)
    unique_ids(points, 'id', 'points')
    previous = points[-1] if closed else None
    for index, point in enumerate(points):
        require(previous is None or math.dist(previous['position'], point['position']) >= 1e-6,
                f"points[{index}] {point['id']}: zero length from previous anchor.")
        previous = point


def validate_module_value(value):
    kind = value['type']
    require(type(value.get('contractVersion')) is int and value['contractVersion'] == 1,
            f'{kind}.contractVersion: unsupported version.', 'VERSION_UNSUPPORTED')
    require(value.get('coordinates') == MODULE_UNITS, f'{kind}.coordinates: expected meter/RH/+Y.')
    common = {'type', 'contractVersion', 'coordinates'}
    if kind == 'Curve':
        exact(value, common | {'curveId', 'points', 'closed'})
        curve_controls(value['curveId'], value['points'], value['closed'])
    elif kind == 'ModuleSlots':
        exact(value, common | {'curveId', 'spacing', 'length', 'slots', 'corners'})
        token(value['curveId'], 40)
        require(finite(value['spacing']) and .05 <= value['spacing'] <= 100, 'spacing: expected .05–100 m.')
        require(finite(value['length']) and 0 < value['length'] <= 10000, 'length: expected 0–10000 m.')
        require(isinstance(value['slots'], list) and 1 <= len(value['slots']) <= MODULE_LIMIT, 'slots: item budget exceeded.', 'BUDGET_EXCEEDED')
        require(isinstance(value['corners'], list) and len(value['corners']) <= 32, 'corners: item budget exceeded.', 'BUDGET_EXCEEDED')
        for index, slot in enumerate(value['slots']):
            exact(slot, {'stableId', 'segmentId', 'distance', 'position', 'tangent'})
            token(slot['segmentId'])
            require(finite(slot['distance']) and 0 <= slot['distance'] < value['length'], f'slots[{index}].distance: invalid chainage.')
            module_vector(slot['position'], 3, f'slots[{index}].position')
            module_vector(slot['tangent'], 3, f'slots[{index}].tangent')
            require(abs(math.hypot(*slot['tangent']) - 1) < 1e-6, f'slots[{index}].tangent: expected unit tangent.')
        unique_ids(value['slots'], 'stableId', 'slots')
        for corner in value['corners']:
            exact(corner, {'id', 'distance'})
            token(corner['id'])
            require(finite(corner['distance']) and 0 <= corner['distance'] < value['length'], 'corner distance: invalid chainage.')
        unique_ids(value['corners'], 'id', 'corners')
    elif kind == 'ModulePrototype':
        exact(value, common | {'prototypeId', 'interface', 'length', 'anchors', 'mesh', 'meshHash'})
        token(value['prototypeId'], 32)
        require(value['interface'] == ROCK_INTERFACE and value['length'] == 2 and value['anchors'] == [[0,0,0], [2,0,0]],
                'anchors: expected rock-wall-straight-v1 with local +X and start pivot.')
        from pcg_geometry import validate_geometry
        require(isinstance(value['mesh'], dict) and value['mesh'].get('type') == 'Mesh', 'prototype.mesh: expected Mesh.', 'PORT_TYPE_MISMATCH')
        mesh = validate_geometry(value['mesh'])
        require(0 < len(mesh['triangles']) <= 12000 and 0 < len(mesh['positions']) <= 12000, 'prototype.mesh: item budget exceeded.', 'BUDGET_EXCEEDED')
        require(value['meshHash'] == content_hash(mesh), 'prototype.meshHash: source hash differs.', 'RESULT_HASH_MISMATCH')
    else:
        exact(value, common | {'prototypes', 'instances'})
        require(isinstance(value['prototypes'], list) and 1 <= len(value['prototypes']) <= 3, 'prototypes: expected 1–3 models.')
        require(isinstance(value['instances'], list) and 1 <= len(value['instances']) <= MODULE_LIMIT, 'instances: item budget exceeded.', 'BUDGET_EXCEEDED')
        for prototype in value['prototypes']:
            require(isinstance(prototype, dict) and prototype.get('type') == 'ModulePrototype',
                    'prototypes: expected ModulePrototype.', 'PORT_TYPE_MISMATCH')
            validate_module_value(prototype)
        ids = unique_ids(value['prototypes'], 'prototypeId', 'prototypes')
        hashes = {item['prototypeId']: item['meshHash'] for item in value['prototypes']}
        for index, instance in enumerate(value['instances']):
            exact(instance, {'stableId', 'prototypeId', 'prototypeHash', 'translation', 'rotation', 'scale'})
            require(isinstance(instance['prototypeId'], str) and instance['prototypeId'] in ids and
                    instance['prototypeHash'] == hashes[instance['prototypeId']], f'instances[{index}]: prototype reference differs.')
            module_vector(instance['translation'], 3, f'instances[{index}].translation')
            module_vector(instance['rotation'], 4, f'instances[{index}].rotation')
            require(abs(math.hypot(*instance['rotation']) - 1) < 1e-6, f'instances[{index}].rotation: invalid quaternion.')
            require(instance['scale'] == [1,1,1], f'instances[{index}].scale: assembly requires unit scale.')
        unique_ids(value['instances'], 'stableId', 'instances')
    return value


def validate_surface_value(value):
    kind = value['type']
    common = {'type', 'contractVersion', 'coordinates'}
    require(type(value.get('contractVersion')) is int and value['contractVersion'] == 1,
            f'{kind}.contractVersion: unsupported version.', 'VERSION_UNSUPPORTED')
    require(value.get('coordinates') == MODULE_UNITS, f'{kind}.coordinates: expected meter/RH/+Y.')
    if kind == 'SurfaceQueries':
        exact(value, common | {'sourceHash', 'queries'})
        digest(value['sourceHash'])
        require(isinstance(value['queries'], list) and len(value['queries']) <= 128, 'queries: item budget exceeded.', 'BUDGET_EXCEEDED')
        for item in value['queries']:
            exact(item, {'xz', 'tile', 'height', 'slope'})
            module_vector(item['xz'], 2, 'query.xz')
            require((item['tile'] is None) == (item['height'] is None) == (item['slope'] is None),
                    'query: incomplete hit.')
            if item['tile'] is not None:
                require(isinstance(item['tile'], list) and len(item['tile']) == 2 and
                        all(type(i) is int and -16 <= i <= 16 for i in item['tile']), 'query.tile: invalid tile.')
                require(finite(item['height']) and finite(item['slope']) and 0 <= item['slope'] <= 90,
                        'query: invalid height or slope.')
        return value

    exact(value, common | {'width', 'height', 'step', 'originXZ', 'rowAxis', 'columnAxis', 'sampleSite',
                           'samplingVersion', 'boundaryVersion', 'rangeY', 'tiles', 'sourceHash', 'samples', 'validMask'})
    require(type(value['width']) is int and type(value['height']) is int and
            value['width'] == HEIGHT_GRID and value['height'] == HEIGHT_GRID and value['step'] == HEIGHT_STEP,
            'HeightField.grid: expected 129 by 129 at 0.5 m.')
    require(value['rowAxis'] == '+Z' and value['columnAxis'] == '+X' and value['sampleSite'] == 'grid-point',
            'HeightField.axes: expected +Z rows, +X columns, grid points.')
    versions = [value[k] for k in ('samplingVersion', 'boundaryVersion')]
    require(all(type(version) is int and version == 1 for version in versions),
            'HeightField: unsupported sampling or boundary version.', 'VERSION_UNSUPPORTED')
    module_vector(value['originXZ'], 2, 'originXZ')
    require(all(v % 32 == 0 and -512 <= v <= 480 for v in value['originXZ']), 'originXZ: invalid tile origin.')
    tile_x, tile_z = (int(v // 32) for v in value['originXZ'])
    require(isinstance(value['tiles'], list) and len(value['tiles']) == 4, 'HeightField.tiles: expected four tiles.')
    for index, tile in enumerate(value['tiles']):
        exact(tile, {'tileX', 'tileZ', 'meshHash'})
        require(type(tile['tileX']) is int and type(tile['tileZ']) is int and
                (tile['tileX'], tile['tileZ']) == (tile_x + index % 2, tile_z + index // 2),
                'HeightField.tiles: misplaced or duplicate tile.')
        digest(tile['meshHash'])
    require(value['sourceHash'] == content_hash(value['tiles']),
            'HeightField.sourceHash: source hash differs.', 'RESULT_HASH_MISMATCH')
    samples, mask = value['samples'], value['validMask']
    require(isinstance(samples, list) and len(samples) == HEIGHT_GRID**2 and
            all(finite(y) and abs(y) <= 2000 for y in samples), 'HeightField.samples: invalid grid data.')
    require(isinstance(mask, str) and len(mask) == len(samples) and set(mask) <= {'0', '1'},
            'HeightField.validMask: invalid grid mask.')
    valid = [y for y, bit in zip(samples, mask) if bit == '1']
    require(valid and value['rangeY'] == [min(valid), max(valid)], 'HeightField.rangeY: inconsistent range.')
    return value


def validate_road_value(value):
    kind = value['type']
    common = {'type', 'contractVersion', 'coordinates'}
    require(type(value.get('contractVersion')) is int and value['contractVersion'] == 1,
            f'{kind}.contractVersion: unsupported version.', 'VERSION_UNSUPPORTED')
    require(value.get('coordinates') == MODULE_UNITS, f'{kind}.coordinates: expected meter/RH/+Y.')
    if kind == 'RoadGrade':
        exact(value, common | {'plan', 'fieldHash', 'mask', 'edgeMetrics', 'maxCutFill'})
        require(isinstance(value['plan'], dict) and value['plan'].get('type') == 'RoadPlan',
                'grade.plan: expected RoadPlan.')
        validate_road_value(value['plan'])
        digest(value['fieldHash'])
        require(isinstance(value['mask'], str) and len(value['mask']) == HEIGHT_GRID**2 and set(value['mask']) <= set('012'),
                'grade.mask: expected grid of 0 unchanged, 1 road, 2 shoulder.')
        require(finite(value['maxCutFill']) and 0 <= value['maxCutFill'] <= value['plan']['settings']['maxCutFill']+1e-8,
                'grade.maxCutFill: exceeds plan.')
        metrics = value['edgeMetrics']
        require(isinstance(metrics, list) and len(metrics) == len(value['plan']['edges']), 'grade.edgeMetrics: count differs.')
        for metric, edge in zip(metrics, value['plan']['edges']):
            exact(metric, {'id', 'maxCutFill', 'maxSlope', 'width'})
            require(metric['id'] == edge['id'] and metric['width'] == value['plan']['settings']['width'] and
                    finite(metric['maxSlope']) and 0 <= metric['maxSlope'] <= value['plan']['settings']['maxGrade']+1e-8 and
                    finite(metric['maxCutFill']) and 0 <= metric['maxCutFill'] <= value['maxCutFill'], 'grade.edgeMetrics: invalid road metric.')
        return value

    exact(value, common | {'networkId', 'sourceHash', 'settings', 'nodes', 'edges', 'lots'})
    token(value['networkId'], 24)
    digest(value['sourceHash'])
    settings = value['settings']
    bounds = {'width': (4,6), 'shoulder': (.5,3), 'thickness': (.02,.15),
              'crown': (0,.1), 'maxGrade': (.001,.08), 'maxCutFill': (.05,1.5), 'sampleStep': (.5,1)}
    exact(settings, bounds)
    for key, (low,high) in bounds.items():
        require(finite(settings[key]) and low <= settings[key] <= high, f'plan.settings.{key}: outside range.')
    require(settings['width'] in (4,5,6), 'plan.settings.width: expected 4, 5 or 6 m.')
    nodes,edges=value['nodes'],value['edges']
    require(isinstance(nodes,list) and 2 <= len(nodes) <= 48 and isinstance(edges,list) and 1 <= len(edges) <= 48,
            'Road plan exceeds node/edge budget.', 'BUDGET_EXCEEDED')
    require(isinstance(value['lots'],list) and len(value['lots']) <= 8, 'Road lot budget exceeded.', 'BUDGET_EXCEEDED')
    for lot in value['lots']:
        exact(lot, {'id', 'bounds', 'entryId'})
        token(lot['id'],24); token(lot['entryId'],24)
        module_vector(lot['bounds'],4,'lot.bounds')
    for point in nodes:
        exact(point, {'id','xz','height','kind','anchors'})
        module_vector(point['xz'],2,'node.xz')
        require(finite(point['height']) and abs(point['height']) <= 2000 and
                point['kind'] in ('end','through','turn','t','cross'), 'Invalid junction.')
        require(isinstance(point['anchors'], list) and len(point['anchors']) <= 8, 'Invalid junction anchors.')
        for anchor in point['anchors']:
            token(anchor,24)
    node_ids = unique_ids(nodes,'id','nodes')
    for edge in edges:
        exact(edge, {'id','start','end','length','stations'})
        require(edge['start'] in node_ids and edge['end'] in node_ids and edge['start'] != edge['end'] and
                finite(edge['length']) and 0 < edge['length'] <= 100, 'Invalid road edge anchors.')
        stations=edge['stations']
        require(isinstance(stations,list) and 2 <= len(stations) <= 130, 'Road edge station budget exceeded.', 'BUDGET_EXCEEDED')
        previous=None
        for station in stations:
            exact(station, {'id','distance','height'})
            require(finite(station['distance']) and 0 <= station['distance'] <= edge['length'] and
                    finite(station['height']) and abs(station['height']) <= 2000, 'Invalid road station.')
            if previous:
                span=station['distance']-previous['distance']
                require(0 < span <= settings['sampleStep']+1e-9 and
                        abs(station['height']-previous['height']) <= settings['maxGrade']*span+1e-8, 'Road station slope or spacing exceeds plan.')
            previous=station
        require(stations[0]['distance']==0 and stations[-1]['distance']==edge['length'], 'Road end station is missing.')
        unique_ids(stations,'id','stations')
    unique_ids(edges,'id','edges')
    return value


def safe_components(path):
    from pathlib import Path
    for component in (Path(path), *Path(path).parents):
        info = component.lstat()
        require(not stat.S_ISLNK(info.st_mode) and not (getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)), 'Linked/reparse paths are forbidden.', 'ASSET_PATH_FORBIDDEN')


class AssetBroker:
    """Reads only registered, hashed, flat PCG JSON; returns no physical path."""
    def __init__(self, store):
        self.store = store

    def read(self, project_id, artifact):
        require(isinstance(artifact, dict) and artifact.get('type') in {'GeometryArtifact', 'InstanceSet'}, 'Expected managed artifact.')
        validate_value(artifact, artifact['type'], project_id)
        project = self.store._project_path(project_id)
        relative = artifact['assetPath']
        candidate = project.parent / relative
        try:
            safe_components(project); safe_components(candidate)
            info = candidate.stat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= MAX_VALUE_BYTES, 'Asset file exceeds storage policy.', 'ASSET_PATH_FORBIDDEN')
            document = self.store._read(project, migrate=False)
            require(document['id'] == project_id, 'Wrong project identity.', 'CROSS_PROJECT')
            entry = next((a for a in document['assets'] if a.get('path') == relative), None)
            require(entry is not None and entry.get('sha256') == artifact['sha256'] and entry.get('bytes') == info.st_size, 'Asset is not registered with this project.', 'ASSET_UNMANAGED')
            with candidate.open('rb') as stream:
                before = stream.fileno()
                import os
                opened = os.fstat(before)
                require((opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino) and opened.st_nlink == 1 and stat.S_ISREG(opened.st_mode), 'Asset changed during open.', 'ASSET_CHANGED')
                body = stream.read(MAX_VALUE_BYTES + 1)
            safe_components(candidate)
            require(len(body) <= MAX_VALUE_BYTES and hashlib.sha256(body).hexdigest() == artifact['sha256'], 'Asset content hash changed.', 'ASSET_HASH_MISMATCH')
            value = parse_json(body)
            exact(value, {'contractVersion', 'format', 'payload'})
            require(type(value['contractVersion']) is int and value['contractVersion'] == 1, 'Unsupported asset container version.', 'VERSION_UNSUPPORTED')
            require(value['format'] == artifact['format'] and isinstance(value['payload'], dict), 'Unknown asset container format.', 'FORMAT_UNSUPPORTED')
            return value
        except (OSError, ValueError, RecursionError) as exc:
            raise PCGError('ASSET_INVALID', 'Managed asset could not be read safely.') from exc


def validate_engine_value(value, kind):
    """Protocol 2 engine data; never reinterpret the protocol 1 asset/Field DAG."""
    from pcg_geometry import validate_value as validate_engine
    require(isinstance(value, dict) and value.get('type') in port_types(kind), 'Engine value differs from declared port type.', 'PORT_TYPE_MISMATCH')
    require(len(canonical(value)) <= 32 * MAX_VALUE_BYTES, 'Engine value exceeds byte budget.', 'BUDGET_EXCEEDED')
    if value['type'] in MODULE_TYPES:
        return validate_module_value(value)
    if value['type'] in SURFACE_TYPES:
        return validate_surface_value(value)
    if value['type'] in ROAD_TYPES:
        return validate_road_value(value)
    if value['type'] in BUILDING_TYPES:
        return validate_building_value(value)
    if value['type'] == 'HeightRaster':
        from pcg_heightmap import unpack_raster
        unpack_raster(value)
        return value
    if value['type'] == 'HeightPreviewInfo':
        from pcg_heightmap import validate_preview_info
        return validate_preview_info(value)
    return validate_engine(value)


def validate_building_value(value):
    from pcg_geometry import validate_geometry
    common = {'type','contractVersion','coordinates'}
    require(type(value.get('contractVersion')) is int and value['contractVersion']==1,
            'Unsupported building version.', 'VERSION_UNSUPPORTED')
    require(value.get('coordinates')==MODULE_UNITS,'Invalid building coordinates.')
    if value['type']=='BuildingUnit':
        exact(value, common | {'record','mesh'})
        geometry=value['mesh']
        require(isinstance(geometry,dict) and geometry.get('type')=='Mesh','building.mesh: expected Mesh.')
        validate_geometry(geometry)
        require(isinstance(value['record'],dict) and content_hash(geometry)==value['record'].get('meshHash'),
                'Building mesh hash differs.','RESULT_HASH_MISMATCH')
        records=[value['record']]
    else:
        exact(value, common | {'buildings'})
        records=value['buildings']
        require(isinstance(records,list) and 1<=len(records)<=4,'Building batch exceeds parcel budget.','BUDGET_EXCEEDED')
    for record in records:
        exact(record,{'lotId','fieldHash','roadHash','template','templateVersion','floors','bounds','footprint',
                      'floorY','entry','rules','facades','modules','prototypes','meshHash'})
        token(record['lotId'],24)
        for name in ('fieldHash','roadHash','meshHash'):
            digest(record[name])
        require(record['template'] in ('warehouse','workshop') and type(record['templateVersion']) is int and
                record['templateVersion']==1,'Unknown building template version.','VERSION_UNSUPPORTED')
        integer(record['floors'],1,3)
        module_vector(record['bounds'],4,'Lot bounds');module_vector(record['footprint'],4,'Building footprint')
        require(finite(record['floorY']),'Invalid building floor height.')
        entry=record['entry']
        exact(entry,{'edgeId','station','side','road','door','clearWidth','clearHeight','inward','path','maxSlope'})
        token(entry['edgeId'])
        require(entry['side'] in ('left','right') and finite(entry['station']) and entry['station']>=0 and
                finite(entry['maxSlope']) and 0<=entry['maxSlope']<=.18+1e-8 and
                finite(entry['clearWidth']) and entry['clearWidth']>=1.4 and
                finite(entry['clearHeight']) and entry['clearHeight']>=2.1,'Invalid building entry dimensions.')
        module_vector(entry['road'],3,'Road attachment');module_vector(entry['door'],3,'Door threshold')
        module_vector(entry['inward'],2,'Door inward')
        require(isinstance(entry['path'],list) and 2<=len(entry['path'])<=80,'Entry path budget exceeded.','BUDGET_EXCEEDED')
        for point in entry['path']:
            module_vector(point,3,'Path sample')
        require(entry['path'][0]==entry['road'] and entry['path'][-1]==entry['door'],'Path endpoints differ.')
        rules=record['rules']
        exact(rules,{'grid','storyHeight','corner','bays','closer','endMode','wallThickness','doorAnchor','doorWidth',
                     'doorHeight','windowSill','windowHead','windowJamb','roofMaxSpan','openingWeights'})
        require(isinstance(record['facades'],list) and len(record['facades'])==4*record['floors'],'Incomplete facade closure records.')
        for facade in record['facades']:
            exact(facade,{'story','side','span','pieces','closureError','ends'})
            integer(facade['story'],0,record['floors']-1)
            require(facade['side'] in ('front','back','left','right') and finite(facade['closureError']) and
                    0<=facade['closureError']<=.002 and isinstance(facade['pieces'],list) and len(facade['pieces'])<=24 and
                    isinstance(facade['ends'],list) and len(facade['ends'])==2,
                    'Invalid facade closure.')
        prototypes,modules=record['prototypes'],record['modules']
        require(isinstance(prototypes,list) and 1<=len(prototypes)<=192 and isinstance(modules,list) and
                1<=len(modules)<=256,'Module budget exceeded.','BUDGET_EXCEEDED')
        refs=unique_ids(prototypes,'id','prototypes')
        for prototype in prototypes:
            exact(prototype,{'id','sha256','version','kind','extents','collision','profile','uv','materialSlot','lod'})
            digest(prototype['sha256'])
            require(type(prototype['version']) is int and prototype['version']==1 and
                    prototype['sha256']==content_hash({k:v for k,v in prototype.items() if k not in ('id','sha256')}),
                    'Building prototype content differs.','RESULT_HASH_MISMATCH')
            module_vector(prototype['extents'],3,'Prototype extents')
        module_ids=unique_ids(modules,'id','modules')
        for facade in record['facades']:
            require(all(isinstance(i,str) and i in module_ids for i in facade['pieces']+facade['ends']),
                    'Facade references missing module or shared end.')
        for used in modules:
            exact(used,{'id','prototypeId','collision'})
            require(isinstance(used['prototypeId'],str) and used['prototypeId'] in refs,'Unknown building prototype reference.')
            rows=used['collision']
            require(isinstance(rows,list) and len(rows)<=4,'Invalid module collision proxy.')
            for bounds in rows:
                module_vector(bounds,6,'Collision bounds')
                require(all(bounds[k]<bounds[k+3] for k in range(3)),'Invalid collision interval.')
    unique_ids(records,'lotId','buildings')
    return value
