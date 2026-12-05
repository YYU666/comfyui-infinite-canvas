"""Deterministic bounded geometry evaluator. All operations consume finite JSON only."""
from __future__ import annotations
import bisect
import copy
import hashlib
import heapq
import math
import random
import re
from pcg_contracts import (HEIGHT_GRID, HEIGHT_STEP, HEIGHT_TILE_CELLS, MODULE_LIMIT, MODULE_UNITS, PCGError, ROCK_INTERFACE,
                           content_hash, load_registry, find_descriptor, validate_engine_value,
                           validate_parameters)
from pcg_fields import (binding, canonical, check, compare, counts, exact, field,
                        field_math, noise, noise_field, number, sample_texture, validate_field, vector)

MAX_TRIANGLES = 100000
MAX_VERTICES = 60000
MAX_POINTS = 10000
MAX_INSTANCES = 10000

def add(a,b): return [x+y for x,y in zip(a,b)]
def sub(a,b): return [x-y for x,y in zip(a,b)]
def mul(a,s): return [x*s for x in a]
def dot(a,b): return sum(x*y for x,y in zip(a,b))
def cross(a,b): return [a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]]
def unit(v):
    length=math.sqrt(dot(v,v))
    check(length > 1e-20, 'Zero length direction or degenerate triangle.')
    return mul(v,1/length)

def budget(vertices=0,triangles=0,points=0,instances=0):
    check(vertices <= MAX_VERTICES and triangles <= MAX_TRIANGLES and points <= MAX_POINTS and instances <= MAX_INSTANCES, 'Geometry exceeds item budget.', 'BUDGET_EXCEEDED')

def mesh(positions,triangles,normals=None,uvs=None):
    return {'contractVersion':1,'type':'Mesh','positions':positions,'triangles':triangles,'normals':normals or [],'uvs':uvs or []}

