from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
from dataclasses import dataclass, replace
from pathlib import Path
import random
import shutil
import tempfile
import xml.etree.ElementTree as ET

from . import method
from .gps import analyze_gps, load_gps_points
from .network import (EstimateError, allocate_by_weights, calc_zone_routes,
                      load_network, parse_taz, osm_activity, zone_activity)
from app.core.auto_taz import generate_grid_taz


@dataclass(frozen=True)
class CalibrationInput:
    network: Path | None
    osm: Path | None
    gps: Path | tuple[Path, ...] | None
    taz: Path | None
    output: Path
    sumo_bin: Path | None = None
    iterations: int = 8
    prior: Path | None = None
    synthetic_reference: bool = False
    duration_s: int | None = None


def _exists(path):
    return path is not None and Path(path).is_file()


def _copy_network(inp: CalibrationInput, out: Path, log):
    destination = out / 'network.net.xml'
    if _exists(inp.network):
        network = Path(inp.network)
        if network.suffix.lower() == '.gz':
            with gzip.open(network, 'rb') as src, destination.open('wb') as dest:
                shutil.copyfileobj(src, dest)
        elif network.resolve() != destination.resolve():
            shutil.copyfile(network, destination)
        log('Используется подготовленная сеть проекта SUMO.')
    elif _exists(inp.osm):
        exe = method.executable('netconvert', inp.sumo_bin)
        method.invoke([exe, '--osm-files', str(Path(inp.osm).resolve()),
                       '--output-file', str(destination.resolve()),
                       '--geometry.remove', 'false', '--junctions.join', 'true'], out, 1200)
        log('Построена сеть SUMO из OSM.')
    else:
        raise EstimateError('Подготовьте сеть OSM в главном окне либо выберите существующую сеть.')
    return destination


def _read_matrix(path: Path, zones: dict, valid_paths: dict):
    root = ET.parse(path).getroot()
    count = {}
    for interval in root.iter('interval'):
        for entry in interval.findall('tazRelation'):
            pair = (entry.get('from'), entry.get('to'))
            value = float(entry.get('count', 0))
            if value < 0 or not value.is_integer():
                raise EstimateError('В исходной матрице некорректное количество поездок.')
            if pair[0] not in zones or pair[1] not in zones:
                raise EstimateError('Исходная матрица содержит зоны, которых нет в текущем TAZ.')
            if pair not in valid_paths and value:
                raise EstimateError(f'Недостижимая пара в исходной матрице: {pair[0]} → {pair[1]}.')
            if pair in valid_paths and value:
                count[pair] = count.get(pair, 0) + int(value)
    if not count:
        raise EstimateError('Исходная OD-матрица не содержит достижимых поездок.')
    return count


def _initial(edges, adjacency, zones, observed, prior_path, log,
             osm=None, network_root=None):
    gps = {'speed_edges': observed} if observed else None
    times, paths, _ = calc_zone_routes(edges, adjacency, zones, gps, blend=.20 if gps else 0)
    if not paths:
        raise EstimateError('Нет достижимых направлений между транспортными зонами.')
    if prior_path is not None and _exists(prior_path):
        prior = _read_matrix(Path(prior_path), zones, paths)
        log(f'Начальная OD-матрица загружена из проекта: {sum(prior.values())} поездок.')
    else:
        features, count = osm_activity(Path(osm) if osm and Path(osm).is_file() else None,
                                       network_root, edges, zones, log)
        origin, dest, _ = zone_activity(edges, zones, features)
        weights = {(a, b): math.sqrt(origin[a] * dest[b]) * math.exp(-0.07 * duration)
                   for (a, b), duration in times.items()}
        log(f'Для начального распределения учтено {count} объектов OSM и '
            'относительная дорожная активность зон.')
        total = max(120, min(2500, 170 * len(zones)))
        prior = allocate_by_weights(weights, total)
        log(f'Исходный спрос оценён по доступной сети: {sum(prior.values())} поездок; '
            'это допущение, а не измеренная интенсивность.')
    return prior, paths


