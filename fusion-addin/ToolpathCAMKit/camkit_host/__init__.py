"""Toolpath CAM Kit host: runs inside Fusion's embedded Python.

This package cannot import ``camkit`` (a different interpreter). The few shared
constants are duplicated in ``constants`` and checked against the client by a test.
"""
