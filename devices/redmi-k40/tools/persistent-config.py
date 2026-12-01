"""Generate device-local persistence changes without editing upstream templates."""
import re
import uuid


def kernel_ufs(source, identity):
    if identity.get('kind', 'partition') != 'partition':
        raise ValueError('Encrypted userdata requires a separate partition, not a file map')
    first, last = identity['first'], identity['last']
    if (type(first) is not int or type(last) is not int or first <= 0 or last >= 2**63
            or last < first or last - first + 1 < 3145728):
        raise ValueError('Invalid darwin bounds: at least 12 GiB required')
    if uuid.UUID(identity['type']) != uuid.UUID('7c3457ef-0000-11aa-aa11-00306543ecac'):
        raise ValueError('darwin must have the APFS partition type')
    if uuid.UUID(identity['unique']).int == 0:
        raise ValueError('darwin must have a nonzero unique GUID')
    for name, value in [('UFS_DARWIN_FIRST', first), ('UFS_DARWIN_BLOCKS', last - first + 1)]:
        source, count = re.subn(r'(#define\s+' + name + r'\s+)\d+ULL',
                               lambda m: m[1] + str(value) + 'ULL', source)
        if count != 1:
            raise ValueError('Kernel UFS template changed: ' + name)
    return source


def prepared_init(source):
    anchor = 'static void\ncheck(int ok, const char *what)'
    call = '\t\t\tflash_root(dev);'
    if source.count(anchor) != 1 or source.count(call) != 1:
        raise ValueError('Init template changed; prepared-root hook not applied')
    source = source.replace(anchor, '#include "persistent_root.h"\n\n' + anchor)
    return source.replace(call, '\t\t\tpersistent_root(dev);')


def prepared_var_store(source):
    anchor = '\t\t\tlast = (uint64_t)tv.tv_sec;\n\t\t\tif (asked)'
    if source.count(anchor) != 1:
        raise ValueError('Var store watcher template changed')
    return source.replace(anchor, '\t\t\tgettimeofday(&tv, NULL);\n' + anchor)
