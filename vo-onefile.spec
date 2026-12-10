# -*- mode: python ; coding: utf-8 -*-

# Single-file (onefile) build by owner request: one exe bundles Python and deps.
# It extracts to %TEMP%\_MEI… at startup; FFmpeg is still external.
a = Analysis(
    ['vo.py'],
    pathex=[],
    binaries=[],
    datas=[('test_video', 'test_video')],
    hiddenimports=['pystray', 'PIL.Image', 'PIL.ImageDraw'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='vo-single',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
