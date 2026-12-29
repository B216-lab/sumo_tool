from __future__ import annotations

from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
import gzip
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Callable
import xml.etree.ElementTree as ET

from app.core.auto_taz import generate_grid_taz, membership_path
from .gps import analyze_gps, build_transformer

Log = Callable[[str], None]


class EstimateError(RuntimeError):
    pass


@dataclass(frozen=True)
class Params:
    osm: Path | None
    network: Path | None
    taz: Path | None
    gps: Path | None
    counts_csv: Path | None
    out_dir: Path
    sumo_bin: Path | None = None
    rows: int = 2
    cols: int = 2
    total_trips: int = 500
    duration_s: int = 3600
    beta_per_min: float = 0.07
    gps_blend: float = 0.0


@dataclass
class Edge:
    id: str
    frm: str
    to: str
    length: float
    speed_mps: float
    lanes: int
    road_type: str
    shape: list[tuple[float,float]]


def _read_xml(path: Path):
    with (gzip.open(path,'rb') if str(path).lower().endswith('.gz') else open(path,'rb')) as fd:
        return ET.parse(fd).getroot()


def _passenger(lane):
    allow=lane.get('allow','').split()
    disallow=lane.get('disallow','').split()
    return 'passenger' not in disallow and (not allow or 'passenger' in allow)


def load_network(path):
    root=_read_xml(Path(path))
    if root.tag!='net':
        raise EstimateError('Указанный файл не является сетью SUMO (*.net.xml).')
    edges={}
    allowed_indices={}
    for el in root.findall('edge'):
        eid=el.get('id','')
        if not eid or eid.startswith(':') or el.get('function')=='internal':
            continue
        lanes=[lane for lane in el.findall('lane') if _passenger(lane)]
        if not lanes or not el.get('from') or not el.get('to'):
            continue
        lane=lanes[0]
        try:
            shape=[tuple(map(float,p.split(','))) for p in lane.get('shape','').split()]
            length=float(lane.get('length','0'))
            speed=float(lane.get('speed','0'))
        except ValueError:
            continue
        if len(shape)<2 or speed<=0 or length<=0:
            continue
        edges[eid]=Edge(eid,el.get('from'),el.get('to'),length,speed,len(lanes),
                        el.get('type',''),shape)
        allowed_indices[eid]={lane.get('index','0') for lane in lanes}
    if not edges:
        raise EstimateError('Нет доступных легковым автомобилям дорог в сети SUMO.')
    adj=defaultdict(set)
    for el in root.findall('connection'):
        a,b=el.get('from'),el.get('to')
        if a in edges and b in edges:

            if (el.get('fromLane','0') in allowed_indices[a]
                    and el.get('toLane','0') in allowed_indices[b]):
                adj[a].add(b)
    return root, edges, {a:sorted(v) for a,v in adj.items()}


def parse_taz(path,edges):
    root=_read_xml(Path(path))
    zones={}
    invalid=[]
    for z in root.iter('taz'):
        zid=z.get('id','').strip()
        if not zid or zid in zones:
            raise EstimateError('Некорректный или дублирующийся ID зоны TAZ.')
        default=z.get('edges','').split()
        sources=sorted(set(default + [el.get('id') for el in z.findall('tazSource') if el.get('id')]))
        sinks=sorted(set(default + [el.get('id') for el in z.findall('tazSink') if el.get('id')]))
        missing=set(sources+sinks)-set(edges)
        if missing:
            invalid.extend(f'{zid}: {x}' for x in sorted(missing))
            raise EstimateError('TAZ ссылаются на отсутствующие дороги: '+', '.join(invalid[:8]) +
                                '. Нужна точно та же сеть SUMO, для которой создавались TAZ.')
        sources=[x for x in sources if x in edges]
        sinks=[x for x in sinks if x in edges]
        if not sources or not sinks:
            raise EstimateError(f'В зоне {zid} нет пригодных Source/Sink на данной сети.')
        raw=[]
        for p in z.get('shape','').split():
            try:
                x,y=map(float,p.split(','));raw.append((x,y))
            except ValueError:
                continue
        coords=raw or [p for eid in set(sources+sinks) for p in edges[eid].shape]
        center=(sum(p[0] for p in coords)/len(coords),sum(p[1] for p in coords)/len(coords))
        zones[zid]={'sources':sources,'sinks':sinks,'center':center,'polygon':raw}
    if not zones:
        raise EstimateError('Файл TAZ не содержит зон.')
    if invalid:
        raise EstimateError('TAZ ссылаются на отсутствующие дороги: '+', '.join(invalid[:8]) +
                            '. Нужно использовать ту же сеть SUMO, для которой создавались TAZ.')
    return zones


