#!/usr/bin/env python3

import copy
from pprint import pprint
import re
import shlex
import subprocess
import glob
from clang.cindex import Config, CursorKind, Index, CompilationDatabase
from collections import OrderedDict, defaultdict, deque
import sys
import json
import os
import hashlib
from utils import find_elements
try:
    from pipeline.function_identity import (
        function_ref_name,
        function_ref_owner,
        make_function_ref,
    )
except ModuleNotFoundError:
    from src.pipeline.function_identity import (
        function_ref_name,
        function_ref_owner,
        make_function_ref,
    )

try:
    import yaml
except ImportError:
    yaml = None

try:
    import graphviz
except ImportError:
    graphviz = None


def _configure_libclang():
    if Config.library_file:
        return

    env_candidates = []
    for env_key in ("LIBCLANG_PATH", "LIBCLANG_FILE"):
        value = os.environ.get(env_key, "").strip()
        if not value:
            continue
        if os.path.isdir(value):
            env_candidates.extend(
                [
                    os.path.join(value, "libclang.so"),
                    os.path.join(value, "libclang.so.1"),
                ]
            )
        else:
            env_candidates.append(value)

    candidate_paths = env_candidates + [
        "/usr/lib/libclang.so",
        "/usr/lib/libclang.so.1",
        "/usr/lib/libclang.so.21.1",
        "/usr/lib/libclang.so.21.1.8",
        "/usr/lib64/libclang.so",
        "/usr/lib/llvm-14/lib/libclang.so.1",
        "/usr/lib/llvm-14/lib/libclang.so",
    ]

    candidate_paths.extend(sorted(glob.glob("/usr/lib*/libclang.so*")))
    candidate_paths.extend(sorted(glob.glob("/usr/lib/llvm-*/lib/libclang.so*")))

    seen = set()
    for path in candidate_paths:
        if not path or path in seen:
            continue
        seen.add(path)
        if not os.path.exists(path):
            continue
        try:
            Config.set_library_file(path)
            return
        except Exception:
            continue


_configure_libclang()

"""
Dumps a callgraph of a function in a codebase
usage: callgraph.py file.cpp|compile_commands.json [-x exclude-list] [extra clang args...]
The easiest way to generate the file compile_commands.json for any make based
compilation chain is to use Bear and recompile with `bear make`.

When running the python script, after parsing all the codebase, you are
prompted to type in the function's name for which you wan to obtain the
callgraph
"""

CALLGRAPH = defaultdict(list)
CALLGRAPH_SEEN = defaultdict(set)
DIRECT_CALLGRAPH = defaultdict(set)
REFERENCEGRAPH = defaultdict(set)
FULLNAMES = defaultdict(set)
FILE_FUNCTIONS = defaultdict(set)
DEFINED_SIGNATURES = set()
SOURCE_ID_BY_PATH = {}
SIGNATURE_ENTITY_KEYS = defaultdict(set)
ENTITY_DEFINITIONS = defaultdict(set)
AMBIGUOUS_CALLGRAPH_REFERENCES = set()

FUNCTION_CURSOR_KINDS = {
    CursorKind.FUNCTION_DECL,
    CursorKind.CXX_METHOD,
    CursorKind.FUNCTION_TEMPLATE,
}

REFERENCE_CURSOR_KINDS = {
    CursorKind.DECL_REF_EXPR,
    CursorKind.MEMBER_REF_EXPR,
    CursorKind.UNEXPOSED_EXPR,
}


def _clear_callgraph_state():
    CALLGRAPH.clear()
    CALLGRAPH_SEEN.clear()
    DIRECT_CALLGRAPH.clear()
    REFERENCEGRAPH.clear()
    FULLNAMES.clear()
    FILE_FUNCTIONS.clear()
    DEFINED_SIGNATURES.clear()
    SIGNATURE_ENTITY_KEYS.clear()
    ENTITY_DEFINITIONS.clear()
    AMBIGUOUS_CALLGRAPH_REFERENCES.clear()


def _safe_kind(cursor):
    try:
        return cursor.kind
    except ValueError:
        return None


def _safe_children(cursor):
    try:
        return list(cursor.get_children())
    except ValueError:
        return []


def _safe_is_definition(cursor):
    try:
        return bool(cursor.is_definition())
    except (AttributeError, ValueError):
        return False


def get_diag_info(diag):
    return {
        'severity': diag.severity,
        'location': diag.location,
        'spelling': diag.spelling,
        'ranges': list(diag.ranges),
        'fixits': list(diag.fixits)
    }


def fully_qualified(c):
    if c is None:
        return ''
    elif isinstance(c, str):
        return c
    elif _safe_kind(c) == CursorKind.TRANSLATION_UNIT:
        return ''
    else:
        res = fully_qualified(c.semantic_parent)
        if res != '':
            return res + '::' + c.spelling
        return c.spelling


def fully_qualified_pretty(c):
    if c is None:
        return ''
    elif isinstance(c, str):
        return c
    elif _safe_kind(c) == CursorKind.TRANSLATION_UNIT:
        return ''
    else:
        res = fully_qualified(c.semantic_parent)
        if res != '':
            return res + '::' + c.displayname
        return c.displayname


def _cursor_file_path(cursor):
    try:
        file_obj = cursor.location.file
        if file_obj and file_obj.name:
            return os.path.abspath(file_obj.name)
    except (AttributeError, ValueError):
        pass
    return ''


def _cursor_signature(cursor, owner_path=''):
    """Return a graph signature whose prefix is the owning compile unit."""
    if isinstance(cursor, str):
        return cursor
    display = fully_qualified_pretty(cursor)
    if not display:
        return ''
    path = os.path.abspath(owner_path) if owner_path else _cursor_file_path(cursor)
    return f"{path}::{display}" if path else display


