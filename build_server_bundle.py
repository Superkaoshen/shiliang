"""只收集服务器版白名单文件，不打包本机账号、密钥、任务或浏览器资料。"""
import hashlib
import json
from pathlib import Path
import shutil
import zipfile

root = Path(__file__).resolve().parent
source = root / 'server-deploy'
for name in ('vectorizer_server.py', 'account_pool.py', 'manager_core.py'):
    shutil.copy2(root / name, source / name)

names = [
    'Dockerfile', 'compose.yaml', '.dockerignore', '.env.example', 'config.example.ini',
    'requirements.txt', 'entrypoint.sh', 'run.sh', 'setup.sh', 'nginx.conf',
    'server_manager.py', 'server_api.py', 'vectorizer_server.py', 'account_pool.py', 'manager_core.py',
    'templates/index.html', 'tests/test_server.py', '部署说明.md', 'verification.json',
]
archive = root / 'Vectorizer服务器部署包.zip'
manifest = {}
with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as output:
    for name in names:
        path = source / name
        raw = path.read_bytes()
        manifest[name] = hashlib.sha256(raw).hexdigest()
        info = zipfile.ZipInfo('vectorizer-server/' + name)
        info.create_system = 3
        info.external_attr = (0o100755 if name.endswith('.sh') else 0o100644) << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        output.writestr(info, raw)
    output.writestr('vectorizer-server/SHA256SUMS.json', json.dumps(manifest, ensure_ascii=False, indent=2))
print(json.dumps({'file': str(archive), 'bytes': archive.stat().st_size,
                  'sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}, ensure_ascii=False))