def allocate_by_weights(scores, total):
    if total<=0 or not scores or sum(scores.values())<=0:
        raise EstimateError('Невозможно распределить спрос: нет достижимых OD-пар или нулевая интенсивность.')
    mass=sum(scores.values())
    exact={pair: total*value/mass for pair,value in scores.items()}
    result={pair:math.floor(x) for pair,x in exact.items()}
    left=total-sum(result.values())
    order=sorted(exact,key=lambda p:(-(exact[p]-result[p]),p))
    for pair in order[:left]:
        result[pair]+=1
    return {p:n for p,n in result.items() if n>0}


def _dijkstra(edges,adj,sources,speeds):
    distance={}
    parents={}
    heap=[]
    for eid in sources:
        val=edges[eid].length/max(speeds[eid],.1)
        if val<distance.get(eid,float('inf')):
            distance[eid]=val;parents[eid]=None;heapq.heappush(heap,(val,eid))
    while heap:
        t,eid=heapq.heappop(heap)
        if t!=distance[eid]:continue
        for dest in adj.get(eid,[]):
            nd=t+edges[dest].length/max(speeds[dest],.1)
            if nd<distance.get(dest,float('inf')):
                distance[dest]=nd;parents[dest]=eid
                heapq.heappush(heap,(nd,dest))
    return distance,parents


def _path_to(parents,dest):
    path=[]
    current=dest
    while current is not None:
        path.append(current)
        current=parents.get(current)
    return list(reversed(path))


def calc_zone_routes(edges,adj,zones,gps_stats,blend=0):
    speeds={eid:e.speed_mps for eid,e in edges.items()}
    adjusted=0
    if gps_stats and blend>0:
        for eid,obs in gps_stats['speed_edges'].items():
            if eid not in edges:continue
            road=speeds[eid]
            bus=max(road*.4,min(road*1.1,obs['mean_bus_kmh']/3.6))
            speeds[eid]=(1-blend)*road+blend*bus
            adjusted+=1
    costs={}; routes={}
    for origin,z in zones.items():
        dist, parents=_dijkstra(edges,adj,z['sources'],speeds)
        for target,other in zones.items():
            if origin==target:continue
            attainable=[(dist[e],e) for e in other['sinks'] if e in dist]
            if not attainable:continue
            secs,end_edge=min(attainable)
            costs[(origin,target)]=secs/60
            routes[(origin,target)]=_path_to(parents,end_edge)
    return costs,routes,adjusted



def _zone_for_point(x,y,zones):


    contained=[]
    for zid,z in zones.items():
        poly=z['polygon']
        if len(poly)>2 and _inside((x,y),poly):
            contained.append(zid)
    candidates=contained if contained else list(zones)
    return min(candidates,key=lambda zid: ((zones[zid]['center'][0]-x)**2+
                                            (zones[zid]['center'][1]-y)**2,zid))


def _inside(point,poly):
    x,y=point;hit=False
    for a,b in zip(poly,poly[1:]+poly[:1]):
        x1,y1=a;x2,y2=b
        if (y1>y)!=(y2>y):
            cross=x1+(y-y1)*(x2-x1)/(y2-y1)
            if x<cross:hit=not hit
    return hit


