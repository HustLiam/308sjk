"""Prepare a second, isolated OpenPLC v3 tree from a portable Windows build."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile


WEB_PORT = 18082
RPC_PORT = 43682
SETTINGS = {
    'Modbus_port': 'disabled',
    'Dnp3_port': 'disabled',
    'Enip_port': 'disabled',
    'Pstorage_polling': 'disabled',
    'Start_run_mode': 'false',
    'snap7': 'false',
}


def replace_literal(path, before, after, count=1):
    source = path.read_text(encoding='utf-8')
    if source.count(before) != count:
        raise ValueError(f'Unexpected OpenPLC template: {path.name}')
    path.write_text(source.replace(before, after), encoding='utf-8', newline='\n')


def prepare(template, work):
    template, work = Path(template).resolve(), Path(work).resolve()
    destination = work / 'openplc'
    if destination.exists() or work.is_relative_to(template) or template.is_relative_to(work):
        raise ValueError('Use separate template and destination trees with a new target openplc directory')
    work.mkdir(parents=True, exist_ok=True)
    if not (work / 'msys64/usr/bin/bash.exe').is_file():
        raise ValueError('The new work directory needs its own portable MSYS2 tree')
    source = template / 'webserver'
    with tempfile.TemporaryDirectory(dir=work) as staged:
        staged = Path(staged) / 'instance'
        web = staged / 'webserver'
        shutil.copytree(source, web, ignore=shutil.ignore_patterns(
            '__pycache__', 'st_files', 'openplc.db*', 'active_program',
            'openplc.exe', '*.o', 'persistent.file', 'mbconfig.cfg', 'robotcell_opcua.conf',
        ))
        shutil.copytree(template / 'utils/snap7_src/wrapper', staged / 'utils/snap7_src/wrapper')
        shutil.copy2(template / 'LICENSE', staged / 'LICENSE')
        (web / 'st_files').mkdir()
        shutil.copy2(source / 'st_files/blank_program.st', web / 'st_files/blank_program.st')
        (web / 'active_program').write_text('blank_program.st\n', encoding='utf-8')
        with closing(sqlite3.connect((source / 'openplc.db').as_uri() + '?mode=ro', uri=True)) as current:
            with closing(sqlite3.connect(web / 'openplc.db')) as database:
                current.backup(database)
                with database:
                    database.executemany('UPDATE Settings SET Value = ? WHERE Key = ?',
                                         [(value, key) for key, value in SETTINGS.items()])
                    database.execute('DELETE FROM Programs WHERE File <> ?', ('blank_program.st',))
                    database.execute('DELETE FROM Slave_dev')
        replace_literal(web / 'webserver.py', "host='127.0.0.1', threaded=True, port=18081",
                        f"host='127.0.0.1', threaded=True, port={WEB_PORT}")
        replace_literal(web / 'webserver.py', "subprocess.call(['./scripts/change_hardware_layer.sh', hardware_layer])",
                        "raise RuntimeError('This isolated runtime has a fixed OPC UA hardware layer')")
        replace_literal(web / 'openplc.py', "s.connect(('127.0.0.1', 43681))",
                        f"s.connect(('127.0.0.1', {RPC_PORT}))")
        bash = Path('msys64/usr/bin/bash.exe')
        replace_literal(web / 'openplc.py', repr(str(template.parent / bash)), repr(str(work / bash)), count=2)
        replace_literal(web / 'core/utils.cpp', 'startInteractiveServer(43681);',
                        f'startInteractiveServer({RPC_PORT});')
        replace_literal(web / 'core/interactive_server.cpp', 'startServer(modbus_port, MODBUS_PROTOCOL);',
                        'return nullptr; // Disabled in the isolated OPC UA runtime.')
        main = web / 'core/main.cpp'
        for line in ('initializeMB();', 'updateBuffersIn_MB();', 'updateBuffersOut_MB();'):
            replace_literal(main, line, '// Modbus master disabled. ' + line)
        replace_literal(web / 'scripts/compile_program.sh', 'snap7.lib -lmodbus -w',
                        'snap7.lib -lmodbus -I /usr/local/include -lopen62541 -w')
        layer = Path(__file__).with_name('hardware_layer.cpp')
        shutil.copy2(layer, web / 'core/hardware_layer.cpp')
        (web / 'scripts/openplc_driver').write_text('robotcell_opcua\n', encoding='utf-8')
        staged.rename(destination)
    info = {'web_url': f'http://127.0.0.1:{WEB_PORT}', 'rpc_port': RPC_PORT,
            'modbus': 'disabled on both native client and server paths',
            'work_dir': str(destination / 'webserver'),
            'binding_file': str(destination / 'webserver/robotcell_opcua.conf'),
            'hardware_layer_sha256': hashlib.sha256(layer.read_bytes()).hexdigest()}
    (work / 'runtime.json').write_text(json.dumps(info, indent=2) + '\n', encoding='utf-8')
    return info


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--template', required=True, help='Existing pinned portable OpenPLC source tree')
    parser.add_argument('--work', required=True, help='Fresh isolated build directory with its own MSYS2')
    args = parser.parse_args()
    print(json.dumps(prepare(args.template, args.work), indent=2))