def _cursor_entity_key(cursor):
    """Return Clang's declaration identity, with a deterministic fallback."""
    try:
        usr = cursor.get_usr()
    except (AttributeError, ValueError):
        usr = ''
    if usr:
        return f"usr:{usr}"
    path = _cursor_file_path(cursor)
    return f"fallback:{path}::{fully_qualified_pretty(cursor)}"


def _register_cursor_identity(cursor, signature, *, is_definition=False):
    if cursor is None or not signature:
        return
    entity_key = _cursor_entity_key(cursor)
    if not entity_key:
        return
    SIGNATURE_ENTITY_KEYS[signature].add(entity_key)
    if is_definition:
        ENTITY_DEFINITIONS[entity_key].add(signature)


def _signature_suffix(signature):
    if not signature:
        return ''
    token = str(signature).strip()
    if '::' in token:
        return token.split('::')[-1].strip()
    return token


def _signature_file_path(signature):
    token = str(signature or '').strip()
    if '::' not in token:
        return ''
    return token.split('::', 1)[0]


def _source_id_for_path(file_path):
    abs_path = os.path.abspath(file_path)
    mapped = SOURCE_ID_BY_PATH.get(abs_path)
    if mapped:
        return mapped
    stem = os.path.splitext(os.path.basename(abs_path))[0]
    same_stem_paths = {
        os.path.abspath(path)
        for path in FILE_FUNCTIONS
        if os.path.splitext(os.path.basename(path))[0] == stem
    }
    if len(same_stem_paths) <= 1:
        return stem
    digest = hashlib.sha256(abs_path.encode('utf-8')).hexdigest()[:10]
    return f"{stem}__{digest}"


def _signature_function_ref(signature):
    name = extract_function_names(signature)
    file_path = _signature_file_path(signature)
    if not name or not file_path:
        return name or ''
    owner = _source_id_for_path(file_path)
    return make_function_ref(owner, name)


def _resolve_to_definition_signature(signature):
    token = str(signature or '').strip()
    if not token:
        return ''

    if token in DEFINED_SIGNATURES:
        return token

    entity_candidates = set()
    for entity_key in SIGNATURE_ENTITY_KEYS.get(token, set()):
        entity_candidates.update(ENTITY_DEFINITIONS.get(entity_key, set()))
    if len(entity_candidates) == 1:
        return next(iter(entity_candidates))
    if len(entity_candidates) > 1:
        token_path = _signature_file_path(token)
        same_owner = [
            candidate
            for candidate in entity_candidates
            if _signature_file_path(candidate) == token_path
        ]
        if len(same_owner) == 1:
            return same_owner[0]
        AMBIGUOUS_CALLGRAPH_REFERENCES.add(token)
        return token

    suffix = _signature_suffix(token)
    func_name = extract_function_names(token)

    exact_candidates = [candidate for candidate in DEFINED_SIGNATURES if _signature_suffix(candidate) == suffix]
    if len(exact_candidates) == 1:
        return exact_candidates[0]
    if len(exact_candidates) > 1:
        AMBIGUOUS_CALLGRAPH_REFERENCES.add(token)
        return token

    if func_name:
        name_candidates = [candidate for candidate in DEFINED_SIGNATURES if extract_function_names(candidate) == func_name]
        if len(name_candidates) == 1:
            return name_candidates[0]

    return token


def canonicalize_callgraph_edges():
    canonical_callgraph = defaultdict(list)
    canonical_seen = defaultdict(set)
    canonical_direct = defaultdict(set)
    canonical_reference = defaultdict(set)

    all_callers = set(CALLGRAPH.keys()) | set(DIRECT_CALLGRAPH.keys()) | set(REFERENCEGRAPH.keys())

    for caller in all_callers:
        canonical_caller = _resolve_to_definition_signature(caller)

        for callee in CALLGRAPH.get(caller, []):
            canonical_callee = _resolve_to_definition_signature(callee)
            if not canonical_callee or canonical_callee == canonical_caller:
                continue
            if canonical_callee in canonical_seen[canonical_caller]:
                continue
            canonical_seen[canonical_caller].add(canonical_callee)
            canonical_callgraph[canonical_caller].append(canonical_callee)

        for callee in DIRECT_CALLGRAPH.get(caller, set()):
            canonical_callee = _resolve_to_definition_signature(callee)
            if canonical_callee and canonical_callee != canonical_caller:
                canonical_direct[canonical_caller].add(canonical_callee)

        for callee in REFERENCEGRAPH.get(caller, set()):
            canonical_callee = _resolve_to_definition_signature(callee)
            if canonical_callee and canonical_callee != canonical_caller:
                canonical_reference[canonical_caller].add(canonical_callee)

    CALLGRAPH.clear()
    CALLGRAPH.update(canonical_callgraph)
    CALLGRAPH_SEEN.clear()
    CALLGRAPH_SEEN.update(canonical_seen)
    DIRECT_CALLGRAPH.clear()
    DIRECT_CALLGRAPH.update(canonical_direct)
    REFERENCEGRAPH.clear()
    REFERENCEGRAPH.update(canonical_reference)


def is_excluded(node, xfiles, xprefs):
    if not node.extent.start.file:
        return False

    for xf in xfiles:
        if node.extent.start.file.name.startswith(xf):
            return True

    fqp = fully_qualified_pretty(node)

    for xp in xprefs:
        if fqp.startswith(xp):
            return True

    return False


def _is_function_cursor(node):
    return _safe_kind(node) in FUNCTION_CURSOR_KINDS


