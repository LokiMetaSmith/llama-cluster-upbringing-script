import sys
from pathlib import Path

# Add capture-node, mcp-bridge, and bringup-controller to path for imports
_tools_dir = Path(__file__).parent.parent
_capture = str(_tools_dir / "capture-node")
_bridge = str(_tools_dir / "mcp-bridge")
_controller = str(_tools_dir / "bringup-controller")
for _p in (_capture, _bridge, _controller):
    if _p not in sys.path:
        sys.path.insert(0, _p)
