from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import gzip
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET


def _open_text(path: Path):
    return gzip.open(path, 'rt', encoding='utf-8') if str(path).lower().endswith('.gz') else open(path, encoding='utf-8')


def _solve3(mat, rhs):
    a = [list(map(float, mat[i])) + [float(rhs[i])] for i in range(3)]
    for i in range(3):
        best = max(range(i, 3), key=lambda r: abs(a[r][i]))
        if abs(a[best][i]) < 1e-10:
            raise ValueError('Не удаётся определить преобразование координат: точки вырождены.')
        a[i], a[best] = a[best], a[i]
        div = a[i][i]
        for c in range(i, 4):
            a[i][c] /= div
        for r in range(3):
            if r == i:
                continue
            mul = a[r][i]
            for c in range(i, 4):
                a[r][c] -= mul * a[i][c]
    return [a[i][3] for i in range(3)]


class GeoTransformer:
    def __init__(self, func, method, rms=0.0):
        self.func = func
        self.method = method
        self.rms_m = rms

    def __call__(self, lon: float, lat: float):
        return self.func(lon, lat)


def build_transformer(osm_path: Path | None, network_root: ET.Element) -> GeoTransformer:

    junctions = {}
    for j in network_root.findall('junction'):
        jid = j.get('id', '')
        if jid and not jid.startswith(':') and j.get('x') and j.get('y'):
            junctions[jid] = (float(j.get('x')), float(j.get('y')))
    matches = []
    if osm_path and Path(osm_path).is_file():
        with _open_text(Path(osm_path)) as fd:
            for _, element in ET.iterparse(fd, events=('end',)):
                if element.tag == 'node':
                    rec = junctions.get(element.get('id'))
                    if rec and 'lon' in element.attrib and 'lat' in element.attrib:
                        matches.append((float(element.get('lon')), float(element.get('lat')), *rec))
                element.clear()
    if len(matches) >= 3:
        try:
            lon0 = sum(a for a, b, x, y in matches) / len(matches)
            lat0 = sum(b for a, b, x, y in matches) / len(matches)
            lat_radians = math.radians(lat0)
            xm_per_degree = 111320 * math.cos(lat_radians)
            ym_per_degree = 111132
            xx = [(lon - lon0)*xm_per_degree for lon, lat, x, y in matches]
            yy = [(lat - lat0)*ym_per_degree for lon, lat, x, y in matches]
            sx = sum(xx);sy = sum(yy)
            n = len(matches)
            mat = [[sum(a*a for a in xx), sum(a*b for a,b in zip(xx, yy)),sx],
                   [sum(a*b for a,b in zip(xx, yy)),sum(b*b for b in yy),sy],
                   [sx,sy,n]]
            xcoef = _solve3(mat, [sum(a*row[2] for a,row in zip(xx,matches)),
                                  sum(b*row[2] for b,row in zip(yy,matches)),
                                  sum(row[2] for row in matches)])
            ycoef = _solve3(mat, [sum(a*row[3] for a,row in zip(xx,matches)),
                                  sum(b*row[3] for b,row in zip(yy,matches)),
                                  sum(row[3] for row in matches)])
            def transform(lon, lat):
                ax=(lon-lon0)*xm_per_degree; ay=(lat-lat0)*ym_per_degree
                return (xcoef[0]*ax+xcoef[1]*ay+xcoef[2],
                        ycoef[0]*ax+ycoef[1]*ay+ycoef[2])
            errors = [math.hypot(transform(lon,lat)[0]-x,transform(lon,lat)[1]-y)
                      for lon,lat,x,y in matches]
            rms=math.sqrt(sum(e*e for e in errors)/len(errors))
            if rms <= 35.0:
                return GeoTransformer(transform, f'OSM узлы → SUMO ({len(matches)} пар)', rms)
        except (ValueError, ZeroDivisionError):
            pass


    loc=network_root.find('location')
    if loc is not None:
        projection=loc.get('projParameter', '')
        try:
            from pyproj import CRS, Transformer
            if projection and projection not in ('!', '-', 'Simple'):
                projector=Transformer.from_crs(CRS.from_epsg(4326),CRS.from_user_input(projection),always_xy=True)
                offx,offy=map(float,loc.get('netOffset','0,0').split(','))
                return GeoTransformer(lambda lon,lat: (projector.transform(lon,lat)[0]+offx,
                                                        projector.transform(lon,lat)[1]+offy),
                                      'SUMO projParameter / pyproj')
        except (ImportError, ValueError, TypeError):
            pass
    raise ValueError(
        'Не удалось перевести GPS-координаты в координаты сети SUMO. '
        'Для этого приложите исходный OSM той же сети (с совпадающими узлами) '
        'либо установите необязательный пакет pyproj: pip install pyproj. '
        'Без GPS данные OSM обрабатываются нормально.')


def _date(text: str):
    if not text:
        return None
    if isinstance(text,(int,float)):
        return datetime.fromtimestamp(text)
    for fmt in ('%d.%m.%Y %H:%M:%S','%Y-%m-%dT%H:%M:%S%z','%Y-%m-%dT%H:%M:%S',
                '%Y-%m-%d %H:%M:%S','%Y-%m-%dT%H:%M:%SZ'):
        try:
            return datetime.strptime(str(text),fmt)
        except ValueError:
            pass
    return None