def _add_callgraph_edge(cur_fun, callee, edge_kind="call", translation_unit_path=''):
    caller_name = _cursor_signature(cur_fun, translation_unit_path)
    caller_is_definition = _safe_is_definition(cur_fun)
    _register_cursor_identity(cur_fun, caller_name, is_definition=caller_is_definition)

    callee_definition = None
    try:
        callee_definition = callee.get_definition()
    except (AttributeError, ValueError):
        pass
    if not _safe_is_definition(callee_definition):
        callee_definition = None
    resolved_callee = callee_definition or callee
    callee_name = _cursor_signature(
        resolved_callee,
        translation_unit_path if callee_definition is not None else '',
    )
    _register_cursor_identity(
        resolved_callee,
        callee_name,
        is_definition=callee_definition is not None,
    )
    if not caller_name or not callee_name or caller_name == callee_name:
        return

    if edge_kind == "call":
        DIRECT_CALLGRAPH[caller_name].add(callee_name)
    elif edge_kind == "reference":
        REFERENCEGRAPH[caller_name].add(callee_name)

    if callee_name in CALLGRAPH_SEEN[caller_name]:
        return
    CALLGRAPH_SEEN[caller_name].add(callee_name)
    CALLGRAPH[caller_name].append(callee_name)


def _record_function_reference(
    cur_fun,
    node,
    xfiles,
    xprefs,
    edge_kind="call",
    translation_unit_path='',
):
    if cur_fun is None:
        return
    referenced = getattr(node, 'referenced', None)
    if referenced is None:
        return
    if not _is_function_cursor(referenced):
        return
    if is_excluded(referenced, xfiles, xprefs):
        return
    _add_callgraph_edge(
        cur_fun,
        referenced,
        edge_kind=edge_kind,
        translation_unit_path=translation_unit_path,
    )


def show_info(
    node,
    xfiles,
    xprefs,
    cur_fun=None,
    suppress_reference_capture=False,
    translation_unit_path='',
):
    kind = _safe_kind(node)
    if kind is None:
        for c in _safe_children(node):
            show_info(
                c,
                xfiles,
                xprefs,
                cur_fun,
                suppress_reference_capture=suppress_reference_capture,
                translation_unit_path=translation_unit_path,
            )
        return

    if kind == CursorKind.FUNCTION_TEMPLATE:
        if not is_excluded(node, xfiles, xprefs):
            # 检查是否是函数定义（不是声明）
            if node.is_definition():
                cur_fun = node
                signature = _cursor_signature(cur_fun, translation_unit_path)
                DEFINED_SIGNATURES.add(signature)
                _register_cursor_identity(cur_fun, signature, is_definition=True)
                FULLNAMES[fully_qualified(cur_fun)].add(
                    signature)
                owner_path = translation_unit_path or _cursor_file_path(cur_fun)
                if owner_path:
                    FILE_FUNCTIONS[os.path.abspath(owner_path)].add(signature)

    if kind == CursorKind.CXX_METHOD or kind == CursorKind.FUNCTION_DECL:
        if not is_excluded(node, xfiles, xprefs):
            # 检查是否是函数定义（不是声明）
            if node.is_definition():
                cur_fun = node
                signature = _cursor_signature(cur_fun, translation_unit_path)
                DEFINED_SIGNATURES.add(signature)
                _register_cursor_identity(cur_fun, signature, is_definition=True)
                FULLNAMES[fully_qualified(cur_fun)].add(
                    signature)
                owner_path = translation_unit_path or _cursor_file_path(cur_fun)
                if owner_path:
                    FILE_FUNCTIONS[os.path.abspath(owner_path)].add(signature)

    if kind == CursorKind.CALL_EXPR:
        _record_function_reference(
            cur_fun,
            node,
            xfiles,
            xprefs,
            edge_kind="call",
            translation_unit_path=translation_unit_path,
        )

        children = _safe_children(node)
        for idx, c in enumerate(children):
            show_info(
                c,
                xfiles,
                xprefs,
                cur_fun,
                suppress_reference_capture=(idx == 0),
                translation_unit_path=translation_unit_path,
            )
        return

    if kind in REFERENCE_CURSOR_KINDS and not suppress_reference_capture:
        _record_function_reference(
            cur_fun,
            node,
            xfiles,
            xprefs,
            edge_kind="reference",
            translation_unit_path=translation_unit_path,
        )

    for c in _safe_children(node):
        show_info(c, xfiles, xprefs, cur_fun, translation_unit_path=translation_unit_path)


def build_reference_dependency_map():
    dependencies = defaultdict(list)

    for caller_func_signature, referenced_funcs in REFERENCEGRAPH.items():
        caller_ref = _signature_function_ref(caller_func_signature)
        if not caller_ref:
            continue

        direct_calls = DIRECT_CALLGRAPH.get(caller_func_signature, set())
        seen = set()
        for callee_signature in referenced_funcs:
            if callee_signature in direct_calls:
                continue
            callee_ref = _signature_function_ref(callee_signature)
            if not callee_ref or callee_ref == caller_ref or callee_ref in seen:
                continue
            seen.add(callee_ref)
            dependencies[caller_ref].append(callee_ref)

    return dependencies


def qualify_signature_graph(graph):
    """Convert Clang signatures into stable owner-qualified function refs."""
    qualified = defaultdict(set)
    for caller_signature, callees in graph.items():
        caller_ref = _signature_function_ref(caller_signature)
        if not caller_ref:
            continue
        for callee_signature in callees:
            callee_ref = _signature_function_ref(callee_signature)
            if callee_ref and callee_ref != caller_ref:
                qualified[caller_ref].add(callee_ref)
        qualified.setdefault(caller_ref, set())
    return {key: sorted(values) for key, values in qualified.items()}


def pretty_print(n):
    if isinstance(n, str):
        return n
    v = ''
    if n.is_virtual_method():
        v = ' virtual'
    if n.is_pure_virtual_method():
        v = ' = 0'
    return fully_qualified_pretty(n) + v

def generate_dot(fun_name, so_far, depth=0, dot=None):
    if graphviz is None:
        raise RuntimeError("graphviz is required to generate call graph dot output")
    if dot is None:
        dot = graphviz.Digraph(comment='Call Graph')
    if depth >= 15:
        dot.node('too_deep', '...<too deep>...')
        return dot
    if fun_name in CALLGRAPH:
        for f in CALLGRAPH[fun_name]:
            if pretty_print(f) in so_far:
                continue
            so_far.append(pretty_print(f))
            # print('  ' * (depth + 1) + pretty_print(f))
            dot.node(pretty_print(f), pretty_print(f))
            dot.edge(fun_name, pretty_print(f))
            if fully_qualified_pretty(f) in CALLGRAPH:
                generate_dot(fully_qualified_pretty(f), list(), depth + 1, dot)
            else:
                generate_dot(fully_qualified(f), list(), depth + 1, dot)
    return dot





