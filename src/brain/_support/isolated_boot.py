"""The ``-c`` preamble of an isolated (``-I``) child that must run THIS brain package."""

# argv[1] is the folder that holds the brain package. Loading it by file means nothing
# in the caller's folder can stand in for it. The folder is then APPENDED to the import
# path: after ``pip install --user`` the dependencies sit there and -I hides them, and
# appending keeps anything in it from overriding the stdlib.
LOAD_BRAIN = (
    "import importlib.util as u, sys; "
    "s = u.spec_from_file_location('brain', sys.argv[1] + '/brain/__init__.py'); "
    "m = u.module_from_spec(s); sys.modules['brain'] = m; s.loader.exec_module(m); "
    "import site; site.addsitedir(sys.argv[1]); ")
