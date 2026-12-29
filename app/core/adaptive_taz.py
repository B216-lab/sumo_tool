from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import statistics
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path


class AdaptiveTazError(RuntimeError):
    pass


def _car_lane(lane):
    allowed = set(lane.get('allow', '').split())
    denied = set(lane.get('disallow', '').split())
    return 'passenger' not in denied and (not allowed or 'passenger' in allowed)


def _shape(lane):
    try:
        return [tuple(map(float, s.split(','))) for s in lane.get('shape', '').split()]
    except (ValueError, TypeError):
        return []


def _read_network(path):
    path = Path(path)
    with (gzip.open(path, 'rb') if str(path).lower().endswith('.gz') else path.open('rb')) as f:
        root = ET.parse(f).getroot()
    if root.tag != 'net':
        raise AdaptiveTazError('Нужен network.net.xml из SUMO.')
    groups, roads, lanes = {}, {}, {}
    junction_groups = defaultdict(set)
    for element in root.findall('edge'):
        eid = element.get('id', '')
        if not eid or eid.startswith(':') or element.get('function') == 'internal':
            continue
        start, end = element.get('from'), element.get('to')
        if not start or not end:
            continue
        valid = [(lane.get('index', '0'), lane) for lane in element.findall('lane') if _car_lane(lane)]
        if not valid:
            continue
        coords = next((p for _, lane in valid if (p := _shape(lane))), [])
        if len(coords) < 2:
            continue
        key = eid.lstrip('-')
        group = groups.setdefault(key, {'ids': [], 'xy': [], 'length': 0.0})
        group['ids'].append(eid)
        group['xy'].extend(coords)
        group['length'] += sum(math.dist(a, b) for a, b in zip(coords, coords[1:]))
        roads[eid] = {'from': start, 'to': end, 'key': key, 'shape': coords}
        lanes[eid] = {index for index, _ in valid}
        junction_groups[start].add(key)
        junction_groups[end].add(key)
    adjacency = defaultdict(set)
    reverse = defaultdict(set)
    for con in root.findall('connection'):
        a, b = con.get('from'), con.get('to')
        if a not in roads or b not in roads:
            continue
        if con.get('fromLane', '0') not in lanes[a] or con.get('toLane', '0') not in lanes[b]:
            continue
        adjacency[a].add(b)
        reverse[b].add(a)
    return groups, roads, adjacency, reverse, junction_groups, root.find('location')


def _largest_scc(nodes, adjacency, reverse):
    visited, order = set(), []
    for node in sorted(nodes):
        if node in visited:
            continue
        visited.add(node)
        stack = [(node, iter(adjacency[node]))]
        while stack:
            current, neighbors = stack[-1]
            nxt = next(neighbors, None)
            if nxt is None:
                order.append(current)
                stack.pop()
            elif nxt not in visited:
                visited.add(nxt)
                stack.append((nxt, iter(adjacency[nxt])))
    visited.clear()
    best = set()
    for node in reversed(order):
        if node in visited:
            continue
        current = {node}
        visited.add(node)
        todo = [node]
        while todo:
            for previous in reverse[todo.pop()]:
                if previous not in visited:
                    visited.add(previous)
                    current.add(previous)
                    todo.append(previous)
        if len(current) > len(best):
            best = current
    return best


def _gps_coordinates(files):
    for name in files or []:
        path = Path(name)
        if not path.is_file():
            continue
        try:
            if path.suffix.lower() in ('.jsonl', '.ndjson'):
                with path.open(encoding='utf-8-sig') as source:
                    chunks = [json.loads(line) for line in source if line.strip()]
            else:
                chunks = [json.loads(path.read_text(encoding='utf-8-sig'))]
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            features = chunk.get('features') if chunk.get('type') == 'FeatureCollection' else [chunk]
            for feature in features or []:
                if feature.get('type') == 'Feature':
                    geometry = feature.get('geometry') or {}
                else:
                    geometry = feature.get('geometry', feature)
                if geometry.get('type') != 'Point':
                    continue
                xy = geometry.get('coordinates') or []
                if len(xy) >= 2:
                    try:
                        lon, lat = float(xy[0]), float(xy[1])
                    except (TypeError, ValueError):
                        continue
                    if -180 <= lon <= 180 and -90 <= lat <= 90:
                        yield lon, lat


def _project_points(coordinates, location):
    if location is None:
        return []
    projection = location.get('projParameter') or ''
    offset = location.get('netOffset') or '0,0'
    try:
        offx, offy = (float(x) for x in offset.split(','))
    except (ValueError, TypeError):
        offx = offy = 0.0
    if projection and projection not in ('!', '-', 'None', 'none'):
        try:
            from pyproj import Proj
            convert = Proj(projection)
            return [(convert(lon, lat)[0] + offx, convert(lon, lat)[1] + offy) for lon, lat in coordinates]
        except Exception:
            pass
    try:
        a, b, c, d = (float(s) for s in location.get('origBoundary', '').split(','))
        x0, y0, x1, y1 = (float(s) for s in location.get('convBoundary', '').split(','))
        if c != a and d != b:
            return [(x0 + (lon - a) * (x1 - x0) / (c - a),
                     y0 + (lat - b) * (y1 - y0) / (d - b)) for lon, lat in coordinates]
    except (ValueError, TypeError):
        pass
    return []


