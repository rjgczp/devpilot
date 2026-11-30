"""Deny-only installation fence for a newly owned Private-Lite wire."""
import hashlib
import json


def table_name(runtime_id):
    return 'dpl_boot_' + hashlib.sha256(runtime_id.encode()).hexdigest()[:12]


def verify(raw, name):
    value = json.loads(raw)
    rows = [v for v in value['nftables'] if 'metainfo' not in v]
    if len(rows) != 2 or set(rows[0]) != {'table'} or set(rows[1]) != {'chain'}:
        raise ValueError('bootstrap must contain only one deny chain')
    table, chain = rows[0]['table'], rows[1]['chain']
    if ({k:v for k,v in table.items() if k != 'handle'} != dict(family='inet', name=name)
            or {k:v for k,v in chain.items() if k != 'handle'} != dict(
                family='inet', table=name, name='forward', type='filter',
                hook='forward', prio=-150, policy='drop')):
        raise ValueError('unproven bootstrap deny')


def script(name):
    if not name.startswith('dpl_boot_') or len(name) != 21 or any(c not in '0123456789abcdef' for c in name[9:]):
        raise ValueError('owned bootstrap name required')
    return f'table inet {name} {{\n chain forward {{ type filter hook forward priority -150; policy drop; }}\n}}\n'