def validate_geometry(value):
    check(type(value) is dict and value.get('type') in ('Mesh','PointSet','InstanceSet'), 'Expected geometry data.')
    kind=value['type']
    if kind == 'Mesh':
        exact(value, ('contractVersion','type','positions','triangles','normals','uvs'))
        check(type(value['positions']) is list and type(value['triangles']) is list, 'Invalid mesh arrays.')
        budget(vertices=len(value['positions']),triangles=len(value['triangles']))
        for point in value['positions']: vector(point)
        for tri in value['triangles']:
            check(type(tri) is list and len(tri) == 3 and all(type(i) is int and 0 <= i < len(value['positions']) for i in tri) and len(set(tri)) == 3, 'Invalid triangle indices.')
            a,b,c=[value['positions'][i] for i in tri]
            normal=cross(sub(b,a),sub(c,a))
            check(dot(normal,normal) > 1e-30, 'Degenerate triangle.')
        for name,size in (('normals',3),('uvs',2)):
            check(type(value[name]) is list and len(value[name]) in (0,len(value['triangles'])*3), 'Corner attribute count mismatch.')
            for item in value[name]:
                vector(item,size)
                if name == 'normals': check(abs(dot(item,item)-1) < 1e-4, 'Normals must be unit vectors.')
    elif kind == 'PointSet':
        exact(value, ('contractVersion','type','positions'))
        check(type(value['positions']) is list, 'Invalid point array.')
        budget(points=len(value['positions']))
        for point in value['positions']: vector(point)
    else:
        exact(value, ('contractVersion','type','prototype','instances'))
        check(type(value['prototype']) is dict and value['prototype'].get('type') == 'Mesh', 'Instance prototype must be Mesh.')
        validate_geometry(value['prototype'])
        check(type(value['instances']) is list, 'Invalid instance array.')
        budget(instances=len(value['instances']))
        ids=set()
        for item in value['instances']:
            exact(item, ('id','translation','rotation','scale'))
            check(type(item['id']) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',item['id']) is not None and item['id'] not in ids, 'Invalid or duplicate instance ID.')
            ids.add(item['id']); vector(item['translation']); vector(item['scale']); vector(item['rotation'],4)
            check(all(abs(x) >= 1e-8 for x in item['scale']), 'Scale cannot be zero.')
            check(abs(dot(item['rotation'],item['rotation'])-1) < 1e-6, 'Rotation must be a unit quaternion.')
    check(type(value['contractVersion']) is int and value['contractVersion'] == 1, 'Unsupported geometry version.')
    canonical(value)
    return value

def recompute_normals(value, mode='smooth'):
    check(value['type'] == 'Mesh', 'Normals require Mesh.')
    result=copy.deepcopy(value)
    faces=[cross(sub(value['positions'][b],value['positions'][a]),sub(value['positions'][c],value['positions'][a])) for a,b,c in value['triangles']]
    if mode == 'flat': result['normals']=[unit(n) for n in faces for _ in range(3)]
    else:
        vertex_normals=[[0.,0.,0.] for _ in value['positions']]
        for tri,n in zip(value['triangles'],faces):
            for i in tri: vertex_normals[i]=add(vertex_normals[i],n)
        # Isolated points have no normals; only referenced vertices need normalization.
        result['normals']=[unit(vertex_normals[i]) for tri in value['triangles'] for i in tri]
    return result

def primitive(kind,size,levels):
    check(all(x > 0 for x in size), 'Primitive size must be positive.')
    if kind == 'box':
        positions=[[x*size[0]/2,y*size[1]/2,z*size[2]/2] for x,y,z in ((-1,-1,-1),(1,-1,-1),(1,1,-1),(-1,1,-1),(-1,-1,1),(1,-1,1),(1,1,1),(-1,1,1))]
        quads=((0,3,2,1),(4,5,6,7),(0,1,5,4),(3,7,6,2),(0,4,7,3),(1,2,6,5))
        triangles=[];uvs=[]
        for a,b,c,d in quads:
            triangles.extend([[a,b,c],[a,c,d]])
            uvs.extend([[0,0],[1,0],[1,1],[0,0],[1,1],[0,1]])
        return recompute_normals(subdivide(mesh(positions,triangles,uvs=uvs),levels),'flat')
    if kind == 'plane':
        value=mesh([[-size[0]/2,0,-size[2]/2],[size[0]/2,0,-size[2]/2],[size[0]/2,0,size[2]/2],[-size[0]/2,0,size[2]/2]],[[0,2,1],[0,3,2]],uvs=[[0,0],[1,1],[1,0],[0,0],[0,1],[1,1]])
        return recompute_normals(subdivide(value,levels),'flat')
    if kind == 'cylinder':
        segments=8*2**levels
        budget(vertices=segments*2+2,triangles=segments*4)
        positions=[[math.cos(i*2*math.pi/segments)*size[0]/2,y*size[1]/2,math.sin(i*2*math.pi/segments)*size[2]/2] for y in (-1,1) for i in range(segments)]
        positions.extend([[0,-size[1]/2,0],[0,size[1]/2,0]])
        triangles=[];uvs=[]
        for i in range(segments):
            j=(i+1)%segments
            triangles.extend([[i,segments+i,segments+j],[i,segments+j,j],[2*segments,j,i],[2*segments+1,segments+i,segments+j]])
            u0,u1=i/segments,(i+1)/segments
            uvs.extend([[u0,0],[u0,1],[u1,1],[u0,0],[u1,1],[u1,0]])
            for tri in triangles[-2:]:
                uvs.extend([[positions[k][0]/size[0]+.5,positions[k][2]/size[2]+.5] for k in tri])
        # Winding corrections must carry each face's Corner UVs with its vertices.
        # Retain side u=1 at the seam and disk-projected UVs on both cap rims.
        for face,tri in enumerate(triangles):
            a,b,c=[positions[k] for k in tri]
            n=cross(sub(b,a),sub(c,a));center=mul(add(add(a,b),c),1/3)
            outward=[center[0],0,center[2]] if len(set(k//segments for k in tri if k < 2*segments)) > 1 else [0,center[1],0]
            if dot(n,outward)<0:
                tri[1],tri[2]=tri[2],tri[1]
                corner=face*3
                uvs[corner+1],uvs[corner+2]=uvs[corner+2],uvs[corner+1]
        return recompute_normals(mesh(positions,triangles,uvs=uvs),'flat')
    positions=[[1,0,0],[-1,0,0],[0,1,0],[0,-1,0],[0,0,1],[0,0,-1]]
    triangles=[[2,0,4],[2,4,1],[2,1,5],[2,5,0],[3,4,0],[3,1,4],[3,5,1],[3,0,5]]
    triangles=[[a,c,b] for a,b,c in triangles]
    value=subdivide(mesh(positions,triangles),levels)
    value['positions']=[[x*s/2 for x,s in zip(unit(p),size)] for p in value['positions']]
    # Longitude UVs live on corners, allowing a seam across one shared point.
    for tri in value['triangles']:
        uv=[[math.atan2(value['positions'][i][2]/size[2],value['positions'][i][0]/size[0])/(2*math.pi)+.5, math.asin(max(-1,min(1,2*value['positions'][i][1]/size[1])))/math.pi+.5] for i in tri]
        if max(p[0] for p in uv)-min(p[0] for p in uv) > .5:
            uv=[[u+1 if u < .5 else u,v] for u,v in uv]
        value['uvs'].extend(uv)
    return recompute_normals(value)

def terrain_tile(tile_x, tile_z, elevation, slope_x, slope_z, amplitude, wavelength, seed):
    cells, step = 64, 0.5
    width = cells + 1
    budget(vertices=width**2, triangles=2*cells**2)
    origin_x, origin_z = tile_x*cells, tile_z*cells

    def height(gx, gz):
        x, z = gx*step, gz*step
        relief = amplitude*noise([x/wavelength, 0, z/wavelength], seed) if amplitude else 0
        return round(elevation + slope_x*x + slope_z*z + relief, 6)

    # Sample a one-point halo in global grid coordinates. The two tiles on
    # either side of a seam use the same derivative, including at four-way corners.
    heights = [[height(origin_x + x, origin_z + z) for x in range(-1, width+1)]
               for z in range(-1, width+1)]
    positions, vertex_normals, vertex_uvs = [], [], []
    for z in range(width):
        for x in range(width):
            world_x, world_z = (origin_x + x)*step, (origin_z + z)*step
            positions.append([world_x, heights[z+1][x+1], world_z])
            dx = (heights[z+1][x+2] - heights[z+1][x]) / (2*step)
            dz = (heights[z+2][x+1] - heights[z][x+1]) / (2*step)
            vertex_normals.append([round(component, 7) for component in unit([-dx, 1, -dz])])
            vertex_uvs.append([world_x, world_z])
    triangles = []
    for z in range(cells):
        for x in range(cells):
            near = z*width + x
            far = near + width
            triangles.extend([[near, far+1, near+1], [near, far, far+1]])
    return mesh(positions, triangles,
                [vertex_normals[i] for face in triangles for i in face],
                [vertex_uvs[i] for face in triangles for i in face])


def module_value(kind, **data):
    return {'type': kind, 'contractVersion': 1, 'coordinates': dict(MODULE_UNITS), **data}


def heightfield(tiles):
    cells, stride = HEIGHT_TILE_CELLS, HEIGHT_TILE_CELLS + 1
    tile_size = cells * HEIGHT_STEP
    indexed = {}
    for port, mesh in tiles.items():
        check(mesh['type'] == 'Mesh' and len(mesh['positions']) == stride**2 and
              len(mesh['triangles']) == cells**2 * 2 and bool(mesh['normals']),
              f'{port}: connect an original 65 × 65 terrain Mesh.', 'HEIGHT_GRID_MISMATCH')
        x, _, z = mesh['positions'][0]
        check(x % tile_size == z % tile_size == 0, f'{port}: terrain origin is off-grid.', 'HEIGHT_GRID_MISMATCH')
        key = int(x / tile_size), int(z / tile_size)
        check(key not in indexed, f'{port}: duplicate tile {key}.', 'HEIGHT_GRID_MISMATCH')
        indexed[key] = (port, mesh)
    base_x, base_z = (min(point[k] for point in indexed) for k in (0, 1))
    order = [(base_x+i, base_z+j) for j in range(2) for i in range(2)]
    check(set(indexed) == set(order), 'a/b/c/d: expected a contiguous 2 × 2 set of tiles.', 'HEIGHT_GRID_MISMATCH')
    heights = [None] * HEIGHT_GRID**2
    seams = {}
    sources = []
    for tx, tz in order:
        port, mesh = indexed[tx, tz]
        expected_faces = []
        for row in range(cells):
            for col in range(cells):
                a = row*stride + col
                b = a + stride
                expected_faces.extend([[a, b+1, a+1], [a, b, b+1]])
        check(mesh['triangles'] == expected_faces, f'{port}: unexpected triangle order or diagonal.', 'HEIGHT_GRID_MISMATCH')
        for index, (x, y, z) in enumerate(mesh['positions']):
            row, col = divmod(index, stride)
            check((x,z) == (tx*tile_size + col*HEIGHT_STEP, tz*tile_size + row*HEIGHT_STEP),
                  f'{port}: reordered or off-grid point {index}.', 'HEIGHT_GRID_MISMATCH')
            world_index = ((tz-base_z)*cells+row)*HEIGHT_GRID + (tx-base_x)*cells+col
            prior = heights[world_index]
            check(prior is None or prior == y, f'{port}: height disagrees at X={x}, Z={z}.', 'HEIGHT_SEAM_MISMATCH')
            heights[world_index] = y
        for corner, vertex in enumerate(i for tri in mesh['triangles'] for i in tri):
            row, col = divmod(vertex, stride)
            if row in (0, cells) or col in (0, cells):
                x, _, z = mesh['positions'][vertex]
                normal = mesh['normals'][corner]
                check(seams.setdefault((x,z), normal) == normal,
                      f'{port}: halo normal disagrees at X={x}, Z={z}.', 'HEIGHT_SEAM_MISMATCH')
        sources.append({'tileX': tx, 'tileZ': tz, 'meshHash': content_hash(mesh)})
    return module_value('HeightField', width=HEIGHT_GRID, height=HEIGHT_GRID, step=HEIGHT_STEP,
                        originXZ=[base_x*tile_size, base_z*tile_size], rowAxis='+Z', columnAxis='+X',
                        sampleSite='grid-point', samplingVersion=1, boundaryVersion=1, rangeY=[min(heights),max(heights)],
                        tiles=sources, sourceHash=content_hash(sources), samples=heights, validMask='1'*len(heights))


def query_height(field, x, z):
    x0, z0 = field['originXZ']
    step, width = field['step'], field['width']
    gx, gz = (x-x0)/step, (z-z0)/step
    if not (0 <= gx <= width-1 and 0 <= gz <= field['height']-1):
        return None
    col, row = min(int(gx), width-2), min(int(gz), field['height']-2)
    u, v = gx-col, gz-row
    a = row*width + col
    b, c, d = a+1, a+width, a+width+1
    # terrain_tile cuts each square across the near-left to far-right diagonal.
    # Only the three vertices of the hit triangle determine validity and slope.
    triangle = (a,b,d) if u >= v else (a,c,d)
    if any(field['validMask'][i] == '0' for i in triangle):
        return None
    y = field['samples']
    dx, dz = (y[b]-y[a], y[d]-y[b]) if u >= v else (y[d]-y[c], y[c]-y[a])
    tx, tz = (int(n/32) for n in field['originXZ'])
    return {'height': y[a]+u*dx+v*dz, 'slope': math.degrees(math.atan(math.hypot(dx,dz)/step)),
            'tile': [tx + col//HEIGHT_TILE_CELLS, tz + row//HEIGHT_TILE_CELLS]}


def element_random(scene_seed, node_id, node_seed, ident, purpose):
    fields = (scene_seed, node_id, node_seed, '1', ident, purpose)
    encoded = [str(field).encode('utf-8') for field in fields]
    return b''.join(len(field).to_bytes(4, 'big') + field for field in encoded)


def draw64(payload):
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], 'big')


def road_rect_overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def road_axis(start, end):
    check((start[0] == end[0]) != (start[1] == end[1]),
          f'{start} → {end}: acute, diagonal or degenerate direction.', 'ROAD_DIRECTION')
    return int(start[0] == end[0])


def road_crossings(lines):
    base = [tuple(sorted((tuple(a),tuple(b)))) for line in lines for a,b in zip(line,line[1:])]
    check(1 <= len(base) <= 48, 'Road input segment budget exceeded.', 'BUDGET_EXCEEDED')
    axes = [road_axis(a,b) for a,b in base]
    splits = [set(segment) for segment in base]
    for i,(a,b) in enumerate(base):
        for j,(c,d) in enumerate(base[:i]):
            axis = axes[i]
            if axis == axes[j]:
                check(a[1-axis] != c[1-axis] or min(b[axis],d[axis]) <= max(a[axis],c[axis]),
                      f'{a} → {b}: overlapping collinear control edges.', 'ROAD_OVERLAP')
                continue
            point = (c[0],a[1]) if axis == 0 else (a[0],c[1])
            if all(a[k] <= point[k] <= b[k] and c[k] <= point[k] <= d[k] for k in (0,1)):
                splits[i].add(point)
                splits[j].add(point)
    edges = sorted((a,b) for group in splits for a,b in zip(sorted(group),sorted(group)[1:]))
    check(len(edges) <= 48, 'Split road edge budget exceeded.', 'BUDGET_EXCEEDED')
    return edges


def road_neighbors(edges):
    neighbors = {}
    for a,b in edges:
        neighbors.setdefault(a,set()).add(b)
        neighbors.setdefault(b,set()).add(a)
    work, seen = [edges[0][0]], set()
    while work:
        point=work.pop()
        if point not in seen:
            seen.add(point)
            work.extend(neighbors[point]-seen)
    check(len(seen)==len(neighbors), 'Road anchors are not connected.', 'ROAD_DISCONNECTED')
    kinds = {}
    for point, links in neighbors.items():
        directions = {road_axis(point,n) for n in links}
        count = len(links)
        check(count <= 4, f'Junction {point}: more than four approaches.', 'ROAD_DIRECTION')
        kinds[point] = 'through' if count==2 and len(directions)==1 else {1:'end',2:'turn',3:'t',4:'cross'}[count]
    return kinds


def road_corridor(a,b,r):
    axis=road_axis(a,b)
    return (a[0]-r*axis,a[1]-r*(1-axis),b[0]+r*axis,b[1]+r*(1-axis))


def road_layout(lines,p,field):
    edges=road_crossings(lines)
    kinds=road_neighbors(edges)
    radius=p['width']/2
    junction=lambda a:kinds[a] in {'turn','t','cross'}
    origin=field['originXZ']
    for point in kinds:
        check(all(value*2==round(value*2) for value in point), f'{point}: controls must lie on the 0.5 m lattice.', 'ROAD_DIRECTION')
    for i,(a,b) in enumerate(edges):
        trim=(int(junction(a))+int(junction(b)))*radius
        check(math.dist(a,b)>=trim+.5, f'{a} → {b}: approaches are too short for the junction trim.', 'ROAD_DIRECTION')
        box=road_corridor(a,b,radius+p['shoulder'])
        check(all(origin[k] <= box[k] and box[k+2] <= origin[k]+64 for k in (0,1)),
              f'{a} → {b}: shoulder exceeds H0.', 'ROAD_MASK_BLOCKED')
        for block in p['blocked']+[lot['bounds'] for lot in p['lots']]:
            check(not road_rect_overlap(box,block), f'{a} → {b}: reserved or blocked corridor.', 'ROAD_MASK_BLOCKED')
        for c,d in edges[:i]:
            if a not in (c,d) and b not in (c,d):
                check(not road_rect_overlap(road_corridor(a,b,radius),road_corridor(c,d,radius)),
                      f'{a} → {b}: paved footprint overlaps {c} → {d}.', 'ROAD_OVERLAP')
    for point in kinds:
        if not junction(point):
            continue
        x,z=point
        padded=radius+p['shoulder']
        box=(x-padded,z-padded,x+padded,z+padded)
        for block in p['blocked']+[lot['bounds'] for lot in p['lots']]:
            check(not road_rect_overlap(box,block),f'{point}: reserved or blocked junction.', 'ROAD_MASK_BLOCKED')
    anchors={item['id']:tuple(item['xz']) for item in p['anchors']}
    for name,point in anchors.items():
        check(point in kinds, f'Anchor {name} at {point}: no connected edge.', 'ROAD_DISCONNECTED')
    for lot in p['lots']:
        point=anchors.get(lot['entryId'])
        a,b,c,d=lot['bounds']
        check(point in kinds and kinds[point]=='end' and
              ((point[0] in (a,c) and b < point[1] < d) or (point[1] in (b,d) and a < point[0] < c)),
              f"Lot {lot['id']}: entry must be a connected terminal on its rectangular boundary.", 'ROAD_MASK_BLOCKED')
    return edges,kinds


def road_grade_profile(edges,kinds,field,p):
    # Equal-distance edges inside a junction have zero permitted grade. The
    # priority searches enforce the slope bound over all other station links.
    radius=p['width']/2
    adjacency,ground,edge_stations={},{},[]
    for a,b in edges:
        axis=road_axis(a,b)
        length=math.dist(a,b)
        count=round(length*2)
        stations=[tuple(a[k]+n*.5*(k==axis) for k in (0,1)) for n in range(count+1)]
        joint_a=kinds[a] in {'turn','t','cross'}
        joint_b=kinds[b] in {'turn','t','cross'}
        for n,point in enumerate(stations):
            hits=[]
            for j in range(-round(radius*2),round(radius*2)+1):
                xz=tuple(point[k]+j*.5*(k!=axis) for k in (0,1))
                hit=query_height(field,*xz)
                check(hit is not None, f'{a} → {b} at {n*.5:g} m: invalid H0 sample {xz}.', 'ROAD_MASK_BLOCKED')
                hits.append(hit['height'])
            ground.setdefault(point,[]).extend(hits)
            adjacency.setdefault(point,[])
            if n:
                frozen=(joint_a and n*.5<=radius) or (joint_b and (count-n+1)*.5<=radius)
                cost=0 if frozen else p['maxGrade']*.5
                prev=stations[n-1]
                adjacency[prev].append((point,cost))
                adjacency[point].append((prev,cost))
        edge_stations.append(stations)
    for x,z in kinds:
        if kinds[x,z] not in {'turn','t','cross'}:
            continue
        for i in range(-round(radius*2),round(radius*2)+1):
            for j in range(-round(radius*2),round(radius*2)+1):
                hit=query_height(field,x+i*.5,z+j*.5)
                check(hit is not None, f'Junction {(x,z)}: invalid H0 mask.', 'ROAD_MASK_BLOCKED')
                ground[x,z].append(hit['height'])
    limit,thickness,crown=p['maxCutFill'],p['thickness'],p['crown']
    # The vertical interval leaves room for the wearing course and camber.
    lows={point:max(values)-limit+thickness+crown for point,values in ground.items()}
    highs={point:min(values)+limit+thickness for point,values in ground.items()}
    preferred={point:max(lows[point],min(highs[point],query_height(field,*point)['height']+thickness)) for point in ground}

    def envelope(values):
        result=dict(values)
        queue=[(value,point) for point,value in values.items()]
        heapq.heapify(queue)
        while queue:
            current,point=heapq.heappop(queue)
            if current!=result[point]:
                continue
            for other,cost in adjacency[point]:
                candidate=current+cost
                if candidate<result[other]:
                    result[other]=candidate
                    heapq.heappush(queue,(candidate,other))
        return result
    lower=envelope({point:-value for point,value in lows.items()})
    upper=envelope(highs)
    wanted=envelope(preferred)
    heights={point:round(max(-lower[point],min(wanted[point],upper[point])),9) for point in ground}
    for (a,b),stations in zip(edges,edge_stations):
        for n,point in enumerate(stations):
            check(-lower[point]<=upper[point]+1e-9,
                  f'{a} → {b} at {n*.5:g} m: grade {p["maxGrade"]*100:g}% and cut/fill {limit:g} m cannot both hold.',
                  'ROAD_PROFILE_UNSOLVED')
    return heights,edge_stations


def road_plan(field,p,node_id):
    if p['mode']=='manual':
        check(p['lines'],'lines: manual mode requires a saved control line.', 'INPUT_UNAVAILABLE')
        layouts=[([line['points'] for line in p['lines']], 'manual')]
    else:
        anchor=p['anchors']
        check(3<=len(anchor)<=4 and len({item['side'] for item in anchor})==len(anchor),
              'Generated mode requires three or four anchors on distinct sides.', 'ROAD_DIRECTION')
        ox,oz=field['originXZ']
        hubs=[(ox+x,oz+z) for x in range(16,49,4) for z in range(16,49,4)]
        picked=sorted(hubs,key=lambda hub:draw64(element_random(p['sceneSeed'],node_id,p['seed'],hub,'road-hub')))[:18]
        layouts=[]
        for x,z in picked:
            lines=[]
            for item in anchor:
                a,b=item['xz']
                side=item['side']
                delta={'west':x-a,'east':a-x,'south':z-b,'north':b-z}[side]
                if delta<12:
                    break
                step={'west':(6,0),'east':(-6,0),'south':(0,6),'north':(0,-6)}[side]
                lead=[a+step[0], b+step[1]]
                elbow=[lead[0],z] if step[0] else [x,lead[1]]
                lines.append([[a,b],[x,z]] if elbow==lead else [[a,b],lead,elbow,[x,z]])
            if len(lines)==len(anchor):
                layouts.append((lines,f'{x:g}:{z:g}'))
    choices=[]
    failure=None
    for lines,ident in layouts:
        try:
            edges,kinds=road_layout(lines,p,field)
            heights,stations=road_grade_profile(edges,kinds,field,p)
        except PCGError as error:
            failure=error
            continue
        length=sum(math.dist(a,b) for a,b in edges)
        slope=sum(abs(query_height(field,*a)['height']-query_height(field,*b)['height']) for a,b in edges)
        turns=sum(kind=='turn' for kind in kinds.values())
        choices.append((length+8*slope+3*turns,ident,edges,kinds,heights,stations))
    if not choices and failure:
        raise failure
    check(choices,'No valid connected road candidates.', 'ROAD_PROFILE_UNSOLVED')
    _,_,edges,kinds,heights,stations=min(choices,key=lambda item:item[:2])
    ids={point:f'{p["networkId"]}:at:{point[0]*2:.0f}:{point[1]*2:.0f}' for point in kinds}
    nodes=[{'id':ids[point],'xz':list(point),'height':heights[point],'kind':kind,
            'anchors':sorted(item['id'] for item in p['anchors'] if tuple(item['xz'])==point)}
           for point,kind in sorted(kinds.items())]
    result=[]
    for (a,b),samples in zip(edges,stations):
        ident=f'{p["networkId"]}:edge:{a[0]*2:.0f}:{a[1]*2:.0f}:{b[0]*2:.0f}:{b[1]*2:.0f}'
        result.append({'id':ident,'start':ids[a],'end':ids[b],'length':math.dist(a,b),
                       'stations':[{'id':f'{ident}:forward:{i}','distance':i*.5,'height':heights[point]}
                                   for i,point in enumerate(samples)]})
    settings={key:p[key] for key in ('width','shoulder','crown','thickness','maxGrade','maxCutFill','sampleStep')}
    return module_value('RoadPlan',networkId=p['networkId'],sourceHash=content_hash(field),settings=settings,
                        nodes=nodes,edges=result,lots=p['lots'])


def road_corridors(plan):
    nodes={node['id']:node for node in plan['nodes']}
    edges=[]
    joints={node['id']:[] for node in plan['nodes'] if node['kind'] in {'turn','t','cross'}}
    for edge in plan['edges']:
        a,b=nodes[edge['start']],nodes[edge['end']]
        edges.append((edge,a,b,road_axis(a['xz'],b['xz'])))
        for node in (a,b):
            if node['id'] in joints:
                joints[node['id']].append(edge['id'])
    return edges,[(nodes[key],ids) for key,ids in joints.items()]


def road_hit(plan,x,z,corridors):
    p=plan['settings']
    radius=p['width']/2
    reaches=radius+p['shoulder']
    edges,joints=corridors
    best=None
    for node,ids in joints:
        u,v=node['xz']
        distance=max(abs(x-u),abs(z-v))-radius
        if distance<=0:
            return (0,node['height'],ids,[x-u,z-v])
        if distance< p['shoulder'] and (best is None or distance<best[0]):
            best=(distance,node['height'],ids,[x-u,z-v])
    point=(x,z)
    for edge,a,b,axis in edges:
        distance=point[axis]-a['xz'][axis]
        side=point[1-axis]-a['xz'][1-axis]
        lateral=abs(side)-radius
        if not (0 <= distance <= edge['length'] and abs(side)<reaches):
            continue
        if best is not None and max(0,lateral)>=best[0]:
            continue
        stations=edge['stations']
        step=min(len(stations)-2,int(distance*2))
        first,second=stations[step:step+2]
        y=first['height']+(second['height']-first['height'])*(distance-first['distance'])*2
        fade=1
        if a['kind'] in {'turn','t','cross'}:
            fade=min(fade,max(0,distance-radius))
        if b['kind'] in {'turn','t','cross'}:
            fade=min(fade,max(0,edge['length']-radius-distance))
        y-=p['crown']*min(1,abs(side)/radius)*fade
        best=(max(0,lateral),y,[edge['id']],[distance,side])
    return best


def road_grade(field,plan):
    check(plan['sourceHash']==content_hash(field), 'Road plan is not bound to the connected H0.', 'FIELD_BINDING_MISMATCH')
    edges=road_corridors(plan)
    p=plan['settings']
    ox,oz=field['originXZ']
    samples=list(field['samples'])
    affected=['0']*len(samples)
    metrics={edge['id']:{'id':edge['id'],'maxCutFill':0,'width':p['width'],
              'maxSlope':max(abs(b['height']-a['height'])/(b['distance']-a['distance'])
                             for a,b in zip(edge['stations'],edge['stations'][1:]))}
             for edge in plan['edges']}
    maximum=0
    for i,y in enumerate(samples):
        row,col=divmod(i,field['width'])
        x,z=ox+col*.5,oz+row*.5
        hit=road_hit(plan,x,z,edges)
        if hit is None:
            continue
        distance,grade,owners,coordinates=hit
        check(field['validMask'][i]=='1', f'{owners[0]} on shoulder at {(x,z)}: invalid H0.', 'ROAD_MASK_BLOCKED')
        amount=(grade-p['thickness']-y)*(1-distance/p['shoulder'])
        check(abs(amount)<=p['maxCutFill']+1e-8,
              f'{owners[0]} near {coordinates} at {(x,z)}: {amount:.3f} m exceeds {p["maxCutFill"]:g} m cut/fill.', 'ROAD_PROFILE_UNSOLVED')
        samples[i]=y+amount
        maximum=max(maximum,abs(amount))
        affected[i]='1' if distance==0 else '2'
        for owner in owners:
            metrics[owner]['maxCutFill']=max(metrics[owner]['maxCutFill'],abs(amount))
    active=[y for y,bit in zip(samples,field['validMask']) if bit=='1']
    h1={**field,'samples':samples,'rangeY':[min(active),max(active)]}
    return {'field':h1,'grade':module_value('RoadGrade',plan=plan,fieldHash=content_hash(h1),
                    mask=''.join(affected),edgeMetrics=list(metrics.values()),maxCutFill=maximum)}


def road_mesh(field,grade,include_ground):
    check(grade['fieldHash']==content_hash(field), 'RoadGrade is not bound to the connected H1.', 'FIELD_BINDING_MISMATCH')
    plan=grade['plan']
    corridors=road_corridors(plan)
    p=plan['settings']; width=field['width']
    ox,oz=field['originXZ']
    ground=[[ox+i%width*.5,y,oz+i//width*.5] for i,y in enumerate(field['samples'])]
    positions,triangles,uvs,road_vertices=[],[],[],{}
    for row in range(width-1):
        for col in range(width-1):
            a=row*width+col
            b=a+width
            cell=(a,a+1,b,b+1)
            if not all(grade['mask'][i]=='1' for i in cell):
                continue
            hit=road_hit(plan,ox+col*.5+.25,oz+row*.5+.25,corridors)
            if hit is None or hit[0]>0:
                continue
            ids=[]
            for i in cell:
                if i not in road_vertices:
                    road_vertices[i]=len(positions)
                    x,y,z=ground[i]
                    positions.append([x,y+p['thickness'],z])
                ids.append(road_vertices[i])
            local_uv=[]
            # Chainage is measured continuously along the owning edge.
            owner=next((entry for entry in corridors[0] if entry[0]['id'] in hit[2]),None)
            for i in cell:
                x,_,z=ground[i]
                if owner and len(hit[2])==1:
                    start=owner[1]['xz']
                    local_uv.append([x-start[0],z-start[1]] if owner[3]==0 else [z-start[1],x-start[0]])
                else:
                    local_uv.append([x-ox,z-oz])
            for face in ((0,3,1),(0,2,3)):
                triangles.append([ids[v] for v in face])
                uvs.extend(local_uv[v] for v in face)
    check(triangles, 'Road grade produced no paved cells.', 'ROAD_PROFILE_UNSOLVED')
    road=recompute_normals(mesh(positions,triangles,uvs=uvs))
    if not include_ground:
        return {'geometry':road}
    ground_faces=[]
    ground_uvs=[]
    for row in range(width-1):
        for col in range(width-1):
            a=row*width+col; b=a+width
            for face in ([a,b+1,a+1],[a,b,b+1]):
                if all(field['validMask'][i]=='1' for i in face):
                    ground_faces.append(face)
                    ground_uvs.extend([[ground[i][0],ground[i][2]] for i in face])
    budget(vertices=len(ground)+len(positions),triangles=len(ground_faces)+len(triangles))
    terrain=recompute_normals(mesh(ground,ground_faces,uvs=ground_uvs))
    return {'geometry':join(terrain,road),'road':road}


BUILDING_RULES = {
    'warehouse': {'grid':.5,'storyHeight':3.2,'corner':.5,'bays':[1,2,3],'closer':.5,
                  'endMode':'shared-corner','wallThickness':.16,'doorAnchor':0,'doorWidth':2,'doorHeight':2.4,
                  'windowSill':1.,'windowHead':2.15,'windowJamb':.2,'roofMaxSpan':12,'openingWeights':[3,1]},
    'workshop': {'grid':.5,'storyHeight':3,'corner':.5,'bays':[1,1.5,2],'closer':.5,
                 'endMode':'shared-corner','wallThickness':.16,'doorAnchor':0,'doorWidth':2,'doorHeight':2.3,
                 'windowSill':1.,'windowHead':2.15,'windowJamb':.2,'roofMaxSpan':10,'openingWeights':[1,3]},
}


def building_bays(span,rules,location):
    grid=rules['grid']
    total=round(span/grid)
    error=abs(span-total*grid)
    check(total>=0 and error<=.002,
          f'{location}: {span:.3f} m leaves {error:.3f} m outside the licensed bay grid.',
          'BUILDING_CLOSURE')
    # Prefer standard wide bays, then a single explicitly authorized closer.
    choices=sorted((round(w/grid),w,'bay') for w in rules['bays'])[::-1]
    solved={0:[]}
    for units in range(1,total+1):
        candidates=[[(size,kind),*solved[units-step]] for step,size,kind in choices if units-step in solved]
        if candidates:
            solved[units]=min(candidates,key=len)
    if total in solved:
        return solved[total]
    closer=rules['closer']
    units=round(closer/grid)
    check(total-units in solved, f'{location}: {span:.3f} m has no permitted bay or closer solution.', 'BUILDING_CLOSURE')
    return [*solved[total-units],(closer,'closer')]


def join_pieces(parts):
    positions,faces,normals,uvs=[],[],[],[]
    budget(vertices=sum(len(p['positions']) for p in parts),triangles=sum(len(p['triangles']) for p in parts))
    for part in parts:
        offset=len(positions)
        positions.extend(part['positions'])
        faces.extend([[i+offset for i in face] for face in part['triangles']])
        normals.extend(part['normals'])
        uvs.extend(part['uvs'])
    return mesh(positions,faces,normals,uvs)


def building_frame(field,grade,p):
    check(grade['fieldHash']==content_hash(field), 'Building must read the H1 bound to the road grade.', 'FIELD_BINDING_MISMATCH')
    plan=grade['plan']
    corridors=road_corridors(plan)
    chosen=next((edge for edge in corridors[0] if edge[0]['id']==p['edgeId']),None)
    check(chosen is not None, f"Lot {p['lotId']}: missing road edge {p['edgeId']}.", 'BUILDING_ENTRY_BLOCKED')
    edge,a,b,axis=chosen
    radius=plan['settings']['width']/2
    station=p['station']
    clearance=radius+1.0
    check(station*2==round(station*2) and p['frontDistance']*2==round(p['frontDistance']*2),
          f"Lot {p['lotId']}: station and entrance run must use the 0.5 m grid.",'BUILDING_ENTRY_BLOCKED')
    check(clearance<=station<=edge['length']-clearance,
          f"Lot {p['lotId']}: road node or turn blocks approach at {edge['id']} station {station:g} m.",
          'BUILDING_ENTRY_BLOCKED')
    side=1 if p['side']=='left' else -1
    inward=(-side,0) if axis else (0,side)
    right=(inward[1],-inward[0])
    start=tuple(a['xz'][k]+(station if k==axis else inward[k]*radius) for k in (0,1))

    def world(u,v):
        return tuple(start[k]+right[k]*u+inward[k]*v for k in (0,1))

    def ground(u,v):
        xz=world(u,v)
        hit=query_height(field,*xz)
        check(hit is not None, f"Lot {p['lotId']}: H1 unavailable at {xz}.", 'BUILDING_ENTRY_BLOCKED')
        return hit['height']

    return plan,corridors,inward,right,world,ground


def building_lot(field,grade,p,node_id):
    lot=p['lotId']; template=p['template']; rules=BUILDING_RULES[template]
    width,depth,front=p['width'],p['depth'],p['frontDistance']
    corner,height,wall=(rules[key] for key in ('corner','storyHeight','wallThickness'))
    door=rules['doorWidth']
    anchor=rules['doorAnchor']
    center_span=(width-2*corner-door)/2
    front_left=building_bays(center_span+anchor,rules,f'Lot {lot} story 1 front')
    front_right=building_bays(center_span-anchor,rules,f'Lot {lot} story 1 front')
    width_parts=building_bays(width-2*corner,rules,f'Lot {lot} story 1 back')
    depth_parts=building_bays(depth-2*corner,rules,f'Lot {lot} story 1 side')
    check(width<=rules['roofMaxSpan'] and depth<=rules['roofMaxSpan'],
          f'Lot {lot}: roof span {max(width,depth):g} m exceeds template.', 'BUILDING_CLOSURE')
    plan,corridors,inward,right,world,ground=building_frame(field,grade,p)
    land=p['bounds']; setback=p['setback']
    corners=[world(u,v) for u in (-width/2,width/2) for v in (front,front+depth)]
    footprint=[min(q[i] for q in corners) for i in (0,1)]+[max(q[i] for q in corners) for i in (0,1)]
    check(all(land[i]+setback<=footprint[i] and footprint[i+2]<=land[i+2]-setback for i in (0,1)),
          f'Lot {lot}: building exceeds the rectangular setback line.', 'BUILDING_SETBACK')
    for reserved in plan['lots']:
        check(not road_rect_overlap(footprint,reserved['bounds']),
              f"Lot {lot}: footprint occupies reserved lot {reserved['id']}.", 'BUILDING_SETBACK')

    def inside(xz):
        return all(land[i]-1e-9<=xz[i]<=land[i+2]+1e-9 for i in (0,1))

    def cut(a,b):
        return [a]+[i*.5 for i in range(math.ceil(a*2),math.floor(b*2)+1) if a<i*.5<b]+[b]

    elevations=[]
    for u in cut(-width/2,width/2):
        for v in cut(front,front+depth):
            for du,dv in ((0,0),(.000001,.000001)):
                xz=world(u+du,v+dv)
                check(road_hit(plan,*xz,corridors) is None,
                      f'Lot {lot}: footprint occupies road or shoulder at {xz}.','BUILDING_SETBACK')
            elevations.append(ground(u,v))
    layer=plan['settings']['thickness']
    road_y=ground(0,0)+layer
    floor=round(max(road_y,max(elevations)+.05),8)
    low=round(min(elevations)-.15,8)
    approach_width=1.5
    steps=math.ceil(front/.25)
    path=[]
    lanes=(-approach_width/2,-.5,0,.5,approach_width/2)
    paths=[[] for _ in lanes]
    for j in range(steps+1):
        ratio=j/steps;v=ratio*front
        for lane,u in zip(paths,lanes):
            x,z=world(u,v)
            y=(ground(u,0)+layer)*(1-ratio)+floor*ratio
            hit=road_hit(plan,x,z,corridors)
            check(inside((x,z)),f'Lot {lot}: entrance strip leaves the reserved lot at {(x,z)}.','BUILDING_ENTRY_BLOCKED')
            check(hit is None or (set(hit[2])=={p['edgeId']} and (hit[0]>0 or j==0)),
                  f'Lot {lot}: entrance crosses another paved edge or junction at {(x,z)}.', 'BUILDING_ENTRY_BLOCKED')
            check(y>=ground(u,v)-1e-7, f'Lot {lot}: H1 blocks entrance at {v:.2f} m.', 'BUILDING_ENTRY_BLOCKED')
            lane.append([x,y,z])
        path.append(paths[2][-1])
    slope=max(abs(q[1]-r[1])/(front/steps) for lane in paths for q,r in zip(lane,lane[1:]))
    check(slope<=.18+1e-8, f'Lot {lot}: entrance slope {slope:.3f} exceeds 0.18 m/m.', 'BUILDING_ENTRY_BLOCKED')

    parts=[]; modules=[]; prototypes={}; facades=[]; occupied=[]

    def world_point(point):
        x,z=world(point[0],point[2])
        return [x,point[1],z]

    def reference(kind,extent,collision,profile):
        contents={'version':1,'kind':kind,'extents':extent,'collision':collision,'profile':profile,
                  'uv':'box-corner-v1' if kind!='entry-ramp' else 'walkway-meter-v1',
                  'materialSlot':f'{template}-{kind}','lod':'LOD0'}
        sha=content_hash(contents)
        identity=f'{template}:v1:{kind}:{sha}'
        prototypes.setdefault(identity, {'id':identity,'sha256':sha,**contents})
        return identity

    def block(identity,kind,rectangles):
        proxies=[];local_boxes=[]
        for x0,y0,z0,x1,y1,z1 in rectangles:
            dimensions=[round(x1-x0,8),round(y1-y0,8),round(z1-z0,8)]
            if min(dimensions)<=1e-8:
                continue
            local=primitive('box',dimensions,0)
            origin=[(x0+x1)/2,(y0+y1)/2,(z0+z1)/2]
            local['positions']=[world_point(add(q,origin)) for q in local['positions']]
            local['normals']=[[right[0]*nx+inward[0]*nz,ny,right[1]*nx+inward[1]*nz] for nx,ny,nz in local['normals']]
            xs,zs=zip(*(world(u,v) for u in (x0,x1) for v in (z0,z1)))
            box=[min(xs),y0,min(zs),max(xs),y1,max(zs)]
            for previous, owner in occupied:
                check(not all(min(box[i+3],previous[i+3])-max(box[i],previous[i])>1e-8 for i in range(3)),
                      f'Lot {lot}: {identity} overlaps {owner}.','BUILDING_CLOSURE')
            occupied.append((box,identity))
            proxies.append(box)
            local_boxes.append([x0,y0,z0,x1,y1,z1])
            parts.append(local)
        check(proxies,f'Lot {lot}: empty module {identity}.','BUILDING_CLOSURE')
        origin=[min(bounds[k] for bounds in local_boxes) for k in range(3)]
        extent=[round(max(bounds[k+3] for bounds in local_boxes)-origin[k],8) for k in range(3)]
        profile=[[round(n-origin[k%3],8) for k,n in enumerate(bounds)] for bounds in local_boxes]
        prototype=reference(kind,extent,'aabb-v1',profile)
        modules.append({'id':f'{lot}:{identity}','prototypeId':prototype,'collision':proxies})

    front_end=front+depth
    xl,xr=-width/2,width/2
    block('foundation','foundation',[(xl,low,front,xr,floor,front_end)])
    cap=.18 if template=='warehouse' else .12
    ends={'front':('fl','fr'),'back':('bl','br'),'left':('fl','bl'),'right':('fr','br')}
    for story in range(p['floors']):
        y=floor+height*story
        top=y+height-cap
        for name,x,z in [('fl',xl,front),('fr',xr-corner,front),
                         ('bl',xl,front_end-corner),('br',xr-corner,front_end-corner)]:
            block(f'l{story}:corner:{name}','corner',[(x,y,z,x+corner,top,z+corner)])
        for side,pieces,offset in [
            ('front',front_left[::-1]+[(door,'door')]+front_right if story==0 else width_parts,xl+corner),
            ('back',width_parts,xl+corner),('left',depth_parts,front+corner),('right',depth_parts,front+corner),
        ]:
            position=offset
            ids=[]
            for ordinal,(span,kind) in enumerate(pieces):
                identity=f'l{story}:{side}:bay:{ordinal}'
                if kind=='bay':
                    lottery=element_random(p['sceneSeed'],node_id,p['seed'],f'{lot}:{identity}','opening')
                    a,b=rules['openingWeights']
                    kind='window' if span>=1 and draw64(lottery)*(a+b)>=a*2**64 else 'solid'
                intervals=[]
                end=position+span
                if kind=='door':
                    intervals.append((position,end,y+rules['doorHeight'],top))
                elif kind=='window':
                    jamb=min(rules['windowJamb'],span/4)
                    intervals.extend([(position,position+jamb,y,top),(end-jamb,end,y,top),
                                      (position+jamb,end-jamb,y,y+rules['windowSill']),
                                      (position+jamb,end-jamb,y+rules['windowHead'],top)])
                else:
                    intervals.append((position,end,y,top))
                boxes=[]
                for a,b,lo,hi in intervals:
                    if side in ('front','back'):
                        z=front if side=='front' else front_end-wall
                        boxes.append((a,lo,z,b,hi,z+wall))
                    else:
                        x=xl if side=='left' else xr-wall
                        boxes.append((x,lo,a,x+wall,hi,b))
                block(identity,kind,boxes)
                ids.append(f'{lot}:{identity}')
                position=end
            expected=(width if side in ('front','back') else depth)-2*corner
            closure=abs(position-offset-expected)
            check(closure<=.002,f'Lot {lot} story {story+1} {side}: remaining {closure:.3f} m.', 'BUILDING_CLOSURE')
            facades.append({'story':story,'side':side,'span':expected,'pieces':ids,'closureError':closure,
                            'ends':[f'{lot}:l{story}:corner:{key}' for key in ends[side]]})
        roof=story==p['floors']-1
        block(f'l{story}:cap','roof' if roof else 'floor',[(xl,top,front,xr,y+height,front_end)])

    # A separate walkable mesh ties the actual curb to the open doorway.
    route_positions=[point for row in zip(*paths) for point in row]
    route_faces=[]
    stride=len(lanes)
    for j in range(steps):
        for k in range(stride-1):
            a=j*stride+k
            b=a+stride
            route_faces.extend([[a,b+1,a+1],[a,b,b+1]])
    route_uv=[[lanes[i%stride]+approach_width/2,(i//stride)*front/steps] for face in route_faces for i in face]
    parts.append(recompute_normals(mesh(route_positions,route_faces,uvs=route_uv)))
    ramp=reference('entry-ramp',[approach_width,round(max(0,floor-min(lane[0][1] for lane in paths)),8),front],
                   'triangle-surface-v1',[round(lane[0][1]-floor,8) for lane in paths])
    modules.append({'id':f'{lot}:entry','prototypeId':ramp,'collision':[]})

    for point in path+[world_point([0,floor,front+.5]),world_point([0,floor,front+1])]:
        x,y,z=point
        # Floor/platform below the path is support, not a portal blocker.
        for item in modules:
            for a,b,c,d,e,f in item['collision']:
                clear_x=abs(right[0])*approach_width/2
                clear_z=abs(right[1])*approach_width/2
                check(not (a+1e-8<x+clear_x and x-clear_x<d-1e-8 and
                           c+1e-8<z+clear_z and z-clear_z<f-1e-8 and b<y+2.1 and e>y+.02),
                      f"Lot {lot}: {item['id']} blocks the entrance headroom.",'BUILDING_ENTRY_BLOCKED')
    rendered=join_pieces(parts)
    record={'lotId':lot,'fieldHash':grade['fieldHash'],'roadHash':content_hash(plan),'template':template,
            'templateVersion':1,'floors':p['floors'],'bounds':land,'footprint':footprint,'floorY':floor,'rules':rules,
            'entry':{'edgeId':p['edgeId'],'station':p['station'],'side':p['side'],'road':path[0],'door':path[-1],
                     'inward':list(inward),'clearWidth':approach_width,'clearHeight':rules['doorHeight'],
                     'maxSlope':slope,'path':path},'facades':facades,'modules':modules,
            'prototypes':list(prototypes.values()),'meshHash':content_hash(rendered)}
    return module_value('BuildingUnit',record=record,mesh=rendered)


def building_batch(units):
    records=[unit['record'] for unit in units]
    check(len({r['lotId'] for r in records})==len(records),'Building batch contains a duplicate lot ID.', 'BUILDING_SETBACK')
    check(len({(r['fieldHash'],r['roadHash']) for r in records})==1,'Building units use different H1 or road provenance.', 'FIELD_BINDING_MISMATCH')
    for i,record in enumerate(records):
        for other in records[:i]:
            check(not road_rect_overlap(record['bounds'],other['bounds']),
                  f"Lots {record['lotId']} and {other['lotId']} overlap.",'BUILDING_SETBACK')
    return {'geometry':join_pieces([unit['mesh'] for unit in units]),
            'layout':module_value('BuildingLayout',buildings=records)}


def surface_scatter(field, prototypes, p, node_id, road=None):
    if road:
        check(road['fieldHash']==content_hash(field), 'Road exclusion belongs to a different H1.', 'FIELD_BINDING_MISMATCH')
        corridors=road_corridors(road['plan'])
    prototypes = sorted(prototypes, key=lambda item: item['prototypeId'])
    check(len({item['prototypeId'] for item in prototypes}) == len(prototypes),
          'Prototype inputs repeat a prototypeId.')
    size, length = p['cellSize'], field['step']*(field['width']-1)
    x0, z0 = field['originXZ']
    cols = range(math.floor(x0/size), math.ceil((x0+length)/size))
    rows = range(math.floor(z0/size), math.ceil((z0+length)/size))
    check(2*len(cols)*len(rows) <= 8192, 'Candidate grid: increase cellSize to meet 8192-candidate budget.', 'BUDGET_EXCEEDED')
    candidates = []
    for row in rows:
        for col in cols:
            for slot in range(2):
                ident = f'surface:{col}:{row}:{slot}'
                def value(purpose):
                    return draw64(element_random(p['sceneSeed'], node_id, p['seed'], ident, purpose))
                x, z = ((cell + (value(axis) >> 11) / 2**53)*size for cell, axis in ((col,'x'),(row,'z')))
                if not (x0 <= x < x0+length and z0 <= z < z0+length):
                    continue
                if any(a <= x <= c and b <= z <= d for a,b,c,d in p['exclude']):
                    continue
                hit = query_height(field, x, z)
                if hit is None or hit['slope'] > p['maxSlope'] or not p['minHeight'] <= hit['height'] <= p['maxHeight']:
                    continue
                if road and road_hit(road['plan'], x, z, corridors) is not None:
                    continue
                candidates.append((value('rank'), ident, x, hit['height'], z))
    spacing = p['minDistance']
    grid, instances = {}, []
    for _, ident, x, y, z in sorted(candidates):
        if spacing:
            col, row = math.floor(x/spacing), math.floor(z/spacing)
            neighbors = (pair for i in range(col-1,col+2) for j in range(row-1,row+2)
                         for pair in grid.get((i,j), ()))
            if any((x-u)**2+(z-v)**2 < spacing**2 for u,v in neighbors):
                continue
            grid.setdefault((col,row), []).append((x,z))
        prototype = module_choice(prototypes, p['sceneSeed'], node_id, p['seed'], ident)
        instances.append({'stableId': ident, 'prototypeId': prototype['prototypeId'], 'prototypeHash': prototype['meshHash'],
                          'translation': [x,y,z], 'rotation': [0,0,0,1], 'scale': [1,1,1]})
        if len(instances) == p['count']:
            break
    check(len(instances) == p['count'], f"Only {len(instances)}/{p['count']} surface candidates met the saved rules.", 'INSUFFICIENT_PLACEMENT')
    return module_value('InstanceBatch', prototypes=prototypes, instances=sorted(instances,key=lambda item:item['stableId']))


def sample_modules(curve, spacing):
    controls = curve['points']
    successors = controls[1:] + (controls[:1] if curve['closed'] else [])
    starts, directions, corners = [], [], []
    length = 0.
    for start, end in zip(controls, successors):
        offset = sub(end['position'], start['position'])
        segment_length = math.hypot(*offset)
        tangent = mul(offset, 1 / segment_length)
        if directions and math.dist(directions[-1], tangent) > 1e-9:
            corners.append({'id': start['id'], 'distance': length})
        starts.append(length)
        directions.append(tangent)
        length += segment_length
    if curve['closed'] and math.dist(directions[-1], directions[0]) > 1e-9:
        corners.append({'id': controls[0]['id'], 'distance': 0})
    count = math.ceil(round(length / spacing, 10))
    check(length <= 10000 and 0 < count <= MODULE_LIMIT,
          f'curve {curve["curveId"]}: {count} slots or {length:.3f} m exceeds sampling budget.', 'BUDGET_EXCEEDED')
    slots = []
    for index in range(count):
        distance = index * spacing
        segment = bisect.bisect_right(starts, distance) - 1
        start, end = controls[segment], successors[segment]
        tangent = directions[segment]
        # Length-prefix the first ID so distinct control pairs cannot collide.
        segment_id = f'{len(start["id"])}:{start["id"]}:{end["id"]}'
        slots.append({'stableId': f'{curve["curveId"]}:slot:{index}', 'segmentId': segment_id,
                      'distance': distance, 'position': add(start['position'], mul(tangent, distance-starts[segment])),
                      'tangent': tangent})
    return module_value('ModuleSlots', curveId=curve['curveId'], spacing=spacing, length=length, slots=slots, corners=corners)


def rock_module(prototype_id, seed, roughness):
    # The same planar rings at each end define identical 50 mm interface bands.
    section = [(0,-.3), (.5,-.3), (1,-.3), (1,.3), (.75,.3), (.5,.3), (.25,.3), (0,.3)]
    stations = [0, .05, .17, .33, .57, .81, 1.04, 1.26, 1.49, 1.7, 1.87, 1.95, 2]
    positions = []
    for x in stations:
        locked = x <= .05 or x >= 1.95
        for y, z in section:
            displacement = roughness*noise([5*x, 5*y, 3*z], seed) if not locked and z > 0 and 0 < y < 1 else 0
            positions.append([x, y, round(z+displacement, 6)])
    width = len(section)
    triangles = []
    for row in range(len(stations)-1):
        for side in range(width):
            a, b = row*width + side, row*width + (side+1) % width
            triangles.extend([[a,b,b+width], [a,b+width,a+width]])
    for last in (False, True):
        center = len(positions)
        positions.append([2 if last else 0, .5, 0])
        offset = (len(stations)-1)*width if last else 0
        for side in range(width):
            a, b = offset+side, offset+(side+1) % width
            triangles.append([center,a,b] if last else [center,b,a])
    geometry = recompute_normals(mesh(positions, triangles), 'flat')
    return module_value('ModulePrototype', prototypeId=prototype_id, interface=ROCK_INTERFACE,
                        length=2, anchors=[[0,0,0],[2,0,0]], mesh=geometry, meshHash=content_hash(geometry))


def module_choice(prototypes, scene_seed, node_id, node_seed, slot_id):
    payload = element_random(scene_seed, node_id, node_seed, slot_id, 'prototype')
    limit = 2**64 - 2**64 % len(prototypes)
    for attempt in range(16):
        data = payload if attempt == 0 else payload + attempt.to_bytes(4, 'big')
        draw = draw64(data)
        if draw < limit:
            return prototypes[draw % len(prototypes)]
    check(False, 'Prototype selection exceeded retry budget.', 'BUDGET_EXCEEDED')


def module_array(slots, prototypes, parameters, node_id):
    if slots['corners']:
        corner = min(slots['corners'], key=lambda item: item['distance'])
        check(False, f"anchor {slots['curveId']}.{corner['id']} at {corner['distance']:.3f} m: straight rock modules require a corner adapter.", 'MODULE_CORNER_UNSUPPORTED')
    check(abs(slots['spacing']-2) <= 1e-9 and abs(slots['length']-2*len(slots['slots'])) <= 1e-6,
          f"curve {slots['curveId']}: {slots['length']:.6f} m cannot close with {len(slots['slots'])} two-meter modules.", 'MODULE_ALIGNMENT')
    prototypes = sorted(prototypes, key=lambda item: item['prototypeId'])
    by_id = {item['prototypeId']: item for item in prototypes}
    check(len(by_id) == len(prototypes), 'Prototype inputs repeat a prototypeId.', 'MODULE_ALIGNMENT')
    by_slot = {slot['stableId'] for slot in slots['slots']}
    overrides = {}
    for rule in parameters['overrides']:
        stable_id, prototype_id = rule['stableId'], rule['prototypeId']
        check(stable_id in by_slot, f'overrides: unknown slot {stable_id}.', 'MODULE_ALIGNMENT')
        check(prototype_id in by_id, f'overrides: {stable_id} has no prototype {prototype_id}.', 'MODULE_PROTOTYPE_MISSING')
        overrides[stable_id] = prototype_id
    instances = []
    for slot in slots['slots']:
        tangent, stable_id = slot['tangent'], slot['stableId']
        check(abs(tangent[1]) <= 1e-9, f'anchor {stable_id}: placement requires a horizontal baseline.', 'MODULE_ALIGNMENT')
        yaw = -.5*math.atan2(tangent[2], tangent[0])
        chosen = by_id[overrides[stable_id]] if stable_id in overrides else module_choice(
            prototypes, parameters['sceneSeed'], node_id, parameters['seed'], stable_id)
        instances.append({'stableId': stable_id, 'prototypeId': chosen['prototypeId'], 'prototypeHash': chosen['meshHash'],
                          'translation': slot['position'], 'rotation': [0, math.sin(yaw), 0, math.cos(yaw)], 'scale': [1,1,1]})
    return module_value('InstanceBatch', prototypes=prototypes, instances=instances)


def sweep_profile(p):
    half_width, half_height = p['width'] / 2, p['height'] / 2
    if p['shape'] == 'rectangle':
        xy = [(half_width, half_height), (-half_width, half_height),
              (-half_width, -half_height), (half_width, -half_height)]
    else:
        xy = [(half_width * math.cos(math.tau * i / p['segments']),
               half_height * math.sin(math.tau * i / p['segments'])) for i in range(p['segments'])]
    return module_value('Curve', curveId='sweep-profile', closed=True,
                        points=[{'id': f'corner-{i}', 'position': [x, y, 0]} for i, (x, y) in enumerate(xy)])


def orient2(a, b, c):
    return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])


def polygon_section(curve):
    check(curve['closed'], 'profile: connect a closed section.', 'SWEEP_PROFILE')
    points = [point['position'] for point in curve['points']]
    check(all(abs(z) <= 1e-8 for _, _, z in points),
          'profile: all points must lie in local XY (Z=0).', 'SWEEP_PROFILE')
    section = [(x, y) for x, y, _ in points]
    edges = list(zip(section, section[1:] + section[:1]))
    for i, (a, b) in enumerate(edges):
        prev = section[i-1]
        check(abs(orient2(prev, a, b)) > 1e-10,
              f'profile: collinear or reversed corner {curve["points"][i]["id"]}.', 'SWEEP_PROFILE')
        for j, (c, d) in enumerate(edges):
            if not i + 2 <= j < len(edges) - (i == 0):
                continue
            if any(max(min(a[k], b[k]), min(c[k], d[k])) >
                   min(max(a[k], b[k]), max(c[k], d[k])) + 1e-9 for k in (0, 1)):
                continue
            separate = any(x > 1e-10 and y > 1e-10 or x < -1e-10 and y < -1e-10
                           for x, y in ((orient2(a,b,c), orient2(a,b,d)), (orient2(c,d,a), orient2(c,d,b))))
            check(separate, f'profile: section edges {i} and {j} intersect.', 'SWEEP_PROFILE')
    area = sum(orient2((0, 0), a, b) for a, b in edges)
    check(abs(area) > 1e-10, 'profile: closed section has no area.', 'SWEEP_PROFILE')
    if area < 0:
        section[1:] = reversed(section[1:])
    return section


def section_caps(outer, inner):
    n = len(outer)
    if inner:
        # Matching radial contours keep the rim fully editable as two curves.
        return [face for i in range(n) for j in ((i+1) % n,)
                for face in ((i, j, j+n), (i, j+n, i+n))]
    if all(orient2(outer[i-1], outer[i], outer[(i+1) % n]) > 0 for i in range(n)):
        return [(0, i, i+1) for i in range(1, n-1)]
    order, faces = list(range(n)), []
    while len(order) > 3:
        for i, b in enumerate(order):
            a, c = order[i-1], order[(i+1) % len(order)]
            A, B, C = outer[a], outer[b], outer[c]
            if orient2(A,B,C) <= 1e-10:
                continue
            if any(min(orient2(A,B,outer[k]), orient2(B,C,outer[k]), orient2(C,A,outer[k])) >= -1e-10
                   for k in order if k not in (a,b,c)):
                continue
            faces.append((a,b,c))
            del order[i]
            break
        else:
            check(False, 'profile: could not triangulate the cap.', 'SWEEP_PROFILE')
    return faces + [tuple(order)]


def transported_axis(across, a, b, anchor):
    cosine = max(-1., min(1., dot(a, b)))
    miter = math.sqrt((1 + cosine) / 2)
    check(miter >= .25, f'path: corner {anchor} turns too sharply.', 'SWEEP_CORNER')
    axis = cross(a, b)
    turn = cross(axis, across)
    outgoing = unit(add(add(across, turn), mul(cross(axis, turn), 1 / (1 + cosine))))
    return outgoing, unit(add(a, b)), miter


def triangle_contacts(a, b):
    # SAT includes in-plane edge normals for coplanar triangles.
    ea = [sub(a[(i+1)%3], a[i]) for i in range(3)]
    eb = [sub(b[(i+1)%3], b[i]) for i in range(3)]
    na, nb = cross(ea[0], ea[1]), cross(eb[0], eb[1])
    axes = [na, nb] + [cross(u, v) for u in ea for v in eb]
    axes += [cross(n, e) for n in (na, nb) for e in ea + eb]
    origin = a[0]
    a, b = [sub(p, origin) for p in a], [sub(p, origin) for p in b]
    for axis in axes:
        norm = math.sqrt(dot(axis, axis))
        if norm <= 1e-25:
            continue
        pa = [dot(axis, p) for p in a]
        pb = [dot(axis, p) for p in b]
        if max(min(pa), min(pb)) > min(max(pa), max(pb)) + norm * 1e-8:
            return False
    return True


def check_sweep_crossings(positions, triangles, spans):
    faces = [[positions[i] for i in tri] for tri in triangles]
    bounds = [(list(map(min, zip(*face))), list(map(max, zip(*face)))) for face in faces]
    axis = max(range(3), key=lambda k: max(hi[k] for _, hi in bounds) - min(lo[k] for lo, _ in bounds))
    active = []
    tested = 0
    for i in sorted(range(len(faces)), key=lambda j: bounds[j][0][axis]):
        lo, hi = bounds[i]
        active = [j for j in active if bounds[j][1][axis] >= lo[axis] - 1e-8]
        for j in active:
            lb, hb = bounds[j]
            if any(max(lo[k], lb[k]) > min(hi[k], hb[k]) + 1e-8 for k in (0,1,2)):
                continue
            if any(v in triangles[j] for v in triangles[i]):
                continue
            tested += 1
            check(tested <= 250000, 'path: self-intersection candidate budget exceeded.', 'BUDGET_EXCEEDED')
            check(not triangle_contacts(faces[i], faces[j]),
                  f'path: sweep surfaces intersect at {spans[i]} and {spans[j]}.', 'SWEEP_INTERSECTION')
        active.append(i)


def sweep_mesh(path, profile, p, hole=None):
    outer = polygon_section(profile)
    inner = polygon_section(hole) if hole else []
    if inner:
        # The inner vertices share the outer seam and sample directions. A
        # uniform positive scale guarantees a nested loop even for concave rims.
        r = dot(outer[0], inner[0]) / max(dot(outer[0], outer[0]), 1e-30)
        check(len(inner) == len(outer) and 0 < r < 1 and
              all(math.dist(b, mul(a,r)) <= 1e-8 * max(1, math.hypot(*a)) for a,b in zip(outer,inner)) and
              all(orient2(a,b,(0,0)) > 1e-10 for a,b in zip(outer, outer[1:]+outer[:1])),
              'inner: connect a smaller concentric profile of the same shape and samples; the origin must see every edge.',
              'SWEEP_PROFILE')
    section = outer + inner
    anchors = path['points']
    centers = [point['position'] for point in anchors]
    closed = path['closed']
    vectors = [sub(b, a) for a, b in zip(centers, centers[1:] + (centers[:1] if closed else []))]
    tangents = [unit(v) for v in vectors]
    lengths = [math.sqrt(dot(v, v)) for v in vectors]
    along_path = [0.]
    for length in lengths:
        along_path.append(along_path[-1] + length)
    initial = tangents[-1 if closed else 0]
    up = [0,1,0] if abs(initial[1]) < .95 else [1,0,0]
    across = unit(cross(up, initial))
    start_axis = across
    frames = []
    for i in range(len(centers)):
        incoming = tangents[i-1 if closed else max(0,i-1)]
        if closed or 0 < i < len(centers)-1:
            outgoing = tangents[i]
            next_across, plane, miter = transported_axis(across, incoming, outgoing, anchors[i]['id'])
        else:
            next_across, plane, miter = across, incoming, 1.
        frames.append((incoming, across, plane, miter))
        across = next_across
    # Spread any accumulated roll over the closed loop, reusing its first ring.
    roll = math.atan2(dot(initial,cross(across,start_axis)), dot(across,start_axis)) if closed else 0.
    rings = []
    for i, (incoming, across, plane, miter) in enumerate(frames):
        if abs(roll) > 1e-12:
            angle = roll * along_path[i] / along_path[-1]
            across = add(mul(across, math.cos(angle)), mul(cross(incoming, across), math.sin(angle)))
        vertical = cross(incoming, across)
        offsets = [add(mul(across,x),mul(vertical,y)) for x,y in section]
        rings.append([sub(v, mul(incoming, dot(plane,v)/miter)) for v in offsets] if miter != 1. else offsets)
    for i, (tangent, length) in enumerate(zip(tangents, lengths)):
        j = (i+1) % len(rings)
        spare = length + min(dot(v,tangent) for v in rings[j]) - max(dot(v,tangent) for v in rings[i])
        check(spare > 1e-6,
              f'path: sections overlap on {anchors[i]["id"]} → {anchors[j]["id"]}; narrow the profile or lengthen the span.',
              'SWEEP_CORNER')

    n, width = len(outer), len(section)
    positions = [add(center, offset) for center, ring in zip(centers, rings) for offset in ring]
    triangles, uvs, spans = [], [], []
    for loop, contour in enumerate([outer, inner] if inner else [outer]):
        perimeter = [0.]
        for a, b in zip(contour, contour[1:] + contour[:1]):
            perimeter.append(perimeter[-1] + math.dist(a,b))
        # Keep v1 UV bounds for a single solid contour.
        vmin, height = ((.34,.29) if loop == 0 else (.66,.32)) if inner else (.34,.64)
        for i in range(len(lengths)):
            k = (i+1) % len(rings)
            v0, v1 = (vmin + height * s / along_path[-1] for s in along_path[i:i+2])
            label = f'{anchors[i]["id"]} → {anchors[k]["id"]}'
            for j in range(n):
                j1 = (j+1) % n
                start = i*width + loop*n
                end = k*width + loop*n
                indices = [start+j, start+j1, end+j1, end+j]
                u0, u1 = (.02 + .96 * s / perimeter[-1] for s in perimeter[j:j+2])
                if loop:
                    u0, u1 = 1-u0, 1-u1
                corners = [[u0,v0],[u1,v0],[u1,v1],[u0,v1]]
                for face in ((0,1,2),(0,2,3)) if loop == 0 else ((0,2,1),(0,3,2)):
                    triangles.append([indices[k] for k in face])
                    uvs.extend(corners[k] for k in face)
                    spans.append(label)

    normals = recompute_normals(mesh(positions, triangles), p['shade'])['normals']
    if p['capEnds'] and not closed:
        xs, ys = zip(*outer)
        center_x, center_y = (min(xs)+max(xs))/2, (min(ys)+max(ys))/2
        scale = .26 / max(max(xs)-min(xs), max(ys)-min(ys))
        caps = section_caps(outer, inner)
        for end in (0, 1):
            center_u, flip = (.25,-1) if end == 0 else (.75,1)
            normal = mul(tangents[0 if end == 0 else -1], flip)
            cap_uv = [[center_u+flip*(x-center_x)*scale, .16+(y-center_y)*scale] for x,y in section]
            base = 0 if end == 0 else len(positions)-width
            for a,b,c in caps:
                face = (a,c,b) if end == 0 else (a,b,c)
                triangles.append([base+k for k in face])
                normals.extend([normal]*3)
                uvs.extend(cap_uv[k] for k in face)
                spans.append(f'end {anchors[-1 if end else 0]["id"]}')
    value = validate_geometry(mesh(positions, triangles, normals, uvs))
    check_sweep_crossings(positions, triangles, spans)
    return value


def extrude_profile(profile, p):
    path = {'closed': False, 'points': [
        {'id': 'base', 'position': [0,0,0]},
        {'id': 'tip', 'position': [0,0,p['distance']]},
    ]}
    return sweep_mesh(path, profile, p)


def revolve_curve(curve, p):
    samples = [point['position'] for point in curve['points']]
    check(not curve['closed'] and all(radius >= 0 and abs(z) <= 1e-8 for radius, _, z in samples),
          'profile: use an open XY meridian, with X as a nonnegative radius.', 'REVOLVE_PROFILE')
    if samples[0][1] > samples[-1][1]:
        samples.reverse()
    check(all(b[1]-a[1] >= 1e-6 for a,b in zip(samples,samples[1:])),
          'profile: successive heights must increase; reverse the entire curve if needed.', 'REVOLVE_PROFILE')
    check(any(r >= 1e-6 for r,_,_ in samples) and all(r >= 1e-6 for r,_,_ in samples[1:-1]) and
          all(r == 0 or r >= 1e-6 for r,_,_ in samples),
          'profile: only end points may touch the Y axis; use finite positive radii elsewhere.', 'REVOLVE_PROFILE')
    count = p['segments']
    positions, rings, triangles, uvs = [], [], [], []
    for r, y, _ in samples:
        rings.append(list(range(len(positions), len(positions)+(count if r else 1))))
        if not r:
            positions.append([0,y,0])
        else:
            positions.extend([r*math.cos(math.tau*j/count), y, r*math.sin(math.tau*j/count)] for j in range(count))
    perimeter = [0.]
    for a,b in zip(samples,samples[1:]):
        perimeter.append(perimeter[-1]+math.dist(a,b))
    for i, (a,b) in enumerate(zip(rings,rings[1:])):
        va,vb = (.34 + .64*t/perimeter[-1] for t in perimeter[i:i+2])
        for j in range(count):
            k = (j+1)%count
            ua,ub = (.98-.96*t/count for t in (j,j+1))
            ids = [a[j%len(a)],b[j%len(b)],b[k%len(b)],a[k%len(a)]]
            uv = [[ua,va],[ua,vb],[ub,vb],[ub,va]]
            for face in ((0,1,2),(0,2,3)):
                tri=[ids[k] for k in face]
                if len(set(tri)) == 3:
                    triangles.append(tri)
                    uvs.extend(uv[k] for k in face)
    normals = recompute_normals(mesh(positions,triangles),p['shade'])['normals']
    if p['capEnds']:
        for end, ring in enumerate((rings[0],rings[-1])):
            if len(ring) == 1:
                continue
            r,y,_ = samples[-1 if end else 0]
            center = len(positions)
            positions.append([0,y,0])
            center_u = .75 if end else .25
            flip = 1 if end else -1
            # Keep both cap islands apart from the circumferential side strip.
            cap_uv = [[center_u+.13*x/r, .16-.13*flip*z/r] for x,_,z in (positions[i] for i in ring)]
            for j in range(count):
                k = (j+1)%count
                a,b = (k,j) if end else (j,k)
                triangles.append([center,ring[a],ring[b]])
                uvs.extend(([center_u,.16],cap_uv[a],cap_uv[b]))
                normals.extend([[0,flip,0]]*3)
    return validate_geometry(mesh(positions,triangles,normals,uvs))


def fuse_mesh(value, distance):
    check(value['type'] == 'Mesh', 'geometry: fuse requires a Mesh.', 'PORT_TYPE_MISMATCH')
    buckets, indices, positions = {}, [], []
    radius_squared = distance**2
    offsets = [(i,j,k) for i in (-1,0,1) for j in (-1,0,1) for k in (-1,0,1)]
    for vertex in value['positions']:
        cell = tuple(math.floor(x/distance) for x in vertex)
        nearby = (index for offset in offsets for index in buckets.get(tuple(a+b for a,b in zip(cell,offset)), ()))
        best = None
        for index in nearby:
            d = sub(positions[index],vertex)
            d2 = dot(d,d)
            if d2 <= radius_squared and (best is None or (d2,index) < best):
                best = (d2,index)
        if best is None:
            index = len(positions)
            buckets.setdefault(cell,[]).append(index)
            positions.append(vertex)
        else:
            _,index = best
        indices.append(index)
    triangles, normals, uvs = [], [], []
    for i, face in enumerate(value['triangles']):
        tri = [indices[k] for k in face]
        if len(set(tri)) < 3:
            continue
        a,b,c = [positions[k] for k in tri]
        n = cross(sub(b,a),sub(c,a))
        A,B,C = [value['positions'][k] for k in face]
        check(dot(n,n) > 1e-30 and dot(n,cross(sub(B,A),sub(C,A))) > 0,
              f'geometry: face {i} became collinear or inverted; reduce the weld distance.', 'FUSE_FACE')
        triangles.append(tri)
        normals.extend(value['normals'][i*3:i*3+3])
        uvs.extend(value['uvs'][i*3:i*3+3])
    check(not value['triangles'] or triangles, 'geometry: all faces collapsed; reduce the weld distance.', 'FUSE_FACE')
    return validate_geometry(mesh(positions,triangles,normals,uvs))


def mirror_mesh(value, p):
    check(value['type'] == 'Mesh', 'geometry: mirror requires a Mesh.', 'PORT_TYPE_MISMATCH')
    direction = 'xyz'.index(p['axis'])
    shift, scale = [0,0,0], [1,1,1]
    shift[direction] = 2*p['offset']
    scale[direction] = -1
    reflected = transform(value,shift,[0,0,0],scale)
    return join(value,reflected) if p['keepOriginal'] else reflected




def linear_distribution(prototype, axis, count, span, rise=0):
    check(prototype['type'] == 'Mesh', 'Linear distribution requires a mesh input.', 'PORT_TYPE_MISMATCH')
    direction = 'xyz'.index(axis)
    gap = span / (count + 1)
    lift = rise / (count + 1)
    instances = []
    for index in range(count):
        shift = [0., (index + 1) * lift, 0.]
        shift[direction] = (index + 1) * gap
        instances.append({'id': f'copy:{index}', 'translation': shift,
                          'rotation': [0, 0, 0, 1], 'scale': [1, 1, 1]})
    return realize({'contractVersion': 1, 'type': 'InstanceSet', 'prototype': prototype, 'instances': instances})

MODULE_OPERATIONS = {'polyline', 'sweep_profile', 'sweep', 'extrude', 'revolve', 'fuse', 'mirror', 'linear_distribution',
                     'sample_modules', 'rock_module', 'module_array', 'heightfield', 'surface_scatter',
                     'road_plan','road_grade','road_surface','building_lot','building_batch'}


def evaluate_module(operation, parameters, inputs, node_id, descriptor):
    descriptor = descriptor or find_descriptor(load_registry(), 'refmuse.pcg.' + operation)
    parameters = validate_parameters(descriptor, parameters)
    ports = {port['name']: port for port in descriptor['inputs']}
    exact(inputs, [name for name, port in ports.items() if port['required']], ports)
    for name, value in inputs.items():
        validate_engine_value(value, ports[name]['type'])
    if operation == 'linear_distribution':
        return {'geometry': linear_distribution(inputs['geometry'], parameters['axis'],
                                                parameters['count'], parameters['span'],
                                                parameters.get('rise', 0))}
    if operation == 'heightfield':
        field = heightfield(inputs)
        out = {'field': field}
        if parameters['queries']:
            hits = [{'xz': [x,z], **(query_height(field,x,z) or {'height':None,'slope':None,'tile':None})}
                    for x,z in parameters['queries']]
            out['queries'] = module_value('SurfaceQueries', sourceHash=field['sourceHash'], queries=hits)
        if parameters['emitMesh']:
            by_tile = {(int(value['positions'][0][0]/32),int(value['positions'][0][2]/32)): value for value in inputs.values()}
            a,b,c,d = [by_tile[(tile['tileX'],tile['tileZ'])] for tile in field['tiles']]
            out['geometry'] = join(join(a,b),join(c,d))
        return out
    if operation == 'surface_scatter':
        prototypes = [inputs[name] for name in ('a','b','c') if name in inputs]
        return {'batch': surface_scatter(inputs['field'],prototypes,parameters,node_id,inputs.get('road'))}
    if operation == 'road_plan':
        return {'plan':road_plan(inputs['field'],parameters,node_id)}
    if operation == 'road_grade':
        return road_grade(inputs['field'],inputs['plan'])
    if operation == 'road_surface':
        return road_mesh(inputs['field'],inputs['grade'],parameters['includeGround'])
    if operation == 'building_lot':
        return {'unit':building_lot(inputs['field'],inputs['grade'],parameters,node_id)}
    if operation == 'building_batch':
        return building_batch([inputs[name] for name in ('a','b','c','d') if name in inputs])
    if operation == 'polyline':
        return {'curve': module_value('Curve', **parameters)}
    if operation == 'sweep_profile':
        return {'profile': sweep_profile(parameters)}
    if operation == 'sweep':
        return {'geometry': sweep_mesh(inputs['path'], inputs['profile'], parameters, inputs.get('inner'))}
    if operation == 'extrude':
        return {'geometry': extrude_profile(inputs['profile'], parameters)}
    if operation == 'revolve':
        return {'geometry': revolve_curve(inputs['profile'], parameters)}
    if operation == 'fuse':
        return {'geometry': fuse_mesh(inputs['geometry'], parameters['distance'])}
    if operation == 'mirror':
        return {'geometry': mirror_mesh(inputs['geometry'], parameters)}
    if operation == 'sample_modules':
        return {'slots': sample_modules(inputs['curve'], parameters['spacing'])}
    if operation == 'rock_module':
        return {'prototype': rock_module(parameters['prototypeId'], parameters['seed'], parameters['roughness'])}
    prototypes = [value for name, value in inputs.items() if name != 'slots']
    return {'batch': module_array(inputs['slots'], prototypes, parameters, node_id)}


def subdivide(value,levels):
    check(value['type'] == 'Mesh', 'Subdivision requires Mesh.')
    # Shared edge midpoint allocation preserves indexed connectivity.
    budget(vertices=len(value['positions'])+len(value['triangles'])*(4**levels-1), triangles=len(value['triangles'])*4**levels)
    result=copy.deepcopy(value)
    for _ in range(levels):
        positions=list(result['positions']); triangles=[]; normals=[]; uvs=[]; edges={}
        def midpoint(a,b):
            key=tuple(sorted((a,b)))
            if key not in edges:
                edges[key]=len(positions);positions.append(mul(add(positions[a],positions[b]),.5))
            return edges[key]
        for face,(a,b,c) in enumerate(result['triangles']):
            ab,bc,ca=midpoint(a,b),midpoint(b,c),midpoint(c,a)
            triangles.extend([[a,ab,ca],[ab,b,bc],[ca,bc,c],[ab,bc,ca]])
            for name,target in (('normals',normals),('uvs',uvs)):
                if result[name]:
                    va,vb,vc=result[name][face*3:face*3+3]
                    vab,vbc,vca=mul(add(va,vb),.5),mul(add(vb,vc),.5),mul(add(vc,va),.5)
                    items=[va,vab,vca,vab,vb,vbc,vca,vbc,vc,vab,vbc,vca]
                    target.extend([unit(v) for v in items] if name == 'normals' else items)
        result=mesh(positions,triangles,normals,uvs)
    return result

def quaternion(euler):
    x,y,z=[v/2 for v in euler];cx,cy,cz=math.cos(x),math.cos(y),math.cos(z);sx,sy,sz=math.sin(x),math.sin(y),math.sin(z)
    return [sx*cy*cz-cx*sy*sz,cx*sy*cz+sx*cy*sz,cx*cy*sz-sx*sy*cz,cx*cy*cz+sx*sy*sz]

def qmul(a,b):
    x,y,z,w=a; X,Y,Z,W=b
    return [w*X+x*W+y*Z-z*Y,w*Y-x*Z+y*W+z*X,w*Z+x*Y-y*X+z*W,w*W-x*X-y*Y-z*Z]

def rotate(p,q):
    qv=q[:3];t=mul(cross(qv,p),2)
    return add(p,add(mul(t,q[3]),cross(qv,t)))

def transform_point(p,translation,rotation,scale): return add(translation,rotate([x*s for x,s in zip(p,scale)],rotation))

def transform(value,translation,euler,scale):
    q=quaternion(euler)
    if value['type'] == 'InstanceSet':
        # A nonuniform parent scale plus child rotation creates shear, outside TRS.
        check(scale[0] == scale[1] == scale[2], 'Instance parent transform requires uniform scale; realize explicitly for nonuniform geometry transform.')
        result=copy.deepcopy(value)
        for item in result['instances']:
            item['translation']=transform_point(item['translation'],translation,q,scale)
            item['rotation']=qmul(q,item['rotation']);item['scale']=[x*s for x,s in zip(item['scale'],scale)]
        return result
    result=copy.deepcopy(value)
    result['positions']=[transform_point(p,translation,q,scale) for p in value['positions']]
    if value['type'] == 'Mesh':
        result['normals']=[unit(rotate([x/s for x,s in zip(n,scale)],q)) for n in value['normals']]
        if scale[0]*scale[1]*scale[2] < 0:
            result['triangles']=[[a,c,b] for a,b,c in value['triangles']]
            for name in ('normals','uvs'):
                if result[name]: result[name]=[result[name][i+j] for i in range(0,len(result[name]),3) for j in (0,2,1)]
    return result

def join(a,b):
    check(a['type'] == b['type'] and a['type'] in ('Mesh','PointSet'), 'Join requires two Mesh values or two PointSets.')
    if a['type'] == 'PointSet':
        budget(points=len(a['positions'])+len(b['positions']))
        return {'contractVersion':1,'type':'PointSet','positions':copy.deepcopy(a['positions']+b['positions'])}
    budget(vertices=len(a['positions'])+len(b['positions']), triangles=len(a['triangles'])+len(b['triangles']))
    offset=len(a['positions'])
    aa,bb=a,b
    if bool(a['normals']) != bool(b['normals']): aa,bb=recompute_normals(a),recompute_normals(b)
    check(bool(a['uvs']) == bool(b['uvs']), 'Join cannot silently drop a Corner UV set.')
    return mesh(copy.deepcopy(a['positions']+b['positions']),copy.deepcopy(a['triangles'])+[[i+offset for i in t] for t in b['triangles']],copy.deepcopy(aa['normals']+bb['normals']),copy.deepcopy(a['uvs']+b['uvs']))

def scatter(value,count,seed,min_distance=0,max_slope=90,min_height=-1e6,max_height=1e6):
    check(value['type'] == 'Mesh' and bool(value['triangles']), 'Scatter requires triangle Mesh.')
    budget(points=count)
    check(min_height <= max_height,'Scatter minimum height exceeds maximum.')
    rng=random.Random(seed);cumulative=[];eligible=[];total=0.
    threshold=math.cos(math.radians(max_slope))
    for tri in value['triangles']:
        a,b,c=[value['positions'][i] for i in tri]
        n=cross(sub(b,a),sub(c,a));length=math.sqrt(dot(n,n))
        if n[1]/length+1e-12 < threshold or max(a[1],b[1],c[1]) < min_height or min(a[1],b[1],c[1]) > max_height: continue
        total+=length/2;cumulative.append(total);eligible.append(tri)
    check(bool(eligible) or count==0,'No surface satisfies placement constraints.','INSUFFICIENT_PLACEMENT')
    positions=[];grid={};attempts=max(1000,count*100)
    for _ in range(attempts):
        if len(positions)==count: break
        tri=eligible[min(bisect.bisect_right(cumulative,rng.random()*total),len(cumulative)-1)]
        a,b,c=[value['positions'][i] for i in tri];r=math.sqrt(rng.random());u=rng.random()
        p=add(mul(a,1-r),add(mul(b,r*(1-u)),mul(c,r*u)))
        if not min_height <= p[1] <= max_height: continue
        if min_distance:
            cell=tuple(math.floor(x/min_distance) for x in p);blocked=False
            for z in (-1,0,1):
                for y in (-1,0,1):
                    for x in (-1,0,1):
                        for q in grid.get((cell[0]+x,cell[1]+y,cell[2]+z),()):
                            if dot(sub(p,q),sub(p,q)) < min_distance*min_distance: blocked=True;break
                        if blocked: break
                    if blocked: break
                if blocked: break
            if blocked: continue
            grid.setdefault(cell,[]).append(p)
        positions.append(p)
    check(len(positions)==count,'Requested placement count cannot be satisfied within the deterministic attempt budget.','INSUFFICIENT_PLACEMENT')
    return {'contractVersion':1,'type':'PointSet','positions':positions}

def realize(value):
    check(value['type'] == 'InstanceSet', 'Realization requires InstanceSet.')
    prototype=value['prototype'];items=value['instances']
    budget(vertices=len(prototype['positions'])*len(items),triangles=len(prototype['triangles'])*len(items))
    result=mesh([],[])
    for item in items:
        current=copy.deepcopy(prototype)
        current['positions']=[transform_point(p,item['translation'],item['rotation'],item['scale']) for p in prototype['positions']]
        current['normals']=[unit(rotate([x/s for x,s in zip(n,item['scale'])],item['rotation'])) for n in prototype['normals']]
        if math.prod(item['scale']) < 0:
            current['triangles']=[[a,c,b] for a,b,c in prototype['triangles']]
            for name in ('normals','uvs'):
                if current[name]: current[name]=[current[name][i+j] for i in range(0,len(current[name]),3) for j in (0,2,1)]
        offset=len(result['positions'])
        result['positions'].extend(current['positions'])
        result['triangles'].extend([[i+offset for i in tri] for tri in current['triangles']])
        result['normals'].extend(current['normals']);result['uvs'].extend(current['uvs'])
    return result

def summarize(value):
    validate_geometry(value)
    if value['type'] == 'InstanceSet':
        prototype=value['prototype'];p=prototype['positions']
        if p:
            low=[min(x[i] for x in p) for i in range(3)];high=[max(x[i] for x in p) for i in range(3)]
            corners=[[x,y,z] for x in (low[0],high[0]) for y in (low[1],high[1]) for z in (low[2],high[2])]
            positions=[transform_point(p,item['translation'],item['rotation'],item['scale']) for item in value['instances'] for p in corners]
        else: positions=[]
        source=value['instances']
    else: positions=value['positions'];source=positions
    bounds={'min':[min(p[i] for p in positions) if positions else 0 for i in range(3)],'max':[max(p[i] for p in positions) if positions else 0 for i in range(3)]}
    size=len(source);sample_count=min(64,size)
    indices=[i*(size-1)//(sample_count-1) for i in range(sample_count)] if sample_count>1 else [0] if size else []
    return {'contractVersion':1,'type':'DiagnosticReport','geometryType':value['type'],'binding':binding(value),'counts':counts(value),'bounds':bounds,'boundsKind':'conservative' if value['type']=='InstanceSet' else 'exact','coordinates':{'unit':'meter','up':'Y','handedness':'right'},'attributes':{'normalDomain':'Corner' if value['type']=='Mesh' and value['normals'] else None,'uvDomain':'Corner' if value['type']=='Mesh' and value['uvs'] else None},'samples':copy.deepcopy([source[i] for i in indices])}

# Closed parameter table doubles as the evaluator's normalization contract.
# Spec values: default plus scalar/enum/vector discriminator and numeric bounds.
V=lambda default: (default,'vector',None,None)
N=lambda default,low,high: (default,'number',low,high)
I=lambda default,low,high: (default,'integer',low,high)
E=lambda default,choices: (default,choices,None,None)
TRS={'translation':V([0,0,0]),'rotation':V([0,0,0]),'scale':V([1,1,1])}
SCATTER={'count':I(100,0,10000),'seed':I(0,0,2147483647),'minDistance':N(0,0,1e6),'maxSlope':N(90,0,90),'minHeight':N(-1e6,-1e6,1e6),'maxHeight':N(1e6,-1e6,1e6)}
TERRAIN={'tileX':I(0,-16,16),'tileZ':I(0,-16,16),'elevation':N(0,-512,512),
         'slopeX':N(0,-1,1),'slopeZ':N(0,-1,1),'amplitude':N(3,0,16),
         'wavelength':N(32,2,256),'seed':I(0,0,2147483647)}
SPECS={
 'primitive':{'kind':E('box',('box','sphere','cylinder','plane')),'size':V([1,1,1]),'subdivisions':I(0,0,6)},
 'terrain_tile':TERRAIN,
 'transform':TRS,'join_geometry':{},'subdivide':{'levels':I(1,0,6)},
 'attribute_read':{'name':E('position',('position','normal'))},
 'noise_field':{'seed':I(0,0,2147483647),'amplitude':N(.1,0,1000),'frequency':N(1,.0001,1000),'output':E('vector3',('scalar','vector3'))},
 'field_math':{'operation':E('multiply',('add','multiply','component_x','component_y','component_z','length','normalize')),'value':N(1,-1000,1000)},
 'compare':{'operation':E('greater',('greater','less','equal')),'value':N(0,-1e12,1e12)},
 'selection':{'domain':E('Point',('Point','Face','Corner','Instance','Detail')),'mode':E('all',('all','none','every_n','and','or','not')),'every':I(2,1,10000)},
 'set_position':{},'recompute_normals':{'mode':E('smooth',('flat','smooth'))},
 'sample_texture':{'interpolation':E('bilinear',('nearest','bilinear')),'mapping':E('uv',('uv','xy','xz','yz')),'channel':E('rgb',('rgb','r','g','b')),'color':V([.5,.5,.5])},
 'scatter_points':SCATTER,
 'instance_on_points':{'scale':V([1,1,1])},'instance_transform':TRS,'realize_instances':{},'inspect_geometry':{},'publish_geometry':{},
 'shape':{'kind':E('box',('box','sphere','cylinder','plane')),'size':V([1,1,1]),'subdivisions':I(0,0,6)},
 'rock':{'seed':I(0,0,2147483647),'subdivisions':I(2,0,6),'size':V([1,1,1]),'roughness':N(.2,0,.4)},
 'scatter':dict(SCATTER,scale=V([1,1,1])),'compose':{}}
PORTS={
 'primitive':((),()),'terrain_tile':((),()),'transform':(('geometry',),()),'join_geometry':(('a','b'),()),'subdivide':(('geometry',),()),'attribute_read':(('geometry',),()),
 'noise_field':(('geometry',),('position',)),'field_math':(('a',),('b',)),'compare':(('field',),()),'selection':(('geometry',),('a','b')),'set_position':(('geometry','offset'),('selection',)),
 'recompute_normals':(('geometry',),()),'sample_texture':(('geometry',),('image',)),'scatter_points':(('geometry',),()),'instance_on_points':(('points','prototype'),()),
 'instance_transform':(('instances',),()),'realize_instances':(('instances',),()),'inspect_geometry':(('geometry',),()),'publish_geometry':(('geometry',),()),
 'shape':((),()),'rock':((),()),'scatter':(('geometry','prototype'),()),'compose':(('a','b'),())}

def parameters(operation, supplied):
    exact(supplied, (), SPECS[operation])
    result={}
    for key,(default,kind,low,high) in SPECS[operation].items():
        value=supplied.get(key,copy.deepcopy(default))
        if kind == 'vector': vector(value)
        elif kind == 'number': number(value,low,high)
        elif kind == 'integer': check(type(value) is int and low <= value <= high, 'Integer parameter exceeds bounds.')
        else: check(type(value) is str and value in kind, 'Unknown enum parameter.')
        if key == 'scale': check(all(abs(x) >= 1e-8 for x in value), 'Scale cannot be zero.')
        result[key]=value
    return result

def evaluate(operation, supplied, inputs, *, node_id='standalone', descriptor=None, source_png=None):
    check(type(operation) is str, 'Operation must be a string.')
    operation=operation.removeprefix('refmuse.pcg.')
    from pcg_heightmap import HEIGHTMAP_OPERATIONS, evaluate_heightmap
    if operation in HEIGHTMAP_OPERATIONS:
        descriptor = descriptor or find_descriptor(load_registry(), 'refmuse.pcg.' + operation)
        p = validate_parameters(descriptor, supplied)
        ports = {port['name']: port for port in descriptor['inputs']}
        exact(inputs, {name for name, port in ports.items() if port['required']}, ports)
        for name, value in inputs.items():
            validate_engine_value(value, ports[name]['type'])
        return evaluate_heightmap(operation, p, inputs, source_png)
    if operation in MODULE_OPERATIONS:
        return evaluate_module(operation, supplied, inputs, node_id, descriptor)
    check(operation in SPECS, 'Operation is unavailable in M2.', 'EXECUTOR_UNAVAILABLE')
    p=parameters(operation,supplied);exact(inputs,*PORTS[operation])
    for port,value in inputs.items():
        if port in ('image',): continue
        if port in ('a','b') and operation in ('field_math','selection') or port in ('field','offset','selection','position'):
            validate_field(value)
        else: validate_geometry(value)
    g=inputs.get('geometry')
    if operation in ('shape','rock','scatter','compose'):
        if operation == 'shape': return evaluate('primitive',p,{})
        if operation == 'rock':
            value=evaluate('primitive',{'kind':'sphere','size':p['size'],'subdivisions':p['subdivisions']},{})['geometry']
            positions=evaluate('attribute_read',{}, {'geometry':value})['field']
            noise=evaluate('noise_field',{'seed':p['seed'],'amplitude':p['roughness'],'frequency':2,'output':'scalar'},{'geometry':value})['field']
            displacement=evaluate('field_math',{'operation':'multiply'},{'a':positions,'b':noise})['field']
            value=evaluate('set_position',{}, {'geometry':value,'offset':displacement})['geometry']
            return evaluate('recompute_normals',{}, {'geometry':value})
        if operation == 'compose': return evaluate('join_geometry',{},inputs)
        points=evaluate('scatter_points',{key:p[key] for key in SCATTER},{'geometry':g})['points']
        return evaluate('instance_on_points',{'scale':p['scale']},{'points':points,'prototype':inputs['prototype']})
    if operation == 'primitive': result=primitive(p['kind'],p['size'],p['subdivisions'])
    elif operation == 'terrain_tile':
        result=terrain_tile(p['tileX'],p['tileZ'],p['elevation'],p['slopeX'],p['slopeZ'],p['amplitude'],p['wavelength'],p['seed'])
    elif operation in ('transform','instance_transform'):
        g=g if g is not None else inputs['instances']
        if operation == 'instance_transform': check(g['type'] == 'InstanceSet', 'Expected InstanceSet.')
        result=transform(g,p['translation'],p['rotation'],p['scale'])
    elif operation == 'join_geometry': result=join(inputs['a'],inputs['b'])
    elif operation == 'subdivide': result=subdivide(g,p['levels'])
    elif operation == 'attribute_read':
        if p['name']=='position':
            check('positions' in g,'Position requires Point domain.')
            return {'field':field(g,'Point','vector3',copy.deepcopy(g['positions']))}
        check(g['type']=='Mesh' and bool(g['normals']),'Normal requires Corner normals.')
        return {'field':field(g,'Corner','vector3',copy.deepcopy(g['normals']))}
    elif operation == 'noise_field': return {'field':noise_field(g,p['seed'],p['amplitude'],p['frequency'],inputs.get('position'),'float' if p['output']=='scalar' else 'vector3')}
    elif operation == 'field_math': return {'field':field_math(inputs['a'],inputs.get('b'),p['operation'],p['value'])}
    elif operation == 'compare': return {'selection':compare(inputs['field'],p['operation'],p['value'])}
    elif operation == 'selection':
        check(p['domain'] in counts(g),'Domain unavailable on geometry.','FIELD_DOMAIN_MISMATCH')
        if p['mode'] in ('and','or','not'):
            check('a' in inputs and (p['mode']=='not' or 'b' in inputs),'Boolean selection inputs are missing.')
            for name in ('a','b'):
                if name in inputs:
                    operand=validate_field(inputs[name],g)
                    check(operand['type']=='Selection' and operand['domain']==p['domain'],'Selection domain mismatch.','FIELD_DOMAIN_MISMATCH')
            a=inputs['a']['values'];b=inputs.get('b',{}).get('values',[])
            values=[not x if p['mode']=='not' else x and b[i] if p['mode']=='and' else x or b[i] for i,x in enumerate(a)]
        else:
            check('a' not in inputs and 'b' not in inputs,'Selection source inputs only apply to boolean combination modes.')
            values=[p['mode']=='all' or p['mode']=='every_n' and i%p['every']==0 for i in range(counts(g)[p['domain']])]
        return {'selection':field(g,p['domain'],'boolean',values,True)}
    elif operation == 'set_position':
        check('positions' in g,'Set position requires Mesh or PointSet.')
        offset=validate_field(inputs['offset'],g)
        check(offset['type']=='Field' and offset['domain']=='Point' and offset['valueType']=='vector3','Position offset must be Point vector3 Field.','FIELD_DOMAIN_MISMATCH')
        selected=inputs.get('selection')
        if selected is not None:
            validate_field(selected,g)
            check(selected['type']=='Selection' and selected['domain']=='Point','Position selection must be Point Selection.','FIELD_DOMAIN_MISMATCH')
        result=copy.deepcopy(g)
        result['positions']=[add(v,offset['values'][i]) if selected is None or selected['values'][i] else list(v) for i,v in enumerate(g['positions'])]
        if result['type']=='Mesh': result['normals']=[]
    elif operation == 'recompute_normals': result=recompute_normals(g,p['mode'])
    elif operation == 'sample_texture':
        for component in p['color']: number(component,0,1)
        image=inputs.get('image',{'contractVersion':1,'type':'Image','width':1,'height':1,'pixels':[p['color']]})
        return {'field':sample_texture(g,image,p['interpolation'],p['mapping'],p['channel'])}
    elif operation == 'scatter_points': result=scatter(g,p['count'],p['seed'],p['minDistance'],p['maxSlope'],p['minHeight'],p['maxHeight'])
    elif operation == 'instance_on_points':
        points,prototype=inputs['points'],inputs['prototype']
        check(points['type']=='PointSet' and prototype['type']=='Mesh','Instances require PointSet and Mesh prototype.')
        result={'contractVersion':1,'type':'InstanceSet','prototype':copy.deepcopy(prototype),'instances':[{'id':f'point:{i}','translation':list(point),'rotation':[0,0,0,1],'scale':list(p['scale'])} for i,point in enumerate(points['positions'])]}
    elif operation == 'realize_instances': result=realize(inputs['instances'])
    elif operation == 'inspect_geometry': return {'report':summarize(g),'geometry':copy.deepcopy(g)}
    else: result=copy.deepcopy(g)
    validate_geometry(result)
    return {'instances' if operation in ('instance_on_points','instance_transform') else 'points' if operation=='scatter_points' else 'geometry':result}


def validate_value(value, geometry=None):
    """Validate an internal output; source binding may additionally be checked."""
    from pcg_fields import validate_image
    check(type(value) is dict, 'Expected typed value.')
    if value.get('type') in ('Mesh','PointSet','InstanceSet'): return validate_geometry(value)
    if value.get('type') in ('Field','Selection'): return validate_field(value,geometry)
    if value.get('type') == 'Image': return validate_image(value)
    if value.get('type') == 'DiagnosticReport':
        exact(value, ('contractVersion','type','geometryType','binding','counts','bounds','boundsKind','coordinates','attributes','samples'))
        check(type(value['contractVersion']) is int and value['contractVersion']==1 and value['geometryType'] in ('Mesh','PointSet','InstanceSet'),'Invalid report type/version.')
        exact(value['binding'],('contentHash','topologyHash'))
        for h in value['binding'].values(): check(type(h) is str and len(h)==64 and all(c in '0123456789abcdef' for c in h),'Invalid report binding.')
        expected={'Point','Face','Corner','Detail'} if value['geometryType']=='Mesh' else {'Point','Detail'} if value['geometryType']=='PointSet' else {'Instance','Detail'}
        exact(value['counts'],expected)
        for n in value['counts'].values(): check(type(n) is int and 0<=n<=300000,'Invalid report counts.')
        check(value['counts']['Detail']==1,'Invalid detail count.')
        exact(value['bounds'],('min','max'))
        for v in value['bounds'].values():vector(v)
        check(all(a<=b for a,b in zip(value['bounds']['min'],value['bounds']['max'])),'Invalid bounds ordering.')
        check(value['boundsKind']==('conservative' if value['geometryType']=='InstanceSet' else 'exact'),'Invalid bounds kind.')
        check(value['coordinates']=={'unit':'meter','up':'Y','handedness':'right'},'Invalid report coordinates.')
        exact(value['attributes'],('normalDomain','uvDomain'))
        check(all(v in (None,'Corner') for v in value['attributes'].values()),'Invalid report attribute domains.')
        check(type(value['samples']) is list and len(value['samples'])<=64,'Invalid geometry report samples.')
        for item in value['samples']:
            if value['geometryType']=='InstanceSet':
                exact(item,('id','translation','rotation','scale'))
                check(type(item['id']) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',item['id']) is not None,'Invalid report instance identity.')
                vector(item['translation']);vector(item['rotation'],4);vector(item['scale'])
                check(abs(dot(item['rotation'],item['rotation'])-1)<1e-6 and all(abs(v)>=1e-8 for v in item['scale']),'Invalid report transform.')
            else:vector(item)
        canonical(value)
        return value
    check(False,'Unknown internal value type.')
