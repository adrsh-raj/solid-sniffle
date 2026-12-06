"""Generate explicitly synthetic Upstox-format observations and reference records."""
import argparse
from datetime import date,timedelta
import hashlib
import json
import math
from pathlib import Path


def generate(directory):
    root=Path(directory)
    root.mkdir(parents=True,exist_ok=False)
    day=date(2024,1,1)
    sessions=[]
    archives=[]
    for i in range(255):
        while day.weekday()>=5:
            day+=timedelta(days=1)
        d=day.isoformat()
        sessions.append(d)
        for j in range(8):
            symbol=f'FIX-{j}'
            ratio=2 if i==70 and j==2 else 1
            scale=2 if i>=70 and j==2 else 1
            price=round(100*math.exp(.0003*i+.055*math.sin(i/12+j)+.01*math.cos(i/4+j/2))/scale,2)
            closing=round(price*(1+.005*math.cos(i+j)),2)
            row=[d+'T00:00:00+05:30',price,max(price,closing),min(price,closing),closing,(200000+j*50000)*scale]
            raw=json.dumps(dict(status='success',data=dict(candles=[row]))).encode()
            filename=f'{d}-{symbol}.json'
            (root/filename).write_bytes(raw)
            stamp=d+'T15:45:00+05:30'
            ref=dict(member=(j!=7 if i<100 else j!=0),sector='BC'[j%2],shares_per_old=ratio,
                     cash_per_old=.5 if i==95 and j==3 else 0,source='synthetic membership',
                     action_source='synthetic ledger',available_at=stamp)
            archives.append(dict(id=symbol,file=filename,sha256=hashlib.sha256(raw).hexdigest(),
                                 received_at=stamp,reference={d:ref}))
        day+=timedelta(days=1)
    manifest=root/'manifest.json'
    manifest.write_text(json.dumps(dict(provider='upstox',kind='synthetic',sessions=sessions,
                                       calendar_source='synthetic weekdays',archives=archives)))
    return manifest


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('new_directory')
    print(generate(cli.parse_args().new_directory))