def _zones(out, inp, edges, adjacency, observed, log):
    if _exists(inp.taz):
        source = Path(inp.taz)
        dest = out / 'sumo.add.xml'
        if source.resolve() != dest.resolve():
            shutil.copyfile(source, dest)
        zones = parse_taz(dest, edges)
        for zid, z in zones.items():
            same = set(z['sources']) & set(z['sinks'])
            if same:
                raise EstimateError(f'В зоне {zid} одна направленная дорога назначена и Source, '
                                    f'и Sink: {", ".join(sorted(same)[:5])}. Исправьте TAZ в NetEdit.')
        log(f'Используются зоны проекта: {len(zones)}. Source/Sink не изменены.')
        return zones
    if observed:
        component = method.biggest_component(edges, adjacency)
        observed_connected = {eid: value for eid, value in observed.items() if eid in component}
        if len(observed_connected) >= 3:
            zones, _ = method.make_zones(edges, component, observed_connected, out / 'sumo.add.xml')
            log(f'Автоматически определены зоны по наблюдаемым участкам: {len(zones)}.')
            return zones
    generate_grid_taz(out / 'network.net.xml', out / 'sumo.add.xml', 2, 2)
    zones = parse_taz(out / 'sumo.add.xml', edges)
    log(f'Созданы черновые зоны: {len(zones)}. Их необходимо проверить в NetEdit.')
    return zones


