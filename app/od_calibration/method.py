from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import csv
import gzip
import heapq
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import threading
import time
import tempfile
import xml.etree.ElementTree as ET

from .network import EstimateError, allocate_by_weights, calc_zone_routes, load_network
from .gps import analyze_gps, load_gps_points


MISSING_ROAD_PENALTY_KMH = 30.0
_cancel_context = threading.local()


def register_cancel_event(event):
    _cancel_context.event = event


def executable(name, base=None):
    suffix = '.exe' if os.name == 'nt' else ''
    folders = [Path(base)] if base else []
    if os.environ.get('SUMO_HOME'):
        folders.append(Path(os.environ['SUMO_HOME']) / 'bin')
    if os.name == 'nt':
        folders += [Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Eclipse' / 'Sumo' / 'bin',
                    Path(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)')) / 'Eclipse' / 'Sumo' / 'bin']
    for folder in folders:
        test = folder / (name + suffix)
        if test.is_file():
            return str(test)
    found = shutil.which(name)
    if found:
        return found
    raise EstimateError(f'Не найден {name}. Установите Eclipse SUMO и добавьте SUMO/bin в PATH или задайте SUMO_HOME.')


def invoke(argv, workdir, timeout=600):
    cancel = getattr(_cancel_context, 'event', None)
    if cancel is not None and cancel.is_set():
        raise EstimateError('Расчёт остановлен пользователем.')
    process = None
    try:
        process = subprocess.Popen(argv, cwd=str(workdir), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, encoding='utf-8',
                                   errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if cancel is None:
            stdout, stderr = process.communicate(timeout=timeout)
        else:
            started = time.monotonic()
            while True:
                if cancel.is_set():
                    raise EstimateError('Расчёт остановлен пользователем.')
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=min(0.35, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
    except (OSError, subprocess.TimeoutExpired, EstimateError) as exc:
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate()
        if isinstance(exc, EstimateError):
            raise
        raise EstimateError(f'Не удалось выполнить {Path(argv[0]).name}: {exc}') from exc
    if process.returncode:
        lines = (stdout + '\n' + stderr).splitlines()
        raise EstimateError(f'Ошибка {Path(argv[0]).name}: ' + '\n'.join(lines[-14:]))
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def biggest_component(edges, adjacency):
    visited = set()
    order = []
    reverse = defaultdict(list)
    for a, targets in adjacency.items():
        for b in targets:
            if a in edges and b in edges:
                reverse[b].append(a)
    for start in edges:
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, iter(adjacency.get(start, ())))]
        while stack:
            node, links = stack[-1]
            nxt = next(links, None)
            if nxt is None:
                order.append(node)
                stack.pop()
            elif nxt in edges and nxt not in visited:
                visited.add(nxt)
                stack.append((nxt, iter(adjacency.get(nxt, ()))))
    visited.clear()
    winner = set()
    for start in reversed(order):
        if start in visited:
            continue
        comp = set()
        stack = [start]
        visited.add(start)
        while stack:
            node = stack.pop()
            comp.add(node)
            for nxt in reverse[node]:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        if len(comp) > len(winner):
            winner = comp
    return winner


def mid(edge):
    coords = edge.shape
    return (sum(p[0] for p in coords) / len(coords), sum(p[1] for p in coords) / len(coords))


def nearest(point, centers):
    return min(range(len(centers)), key=lambda i:
               (centers[i][0] - point[0]) ** 2 + (centers[i][1] - point[1]) ** 2)


def make_zones(edges, component, speed_edges, destination):
    observed = sorted(eid for eid in speed_edges if eid in component)
    if len(observed) < 3:
        raise EstimateError('GPS совпал с сетью, но слишком мало дорог лежит в связной автомобильной сети. Возьмите полный OSM маршрута.')
    points = {eid: mid(edges[eid]) for eid in observed}
    k = max(2, min(7, round(math.sqrt(len(observed) / 4))))
    k = min(k, len(observed))
    selected = [min(observed)]
    while len(selected) < k:
        candidate = max((eid for eid in observed if eid not in selected),
                        key=lambda eid: (min(math.dist(points[eid], points[s]) for s in selected), eid))
        selected.append(candidate)
    centers = [points[eid] for eid in selected]
    for _ in range(12):
        groups = defaultdict(list)
        for eid in observed:
            groups[nearest(points[eid], centers)].append(eid)
        updated = []
        for i in range(k):
            group = groups.get(i)
            if not group:
                updated.append(centers[i])
            else:
                updated.append((sum(points[e][0] for e in group) / len(group),
                                sum(points[e][1] for e in group) / len(group)))
        if all(math.dist(a, b) < 0.1 for a, b in zip(centers, updated)):
            break
        centers = updated
    groups = defaultdict(list)
    for eid in observed:
        groups[nearest(points[eid], centers)].append(eid)
    candidates = defaultdict(list)
    for eid in component:
        location = mid(edges[eid])
        index = nearest(location, centers)
        if math.dist(location, centers[index]) <= 1200:
            candidates[index].append(eid)
    root = ET.Element('additional')
    zones = {}
    sizes = {}
    for index, observed_ids in sorted(groups.items()):
        local = set(candidates[index])
        sorted_ids = sorted(observed_ids, key=lambda e: (math.dist(points[e], centers[index]), e))
        source = sorted_ids[0]
        counterpart = ('-' + source) if not source.startswith('-') else source[1:]
        if counterpart in local and counterpart != source:
            sink = counterpart
        else:
            alternative = [e for e in sorted(local) if e != source]
            if not alternative:
                raise EstimateError('Недостаточно направленных дорог для выбора Source/Sink. Выгрузите OSM с запасом.')
            sink = min(alternative, key=lambda eid: (math.dist(mid(edges[eid]), centers[index]), eid))
        coords = [p for eid in local for p in edges[eid].shape]
        if not coords:
            coords = [p for eid in observed_ids for p in edges[eid].shape]
        pad = 12
        x0, x1 = min(p[0] for p in coords) - pad, max(p[0] for p in coords) + pad
        y0, y1 = min(p[1] for p in coords) - pad, max(p[1] for p in coords) + pad
        name = f'Z{len(zones) + 1}'
        shape = f'{x0:.2f},{y0:.2f} {x1:.2f},{y0:.2f} {x1:.2f},{y1:.2f} {x0:.2f},{y1:.2f}'
        zone = ET.SubElement(root, 'taz', {'id': name, 'shape': shape})
        ET.SubElement(zone, 'tazSource', {'id': source, 'weight': '1'})
        ET.SubElement(zone, 'tazSink', {'id': sink, 'weight': '1'})
        zones[name] = {'sources': [source], 'sinks': [sink], 'center': centers[index], 'polygon': []}
        sizes[name] = len(observed_ids)
    if len(zones) < 2:
        raise EstimateError('Не удалось выделить две зоны по GPS. Нужен более длинный маршрут.')
    xml = ET.ElementTree(root)
    ET.indent(xml, space='  ')
    xml.write(destination, encoding='utf-8', xml_declaration=True)
    return zones, sizes


def matrix_xml(destination, demand, seconds):
    root = ET.Element('odMatrix')
    period = ET.SubElement(root, 'interval', {'begin': '0', 'end': str(seconds)})
    for (a, b), count in sorted(demand.items()):
        if count:
            ET.SubElement(period, 'tazRelation', {'from': a, 'to': b, 'count': str(count)})
    tree = ET.ElementTree(root)
    ET.indent(tree, space='  ')
    tree.write(destination, encoding='utf-8', xml_declaration=True)


def measured_speeds(path):
    result = {}
    for interval in ET.parse(path).iter('interval'):
        for road in interval.findall('edge'):
            try:
                value = float(road.get('speed', 'nan'))
                samples = float(road.get('sampledSeconds', '0'))
            except ValueError:
                continue
            if math.isfinite(value) and samples > 0:
                eid = road.get('id')
                previous = result.get(eid, (0.0, 0.0))
                result[eid] = (previous[0] + value * samples, previous[1] + samples)
    return {eid: total / seconds * 3.6 for eid, (total, seconds) in result.items() if seconds > 0}


def evaluate(real, simulated, edges, missing_penalty_kmh=MISSING_ROAD_PENALTY_KMH):
    if not math.isfinite(missing_penalty_kmh) or missing_penalty_kmh <= 0:
        raise EstimateError('Штраф за дорогу без модельного движения должен быть положительным.')
    residual = {}
    weighted_errors = 0.0
    weight_sum = 0.0
    covered = 0
    for eid, record in real.items():
        if eid not in edges:
            continue
        observed = record['mean_bus_kmh']
        samples = record['samples']
        if not math.isfinite(observed) or observed < 0 or samples <= 0:
            continue
        weight = min(10.0, math.sqrt(samples))
        predicted = simulated.get(eid)
        if predicted is None or not math.isfinite(predicted) or predicted < 0:
            difference = missing_penalty_kmh
            residual[eid] = min(1.5, max(0.35, missing_penalty_kmh / max(observed, 10.0)))
        else:
            difference = abs(predicted - observed)
            residual[eid] = max(-1.5, min(1.5, (predicted - observed) / max(observed, 10.0)))
            covered += 1
        weighted_errors += weight * difference
        weight_sum += weight
    if not weight_sum:
        raise EstimateError('Нет GPS-скоростей для оценки качества модели.')
    return weighted_errors / weight_sum, covered, residual


def update_demand(demand, prior, paths, residual, step):
    result = {}
    for pair, amount in sorted(demand.items()):
        matching = [residual[e] for e in paths[pair] if e in residual]
        if matching:
            signal = sum(matching) / len(matching)
            correction = 0.10 * math.log(max(amount, 1) / max(prior[pair], 1))
            next_value = amount * math.exp(step * signal - correction)
            result[pair] = max(1.0, min(prior[pair] * 4.0, next_value))
        else:
            result[pair] = float(amount)
    count = max(80, min(9000, round(sum(result.values()))))
    return allocate_by_weights(result, count)


def save_config(out, seconds):
    root = ET.Element('configuration')
    inputs = ET.SubElement(root, 'input')
    ET.SubElement(inputs, 'net-file', {'value': 'network.net.xml'})
    ET.SubElement(inputs, 'route-files', {'value': 'routes.rou.xml'})
    time = ET.SubElement(root, 'time')
    ET.SubElement(time, 'begin', {'value': '0'})
    ET.SubElement(time, 'end', {'value': str(seconds + 1800)})
    tree = ET.ElementTree(root)
    ET.indent(tree, space='  ')
    tree.write(out / 'sumo.sumocfg', encoding='utf-8', xml_declaration=True)