def read_compile_commands(filename):
    if filename.endswith('.json'):
        with open(filename) as compdb:
            return json.load(compdb)
    else:
        return [{'command': '', 'file': filename}]




def read_args(args):
    db = None
    clang_args = []
    excluded_prefixes = []
    excluded_paths = []
    config_filename = None
    lookup = None
    i = 0
    while i < len(args):
        if args[i] == '-x':
            i += 1
            excluded_prefixes += args[i].split(',')
        elif args[i] == '-p':
            i += 1
            excluded_paths += args[i].split(',')
        elif args[i] == '--cfg':
            i += 1
            config_filename = args[i]
        elif args[i] == '--lookup':
            i += 1
            lookup = args[i]
        # elif args[i][0] == '-':
        #     clang_args.append(args[i])
        else:
            db = args[i]
        i += 1

    if len(excluded_paths) == 0:
        excluded_paths.append('/usr')
    return {
        'db': db,
        'clang_args': clang_args,
        'excluded_prefixes': excluded_prefixes,
        'excluded_paths': excluded_paths,
        'config_filename': config_filename,
        'lookup': lookup,
        'ask': (lookup is None)
    }

def load_config_file(cfg):
    if cfg['config_filename']:
        if yaml is None:
            raise RuntimeError("PyYAML is required when --cfg is used")
        with open(cfg['config_filename'], 'r') as yamlfile:
            data = yaml.load(yamlfile, Loader=yaml.FullLoader)
            cfg['clang_args'] += data['clang_args']
            cfg['excluded_prefixes'] += data['excluded_prefixes']
            cfg['excluded_paths'] += data['excluded_paths']


def keep_arg(x) -> bool:
    keep_this = x.startswith('-I') or x.startswith('-std=') or x.startswith('-D')
    return keep_this


_CLANG_PARSE_OPTIONS_WITH_VALUE = {
    "-D",
    "-I",
    "-U",
    "-idirafter",
    "-imacros",
    "-include",
    "-iprefix",
    "-iquote",
    "-isysroot",
    "-isystem",
    "-iwithprefix",
    "-iwithprefixbefore",
    "-std",
    "--sysroot",
    "-x",
}
_CLANG_PARSE_PATH_OPTIONS = {
    "-I",
    "-idirafter",
    "-imacros",
    "-include",
    "-iquote",
    "-isysroot",
    "-isystem",
    "--sysroot",
}
_CLANG_PARSE_EXACT_FLAGS = {
    "-ansi",
    "-nostdinc",
    "-nostdinc++",
    "-nostdlibinc",
    "-pedantic",
    "-pedantic-errors",
    "-pthread",
    "-undef",
}
_CLANG_PARSE_PREFIXES = (
    "-D",
    "-I",
    "-U",
    "-f",
    "-m",
    "-std=",
    "--sysroot=",
)


def extract_clang_parse_arguments(entry):
    """Keep parse-relevant compiler argv without losing split option values."""
    arguments = entry.get("arguments")
    if isinstance(arguments, list):
        tokens = [str(value) for value in arguments]
    else:
        try:
            tokens = shlex.split(str(entry.get("command", "") or ""))
        except ValueError:
            tokens = str(entry.get("command", "") or "").split()

    directory = os.path.abspath(str(entry.get("directory", "") or "."))
    retained = []
    index = 1 if tokens and not tokens[0].startswith("-") else 0
    while index < len(tokens):
        token = tokens[index]
        if token in _CLANG_PARSE_OPTIONS_WITH_VALUE and index + 1 < len(tokens):
            value = tokens[index + 1]
            if token in _CLANG_PARSE_PATH_OPTIONS:
                value = _absolute_compile_path(value, directory)
            retained.extend([token, value])
            index += 2
            continue
        if token in _CLANG_PARSE_EXACT_FLAGS or token.startswith(_CLANG_PARSE_PREFIXES):
            retained.append(_normalize_combined_parse_option(token, directory))
        index += 1
    return retained


def _absolute_compile_path(value, directory):
    path = str(value)
    if not path or os.path.isabs(path):
        return path
    return os.path.abspath(os.path.join(directory, path))


def _normalize_combined_parse_option(token, directory):
    for prefix in ("-I", "--sysroot="):
        if token.startswith(prefix) and len(token) > len(prefix):
            return prefix + _absolute_compile_path(token[len(prefix):], directory)
    return token


def get_system_include_paths():
    cmd = ['gcc', '-E', '-Wp,-v', '-']
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, stdout=subprocess.PIPE)
    _, stderr = proc.communicate(input=b'')
    lines = stderr.decode().splitlines()
    start = False
    paths = []
    for line in lines:
        if line.strip() == '#include <...> search starts here:':
            start = True
            continue
        if line.strip() == 'End of search list.':
            break
        if start:
            paths.append(line.strip())
    return paths

def analyze_source_files(cfg):
    print('reading source files...')
    system_include_paths = get_system_include_paths()
    system_include_paths = ['-I' + path for path in system_include_paths]
    for cmd in read_compile_commands(cfg['db']):
        source_file = cmd.get('file', '')
        # This pipeline targets C projects; skip C++ compile units to avoid TU load failures.
        if not source_file.endswith('.c'):
            continue

        index = Index.create()

        c = system_include_paths + extract_clang_parse_arguments(cmd) + cfg['clang_args']
        try:
            tu = index.parse(source_file, c)
        except Exception as exc:
            print(f"[WARN] skip translation unit parse failure: {source_file} ({exc})")
            continue
        print(source_file)
        if not tu:
            print("unable to load input")

        for d in tu.diagnostics:
            if d.severity > 3:
                print(' '.join(c))
                pprint(('diags', list(map(get_diag_info, tu.diagnostics))))
                exit(1)
                return
        show_info(
            tu.cursor,
            cfg['excluded_paths'],
            cfg['excluded_prefixes'],
            translation_unit_path=os.path.abspath(source_file),
        )



