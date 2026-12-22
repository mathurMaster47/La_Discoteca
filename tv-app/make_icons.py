# Generates icon.png (80x80) and largeIcon.png (130x130) - dark neon disc
import struct, zlib, math
def png(path,size):
    rows=[]
    for y in range(size):
        row=bytearray([0])
        for x in range(size):
            cx,cy=(x-size/2)/(size/2),(y-size/2)/(size/2)
            r=math.hypot(cx,cy)
            if r<0.18: px=(255,45,149)
            elif r<0.85:
                t=(math.atan2(cy,cx)+math.pi)/(2*math.pi)
                px=(int(20+60*t),int(10+40*(1-t)),int(60+120*t))
                if abs(r-0.55)<0.03: px=(0,229,255)
            else: px=(8,8,18)
            row+=bytes(px)
        rows.append(bytes(row))
    raw=b''.join(rows)
    def chunk(t,d):
        c=struct.pack('>I',len(d))+t+d
        return c+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
    data=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',size,size,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(raw))+chunk(b'IEND',b'')
    open(path,'wb').write(data)
png('icon.png',80); png('largeIcon.png',130)
print('icons done')
