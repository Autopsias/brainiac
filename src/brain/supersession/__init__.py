"""Supersession primitives that sit below ``brain.core``.

Durable-write helpers, the durable crash journal, the one-lock
``SupersedeBatch`` and the supersede error classes. They import only root and
``brain._support`` helpers, so the maintenance folds, the deliverables shelf and
setup can use them without importing the ``BrainCore`` facade (ADR-0016 s09: no
package cycle through ``brain.core``). ``brain.core`` re-exports the names of
the helpers, the batch and the errors.
"""
