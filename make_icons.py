import struct,zlib
from pathlib import Path
def chunk(t,b):
    return struct.pack('>I',len(b))+t+b+struct.pack('>I',zlib.crc32(t+b)&0xffffffff)
for n in (192,512):
    data=[]
    for y in range(n):
        row=bytearray([0])
        for x in range(n):
            a=x/n;b=y/n
            letter=(.30<a<.41 and .22<b<.79) or (.30<a<.72 and .22<b<.34) or (.30<a<.62 and .45<b<.56)
            gold=(a-.70)**2+(b-.72)**2<.045**2
            row.extend((181,138,81) if gold else (246,245,239) if letter else (49,91,77))
        data.append(row)
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',n,n,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(b''.join(data),9))+chunk(b'IEND',b'')
    Path(f'public/icon-{n}.png').write_bytes(png)