def print_callgraph(fun):
    if fun in CALLGRAPH:
        # print(fun)
        dot = generate_dot(fun, list())
        # dot.render('callgraph', format='png', cleanup=True)
    else:
        print('matching:')
        # for f, ff in FULLNAMES.items():
        #     if f.startswith(fun):
        #         for fff in ff:
        #             print(fff)

def func_match(fun):
    fs = []
    for f, ff in FULLNAMES.items():
        canonical_f = extract_function_names(f) or f
        if f == fun or canonical_f == fun:
            for fff in ff:
                fs.append(fff)
    return fs

def ask_and_print_callgraph():
    while True:
        fun = input('> ')
        if not fun:
            break
        print_callgraph(fun)


def get_c_filenames(directory):
    # 创建一个空列表来保存文件名
    c_filenames = []

    # 遍历给定目录中的所有文件和子目录
    for filename in os.listdir(directory):
        # 检查文件是否是.c文件
        if filename.endswith('.c'):
            # 去掉.c后缀并添加到列表中
            c_filenames.append(os.path.splitext(filename)[0])
            # c_filenames = [s.replace("-","_") for s in c_filenames]
    print(c_filenames)
    return c_filenames

def _excluded_source_subtree(root, source_root, *, is_test=False):
    """Apply generated/test subtree exclusions relative to the configured root."""
    try:
        relative = os.path.relpath(os.path.abspath(root), os.path.abspath(source_root))
    except ValueError:
        return True
    parts = () if relative == os.curdir else tuple(relative.split(os.sep))
    return (
        'Output' in parts
        or 'build' in parts
        or ('test' in parts and not is_test)
    )


def get_c_filepaths(directory_path, is_test=False):
    c_filepaths = []
    for root, dirs, files in os.walk(directory_path):
        if _excluded_source_subtree(root, directory_path, is_test=is_test):
            continue

        for filename in files:
            if filename.endswith('.c') and (filename.startswith('test-') is False or is_test):
                # 使用 os.path.abspath 获取绝对路径
                abs_path = os.path.abspath(os.path.join(root, filename))
                c_filepaths.append(abs_path)
    
    # 添加没有对应.c文件的.h文件
    # 首先收集所有.c文件的基础名称
    c_basenames = set()
    for filepath in c_filepaths:
        basename = os.path.splitext(os.path.basename(filepath))[0]
        c_basenames.add(basename)
    
    # 检查所有.h文件，添加没有对应.c文件的
    additional_h_files = []
    for root, dirs, files in os.walk(directory_path):
        if _excluded_source_subtree(root, directory_path, is_test=is_test):
            continue
            
        for filename in files:
            if filename.endswith('.h'):
                h_basename = os.path.splitext(filename)[0]
                # 检查是否有对应的.c文件
                if h_basename not in c_basenames:
                    abs_path = os.path.abspath(os.path.join(root, filename))
                    additional_h_files.append(abs_path)
    
    # 将独立的.h文件添加到结果中
    c_filepaths.extend(additional_h_files)
    
    return c_filepaths

def get_path_suffix(file_path, depth=2):
    """获取路径的最后depth个层级"""
    parts = file_path.split('/')
    if len(parts) >= depth:
        return '/'.join(parts[-depth:])
    return file_path


def get_c_functions_name(
    c_path,
    unprocess_path,
    compile_commands_path,
    is_test=False,
    source_id_map=None,
):
    #找到文件夹下的所有的.c文件
    # filenames = get_c_filenames("/home/mins01/project/c-algorithms/src")
    # #将文件的所有函数合成json格式
    cfg = read_args(sys.argv)
    cfg['db'] = compile_commands_path
    load_config_file(cfg)
    _clear_callgraph_state()
    SOURCE_ID_BY_PATH.clear()
    if source_id_map is not None:
        SOURCE_ID_BY_PATH.update(
            {
                os.path.abspath(path): source_id
                for path, source_id in source_id_map.items()
            }
        )
    analyze_source_files(cfg)
    if c_path != '':
        filepaths = get_c_filepaths(c_path, is_test)
    else:
        filepaths = {f['file'] for f in read_compile_commands(cfg['db'])}

    print("FILE_FUNCTIONS: ", FILE_FUNCTIONS)
    print("filepaths: ", filepaths)
    
    results = []
    for file in filepaths:
        # functions_list = list(FILE_FUNCTIONS.get(file, []))
        # 使用路径的最后两个层级作为键
        file_key = get_path_suffix(file, 2)
        functions_list = list(FILE_FUNCTIONS.get(file, []))
        
        # 如果直接匹配失败，尝试在FILE_FUNCTIONS中查找匹配的路径
        if not functions_list:
            for full_path in FILE_FUNCTIONS.keys():
                if get_path_suffix(full_path, 2) == file_key:
                    functions_list = list(FILE_FUNCTIONS.get(full_path, []))
                    break


        if functions_list:  # 只添加有函数的文件
            abs_file = os.path.abspath(file)
            source_id = SOURCE_ID_BY_PATH.get(abs_file)
            output_name = f"{source_id}.c" if source_id else os.path.basename(file)
            results.append({output_name: sorted(set(functions_list))})
    
    # 指定要保存的文件名
    # 使用 json.dump 将数据写入文件
    with open(unprocess_path, 'w') as json_file:
        json.dump(results, json_file, indent=4)

