"""Wire constants shared with the add-in (``camkit_host/constants.py``).

The add-in runs in Fusion's own Python and cannot import this package, so the
values are duplicated there; a test checks that both copies agree.
"""

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_PATH = "/mcp"
HELLO_PATH = "/camkit/hello"
HOST = "127.0.0.1"
ATTRIBUTE_GROUP = "toolpath.camkit"
DEV_MARKER = ".camkit-dev"