def _duration(gps, default=3600):
    stamps = [item[5] for item in load_gps_points(gps) if item[5] is not None]
    if not stamps:
        return default
    try:
        span = int((max(stamps) - min(stamps)).total_seconds())
    except (TypeError, ValueError):
        return default
    return max(900, min(14400, ((max(0, span) + 59) // 60) * 60))


def _write_trips(out: Path, demand, paths, duration):
    records = []
    for (a, b), count in sorted(demand.items()):
        if count <= 0:
            continue
        route = paths.get((a, b))
        if not route:
            raise EstimateError(f'Нет достижимого маршрута для {a} → {b}.')
        source, sink = route[0], route[-1]
        rng = random.Random(f'od-unified-{a}-{b}')
        for j in range(count):
            depart = (j + rng.random()) / count * duration
            records.append((depart, a, b, source, sink))
    records.sort()
    root = ET.Element('routes')
    for i, (depart, a, b, source, sink) in enumerate(records):
        ET.SubElement(root, 'trip', {'id': f'v{i}', 'depart': f'{depart:.3f}',
                                     'from': source, 'to': sink, 'fromTaz': a, 'toTaz': b})
    tree = ET.ElementTree(root)
    tree.write(out, encoding='utf-8', xml_declaration=True)
    return len(records)


def _run_sumo(tools, work: Path, network: Path, trips: Path, duration: int,
              name: str, log, seed: int = 42):
    routes = work / f'{name}.rou.xml'
    edgefile = work / f'{name}.edges.xml'
    tripinfo = work / f'{name}.tripinfo.xml'
    additional = work / f'{name}.additional.xml'
    root = ET.Element('additional')
    ET.SubElement(root, 'edgeData', {'id': 'speed_data', 'file': edgefile.name,
                                    'begin': '0', 'end': str(duration),
                                    'period': str(duration), 'excludeEmpty': 'true'})
    ET.ElementTree(root).write(additional, encoding='utf-8', xml_declaration=True)
    method.invoke([tools['duarouter'], '-n', str(network.resolve()), '-r', str(trips.resolve()),
                   '-o', str(routes.resolve()), '--seed', str(seed)], work, 900)
    intended = sum(1 for _ in ET.parse(trips).iter('trip'))
    generated = sum(1 for _ in ET.parse(routes).iter('vehicle'))
    if intended != generated:
        raise EstimateError(f'Маршрутизация: {intended} поездок, {generated} маршрутов. '
                            'Проверьте Source/Sink, направления и соединения дорожной сети.')
    edgefile.unlink(missing_ok=True)
    method.invoke([tools['sumo'], '-n', str(network.resolve()), '-r', str(routes.resolve()),
                   '-a', str(additional.resolve()), '--begin', '0',
                   '--end', str(duration + 1800), '--seed', str(seed),
                   '--no-step-log', 'true', '--tripinfo-output', str(tripinfo.resolve())], work, 2400)
    if not edgefile.is_file():
        raise EstimateError('SUMO не сформировал скорости на дорогах. Проверьте конфигурацию сети.')
    speeds = method.measured_speeds(edgefile)
    log(f'SUMO: {generated} маршрутов, модельные скорости получены на {len(speeds)} дорогах.')
    return {'routes': routes, 'edgefile': edgefile, 'tripinfo': tripinfo,
            'speeds': speeds, 'routed': generated}


def _observations(inp, network_root, edges, out, log):
    if not _exists(inp.gps):
        raise EstimateError('Выберите файл GeoJSON/JSONL с GPS-наблюдениями.')
    log('Сопоставление GPS-наблюдений с направленными дорогами SUMO…')
    osm = Path(inp.osm) if _exists(inp.osm) else None
    gps_stats = analyze_gps(inp.gps, osm, network_root, edges, minimum_samples=3)
    total = gps_stats['total_valid_points']
    matched = gps_stats['matched_points']
    speeds = gps_stats['speed_edges']
    log(f'GPS: сопоставлено {matched}/{total} допустимых точек; дорог со скоростями: {len(speeds)}. '
        f'Почти неподвижных точек: {gps_stats.get("stationary_matched_points", 0)}; '
        'их нельзя автоматически считать заторами.')
    if total < 15 or matched < 15 or matched < 0.05 * total or len(speeds) < 3:
        raise EstimateError('Недостаточно GPS-наблюдений на дорожной сети. Проверьте соответствие '
                            'территории, даты, OSM и направления движения.')
    with (out / 'gps_edge_speeds.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['edge_id', 'bus_speed_kmh', 'gps_samples'])
        writer.writerows((eid, round(v['mean_bus_kmh'], 3), v['samples'])
                         for eid, v in sorted(speeds.items()))
    return speeds, {'gps_matched_points': matched, 'gps_valid_points': total,
                    'gps_road_count': len(speeds), 'gps_transformer': gps_stats['coordinate_method']}


def _synthetic_observations(tools, net, edges, adj, zones, out, log, duration):
    _, routes, _ = calc_zone_routes(edges, adj, zones, None)
    if not routes:
        raise EstimateError('Для контрольного теста нужно хотя бы два связанных TAZ.')
    rng = random.Random(2026)
    weights = {p: math.exp(rng.uniform(-1.0, 1.0)) for p in routes}
    truth = allocate_by_weights(weights, max(120, 60 * len(zones)))
    reference = out / 'matrix_reference_secret.xml'
    method.matrix_xml(reference, truth, duration)
    tripfile = out / 'reference.trips.xml'
    _write_trips(tripfile, truth, routes, duration)
    benchmark = _run_sumo(tools, out, net, tripfile, duration, 'reference', log)
    observed = {eid: {'mean_bus_kmh': speed, 'samples': 10}
                for eid, speed in benchmark['speeds'].items() if eid in edges}
    if len(observed) < 3:
        raise EstimateError('В контрольной симуляции недостаточно дорог со скоростями.')
    log(f'Контрольная матрица скрыта от алгоритма; наблюдаемых дорог: {len(observed)}.')
    return observed, truth


def _matrix_csv(out, demand, zones):
    zids = sorted(zones)
    with (out / 'matrix.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['from/to'] + zids)
        for a in zids:
            writer.writerow([a] + [demand.get((a, b), 0) for b in zids])


def _save_config(out, duration):
    method.save_config(out, duration)


def _summary_info(path: Path, duration: int):
    if not path.exists():
        return {'completed': 0, 'mean_duration_s': None, 'mean_waiting_s': None,
                'mean_time_loss_s': None}
    records = []
    for item in ET.parse(path).iter('tripinfo'):
        try:
            depart = float(item.get('depart', 'nan'))
            arrival = float(item.get('arrival', 'nan'))
            if not (math.isfinite(depart) and math.isfinite(arrival) and arrival >= depart):
                continue
            records.append((arrival-depart, float(item.get('waitingTime', 0)),
                            float(item.get('timeLoss', 0))))
        except (ValueError, TypeError):
            continue
    if not records:
        return {'completed': 0, 'mean_duration_s': None, 'mean_waiting_s': None,
                'mean_time_loss_s': None}
    return {'completed': len(records), 'mean_duration_s': round(sum(x[0] for x in records)/len(records), 3),
            'mean_waiting_s': round(sum(x[1] for x in records)/len(records), 3),
            'mean_time_loss_s': round(sum(x[2] for x in records)/len(records), 3)}


def _combined_gps(gps, output: Path):
    if gps is None:
        return None, []
    sources = list(gps) if isinstance(gps, (list, tuple)) else [gps]
    sources = [Path(p) for p in sources]
    if any(not p.is_file() for p in sources):
        raise EstimateError('Не найдены файлы скоростных наблюдений.')
    if len(sources) == 1:
        return sources[0], [str(sources[0])]
    features = []
    for path in sources:
        for lon, lat, velocity, heading, bus, time in load_gps_points(path):
            props = {'id': bus, 'speed': velocity}
            if math.isfinite(heading):
                props['dir'] = heading
            if time is not None:
                props['time'] = time.isoformat()
            features.append({'type': 'Feature',
                             'geometry': {'type': 'Point', 'coordinates': [lon, lat]},
                             'properties': props})
    combined = output/'gps_merged.geojson'
    combined.write_text(json.dumps({'type': 'FeatureCollection', 'features': features},
                                   ensure_ascii=False), encoding='utf-8')
    return combined, [str(p) for p in sources]


def calibrate(inp: CalibrationInput, log=print):
    out = Path(inp.output)
    if out.exists() and any(out.iterdir()):
        raise EstimateError('Выберите новую пустую папку для результатов калибровки.')
    if inp.iterations < 2 or inp.iterations > 40:
        raise EstimateError('Допустимо от 2 до 40 итераций.')
    out.mkdir(parents=True, exist_ok=True)
    gps_path, gps_sources = _combined_gps(inp.gps, out)
    inp = replace(inp, gps=gps_path)
    tools = {name: method.executable(name, inp.sumo_bin) for name in ('duarouter', 'sumo')}
    log('=== 1. Проверка дорожной сети ===')
    net = _copy_network(inp, out, log)
    net_root, edges, adjacency = load_network(net)
    log(f'Доступных направленных автомобильных дорог: {len(edges)}.')
    duration = inp.duration_s or (3600 if inp.synthetic_reference else _duration(inp.gps))
    if inp.synthetic_reference:
        observed = {}
        gps_stats = {'test_type': 'synthetic_reference'}
    else:
        log('=== 2. Загрузка скоростных наблюдений ===')
        observed, gps_stats = _observations(inp, net_root, edges, out, log)
    zones = _zones(out, inp, edges, adjacency, observed, log)
    reference_truth = None
    if inp.synthetic_reference:
        log('=== 2. Контрольный эксперимент с известным спросом ===')
        observed, reference_truth = _synthetic_observations(tools, net, edges, adjacency,
                                                            zones, out, log, duration)
    original_observed = len(observed)
    observed = {eid: values for eid, values in observed.items() if eid in edges}
    if not _exists(inp.taz):
        main_component = method.biggest_component(edges, adjacency)
        unused = len(observed) - len(set(observed) & main_component)
        if unused:
            log(f'Предупреждение: {unused} наблюдаемых дорог за пределами основной '
                'сильносвязной компоненты. Они исключены из оценки; это будет записано в отчёте.')
            observed = {eid: v for eid, v in observed.items() if eid in main_component}
    if len(observed) < 3:
        raise EstimateError('Слишком мало наблюдаемых дорог для проверки модели.')
    log(f'Наблюдаемые дороги в текущем графе: {len(observed)}/{original_observed}.')
    prior, paths = _initial(edges, adjacency, zones, observed,
                            None if inp.synthetic_reference else inp.prior, log,
                            inp.osm, net_root)
    method.matrix_xml(out / 'matrix_initial.xml', prior, duration)
    optimizable_roads = {edge for route in paths.values() for edge in route} & set(observed)
    log(f'Из {len(observed)} дорог с наблюдениями {len(optimizable_roads)} '
        'лежат на первоначальных кратчайших OD-маршрутах. Для остальных '
        'корректировка спроса может быть неэффективной.')
    current = prior.copy()
    history = []
    best_error = float('inf')
    best_coverage = 0
    best_iteration = 0
    best_demand = None
    log('=== 3. Итерационная калибровка: маршруты → SUMO → оценка скорости ===')
    for i in range(1, inp.iterations + 1):
        method.matrix_xml(out / f'iteration_{i:02d}.xml', current, duration)
        trips = out / f'iteration_{i:02d}.trips.xml'
        _write_trips(trips, current, paths, duration)
        result = _run_sumo(tools, out, net, trips, duration, f'iteration_{i:02d}', log)
        score, covered, residual = method.evaluate(observed, result['speeds'], edges)
        coverage = covered / len(observed)
        row = {'iteration': i, 'trips': sum(current.values()), 'routes': result['routed'],
               'speed_mae_kmh': round(score, 6), 'covered_roads': covered,
               'observed_roads': len(observed), 'coverage_fraction': round(coverage, 6)}
        history.append(row)
        log(f'Итерация {i}: MAE {score:.3f} км/ч; покрытие {covered}/{len(observed)}; '
            f'поездок {row["trips"]}.')
        if score < best_error - 1e-8:
            best_error = score
            best_iteration = i
            best_coverage = covered
            best_demand = current.copy()
            shutil.copyfile(trips, out / 'trips.trips.xml')
            shutil.copyfile(result['routes'], out / 'routes.rou.xml')
            shutil.copyfile(result['edgefile'], out / 'edge_speeds_best.xml')
            if result['tripinfo'].exists():
                shutil.copyfile(result['tripinfo'], out / 'tripinfo.xml')
            method.matrix_xml(out / 'matrix_taz.xml', current, duration)
        if i < inp.iterations:
            current = method.update_demand(current, prior, paths, residual, step=.65)
    if best_demand is None:
        raise EstimateError('Не удалось получить подходящую матрицу.')
    with (out / 'iterations.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(history[0]))
        writer.writeheader()
        writer.writerows(history)
    _matrix_csv(out, best_demand, zones)
    _save_config(out, duration)
    benchmark = {}
    if reference_truth is not None:
        pairs = set(best_demand) | set(reference_truth)
        error_abs = sum(abs(best_demand.get(p, 0)-reference_truth.get(p, 0)) for p in pairs)
        benchmark = {'reference_total': sum(reference_truth.values()),
                     'estimated_total': sum(best_demand.values()),
                     'od_l1_difference': error_abs,
                     'od_normalized_l1': round(error_abs/max(1, sum(reference_truth.values())), 6)}
    report = {
        'method': 'iterative_speed_calibration_experimental',
        'network': str(inp.network or inp.osm),
        'gps': str(inp.gps) if inp.gps else None,
        'gps_sources': gps_sources,
        'taz_source': str(inp.taz) if inp.taz else 'auto',
        'prior_source': str(inp.prior) if inp.prior and not inp.synthetic_reference else 'generated',
        'observations': gps_stats, 'observed_roads': len(observed),
        'duration_s': duration, 'zones': len(zones), 'runs': len(history),
        'observed_roads_before_component_filter': original_observed,
        'observed_roads_on_prior_routes': len(optimizable_roads),
        'best_iteration': best_iteration, 'best_speed_mae_kmh': round(best_error, 6),
        'best_covered_observed_edges': best_coverage,
        'best_coverage_fraction': round(best_coverage/len(observed), 6),
        'missing_road_penalty_kmh': method.MISSING_ROAD_PENALTY_KMH,
        'best_trips': sum(best_demand.values()),
        'initial_trips': sum(prior.values()),
        'initial_speed_mae_kmh': history[0]['speed_mae_kmh'],
        'improvement_kmh': round(history[0]['speed_mae_kmh'] - best_error, 6),
        'evaluation': 'weighted_absolute_speed_error_kmh_with_uncovered_penalty',
        'benchmark': benchmark,
        'completed_trip_statistics': _summary_info(out/'tripinfo.xml', duration),
        'warning': 'Автобусные скорости не определяют однозначно число и корреспонденции автомобилей.',
        'history_file': 'iterations.csv',
    }
    (out / 'report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    log(f'=== Готово: итерация {best_iteration}, MAE {best_error:.3f} км/ч, '
        f'покрытие {best_coverage}/{len(observed)} ===')
    return report


def apply_to_project(calibration: Path, project, log=print):
    root = Path(calibration)
    if not (root/'report.json').is_file():
        raise EstimateError('Нет отчёта успешно завершённой калибровки.')
    report = json.loads((root/'report.json').read_text(encoding='utf-8'))
    if report.get('observations', {}).get('test_type') == 'synthetic_reference':
        raise EstimateError('Контрольный эксперимент нельзя применять к реальному проекту. '
                            'Сначала выполните калибровку по GeoJSON.')
    network = project.network
    if not _exists(network):
        raise EstimateError('В проекте отсутствует исходная сеть.')
    current_hash = hashlib.sha256(Path(network).read_bytes()).hexdigest()
    calibrated = root/'network.net.xml'
    if str(network).endswith('.gz'):
        with gzip.open(network,'rb') as fd:
            comparable = hashlib.sha256(fd.read()).hexdigest()
    else:
        comparable = current_hash
    if comparable != hashlib.sha256(calibrated.read_bytes()).hexdigest():
        raise EstimateError('Сеть проекта изменилась после калибровки. '
                            'Сначала повторите расчёт для актуальной сети.')
    if not (root/'matrix_taz.xml').is_file() or not (root/'sumo.add.xml').is_file():
        raise EstimateError('Отсутствуют файлы лучшей матрицы или TAZ.')
    from datetime import datetime
    backup = project.root / ('backup_before_calibration_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    backup.mkdir(parents=True)
    for name in ('matrix_taz.xml', 'sumo.add.xml', 'sumo.add.xml.membership.json',
                 'trips.trips.xml', 'routes.rou.xml', 'sumo.sumocfg'):
        dest = project.root / name
        if dest.exists():
            shutil.copy2(dest, backup / name)
    shutil.copy2(root/'matrix_taz.xml', project.matrix)
    shutil.copy2(root/'sumo.add.xml', project.taz)
    (project.root/'sumo.add.xml.membership.json').unlink(missing_ok=True)
    for name in ('trips.trips.xml', 'routes.rou.xml', 'sumo.sumocfg'):
        (project.root/name).unlink(missing_ok=True)
    log('Применена лучшая оценочная матрица. Текущие файлы сохранены: ' + str(backup))
    log('Нажмите «ПОДГОТОВИТЬ МОДЕЛЬ», чтобы пересчитать маршруты через od2trips.')
    return report


def _trip_files(project_root: Path):
    trips = project_root / 'trips.trips.xml'
    if not trips.is_file():
        raise EstimateError('Нет trips.trips.xml. Сначала подготовьте модель.')
    return trips


def compare_networks(source_network: Path, alternative: Path | list[Path], trips: Path,
                     output: Path, sumo_bin=None, log=print):
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise EstimateError('Папка сравнения не должна содержать старых результатов.')
    output.mkdir(parents=True, exist_ok=True)
    tools = {name: method.executable(name, sumo_bin) for name in ('duarouter', 'sumo')}
    alternatives = list(alternative) if isinstance(alternative, (list, tuple)) else [alternative]
    if not alternatives or len(alternatives) > 25:
        raise EstimateError('Выберите от 1 до 25 дополнительных дорожных сетей.')
    if not _exists(source_network) or any(not _exists(p) for p in alternatives) or not _exists(trips):
        raise EstimateError('Для сравнения необходимы все сети и файл исходных поездок.')
    root = ET.parse(trips).getroot()
    n = len(list(root.iter('trip')))
    if n == 0:
        raise EstimateError('Исходный файл поездок пуст.')
    latest_depart = max(float(el.get('depart', 0)) for el in root.iter('trip'))
    duration = max(900, math.ceil((latest_depart + 1)/60)*60)
    shutil.copy2(trips, output/'trips.trips.xml')
    files = []
    for k, src in enumerate([Path(source_network)] + [Path(p) for p in alternatives]):
        label = chr(65+k)
        dest = output/f'network_{label}.net.xml'
        if src.suffix.lower() in ('.osm', '.gz') and '.net.xml' not in src.name:
            if src.name.endswith('.osm') or src.name.endswith('.osm.gz'):
                method.invoke([method.executable('netconvert', sumo_bin), '--osm-files',
                               str(src.resolve()), '-o', str(dest.resolve())], output, 1200)
            else:
                with gzip.open(src,'rb') as fd, dest.open('wb') as out:
                    shutil.copyfileobj(fd, out)
        elif src.suffix == '.gz':
            with gzip.open(src,'rb') as fd, dest.open('wb') as out:
                shutil.copyfileobj(fd, out)
        else:
            shutil.copy2(src, dest)
        _, roads, adjacency = load_network(dest)
        required = {e.get('from') for e in root.iter('trip')} | {e.get('to') for e in root.iter('trip')}
        missing = required - set(roads)
        if missing:
            raise EstimateError(f'Сеть {label}: отсутствуют исходные дороги поездок: '
                                + ', '.join(sorted(missing)[:10]) + '. Сохраните внешние въезды и выезды.')
        result = _run_sumo(tools, output, dest, output/'trips.trips.xml',
                           duration, f'compare_{label}', log)
        stats = _summary_info(result['tripinfo'], duration)
        stats.update({'variant': label, 'network_path': str(src), 'demand': n, 'routes': result['routed'],
                      'speed_roads': len(result['speeds'])})
        files.append(stats)
    with (output/'comparison.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(files[0]))
        writer.writeheader()
        writer.writerows(files)
    report = {'type':'road_network_comparison_fixed_demand', 'variants': files,
              'note':'Одинаковые поездки и времена отправления; в каждой сети маршруты построены заново.'}
    (output/'comparison.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    log('Сравнение готово: ' + str(output/'comparison.csv'))
    return report
