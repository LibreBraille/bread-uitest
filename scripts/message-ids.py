#!/usr/bin/env python3
"""The firmware's message ids: the gettext catalogs its UI translates labels with.

Any label an app shows that is one of these ids comes out in the device's language (see TEXT
AND TRANSLATION in cellshock's native_runtime.h). The catalogs differ between firmware
versions, so this reads them from a firmware chroot or a device, never from a list kept here.

  scripts/message-ids.py list [--fw 3.1.0 | --device root@HOST] [--lang en]
        every id with its braille text and, where it differs, its spoken text
  scripts/message-ids.py check ID...
        whether each id is in both configured firmwares, and its English text
  scripts/message-ids.py sdk
        the BREAD_TEXT_* block for cellshock's app.h, from SDK_IDS below, checked against both
        firmwares (paste it over the block in app.h)

Braille text comes from the "br" catalog; speech prefers "br_tts", the spoken wording ("U S B"
for "usb"), as HWLabel::getTTSString does. --device reads the catalogs over SSH (cat only).
"""
import argparse, gettext, io, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
FIRMWARES = ('3.1.0', '2.6.0')

# General-purpose ids for the Bread SDK (app.h), as (macro suffix, id), grouped as they appear
# there. Each must be in both firmwares with the same English text; `sdk` checks.
SDK_IDS = [
    ('Answers', [('OK', 'Mess_Confirm'), ('CANCEL', 'Mess_Cancel'), ('YES', 'Mess_Yes'),
                 ('NO', 'Mess_No'), ('ACCEPT', 'Mess_Accept')]),
    ('States', [('ON', 'Mess_On'), ('OFF', 'Mess_Off'), ('ENABLED', 'Mess_Enabled'),
                ('DISABLED', 'Mess_Disabled'), ('SELECTED', 'Mess_Selected'),
                ('DEFAULT', 'Mess_Default'), ('ALL', 'Mess_All'), ('NONE', 'Mess_None'),
                ('ALWAYS', 'Mess_Always'), ('NEVER', 'Mess_Never'), ('EMPTY', 'Mess_Empty'),
                ('UNKNOWN', 'Mess_Unknown')]),
    ('Actions', [('SAVE', 'Mess_Save'), ('DELETE', 'Mess_Delete'), ('CLOSE', 'Mess_Close'),
                 ('OPEN', 'Mess_Open'), ('NEW', 'Mess_New'), ('RENAME', 'Mess_Rename'),
                 ('COPY', 'Mess_Copy'), ('CUT', 'Mess_Cut'), ('PASTE', 'Mess_Paste'),
                 ('SEARCH', 'Mess_Search'), ('DOWNLOAD', 'Mess_Download'),
                 ('START', 'Mess_Start'), ('STOP', 'Mess_Stop'), ('NEXT', 'Mess_Next'),
                 ('PREVIOUS', 'Mess_Previous'), ('BACK', 'Mess_Back'), ('MENU', 'Mess_Menu')]),
    ('Progress and results', [
        ('PLEASE_WAIT', 'Mess_PleaseWait'), ('LOADING', 'Mess_Loading'),
        ('DOWNLOADING', 'Mess_Downloading'), ('COMPLETED', 'Mess_Completed'),
        ('FAILED', 'Mess_Failed'), ('ERROR', 'Mess_Error'), ('SAVED', 'Mess_Saved'),
        ('DELETED', 'Mess_Deleted'), ('COPIED', 'Mess_Copied'), ('CREATED', 'Mess_Created'),
        ('NO_RESULTS', 'Mess_NoResults'), ('EMPTY_LIST', 'Mess_EmptyList'),
        ('FILE_NOT_FOUND', 'Mess_FileNotFound'), ('NOT_AVAILABLE', 'Mess_NotAvailable'),
        ('NOT_SUPPORTED', 'Mess_NotSupported'), ('ALREADY_EXISTS', 'Mess_AlreadyExists')]),
    ('Fields', [('NAME', 'Mess_Name'), ('TITLE', 'Mess_Title'), ('AUTHOR', 'Mess_Author'),
                ('DATE', 'Mess_Date'), ('TIME', 'Mess_Time'), ('SIZE', 'Mess_Size'),
                ('VERSION', 'Mess_Version'), ('VOLUME', 'Mess_Volume'),
                ('PASSWORD', 'Mess_Password'), ('USERNAME', 'Mess_Username')]),
    ('Reading', [('TOP', 'Mess_TopOfFile'), ('BOTTOM', 'Mess_EndOfFile')]),
]


def catalog(data):
    if not data:
        return {}
    entries = gettext.GNUTranslations(io.BytesIO(data))._catalog
    out = {}
    for key, text in entries.items():
        if isinstance(key, tuple):          # plural forms: (id, n)
            key, n = key
            if n:
                continue
        if key:
            out[key] = text
    return out


def read(source, lang, domain):
    path = f'/usr/share/locale/bread/{lang}/LC_MESSAGES/{domain}.mo'
    if source.startswith('device:'):
        r = subprocess.run(['ssh', '-o', 'ConnectTimeout=10', source[7:], 'cat', path],
                           capture_output=True)
        return r.stdout if r.returncode == 0 else b''
    file = HERE / 'work' / 'chroot' / source / path.lstrip('/')
    return file.read_bytes() if file.exists() else b''


def catalogs(source, lang='en'):
    braille = catalog(read(source, lang, 'br'))
    if not braille:
        sys.exit(f'no catalog for {lang} in {source} (run scripts/setup-chroot.sh, or check --lang)')
    return braille, catalog(read(source, lang, 'br_tts'))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('command', choices=('list', 'check', 'sdk'))
    ap.add_argument('ids', nargs='*')
    ap.add_argument('--fw', default=FIRMWARES[0], choices=FIRMWARES)
    ap.add_argument('--device', metavar='USER@HOST')
    ap.add_argument('--lang', default='en')
    args = ap.parse_args()

    if args.command == 'list':
        braille, speech = catalogs(f'device:{args.device}' if args.device else args.fw, args.lang)
        for key in sorted(braille):
            spoken = speech.get(key)
            print(key, braille[key], *([spoken] if spoken and spoken != braille[key] else []), sep='\t')
        return

    found = {fw: catalogs(fw)[0] for fw in FIRMWARES}
    if args.command == 'check':
        for key in args.ids:
            have = [fw for fw in FIRMWARES if key in found[fw]]
            texts = {found[fw][key] for fw in have}
            print(key, ', '.join(have) or 'missing', ' / '.join(sorted(texts)), sep='\t')
        return

    bad = []
    lines = []
    width = max(len(name) for _, group in SDK_IDS for name, _ in group) + len('BREAD_TEXT_')
    for title, group in SDK_IDS:
        lines.append(f'/* {title} */')
        for name, key in group:
            texts = [found[fw].get(key) for fw in FIRMWARES]
            if None in texts or len(set(texts)) != 1:
                bad.append(f'{key}: {dict(zip(FIRMWARES, texts))}')
                continue
            macro = f'#define BREAD_TEXT_{name}'.ljust(width + 9)
            lines.append(f'{macro} {f"{key!r}".replace(chr(39), chr(34)):<24}/* {texts[0]} */')
    if bad:
        sys.exit('not the same in both firmwares:\n  ' + '\n  '.join(bad))
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
