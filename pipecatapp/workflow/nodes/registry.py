import inspect
import re
from typing import Dict, Type, Any
from ..node import Node

class NodeRegistry:
    """A registry for mapping node type names to node classes."""

    def __init__(self) -> None:
        self._registry: Dict[str, Type[Node]] = {}

    def register(self, node_class: Type[Node]) -> Type[Node]:
        """Register a node class."""
        type_name = node_class.__name__
        if type_name in self._registry and self._registry[type_name] is not node_class:
            # We skip duplicate registrations for test modules reloading the same file.
            return node_class
        self._registry[type_name] = node_class
        return node_class

    def get_node_class(self, type_name: str) -> Type[Node] | None:
        """Get a node class by its type name."""
        return self._registry.get(type_name)

    def get_all_nodes_metadata(self) -> list:
        """Returns metadata for all registered nodes for UI generation."""
        metadata = []
        for name, cls in self._registry.items():
            doc = inspect.getdoc(cls) or cls.__doc__ or ""
            summary = doc.strip().split("\n")[0] if doc else "No description available."

            # Extract inputs/outputs if defined on the class or via generic config
            # (Fallback to empty arrays if not defined to prevent UI crashes)
            inputs = []
            outputs = []

            # Temporary hack: Instantiate a dummy node to inspect its expected inputs/outputs.
            # In a real system, these should be static class attributes or Pydantic models.
            try:
                dummy_instance = cls({"id": "dummy"})
                if hasattr(dummy_instance, "expected_inputs"):
                    inputs = [{"name": i, "type": "any"} for i in dummy_instance.expected_inputs]
                if hasattr(dummy_instance, "expected_outputs"):
                    outputs = [{"name": o, "type": "any"} for o in dummy_instance.expected_outputs]
            except Exception:
                pass # Ignore if dummy instantiation fails

            # Fallback: infer declared get_input / set_output ports from node source
            if not inputs or not outputs:
                try:
                    src = inspect.getsource(cls)
                except Exception:
                    src = ""
                if not inputs and src:
                    inferred_in = list(dict.fromkeys(re.findall(r"self\.get_input\([^,]+,\s*['\"]([^'\"]+)['\"]", src)))
                    inputs = [{"name": i, "type": "any"} for i in inferred_in]
                if not outputs and src:
                    inferred_out = list(dict.fromkeys(re.findall(r"self\.set_output\([^,]+,\s*['\"]([^'\"]+)['\"]", src)))
                    outputs = [{"name": o, "type": "any"} for o in inferred_out]

            node_info: Dict[str, Any] = {
                "name": name,
                "description": summary,
                "full_doc": doc.strip() if doc else "No documentation available.",
                "category": getattr(cls, "category", "General"),
                "icon": getattr(cls, "icon", "node.svg"),
                "inputs": inputs,
                "outputs": outputs,
                "properties": {} # Placeholder for future dynamic properties schema
            }
            metadata.append(node_info)
        return metadata
        return metadata

# Global registry instance

registry = NodeRegistry()
