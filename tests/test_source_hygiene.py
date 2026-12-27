"""Read the sources for mistakes an interpreter accepts and a linter would refuse.

The checks need only the standard library, so they run wherever the suite does.
"""
import ast
import builtins
from functools import lru_cache
from pathlib import Path
import re
import symtable

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [ROOT / 'cedar.py', *sorted((ROOT / 'org').rglob('*.py')), *sorted((ROOT / 'scripts').glob('*/*.py'))]
TESTS = sorted((ROOT / 'tests').glob('*.py'))
# These modules re-export names of the components behind them for the callers that import or patch
# them there. A name no caller refers to is an unused import like any other.
FACADES = {'org.metadatacenter.release_train', 'org.metadatacenter.worker.BuildTrainWorker',
           'org.metadatacenter.worker.DockerWorker'}


@lru_cache(maxsize=None)
def parsed(path):
    return ast.parse(path.read_text(encoding='utf-8'), str(path))


def module_name(path):
    return '.'.join(path.relative_to(ROOT).with_suffix('').parts)


def imports(tree):
    """Each name an import binds, with its line."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) or isinstance(node, ast.ImportFrom) and node.module != '__future__':
            for alias in node.names:
                yield (alias.asname or alias.name).split('.')[0], node.lineno


def unused_imports(tree):
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    return [(name, line) for name, line in imports(tree) if name not in used]


def undefined_globals(source):
    """Check global reads in every lexical scope, including rarely taken error paths.

    Let Python distinguish locals and closures from globals. This checks for missing
    bindings, not whether every branch assigns a value before it is read.
    """
    module = symtable.symtable(source, '<source>', 'exec')
    # The loader supplies __file__/__cached__, and Python 3.14 generates a binding
    # for conditional annotations that does not appear among the source assignments.
    defined = set(vars(builtins)) | {'__file__', '__cached__', '__conditional_annotations__'}
    defined.update(symbol.get_name() for symbol in module.get_symbols()
                   if symbol.is_assigned() or symbol.is_imported())
    scopes = [module]
    while scopes:
        scope = scopes.pop()
        scopes.extend(scope.get_children())
        for symbol in scope.get_symbols():
            if symbol.is_referenced() and symbol.is_global() and symbol.get_name() not in defined:
                yield symbol.get_name(), scope.get_name(), scope.get_lineno()


def names_taken_from(module, tree):
    """The names of `module` that another file imports, reads, patches or spells in a dotted path."""
    parent, _, leaf = module.rpartition('.')
    aliases, taken = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == module:
                taken.update(alias.name for alias in node.names)
            elif node.module == parent:
                aliases.update(alias.asname or alias.name for alias in node.names if alias.name == leaf)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
            taken.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            taken.update(re.findall(re.escape(module) + r'\.(\w+)', node.value))
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Name) \
                and node.args[0].id in aliases:
            taken.update(argument.value for argument in node.args[1:2] if isinstance(argument, ast.Constant))
            taken.update(keyword.arg for keyword in node.keywords)
    return taken


def duplicate_definitions(tree):
    """A second definition of one name in one body, which silently replaces the first."""
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        seen = {}
        for node in scope.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # A property's setter and an overload repeat the name on purpose.
                decorators = {ast.unparse(decorator).rpartition('.')[2] for decorator in node.decorator_list}
                if node.name in seen and not decorators & {'setter', 'deleter', 'overload'}:
                    yield node.name, seen[node.name], node.lineno
                seen[node.name] = node.lineno


def annotations(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.returns
        elif isinstance(node, (ast.arg, ast.AnnAssign)):
            yield node.annotation


def undeclared_urllib_modules(tree):
    """`import urllib` alone binds none of its modules; they are there only if something else loaded them."""
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    used = {f'urllib.{node.attr}' for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'urllib'}
    return used - imported


def findings(paths, check):
    """What `check` finds in each file, by the file's path, leaving out the files it finds nothing in."""
    return {str(path.relative_to(ROOT)): found for path in paths if (found := list(check(path)))}


def test_every_import_is_used():
    def check(path):
        unused = unused_imports(parsed(path))
        module = module_name(path)
        if module in FACADES:
            taken = set().union(*(names_taken_from(module, parsed(other))
                                  for other in [*SOURCES, *TESTS] if other != path))
            unused = [(name, line) for name, line in unused if name not in taken]
        return unused
    assert findings(SOURCES, check) == {}


def test_no_definition_replaces_another():
    assert findings([*SOURCES, *TESTS], lambda path: duplicate_definitions(parsed(path))) == {}


def test_production_globals_are_defined():
    assert findings(SOURCES, lambda path: undefined_globals(path.read_text(encoding='utf-8'))) == {}


def test_missing_formatter_in_exception_handler_is_detected():
    source = """\
def report(prefix):
    def format_error():
        try:
            return int(prefix)
        except ValueError as error:
            return escape(str(error))
    return format_error()
"""
    assert list(undefined_globals(source)) == [('escape', 'format_error', 2)]
    assert not list(undefined_globals('from html import escape\n' + source))


def test_annotations_are_types():
    """`[Repo]` and `Plan or PlanTask` are values. The first is a list and the second is `Plan`."""
    assert findings(SOURCES, lambda path: [
        ast.unparse(annotation) for annotation in annotations(parsed(path))
        if isinstance(annotation, (ast.List, ast.BoolOp))]) == {}


def test_every_urllib_module_is_imported_by_name():
    assert findings(SOURCES, lambda path: undeclared_urllib_modules(parsed(path))) == {}


def test_the_checks_find_what_they_look_for():
    tree = ast.parse('import os\n'
                     'import urllib.request\n'
                     'from typing import Any as Anything\n'
                     'def twice(value: [str]) -> int or str: return urllib.parse.quote(value)\n'
                     'def twice(value): return value\n')
    assert unused_imports(tree) == [('os', 1), ('Anything', 3)]
    assert list(duplicate_definitions(tree)) == [('twice', 4, 5)]
    assert undeclared_urllib_modules(tree) == {'urllib.parse'}
    assert sum(isinstance(annotation, (ast.List, ast.BoolOp)) for annotation in annotations(tree)) == 2


def test_a_property_and_its_setter_are_one_definition():
    assert list(duplicate_definitions(ast.parse(
        'class Settings:\n'
        '    @property\n    def home(self): ...\n'
        '    @home.setter\n    def home(self, value): ...\n'))) == []


@pytest.mark.parametrize('caller', [
    'from pkg.facade import name', 'from pkg import facade\nfacade.name()',
    'from pkg import facade as other\npatch.object(other, "name")', 'patch("pkg.facade.name.run")'])
def test_a_caller_s_use_of_a_re_exported_name_is_seen(caller):
    assert 'name' in names_taken_from('pkg.facade', ast.parse(caller))
