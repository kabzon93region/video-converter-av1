# -*- mode: python ; coding: utf-8 -*-

# V08: onedir-сборка. Один каталог рядом с exe, без onefile-распаковки во временный TMP.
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
    [],
    exclude_binaries=True,
    name='vo',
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

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='vo',
)