def _tag_weights(tags):

    origin=dest=0.0
    if tags.get('building') and tags['building']!='no':
        kind=tags['building']
        if kind in ('residential','apartments','house','detached','semidetached_house','terrace','yes'):
            origin+=2.0;dest+=.6
        elif kind in ('commercial','office','retail','industrial','warehouse'):
            origin+=.5;dest+=2.5
        else:
            origin+=.5;dest+=1.0
    if tags.get('shop'):
        origin+=.1;dest+=3.0
    if tags.get('office'):
        origin+=.3;dest+=2.5
    if tags.get('amenity') in ('school','university','college','hospital','clinic','marketplace','restaurant','bank'):
        origin+=.2;dest+=3.0
    if tags.get('landuse') in ('residential','commercial','industrial','retail'):
        if tags['landuse']=='residential':origin+=2.;dest+=.3
        else:origin+=.3;dest+=2.
    return origin,dest


def osm_activity(osm_path,network_root,edges,zones,log):
    result={z:{'origin_poi':0.,'dest_poi':0.,'feature_count':0} for z in zones}
    if not osm_path or not osm_path.is_file():
        return result,0


    points={}
    try:
        opener=lambda: gzip.open(osm_path,'rb') if str(osm_path).lower().endswith('.gz') else open(osm_path,'rb')
        with opener() as fd:
            parser=ET.iterparse(fd,events=('start','end'))
            root_tag=None
            for event,el in parser:
                if root_tag is None:
                    root_tag=el
                if event!='end':continue
                if el.tag=='node' and el.get('lon') and el.get('lat'):
                    points[el.get('id')]=(float(el.get('lon')),float(el.get('lat')))
                if el.tag in ('node','way','relation'):
                    el.clear()
                    root_tag.clear()
        tr=build_transformer(osm_path,network_root)
        n=0
        with opener() as fd:
            parser=ET.iterparse(fd,events=('start','end'))
            root_tag=None
            for event,el in parser:
                if root_tag is None:
                    root_tag=el
                if event!='end':continue
                if el.tag in ('node','way'):


                    tags={k.get('k'):k.get('v') for k in el.findall('tag')}
                    a,b=_tag_weights(tags)
                    if a or b:
                        if el.tag=='node':
                            coords=[points[el.get('id')]] if el.get('id') in points else []
                        else:
                            coords=[points[e.get('ref')] for e in el.findall('nd') if e.get('ref') in points]
                        if coords:
                            lon=sum(x for x,y in coords)/len(coords)
                            lat=sum(y for x,y in coords)/len(coords)
                            x,y=tr(lon,lat)
                            zid=_zone_for_point(x,y,zones)
                            result[zid]['origin_poi']+=a
                            result[zid]['dest_poi']+=b
                            result[zid]['feature_count']+=1
                            n+=1
                    el.clear()
                    root_tag.clear()
                elif el.tag=='relation':
                    el.clear();root_tag.clear()
        log(f'OSM: найдены и распределены по зонам {n} объектов активности.')
        return result,n
    except (OSError,ValueError,ET.ParseError,TypeError) as exc:
        log(f'ВНИМАНИЕ: OSM POI/застройку не удалось распределить ({exc}). Используем дорожные признаки.')
        return {z:{'origin_poi':0.,'dest_poi':0.,'feature_count':0} for z in zones},0


def zone_activity(edges,zones,osm_features):
    base={z:0. for z in zones}
    counts={z:0 for z in zones}
    for edge in edges.values():
        cx=sum(p[0] for p in edge.shape)/len(edge.shape)
        cy=sum(p[1] for p in edge.shape)/len(edge.shape)
        zid=_zone_for_point(cx,cy,zones)


        weight=1.0
        etype=edge.road_type.lower()
        if 'motorway' in etype:weight=.4
        elif 'trunk' in etype:weight=.6
        elif 'primary' in etype:weight=.85
        elif 'service' in etype:weight=.3
        elif 'residential' in etype:weight=1.2
        base[zid]+=edge.length/1000*weight
        counts[zid]+=1
    origin={};dest={};details={}
    for zid in zones:
        f=osm_features[zid]
        road=max(.3,base[zid])
        origin[zid]=road+f['origin_poi']
        dest[zid]=road+f['dest_poi']
        details[zid]={'road_proxy':round(road,3),'passenger_edges_approx':counts[zid],
                      'osm_objects':f['feature_count'],
                      'origin_proxy':round(origin[zid],3),
                      'destination_proxy':round(dest[zid],3)}
    return origin,dest,details


