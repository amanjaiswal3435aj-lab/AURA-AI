"""Tree-structured conversation branching and local JSON branch persistence."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class BranchNode:
    """Single message node inside a branching conversation tree."""

    node_id: str
    parent_id: str | None
    speaker: str
    content: str
    children: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class BranchInfo:
    """1-based sibling position metadata for a message node."""

    node_id: str
    index: int
    total: int


@dataclass(frozen=True, slots=True)
class BranchRenderItem:
    """Flattened view item for rendering one node along the active branch path."""

    node_id: str
    speaker: str
    content: str
    branch_index: int
    branch_total: int


class ConversationBranchTree:
    """In-memory tree tracking message edits, sibling branches, and active path."""

    def __init__(self) -> None:
        self._nodes: dict[str, BranchNode] = {}
        self._root_ids: list[str] = []
        self._active_child: dict[str | None, int] = {}

    def _new_id(self) -> str:
        return uuid.uuid4().hex[:12]

    def clear(self) -> None:
        self._nodes.clear()
        self._root_ids.clear()
        self._active_child.clear()

    def reset_linear(self, entries: Sequence[tuple[str, str]]) -> None:
        """Replace the tree with a single linear chain of (speaker, content) messages."""
        self.clear()
        for speaker, content in entries:
            self.append_entry(speaker, content)

    def has_branches(self) -> bool:
        """Return True if any root or node has more than one sibling branch."""
        if len(self._root_ids) > 1:
            return True
        return any(len(node.children) > 1 for node in self._nodes.values())

    def active_path(self) -> list[BranchNode]:
        """Walk from the active root through selected child branches to the active leaf."""
        path: list[BranchNode] = []
        parent_id: str | None = None
        while True:
            siblings = self._siblings_for(parent_id)
            if not siblings:
                break
            idx = self._active_child.get(parent_id, len(siblings) - 1)
            idx = max(0, min(idx, len(siblings) - 1))
            self._active_child[parent_id] = idx
            node_id = siblings[idx]
            node = self._nodes.get(node_id)
            if node is None:
                break
            path.append(node)
            parent_id = node.node_id
        return path

    def active_entries(self) -> list[tuple[str, str]]:
        """Return (speaker, content) tuples along the currently active branch."""
        return [(node.speaker, node.content) for node in self.active_path()]

    def active_render_items(self) -> list[BranchRenderItem]:
        """Return render-ready items with 1-based branch counters along the active path."""
        items: list[BranchRenderItem] = []
        for node in self.active_path():
            info = self.branch_info_for(node.node_id)
            items.append(
                BranchRenderItem(
                    node_id=node.node_id,
                    speaker=node.speaker,
                    content=node.content,
                    branch_index=info.index,
                    branch_total=info.total,
                )
            )
        return items

    def active_leaf(self) -> BranchNode | None:
        path = self.active_path()
        return path[-1] if path else None

    def get_node(self, node_id: str) -> BranchNode | None:
        return self._nodes.get(node_id)

    def branch_info_for(self, node_id: str) -> BranchInfo:
        node = self._nodes.get(node_id)
        if node is None:
            return BranchInfo(node_id=node_id, index=1, total=1)
        siblings = self._siblings_for(node.parent_id)
        if node_id not in siblings:
            return BranchInfo(node_id=node_id, index=1, total=1)
        return BranchInfo(
            node_id=node_id,
            index=siblings.index(node_id) + 1,
            total=len(siblings),
        )

    def append_entry(self, speaker: str, content: str) -> BranchNode:
        """Append a new message node under the current active leaf."""
        leaf = self.active_leaf()
        parent_id = leaf.node_id if leaf is not None else None
        node = BranchNode(
            node_id=self._new_id(),
            parent_id=parent_id,
            speaker=speaker,
            content=content,
        )
        self._nodes[node.node_id] = node
        siblings = self._siblings_for(parent_id)
        siblings.append(node.node_id)
        self._active_child[parent_id] = len(siblings) - 1
        return node

    def update_active_leaf(self, content: str) -> BranchNode | None:
        """Update text on the active leaf node (used during token streaming)."""
        leaf = self.active_leaf()
        if leaf is None:
            return None
        leaf.content = content
        return leaf

    def edit_and_branch(self, node_id: str, new_content: str) -> BranchNode:
        """Create a new sibling branch for node_id with edited content and activate it."""
        target = self._nodes.get(node_id)
        if target is None:
            raise KeyError(f"Unknown conversation node: {node_id}")
        cleaned = new_content.strip()
        if not cleaned:
            raise ValueError("Edited message cannot be empty.")

        sibling = BranchNode(
            node_id=self._new_id(),
            parent_id=target.parent_id,
            speaker=target.speaker,
            content=cleaned,
        )
        self._nodes[sibling.node_id] = sibling
        siblings = self._siblings_for(target.parent_id)
        siblings.append(sibling.node_id)
        self._active_child[target.parent_id] = len(siblings) - 1
        return sibling

    def switch_branch(self, node_id: str, delta: int) -> bool:
        """Move active sibling selection at node_id's fork point by delta (-1 or +1)."""
        target = self._nodes.get(node_id)
        if target is None or delta == 0:
            return False
        siblings = self._siblings_for(target.parent_id)
        if len(siblings) <= 1 or node_id not in siblings:
            return False
        current_idx = siblings.index(node_id)
        next_idx = max(0, min(current_idx + delta, len(siblings) - 1))
        if next_idx == current_idx:
            return False
        self._active_child[target.parent_id] = next_idx
        return True

    def latest_branched_node_id(self) -> str | None:
        """Return the deepest node on the active path that has multiple sibling branches."""
        for node in reversed(self.active_path()):
            if self.branch_info_for(node.node_id).total > 1:
                return node.node_id
        return None

    def to_dict(self) -> dict[str, object]:
        return {
            "root_ids": list(self._root_ids),
            "active_child": {
                ("__root__" if k is None else k): v for k, v in self._active_child.items()
            },
            "nodes": [
                {
                    "node_id": n.node_id,
                    "parent_id": n.parent_id,
                    "speaker": n.speaker,
                    "content": n.content,
                    "children": list(n.children),
                }
                for n in self._nodes.values()
            ],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> ConversationBranchTree:
        tree = cls()
        raw_nodes = payload.get("nodes")
        if not isinstance(raw_nodes, list):
            return tree
        for item in raw_nodes:
            if not isinstance(item, dict):
                continue
            nid = str(item.get("node_id") or "").strip()
            if not nid:
                continue
            parent_raw = item.get("parent_id")
            parent_id = str(parent_raw) if isinstance(parent_raw, str) and parent_raw else None
            children_raw = item.get("children")
            children = (
                [str(c) for c in children_raw if isinstance(c, str)]
                if isinstance(children_raw, list)
                else []
            )
            tree._nodes[nid] = BranchNode(
                node_id=nid,
                parent_id=parent_id,
                speaker=str(item.get("speaker") or "AURA"),
                content=str(item.get("content") or ""),
                children=children,
            )
        roots_raw = payload.get("root_ids")
        if isinstance(roots_raw, list):
            tree._root_ids = [
                str(r) for r in roots_raw if isinstance(r, str) and str(r) in tree._nodes
            ]
        active_raw = payload.get("active_child")
        if isinstance(active_raw, dict):
            for key, val in active_raw.items():
                if not isinstance(val, int):
                    continue
                resolved_key = None if key == "__root__" else str(key)
                tree._active_child[resolved_key] = val
        return tree

    def _siblings_for(self, parent_id: str | None) -> list[str]:
        if parent_id is None:
            return self._root_ids
        parent = self._nodes.get(parent_id)
        if parent is None:
            return self._root_ids
        return parent.children


class ConversationBranchStore:
    """JSON-backed persistence for conversation branch trees keyed by conversation ID."""

    def __init__(self, storage_path: Path | None = None) -> None:
        self._storage_path = storage_path
        self._trees: dict[str, dict[str, object]] = {}
        self.reload()

    @property
    def storage_path(self) -> Path | None:
        return self._storage_path

    def set_storage_path(self, storage_path: Path | None) -> None:
        self._storage_path = storage_path
        self.reload()

    def reload(self) -> None:
        self._trees.clear()
        if self._storage_path is None or not self._storage_path.exists():
            return
        try:
            data = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return
        if isinstance(data, dict):
            for key, val in data.items():
                if isinstance(key, str) and isinstance(val, dict):
                    self._trees[key] = val

    def save_tree(self, conversation_id: str, tree: ConversationBranchTree) -> None:
        if not conversation_id:
            return
        self._trees[conversation_id] = tree.to_dict()
        self._persist()

    def load_tree(self, conversation_id: str) -> ConversationBranchTree | None:
        payload = self._trees.get(conversation_id)
        if payload is None:
            return None
        return ConversationBranchTree.from_dict(payload)

    def delete_tree(self, conversation_id: str) -> bool:
        if conversation_id not in self._trees:
            return False
        del self._trees[conversation_id]
        self._persist()
        return True

    def _persist(self) -> None:
        if self._storage_path is None:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        self._storage_path.write_text(
            json.dumps(self._trees, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
