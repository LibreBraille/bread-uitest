#!/usr/bin/env python3
# Decode raw /dev/brailledisplay cell bytes -> computer-braille ASCII.
# bit0=dot1 .. bit7=dot8 ; computer braille (en-us-comp8) is ~1:1 char<->cell.
import sys, re, os
TDIR = os.environ.get("BRAILLE_TABLES","")
def dots_to_mask(s):
    s=s.strip()
    if s=='0': return 0
    m=0
    for ch in s:
        if ch.isdigit() and ch!='0':
            m |= 1<<(int(ch)-1)
    return m
OPS={'space','sign','punctuation','math','letter','lowercase','uppercase',
     'digit','litdigit','grouping','begword','midword'}
def load(path, m2c):
    with open(path,encoding='utf-8',errors='replace') as f:
        for line in f:
            line=line.rstrip('\n')
            if not line or line.lstrip().startswith('#'): continue
            parts=line.split()
            if not parts: continue
            op=parts[0]
            if op=='include' and len(parts)>=2:
                ip=os.path.join(TDIR,parts[1])
                if os.path.exists(ip): load(ip,m2c)
                continue
            if len(parts)<3: continue
            if op not in OPS: continue
            chtok=parts[1]; dots=parts[2]
            if chtok.startswith('\\x'):
                try: ch=chr(int(chtok[2:],16))
                except: continue
            elif chtok=='\\t': ch='\t'
            elif chtok=='\\s': ch=' '
            elif len(chtok)==1: ch=chtok
            else: continue
            if not re.fullmatch(r'[0-8]+',dots): continue
            m2c.setdefault(dots_to_mask(dots),ch)
m2c={}
if TDIR and os.path.exists(os.path.join(TDIR,'en-us-comp8.ctb')):
    load(os.path.join(TDIR,'en-us-comp8.ctb'),m2c)
m2c.setdefault(0,' ')
def decode_byte(b):
    if b in m2c:
        c=m2c[b]
        return c if (c.isprintable() and c!='\t') else '·'
    return chr(0x2800+b)
def decode(data):
    return ''.join(decode_byte(b) for b in data)

def frames(data, width=None):
    import os
    w = width or int(os.environ.get("BRAILLE_CELLS","20"))
    if w<=0 or len(data)%w: return [data]        # not a clean multiple -> one blob
    return [data[i:i+w] for i in range(0,len(data),w)]

if __name__=='__main__':
    print(f"[map] {len(m2c)} cell->char entries from {TDIR}",file=sys.stderr)
    data=open(sys.argv[1],'rb').read() if len(sys.argv)>1 else sys.stdin.buffer.read()
    fr=frames(data)
    print(f"len={len(data)} = {len(fr)} frame(s) x {len(fr[0]) if fr else 0} cells",file=sys.stderr)
    for i,f in enumerate(fr):
        tag = 'display' if i==len(fr)-1 else f'frame{i}'
        print(f"{tag}: |{decode(f)}|")
