"""Wire constants shared with the external client (``camkit.fusion._constants``).

A test checks that both copies agree.
"""

ADDIN_VERSION = "0.1.0"
PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_PATH = "/mcp"
HELLO_PATH = "/camkit/hello"
HOST = "127.0.0.1"
ATTRIBUTE_GROUP = "toolpath.camkit"
DEV_MARKER = ".camkit-dev"

SERVER_NAME = "Toolpath CAM Kit"
CUSTOM_EVENT_ID = "Toolpath.CAMKit.TaskManagerEvent"

# The setup dialogs and toolbar (kit_ui); not shared with the client.
SETUP_EVENT_ID = "Toolpath.CAMKit.SetupEvent"
PANEL_ID = "ToolpathCAMKitPanel"
STATUS_COMMAND_ID = "ToolpathCAMKit.Status"
KEY_COMMAND_ID = "ToolpathCAMKit.SetApiKey"
SETUP_COMMAND_ID = "ToolpathCAMKit.RunSetup"
INSTRUCTIONS = (
    "Toolpath CAM Kit host for the Toolpath Python client. Use the kit_* tools for "
    "typed reads (kit_context first) and pass expect_document on every write."
)
