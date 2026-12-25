"""Build one .dmp file: python plugin_pack.py plugins/example dist/example.dmp"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import zipfile
from plugin_store import PluginStore
from plugin_assets import build_frontend


def _inside(source, name, label):
    if not isinstance(name, str) or not name or '\\' in name or ':' in name:
        raise ValueError(f'{label} 路径无效: {name!r}')
    relative = Path(name)
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError(f'{label} 必须位于插件目录内: {name!r}')
    path = (source / relative).resolve()
    if not path.is_relative_to(source):
        raise ValueError(f'{label} 越过插件目录: {name!r}')
    return path


def pack_spec(source, manifest):
    """校验 manifest 的可选 pack 字段，返回构建脚本与资产映射的绝对路径。"""
    source = Path(source).resolve()
    spec = manifest.get('pack')
    if spec is None:
        return {'build': None, 'assets': {}}
    if not isinstance(spec, dict):
        raise ValueError('manifest.pack 必须是对象')
    unknown = sorted(set(spec) - {'build', 'assets'})
    if unknown:
        raise ValueError('manifest.pack 含未知字段: ' + ', '.join(unknown))
    result = {'build': None, 'assets': {}}
    build = spec.get('build')
    if build is not None:
        path = _inside(source, build, 'pack.build')
        if path.suffix != '.py' or not path.is_file():
            raise ValueError('pack.build 必须是插件目录内存在的 .py 脚本: ' + str(build))
        result['build'] = path
    assets = spec.get('assets', {})
    if not isinstance(assets, dict):
        raise ValueError('manifest.pack.assets 必须是对象')
    for target, origin in assets.items():
        if not isinstance(target, str) or not target or '\\' in target or ':' in target:
            raise ValueError('pack.assets 目标路径无效: ' + str(target))
        relative = Path(target)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('pack.assets 目标必须位于包根目录内: ' + target)
        result['assets'][relative.as_posix()] = _inside(source, origin, 'pack.assets')
    return result


def run_pack_build(source, spec):
    """执行插件自带的打包前构建脚本；非零退出直接失败。"""
    build = spec.get('build') if spec else None
    if not build:
        return
    result = subprocess.run([sys.executable, str(build)], cwd=source, text=True, encoding='utf-8',
                            capture_output=True)
    if result.returncode:
        detail = (result.stderr or result.stdout or '').strip()
        raise RuntimeError('插件打包前构建失败（' + build.name + '）：' + detail[-1000:])


def pack(source, output):
    source = Path(source).resolve()
    manifest = json.loads((source / 'manifest.json').read_text(encoding='utf-8-sig'))
    PluginStore.validate(manifest)
    spec = pack_spec(source, manifest)
    run_pack_build(source, spec)
    frontend = build_frontend(source, manifest['frontend']) if manifest.get('frontend') else None
    backend = source / manifest['backend']
    if not backend.is_file():raise ValueError('插件后端入口不存在: ' + manifest['backend'])
    compile(backend.read_text(encoding='utf-8-sig'),str(backend),'exec')
    output = Path(output).resolve()
    if output.is_relative_to(source):
        relative_output = output.relative_to(source)
        if not relative_output.parts or relative_output.parts[0] != 'dist':
            raise ValueError('输出文件不能位于插件源目录内（dist/ 除外）')
    members = {}
    for path in sorted(source.rglob('*')):
        if path.is_symlink():
            raise ValueError('插件源不能包含符号链接')
        if path.is_file() and not any(part.startswith('.') or part in ('__pycache__', 'build', 'dist')
                                      for part in path.relative_to(source).parts):
            members[path.relative_to(source).as_posix()] = path
    for target, origin in spec['assets'].items():
        if not origin.is_file():
            raise ValueError('pack.assets 声明的文件不存在: ' + str(origin.relative_to(source)))
        if target in members or target == 'manifest.json' or target == manifest.get('frontend'):
            raise ValueError('pack.assets 目标与插件文件冲突: ' + target)
        members[target] = origin
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        if 'manifest.json' in members:
            archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False))
        for name, path in sorted(members.items()):
            if name == 'manifest.json':
                continue
            if name == manifest.get('frontend'):
                archive.writestr(name, frontend)
            else:
                archive.write(path, name)
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source'); parser.add_argument('output')
    args = parser.parse_args()
    print(pack(args.source, args.output))
