"""Join Upstox archives to a dated session calendar and corporate-action evidence."""
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from .upstox import inspect, instant


@dataclass(frozen=True)
class Bar:
    opening: float
    close: float
    volume: int
    member: bool
    sector: str
    ratio: float
    dividend: float
    available: object


def load(path):
    path = Path(path)
    raw = path.read_bytes()
    manifest = json.loads(raw)
    if manifest['provider'] != 'upstox' or not manifest['calendar_source']:
        raise ValueError('Upstox archives and a referenced exchange calendar are required')
    days = manifest['sessions']
    if days != sorted(set(days)) or not days:
        raise ValueError('Invalid calendar')
    for day in days:
        date.fromisoformat(day)
    panel = {day:{} for day in days}
    fixture = manifest['kind'] == 'synthetic'
    if not fixture and manifest['kind'] != 'historical':
        raise ValueError('Unknown dataset kind')
    for archive in manifest['archives']:
        name = archive['id']
        source = (path.parent / archive['file']).resolve()
        if not source.is_relative_to(path.parent.resolve()):
            raise ValueError('Archive outside bundle')
        data = source.read_bytes()
        snap = inspect(data, archive['received_at'])
        if snap.sha256 != archive['sha256']:
            raise ValueError('Upstox archive digest mismatch')
        for c in json.loads(data)['data']['candles']:
            day = instant(c[0]).astimezone(ZoneInfo('Asia/Kolkata')).date().isoformat()
            if day not in panel:
                raise ValueError('Candle outside calendar')
            if name in panel[day]:
                raise ValueError('Duplicate instrument session')
            ref = archive['reference'][day]
            if type(ref['member']) is not bool or not ref['sector'] or not ref['source'] or not ref['action_source']:
                raise ValueError('Missing membership, sector or action evidence')
            ratio,dividend = float(ref['shares_per_old']),float(ref['cash_per_old'])
            if not math.isfinite(ratio) or not math.isfinite(dividend) or ratio<=0 or dividend<0:
                raise ValueError('Invalid split, bonus or cash distribution')
            available = max(instant(ref['available_at']),snap.received)
            panel[day][name] = Bar(float(c[1]),float(c[4]),c[5],ref['member'],ref['sector'],
                                   ratio,dividend,available)
    for day,rows in panel.items():
        if not rows or (not fixture and sum(b.member for b in rows.values())!=200):
            raise ValueError('Incomplete membership on '+day)
    return panel, fixture, hashlib.sha256(raw).hexdigest()


class View:
    def __init__(self,panel,days,index):
        self.day = days[index]
        cutoff = instant(self.day+'T16:00:00+05:30')
        self._rows = {d:{k:v for k,v in panel[d].items() if v.available<=cutoff}
                      for d in days[:index+1]}

    def rows(self, day):
        if day>self.day:
            raise ValueError('Future observation requested')
        return self._rows[day].copy()
