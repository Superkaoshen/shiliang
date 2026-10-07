# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = Path(SPECPATH)
a = Analysis(
    [str(root / 'desktop_manager.py')],
    pathex=[str(root)],
    binaries=[(str(root / 'manager_bin/cloudflared.exe'), '.')],
    datas=collect_data_files('DrissionPage'),
    hiddenimports=collect_submodules('oss2'),
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['pytest', 'IPython', 'matplotlib', 'numpy', 'pandas'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name='Vectorizer管理中心', debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=False,
    icon=str(root / 'manager.ico'),
)