def load_gps_points(path: Path):

    path=Path(path)
    if path.suffix.lower() in ('.jsonl','.ndjson'):
        with _open_text(path) as fd:
            entries=(json.loads(line) for line in fd if line.strip())
            for obj in entries:
                if obj.get('type')=='FeatureCollection':
                    for f in obj.get('features',[]):
                        rec=_point(f)
                        if rec:yield rec
                else:
                    rec=_point(obj)
                    if rec:yield rec
    else:
        with _open_text(path) as fd:
            content=json.load(fd)
        items=content.get('features',[]) if content.get('type')=='FeatureCollection' else [content]
        for f in items:
            rec=_point(f)
            if rec:yield rec


def _point(feature):

    geo=feature.get('geometry') or {}
    if geo.get('type')!='Point':
        return None
    coord=geo.get('coordinates') or []
    if len(coord)<2:
        return None
    p=feature.get('properties') or {}
    try:
        lon,lat=float(coord[0]),float(coord[1])
        velocity=float(p.get('speed',p.get('speed_kmh',float('nan'))))
        heading=float(p.get('dir', p.get('heading',float('nan'))))
    except (TypeError, ValueError):
        return None
    if not all(map(math.isfinite,(lon,lat,velocity))) or not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    if not (0.0 <= velocity <= 115.0):
        return None
    return (lon,lat,velocity,heading,str(p.get('id',p.get('vehicle_id',''))),_date(p.get('time',p.get('timestamp',''))))


class RoadIndex:
    def __init__(self, edges: dict, cell=100.0):
        self.cell=cell
        self.cells=defaultdict(list)
        for eid,edge in edges.items():
            pts=edge.shape
            if len(pts)<2:
                continue
            for a,b in zip(pts,pts[1:]):
                xmin,xmax=sorted((a[0],b[0]));ymin,ymax=sorted((a[1],b[1]))
                x0=math.floor(xmin/cell);x1=math.floor(xmax/cell)
                y0=math.floor(ymin/cell);y1=math.floor(ymax/cell)
                for cx in range(x0,x1+1):
                    for cy in range(y0,y1+1):
                        self.cells[(cx,cy)].append((eid,a,b))

    @staticmethod
    def _distance_and_heading(p,a,b):
        dx=b[0]-a[0];dy=b[1]-a[1]; norm=dx*dx+dy*dy
        if norm<1e-8:
            return math.hypot(p[0]-a[0],p[1]-a[1]),float('nan')
        t=max(0.,min(1.,((p[0]-a[0])*dx+(p[1]-a[1])*dy)/norm))
        dist=math.hypot(p[0]-(a[0]+t*dx),p[1]-(a[1]+t*dy))
        heading=math.degrees(math.atan2(dx,dy))%360
        return dist,heading

    def nearest(self,x,y,heading=float('nan'),radius=35.):
        cell=self.cell
        bx,by=math.floor(x/cell),math.floor(y/cell)
        search=range(-math.ceil(radius/cell)-1,math.ceil(radius/cell)+2)
        result=None
        seen=set()
        for dx in search:
            for dy in search:
                for eid,a,b in self.cells.get((bx+dx,by+dy),[]):
                    key=(eid,a,b)
                    if key in seen:continue
                    seen.add(key)
                    distance,road_dir=self._distance_and_heading((x,y),a,b)
                    if distance>radius:continue
                    penalty=0.0
                    if math.isfinite(heading):
                        angular=abs((heading-road_dir+180)%360-180)
                        if angular>75:continue
                        penalty=angular*0.12
                    score=distance+penalty
                    if result is None or score<result[0]:
                        result=(score,eid,distance)
        return None if result is None else (result[1],result[2])


def analyze_gps(path, osm_path, network_root, edges, minimum_samples=3):
    gps_points=list(load_gps_points(path))
    transform=build_transformer(osm_path,network_root)
    index=RoadIndex(edges)
    measured=defaultdict(list)
    n_matches=0
    stationary_matched=0
    unique=set()
    for lon,lat,speed,heading,vehicle_id,dt in gps_points:
        dedup=(vehicle_id,dt,round(lon,6),round(lat,6))
        if dt is not None and dedup in unique:continue
        unique.add(dedup)
        x,y=transform(lon,lat)
        match=index.nearest(x,y,heading)
        if match is None:continue
        eid,dist=match
        measured[eid].append((speed,dist))
        n_matches+=1
        if speed < 3.0:
            stationary_matched += 1
    speeds={}
    for eid,values in measured.items():
        if len(values)>=minimum_samples:
            speeds[eid]={'mean_bus_kmh':sum(v for v,d in values)/len(values),
                         'samples':len(values),
                         'mean_snap_m':sum(d for v,d in values)/len(values)}
    return {'total_valid_points':len(gps_points), 'matched_points':n_matches,
            'stationary_matched_points': stationary_matched,
            'speed_edges':speeds, 'coordinate_method':transform.method,
            'coordinate_rms_m':round(transform.rms_m,3)}
