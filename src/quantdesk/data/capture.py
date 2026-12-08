"""Capture an actual Upstox V3 daily response outside Git."""
import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import quote
from urllib.request import Request, urlopen

from .credentials import access_token
from .upstox import inspect


def capture(isin, start, end, store, opener=urlopen):
    if len(isin)!=12 or not isin.startswith('IN') or not isin.isalnum():
        raise ValueError('Provide a 12-character equity ISIN')
    if not date.fromisoformat(start)<=date.fromisoformat(end)<date.today():
        raise ValueError('Request completed daily sessions only')
    url=f"https://api.upstox.com/v3/historical-candle/{quote('NSE_EQ|'+isin,safe='')}/days/1/{end}/{start}"
    req=Request(url,headers={'Accept':'application/json','Content-Type':'application/json',
                             'User-Agent':'quantdesk/1.0'})
    token=access_token()
    if token:
        req.add_header('Authorization','Bearer '+token)
    with opener(req,timeout=20) as response:
        raw=response.read()
    received=datetime.now(timezone.utc).isoformat()
    snap=inspect(raw,received)
    root=Path(store)
    root.mkdir(parents=True,exist_ok=True)
    dest=root/(snap.sha256+'.json')
    with tempfile.NamedTemporaryFile(dir=root,delete=False) as f:
        temp=Path(f.name)
    try:
        temp.write_bytes(raw)
        try:
            os.link(temp,dest)
        except FileExistsError:
            if dest.read_bytes()!=raw:
                raise ValueError('Stored digest conflict')
    finally:
        temp.unlink(missing_ok=True)
    return dict(id=isin,file=dest.name,sha256=snap.sha256,received_at=received,url=url)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for field in ('isin','start','end','store'):
        p.add_argument(field)
    a=p.parse_args()
    print(json.dumps(capture(a.isin,a.start,a.end,a.store)))