def get_func_depth(fun_name, so_far, depth=0, funcs_depth={}, visited=None):
    if visited is None:
        visited = set()

    # 检查是否已经访问过
    if fun_name in visited:
        return
    
    visited.add(fun_name)
    
    if fun_name in CALLGRAPH:
        for f in CALLGRAPH[fun_name]:
            child_name = pretty_print(f)
            
            # 检查循环引用
            if child_name in so_far:
                continue
                
            so_far.append(child_name)
            print('  ' * (depth + 1) + child_name)
            
            # 更新深度
            if funcs_depth.get(child_name) is None:
                funcs_depth[child_name] = depth + 1
            else:
                if funcs_depth[child_name] < depth + 1:
                    funcs_depth[child_name] = depth + 1
            
            # 递归调用
            if fully_qualified_pretty(f) in CALLGRAPH:
                get_func_depth(fully_qualified_pretty(f), so_far, depth + 1, funcs_depth, visited)
            else:
                get_func_depth(fully_qualified(f), so_far, depth + 1, funcs_depth, visited)
            
            so_far.pop()

pattern_func = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*\(.*\)$')
pattern_file = re.compile(r'^(.+)\.\w+$')

def extract_function_names(func):
    if not isinstance(func, str):
        return None

    token = func.strip()
    if '::' in token:
        token = token.split('::')[-1]

    match = pattern_func.match(token)
    if match:
        return match.group(1)

    bare = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)$', token)
    if bare:
        return bare.group(1)
    return None


def analyze_function_calls(funcs_childs):
    # 将有向有环图转换为有向无环图，并计算深度
    def remove_cycles(graph):
        visited = set()
        stack = set()
        result = defaultdict(list)
        depth = defaultdict(int)

        def visit(node, current_depth):
            if node in stack:
                return False
            if node in visited:
                return True
            stack.add(node)
            for neighbor in graph.get(node, []):
                if not visit(neighbor, current_depth + 1):
                    continue
                result[node].append(neighbor)
                depth[neighbor] = max(depth[neighbor], current_depth + 1)
            stack.remove(node)
            visited.add(node)
            depth[node] = max(depth[node], current_depth)
            return True

        for node in graph:
            if node not in visited:
                visit(node, 0)

        # 确保所有节点都在结果中，即使它们没有子节点
        for node in graph:
            if node not in result:
                result[node] = []
                depth[node] = 0

        return result, depth

    # 拓扑排序并返回有序字典
    def topological_sort(graph, depth):
        in_degree = defaultdict(int)
        for u in graph:
            for v in graph[u]:
                in_degree[v] += 1

        queue = deque([u for u in graph if in_degree[u] == 0])
        topo_order = []

        while queue:
            u = queue.popleft()
            topo_order.append(u)
            for v in graph[u]:
                in_degree[v] -= 1
                if in_degree[v] == 0:
                    queue.append(v)

        # 反转结果以确保子函数在前，父函数在后
        topo_order.reverse()

        # 创建有序字典
        ordered_depth = OrderedDict()
        for node in topo_order:
            ordered_depth[node] = depth[node]

        return ordered_depth

    def ensure_ordered_depth(ordered_depth):
        max_depth = float('-inf')
        for key in reversed(ordered_depth):
            if ordered_depth[key] < max_depth:
                ordered_depth[key] = max_depth
            else:
                max_depth = ordered_depth[key]
        return ordered_depth

    # 转换为无环图并计算深度
    dag, depth = remove_cycles(funcs_childs)

    # 进行拓扑排序并返回有序字典
    ordered_depth = topological_sort(dag, depth)

    result = ensure_ordered_depth(ordered_depth)

    return result

def build_module_dependencies_from_callgraph(include_dirs):
    """Add exact cross-module call edges to the include dependency graph."""
    enhanced_include_dirs = copy.deepcopy(include_dirs or {})

    for caller_signature, called_signatures in CALLGRAPH.items():
        caller_ref = _signature_function_ref(caller_signature)
        caller_module = function_ref_owner(caller_ref)
        if not caller_module or caller_module not in enhanced_include_dirs:
            continue

        for called_signature in called_signatures:
            called_ref = _signature_function_ref(called_signature)
            target_module = function_ref_owner(called_ref)
            if (
                not target_module
                or target_module == caller_module
                or target_module.startswith('test-')
                or target_module not in enhanced_include_dirs
            ):
                continue
            if target_module in enhanced_include_dirs[caller_module]:
                continue
            enhanced_include_dirs[caller_module].append(target_module)
            print(
                "添加依赖: "
                f"{caller_module} -> {target_module} "
                f"(因为函数 {function_ref_name(caller_ref)} "
                f"调用了 {function_ref_name(called_ref)})"
            )

    return enhanced_include_dirs