def _observed_groups(groups, gps_files, location):
    coords = list(_gps_coordinates(gps_files))
    if not coords:
        return Counter(), 0
    points = _project_points(coords, location)
    if not points:
        return Counter(), len(coords)
    centers = {key: (statistics.fmean(x for x, y in g['xy']),
                     statistics.fmean(y for x, y in g['xy'])) for key, g in groups.items()}
    xs = [p[0] for p in centers.values()]
    ys = [p[1] for p in centers.values()]
    cell = max(50.0, math.hypot(max(xs) - min(xs), max(ys) - min(ys)) / 65)
    spatial = defaultdict(list)
    for key, (x, y) in centers.items():
        spatial[int(x // cell), int(y // cell)].append((key, x, y))
    count = Counter()
    for x, y in points:
        cx, cy = int(x // cell), int(y // cell)
        candidates = [p for i in (-2, -1, 0, 1, 2) for j in (-2, -1, 0, 1, 2)
                      for p in spatial.get((cx + i, cy + j), ())]
        if not candidates:
            continue
        key, ex, ey = min(candidates, key=lambda p: (p[1] - x)**2 + (p[2] - y)**2)
        if (ex - x)**2 + (ey - y)**2 < (3 * cell)**2:
            count[key] += 1
    return count, len(coords)


def _partitions(items, k, observations):
    regions = [items]
    while len(regions) < k:
        choice, axis = None, 0
        max_priority = -1
        for idx, part in enumerate(regions):
            if len(part) <= 3:
                continue
            xmin, xmax = min(i[1] for i in part), max(i[1] for i in part)
            ymin, ymax = min(i[2] for i in part), max(i[2] for i in part)
            dx, dy = xmax - xmin, ymax - ymin
            size = sum(1 + min(5, math.log1p(observations[i[0]])) for i in part)
            priority = size * max(dx, dy, 1.0)
            if priority > max_priority:
                choice, axis, max_priority = idx, int(dy > dx), priority
        if choice is None:
            break
        part = sorted(regions.pop(choice), key=lambda i: (i[1 + axis], i[2 - axis], i[0]))
        weights = [1 + min(5, math.log1p(observations[i[0]])) for i in part]
        half, total = 0.0, sum(weights)
        pivot = len(part) // 2
        for index, weight in enumerate(weights):
            half += weight
            if half >= total / 2:
                pivot = index + 1
                break
        pivot = min(len(part) - 2, max(2, pivot))
        regions += [part[:pivot], part[pivot:]]
    return regions


def _quality(regions, items, observations, eligible):
    meanx = statistics.fmean(p[1] for p in items)
    meany = statistics.fmean(p[2] for p in items)
    base = sum((p[1] - meanx)**2 + (p[2] - meany)**2 for p in items) or 1.0
    spread = 0.0
    invalid = 0
    obs_sum = sum(observations.values())
    obs_concentration = 0.0
    for part in regions:
        mx = statistics.fmean(p[1] for p in part)
        my = statistics.fmean(p[2] for p in part)
        spread += sum((p[1] - mx)**2 + (p[2] - my)**2 for p in part)
        if sum(len(eligible & set(p[3])) for p in part) < 2:
            invalid += 1
        if obs_sum:
            share = sum(observations[p[0]] for p in part) / obs_sum
            obs_concentration += share**2
    return (spread / base + len(regions) / len(items)
            + 2.0 * invalid / len(regions)
            + (0.18 * obs_concentration if obs_sum else 0.0))


def _choose_regions(items, observations, eligible):
    if len(items) < 2:
        raise AdaptiveTazError('Недостаточно дорожных участков для выделения TAZ.')
    max_k = min(90, max(2, int(2.4 * math.sqrt(len(items)))))
    best_score = float('inf')
    best = []
    for k in range(2, max_k + 1):
        parts = _merge_bad(_partitions(items, k, observations), eligible, None)
        score = _quality(parts, items, observations, eligible)
        if score < best_score - 1e-10:
            best_score, best = score, parts
    return best, best_score


def _merge_bad(regions, eligible, centers):
    regions = [list(part) for part in regions]
    while len(regions) > 1:
        bad = next((index for index, part in enumerate(regions)
                    if len(set(e for p in part for e in p[3]) & eligible) < 2), None)
        if bad is None:
            break
        part = regions.pop(bad)
        mx, my = statistics.fmean(p[1] for p in part), statistics.fmean(p[2] for p in part)
        other = min(range(len(regions)), key=lambda idx:
                    (statistics.fmean(p[1] for p in regions[idx]) - mx)**2 +
                    (statistics.fmean(p[2] for p in regions[idx]) - my)**2)
        regions[other].extend(part)
    return regions


def generate_adaptive_taz(network, destination, gps_files=()):
    network, destination = Path(network), Path(destination)
    if not network.is_file():
        raise AdaptiveTazError(f'Не найдена дорожная сеть: {network}')
    groups, roads, forward, backward, intersections, location = _read_network(network)
    if len(groups) < 2:
        raise AdaptiveTazError('В сети меньше двух групп дорог, нельзя построить несколько зон.')
    main_scc = _largest_scc(roads.keys(), forward, backward)
    observations, samples = _observed_groups(groups, gps_files, location)
    items = []
    for key, g in groups.items():
        x = statistics.fmean(p[0] for p in g['xy'])
        y = statistics.fmean(p[1] for p in g['xy'])
        items.append((key, x, y, tuple(sorted(g['ids']))))
    regions, loss = _choose_regions(items, observations, main_scc)
    regions = _merge_bad(regions, main_scc, groups)
    if len(regions) < 2:
        raise AdaptiveTazError('Дорожная сеть не содержит достаточно взаимно достижимых дорог для нескольких TAZ.')
    result = ET.Element('additional')
    membership = {}
    stats = []
    for idx, part in enumerate(sorted(regions, key=lambda r: (statistics.fmean(p[1] for p in r),
                                                             statistics.fmean(p[2] for p in r)))):
        zid = 'ZA' + str(idx + 1)
        all_ids = sorted({eid for p in part for eid in p[3]})
        qualified = set(all_ids) & main_scc
        if len(qualified) < 2:
            continue
        xs = [pt[0] for p in part for pt in groups[p[0]]['xy']]
        ys = [pt[1] for p in part for pt in groups[p[0]]['xy']]
        padx, pady = 1.0, 1.0
        x0, x1, y0, y1 = min(xs) - padx, max(xs) + padx, min(ys) - pady, max(ys) + pady
        shape = f'{x0:.2f},{y0:.2f} {x1:.2f},{y0:.2f} {x1:.2f},{y1:.2f} {x0:.2f},{y1:.2f}'
        zone = ET.SubElement(result, 'taz', {'id': zid, 'shape': shape})
        membership[zid] = all_ids
        stats.append({'id': zid, 'road_groups': len(part), 'roads': len(all_ids),
                      'observed_points': sum(observations[p[0]] for p in part),
                      'qualified_edges': sorted(qualified)})
    if len(stats) < 2:
        raise AdaptiveTazError('Не удалось создать две зоны с допустимыми направленными дорогами.')
    edge_zone = {eid: s['id'] for s in stats for eid in membership[s['id']]}
    for zone, s in zip(result.findall('taz'), stats):
        usable = s.pop('qualified_edges')
        entries, exits = [], []
        for eid in usable:
            inc = backward[eid]
            out = forward[eid]
            in_external = sum(edge_zone.get(p) != s['id'] for p in inc)
            out_external = sum(edge_zone.get(p) != s['id'] for p in out)
            src_score = in_external * 3 + int(not inc)
            dst_score = out_external * 3 + int(not out)
            entries.append((src_score, eid))
            exits.append((dst_score, eid))
        entries.sort(key=lambda t: (-t[0], t[1]))
        exits.sort(key=lambda t: (-t[0], t[1]))
        src = [eid for _, eid in entries[:max(1, min(5, len(entries) // 5))]]
        dst = [eid for _, eid in exits if eid not in src][:max(1, min(5, len(exits) // 5))]
        if not dst:
            src = [entries[0][1]]
            dst = [eid for _, eid in exits if eid != src[0]][:1]
        if not src or not dst:
            raise AdaptiveTazError(f'Нет раздельных Source/Sink для {s["id"]}.')
        for eid in src:
            ET.SubElement(zone, 'tazSource', {'id': eid, 'weight': '1'})
        for eid in dst:
            ET.SubElement(zone, 'tazSink', {'id': eid, 'weight': '1'})
        s['sources'], s['sinks'] = src, dst
    ET.indent(result, space='  ')
    raw = io.BytesIO()
    ET.ElementTree(result).write(raw, encoding='utf-8', xml_declaration=True)
    payload = raw.getvalue()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    metadata_path = destination.with_name(destination.name + '.membership.json')
    metadata_path.write_text(json.dumps({'version': 1, 'taz_sha256': hashlib.sha256(payload).hexdigest(),
                                         'members': membership}, ensure_ascii=False, indent=2), encoding='utf-8')
    report = {'algorithm': 'automatic_multiscale_spatial_partition_v1',
              'zone_count': len(stats), 'road_groups': len(groups),
              'total_directed_roads': len(roads), 'largest_scc_edges': len(main_scc),
              'gps_points_read': samples, 'gps_points_roughly_matched': sum(observations.values()),
              'objective_score': round(loss, 7), 'zones': stats,
              'warning': 'Число зон оценивается по структуре сети и распределению GPS; не является единственным математически правильным.'}
    destination.with_name(destination.stem + '.adaptive_report.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report
