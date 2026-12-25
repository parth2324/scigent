"""Code-dev runtime: active directories, region buffer, per-directory daemons and the code graph.

Subpackages: ``workspace`` (active directory), ``buffer`` (region buffer), ``devd`` (daemons and
the flush barrier), ``graph`` (addressable code graph). The pinned cross-package contracts live in
:mod:`scigent.code_dev.interfaces`, the telemetry vocabulary in :mod:`scigent.code_dev.events`, and
the seams to the not-yet-built permission broker / persisted autonomy mode in
:mod:`scigent.code_dev.x4_adapters`.

Importing this package is cheap and side-effect free: nothing is imported eagerly here, so leaf
modules can import ``scigent.code_dev.interfaces`` without cycles.
"""