def process_test_and_uncovered_functions(data, data_src, include_dirs, all_file_paths):
    """
    处理测试函数和未覆盖函数的依赖关系
    
    Args:
        data: 测试文件的函数数据
        data_src: 源文件的函数数据  
        include_dirs: 包含目录依赖关系
        all_file_paths: 所有文件路径列表
        
    Returns:
        tuple: (result_funcs_depth, result_funcs_child, all_pointer_funcs, updated_include_dirs)
    """
    
    def get_all_funcs(source_name, include_dirs, data_src, all_funcs):
        child_source = include_dirs.get(source_name, [])
        for source in child_source:
            # 如果 data_src[source] 的所有元素都已经在 all_funcs 中，则跳过
            if all(func in all_funcs for func in data_src.get(source, [])):
                continue
            
            # 否则，添加新的函数并递归处理
            all_funcs += data_src.get(source, [])
            get_all_funcs(source, include_dirs, data_src, all_funcs)

    def func_avaliabe(func, source_name, include_dirs=include_dirs, data=data, data_src=data_src):
        owner = function_ref_owner(func)
        func = function_ref_name(func)
        if owner:
            if func not in (data.get(owner, []) or data_src.get(owner, []) or []):
                return False
            return owner in _collect_reachable_sources(source_name)
        all_funcs = data.get(source_name, []).copy()
        get_all_funcs(source_name, include_dirs, data_src, all_funcs)
        return func in all_funcs

    def _signature_source_name(signature):
        file_path = _signature_file_path(signature)
        if not file_path:
            return ''
        return _source_id_for_path(file_path)

    reachable_source_cache = {}

    def _collect_reachable_sources(source_name):
        cached = reachable_source_cache.get(source_name)
        if cached is not None:
            return cached

        reachable = {source_name}
        stack = [source_name]
        while stack:
            current = stack.pop()
            for dep in include_dirs.get(current, []) or []:
                if dep in reachable:
                    continue
                reachable.add(dep)
                stack.append(dep)

        reachable_source_cache[source_name] = reachable
        return reachable

    def _pick_seed_matches(func_name, source_name):
        matches = func_match(func_name)
        if not matches:
            return []

        exact_source_matches = [m for m in matches if _signature_source_name(m) == source_name]
        if exact_source_matches:
            return exact_source_matches

        reachable_sources = _collect_reachable_sources(source_name)
        reachable_matches = [m for m in matches if _signature_source_name(m) in reachable_sources]
        if reachable_matches:
            return reachable_matches

        return matches

    result_funcs_depth = {}
    result_funcs_child = {}
    all_file_paths = [os.path.abspath(file) for file in all_file_paths if file.endswith('.c')]
    dependencies = build_reference_dependency_map()

    # 处理测试文件
    for source_name, value in data.items():
        funcs_depth = {}
        funcs_child = defaultdict(set)
        for func in value:
            matchs = _pick_seed_matches(func, source_name)
            for match in matchs:
                if funcs_depth.get(match) is None:
                    funcs_depth[match] = 0
                    get_func_depth(match, [], funcs_depth=funcs_depth)  # 使用空列表而不是 list()

        for func, depth in funcs_depth.items():
            func_ref = _signature_function_ref(func)
            if func_ref and func_avaliabe(func_ref, source_name):
                funcs_child[func] = set()
                for child in CALLGRAPH[func]:
                    child_ref = _signature_function_ref(pretty_print(child))
                    if child_ref and func_avaliabe(child_ref, source_name):
                        funcs_child[func].add(pretty_print(child))
        
        funcs_child = qualify_signature_graph(funcs_child)

        for caller_ref, pointer_dependencies in dependencies.items():
            if caller_ref in funcs_child:
                funcs_child[caller_ref] = sorted(
                    set(funcs_child[caller_ref]).union(pointer_dependencies)
                )

        sorted_funcs_depth = analyze_function_calls(funcs_child)
        sorted_funcs_depth = {k: v for k, v in sorted_funcs_depth.items() if k and func_avaliabe(k, source_name)}
        
        result_funcs_depth[source_name] = sorted_funcs_depth
        result_funcs_child[source_name] = funcs_child

    # 处理函数指针
    all_pointer_funcs = set()
    for values in dependencies.values():
        all_pointer_funcs.update(values)

    for pointer in list(all_pointer_funcs): 
        file_cnt = 0
        for k, v in result_funcs_depth.items():
            if pointer in v:
                file_cnt += 1
        if file_cnt <= 1:
            all_pointer_funcs.remove(pointer)

    # 展平函数深度信息
    flattened_sorted_funcs_depth = {}
    for source, funcs in result_funcs_depth.items():
        for func_name, depth in funcs.items():
            if func_name in flattened_sorted_funcs_depth:
                flattened_sorted_funcs_depth[func_name] = max(flattened_sorted_funcs_depth[func_name], depth)
            else:
                flattened_sorted_funcs_depth[func_name] = depth

    # 检查源文件覆盖情况
    print("\n==========================\n")
    covered_by_source = defaultdict(set)
    for ref in flattened_sorted_funcs_depth:
        owner = function_ref_owner(ref)
        if owner:
            covered_by_source[owner].add(function_ref_name(ref))

    for source_name, value in data_src.items():
        covered_names = covered_by_source.get(source_name, set())
        union_list = find_elements(value, covered_names)
        difference = list(set(value) - set(union_list))
        if difference:
            print(f"Warning: Source file {source_name} has uncovered functions: {difference}")
        else:
            print(f"Source file {source_name} all functions are covered by tests")

    print("\n==========================\n")

    # 处理未覆盖的函数
    updated_include_dirs = copy.deepcopy(include_dirs)
    
    for source_name, value in data_src.items():
        covered_names = covered_by_source.get(source_name, set())
        union_list = find_elements(value, covered_names)
        difference = list(set(value) - set(union_list))
        if difference == []:
            continue

        test_source_name = 'test-uncovered_' + source_name

        funcs_depth = {}
        funcs_child = defaultdict(set)
        for func in value:
            matchs = _pick_seed_matches(func, source_name)
            for match in matchs:
                if funcs_depth.get(match) is None:
                    funcs_depth[match] = 0
                    get_func_depth(match, [], funcs_depth=funcs_depth)

        for func, depth in funcs_depth.items():
            func_ref = _signature_function_ref(func)
            if func_ref and func_avaliabe(func_ref, source_name, data=data_src):
                funcs_child[func] = set()
                for child in CALLGRAPH[func]:
                    child_ref = _signature_function_ref(pretty_print(child))
                    if child_ref and func_avaliabe(child_ref, source_name, data=data_src):
                        funcs_child[func].add(pretty_print(child))
        
        funcs_child = qualify_signature_graph(funcs_child)

        for caller_ref, pointer_dependencies in dependencies.items():
            if caller_ref in funcs_child:
                funcs_child[caller_ref] = sorted(
                    set(funcs_child[caller_ref]).union(pointer_dependencies)
                )

        sorted_funcs_depth = analyze_function_calls(funcs_child)
        sorted_funcs_depth = {k: v for k, v in sorted_funcs_depth.items() if k and func_avaliabe(k, source_name, data=data_src)}
        
        result_funcs_depth[test_source_name] = sorted_funcs_depth
        result_funcs_child[test_source_name] = funcs_child

        if test_source_name not in updated_include_dirs:
            updated_include_dirs[test_source_name] = []

        if source_name not in updated_include_dirs[test_source_name]:
            updated_include_dirs[test_source_name].append(source_name)

    return result_funcs_depth, result_funcs_child, all_pointer_funcs, updated_include_dirs

