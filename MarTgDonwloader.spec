# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_dynamic_libs
from PyInstaller.utils.hooks import collect_submodules

binaries = [('tdl.exe', '.'), ('7z.exe', '.'), ('7z.dll', '.')]
hiddenimports = ['cryptg', 'python_socks', 'socks', 'pyaes', 'rsa', 'network_probe', 'updater']
binaries += collect_dynamic_libs('cryptg')
hiddenimports += collect_submodules('telethon')
hiddenimports += collect_submodules('python_socks')


a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=binaries,
    datas=[('ui', 'ui'), ('languages', 'languages')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', '_tkinter', 'numpy', 'scipy', 'matplotlib', 'pandas', 'PIL', 'eventlet', 'IPython', 'pytest', 'unittest', 'pydoc', 'setuptools', 'pkg_resources'],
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
    name='MarTgDonwloader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['app_icon.ico'],
)