def _default_processed_json_dir():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), os.path.pardir, "func_result"))


def clang_callgraph(
    compile_commands_path,
    include_dirs=None,
    all_file_paths=None,
    has_test=True,
    processed_json_dir=None,
    func_result_dir=None,
    source_id_map=None,
):
    _clear_callgraph_state()
    SOURCE_ID_BY_PATH.clear()
    SOURCE_ID_BY_PATH.update(
        {
            os.path.abspath(path): source_id
            for path, source_id in (source_id_map or {}).items()
        }
    )

    if len(sys.argv) < 2:
        print('usage: ' + sys.argv[0] +
              '[extra clang args...]')
        return
    cfg = read_args(sys.argv)
    cfg['db'] = compile_commands_path
    load_config_file(cfg)
    analyze_source_files(cfg)
    canonicalize_callgraph_edges()
    if AMBIGUOUS_CALLGRAPH_REFERENCES:
        examples = sorted(AMBIGUOUS_CALLGRAPH_REFERENCES)[:5]
        print(
            "[CALLGRAPH-AMBIGUOUS] unresolved declarations kept unbound: "
            + ", ".join(examples)
        )

    processed_dir = os.path.abspath(processed_json_dir or func_result_dir or _default_processed_json_dir())

    with open(os.path.join(processed_dir, 'new_test_processed.json'), 'r') as json_file:
        data = json.load(json_file)[0]

    with open(os.path.join(processed_dir, 'new_src_processed.json'), 'r') as json_file:
        data_src = json.load(json_file)[0]


    result_funcs_depth, result_funcs_child, all_pointer_funcs, include_dirs = process_test_and_uncovered_functions(
        data, data_src, include_dirs, all_file_paths
    )

    module_dependencies = build_module_dependencies_from_callgraph(include_dirs)
    if module_dependencies != include_dirs:
        result_funcs_depth, result_funcs_child, all_pointer_funcs, include_dirs = process_test_and_uncovered_functions(
            data, data_src, module_dependencies, all_file_paths
        )

    flattened_funcs_child = {}
    flattened_funcs_child_without_fn_pointer = {}
    for source, funcs in result_funcs_child.items():
        for func_name, children in funcs.items():
            prev_children = set(flattened_funcs_child.get(func_name, []))
            merged_children = sorted(prev_children.union(set(children)))
            flattened_funcs_child[func_name] = merged_children
            flattened_funcs_child_without_fn_pointer[func_name] = [
                child
                for child in merged_children
                if child not in all_pointer_funcs
            ]


    if not has_test:
        for file, funcs in data_src.items():
            # 获取当前文件的依赖列表
            current_deps = set(include_dirs.get(file, []))

            # 遍历文件中的每个函数
            for func in funcs:
                # 获取该函数的子函数列表
                child_funcs = flattened_funcs_child.get(
                    make_function_ref(file, func),
                    [],
                )

                # 遍历子函数，找到子函数所在的文件
                for child_func in child_funcs:
                    # 找到子函数所在的文件
                    other_file = function_ref_owner(child_func)
                    if other_file and other_file not in current_deps and other_file != file:
                        current_deps.add(other_file)

            # 更新 include_dirs 的依赖列表
            include_dirs[file] = list(current_deps)

    

    all_data = data.copy() 
    all_data.update(data_src)
    include_dirs_without_fn_pointer = copy.deepcopy(include_dirs)
    for file,file_childs in include_dirs.items():
        funcs = all_data.get(file, [])
        all_childs = set()
        all_childs_without_fn_pointer = set()
        for func in funcs:
            function_ref = make_function_ref(file, func)
            if function_ref in flattened_funcs_child:
                all_childs.update(flattened_funcs_child[function_ref])
            if function_ref in flattened_funcs_child_without_fn_pointer:
                all_childs_without_fn_pointer.update(flattened_funcs_child_without_fn_pointer[function_ref])
        all_child_owners = {
            function_ref_owner(ref) for ref in all_childs if function_ref_owner(ref)
        }
        all_child_owners_without_fn_pointer = {
            function_ref_owner(ref)
            for ref in all_childs_without_fn_pointer
            if function_ref_owner(ref)
        }
        unresolved_child_names = {
            function_ref_name(ref) for ref in all_childs if not function_ref_owner(ref)
        }
        unresolved_child_names_without_fn_pointer = {
            function_ref_name(ref)
            for ref in all_childs_without_fn_pointer
            if not function_ref_owner(ref)
        }
        excluded_childs = set()
        excluded_childs_without_fn_pointer = set()
        for child in file_childs:
            all_funcs = all_data.get(child, [])
            # 特殊处理 uncovered 文件：不排除它们
            if file.startswith('test-uncovered_'):
                # 对于 uncovered 文件，保留所有依赖关系
                continue
            if (
                child not in all_child_owners
                and set(all_funcs).isdisjoint(unresolved_child_names)
            ):
                excluded_childs.add(child)
            if (
                child not in all_child_owners_without_fn_pointer
                and set(all_funcs).isdisjoint(unresolved_child_names_without_fn_pointer)
            ):
                excluded_childs_without_fn_pointer.add(child)

        include_dirs[file] = [child for child in file_childs if child not in excluded_childs]
        include_dirs_without_fn_pointer[file] = [child for child in file_childs if child not in excluded_childs_without_fn_pointer]



               
    # if cfg['lookup']:
    #     print_callgraph(cfg['lookup'])
    # if cfg['ask']:
    #     ask_and_print_callgraph()
    # import ipdb; ipdb.set_trace()
    
    return result_funcs_depth,result_funcs_child,include_dirs,include_dirs_without_fn_pointer,all_pointer_funcs
if __name__ == '__main__':
    clang_callgraph()
