"""Cost-stack YAML editor TUI. SPEC §8B.

Round-trips comments + blank lines via ruamel.yaml. Tree view of the document;
press Enter on a scalar leaf to edit it in a modal. Save persists in-place;
Save As writes to a new path.

Bindings:
  Enter   — edit the selected scalar leaf
  Ctrl+S  — save (in place)
  Ctrl+Shift+S / F2 — save as (prompts for path)
  F5      — validate against the cost-stack loader
  Ctrl+Q  — quit
"""
from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Footer, Header, Input, Label, Static, Tree
from textual.widgets.tree import TreeNode

from ..cost_stack.yaml_loader import load_cost_stack

try:
    from ruamel.yaml import YAML  # type: ignore
    from ruamel.yaml.scalarbool import ScalarBoolean
    from ruamel.yaml.scalarfloat import ScalarFloat
    from ruamel.yaml.scalarint import ScalarInt
    from ruamel.yaml.scalarstring import (
        DoubleQuotedScalarString,
        SingleQuotedScalarString,
    )
    _RUAMEL_OK = True
except Exception:  # pragma: no cover
    YAML = None  # type: ignore
    _RUAMEL_OK = False


_DEFAULT_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "data" / "cost_stack_template.yaml"
)


def _make_yaml() -> Any:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    return y


# ---------------------------------------------------------------------------
# Tree walk — records the full path to each leaf so the editor knows what
# to update.
# ---------------------------------------------------------------------------


def _is_scalar(v: Any) -> bool:
    return not isinstance(v, (dict, list))


def _walk(node: TreeNode, key: Any, value: Any, path: list[Any]) -> None:
    """Recursively populate a Tree with `path` recording the route to each cell."""
    if isinstance(value, dict):
        sub = node.add(f"{key}", expand=True, data={"kind": "dict", "path": path[:]})
        for k, v in value.items():
            _walk(sub, k, v, path + [k])
    elif isinstance(value, list):
        sub = node.add(
            f"{key} (list, {len(value)})", expand=False,
            data={"kind": "list", "path": path[:]},
        )
        for i, v in enumerate(value):
            _walk(sub, f"[{i}]", v, path + [i])
    else:
        node.add_leaf(
            f"{key} = {value!r}",
            data={"kind": "scalar", "path": path[:], "value": value},
        )


def _get_at(doc: Any, path: list[Any]) -> Any:
    cur = doc
    for p in path:
        cur = cur[p]
    return cur


def _set_at(doc: Any, path: list[Any], value: Any) -> None:
    parent = _get_at(doc, path[:-1])
    parent[path[-1]] = value


def _coerce_value(new_text: str, existing: Any) -> Any:
    """Parse the user's text back to the same type as the existing value.

    Booleans, integers, floats round-trip; strings keep their original quote
    style. ruamel ScalarFloat/ScalarInt preserve number-format quirks (e.g.
    1.0500 instead of 1.05), so we instantiate them when we can.
    """
    txt = new_text.strip()
    # Bool first — "true"/"false" beat any numeric parse.
    if isinstance(existing, (bool, ScalarBoolean)):
        if txt.lower() in {"true", "yes", "on", "1"}:
            return True
        if txt.lower() in {"false", "no", "off", "0"}:
            return False
        raise ValueError(f"Cannot parse {new_text!r} as bool")
    if isinstance(existing, (int, ScalarInt)) and not isinstance(existing, bool):
        return int(txt)
    if isinstance(existing, (float, ScalarFloat)):
        try:
            v = float(txt)
        except ValueError as e:
            raise ValueError(f"Cannot parse {new_text!r} as float") from e
        return v
    # Strings — preserve quote style when present.
    if isinstance(existing, DoubleQuotedScalarString):
        return DoubleQuotedScalarString(txt)
    if isinstance(existing, SingleQuotedScalarString):
        return SingleQuotedScalarString(txt)
    return txt


# ---------------------------------------------------------------------------
# Modal screens
# ---------------------------------------------------------------------------


class EditModal(ModalScreen[str | None]):
    """Edit a single scalar value. Returns the new text, or None on cancel."""

    CSS = """
    EditModal { align: center middle; }
    #edit-box {
      width: 70; padding: 1 2; background: $panel; border: round $accent;
    }
    #edit-box Label { color: $secondary; }
    #edit-prompt { color: $primary; }
    """
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "submit", "OK"),
    ]

    def __init__(self, label: str, current_value: Any) -> None:
        super().__init__()
        self.label = label
        self.current_value = current_value

    def compose(self) -> ComposeResult:
        with Vertical(id="edit-box"):
            yield Static(f"[b]Edit:[/b] {self.label}", id="edit-prompt")
            yield Static(f"Current ({type(self.current_value).__name__}): "
                         f"{self.current_value!r}")
            yield Label("New value:")
            yield Input(value=str(self.current_value), id="edit-input")
            yield Static("[Enter] Save  ·  [Escape] Cancel")

    def on_mount(self) -> None:
        self.query_one("#edit-input", Input).focus()

    def action_submit(self) -> None:
        self.dismiss(self.query_one("#edit-input", Input).value)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_input_submitted(self, _: Input.Submitted) -> None:
        self.action_submit()


class TextPromptModal(ModalScreen[str | None]):
    """Generic 'type one line' modal — used for Save As path entry."""

    CSS = """
    TextPromptModal { align: center middle; }
    #prompt-box {
      width: 80; padding: 1 2; background: $panel; border: round $accent;
    }
    """
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "submit", "OK"),
    ]

    def __init__(self, prompt: str, default: str = "") -> None:
        super().__init__()
        self.prompt = prompt
        self.default = default

    def compose(self) -> ComposeResult:
        with Vertical(id="prompt-box"):
            yield Static(f"[b]{self.prompt}[/b]")
            yield Input(value=self.default, id="prompt-input")
            yield Static("[Enter] OK  ·  [Escape] Cancel")

    def on_mount(self) -> None:
        self.query_one("#prompt-input", Input).focus()

    def action_submit(self) -> None:
        self.dismiss(self.query_one("#prompt-input", Input).value)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_input_submitted(self, _: Input.Submitted) -> None:
        self.action_submit()


class ValidationModal(ModalScreen):
    """Show validation output."""

    CSS = """
    ValidationModal { align: center middle; }
    #val-box { width: 80; padding: 1 2; background: $panel; border: round $accent; }
    """
    BINDINGS = [Binding("escape", "app.pop_screen", "Close")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="val-box"):
            yield Static(self.message, id="modal-msg")
            yield Static("[Escape] Close")


# ---------------------------------------------------------------------------
# Main app
# ---------------------------------------------------------------------------


class YamlEditorApp(App):
    TITLE = "wem-yaml-editor"
    SUB_TITLE = "edit cost-stack YAML with comment-preserving round-trip"
    CSS = """
    Horizontal { height: 1fr; }
    #yaml-tree { width: 55%; border: solid $accent; }
    #detail { width: 45%; padding: 1 2; }
    #status { padding: 0 1; height: 2; }
    """
    BINDINGS = [
        Binding("enter", "edit", "Edit value"),
        Binding("ctrl+s", "save", "Save"),
        Binding("f2", "save_as", "Save as…"),
        Binding("f5", "validate", "Validate"),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    def __init__(self, target: Path | None = None) -> None:
        super().__init__()
        self.target = Path(target) if target else _DEFAULT_TEMPLATE
        self.dirty = False
        self.yaml = _make_yaml() if _RUAMEL_OK else None
        self.doc: Any = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal():
            yield Tree("YAML", id="yaml-tree")
            yield Static("Select a leaf in the tree and press [b]Enter[/b] to edit.\n\n"
                         "Numbers are parsed as int/float, true/false as bool, the\n"
                         "rest as text. The original YAML quote style is preserved.\n\n"
                         "Ctrl-S saves in place. F2 saves to a different path.",
                         id="detail")
        yield Static("", id="status")
        yield Footer()

    def on_mount(self) -> None:
        if not _RUAMEL_OK:
            self.query_one("#status", Static).update(
                "[red]ruamel.yaml is required for editing.[/red]"
            )
            return
        self._load_file()

    def _load_file(self) -> None:
        try:
            self.doc = self.yaml.load(self.target.read_text(encoding="utf-8"))
        except Exception as exc:
            self.query_one("#status", Static).update(f"[red]Load error:[/red] {exc}")
            return
        self._rebuild_tree()
        self.dirty = False
        self._set_status(f"Loaded [b]{self.target}[/b]")

    def _rebuild_tree(self) -> None:
        tree: Tree = self.query_one("#yaml-tree", Tree)
        tree.clear()
        tree.show_root = False
        for k, v in self.doc.items():
            _walk(tree.root, k, v, [k])
        tree.root.expand()

    def _set_status(self, msg: str) -> None:
        suffix = " [yellow]*unsaved changes*[/yellow]" if self.dirty else ""
        self.query_one("#status", Static).update(msg + suffix)

    # ---- actions --------------------------------------------------------

    def action_edit(self) -> None:
        tree: Tree = self.query_one("#yaml-tree", Tree)
        cur = tree.cursor_node
        if cur is None or cur.data is None:
            self._set_status("[yellow]Select a leaf to edit.[/yellow]")
            return
        meta = cur.data
        if meta.get("kind") != "scalar":
            self._set_status("[yellow]Selected node isn't a scalar — drill into a leaf.[/yellow]")
            return
        path = meta["path"]
        current = meta["value"]
        label = "/".join(str(p) for p in path)

        def _apply(new_text: str | None) -> None:
            if new_text is None:
                self._set_status("Edit cancelled.")
                return
            try:
                new_val = _coerce_value(new_text, current)
                _set_at(self.doc, path, new_val)
            except Exception as exc:
                self._set_status(f"[red]Edit error:[/red] {exc}")
                return
            self.dirty = True
            self._rebuild_tree()
            self._set_status(f"Updated [b]{label}[/b] -> {new_val!r}")

        self.push_screen(EditModal(label, current), _apply)

    def action_save(self) -> None:
        if self.doc is None or self.yaml is None:
            return
        buf = io.StringIO()
        self.yaml.dump(self.doc, buf)
        try:
            self.target.write_text(buf.getvalue(), encoding="utf-8")
        except OSError as exc:
            self._set_status(f"[red]Save failed:[/red] {exc}")
            return
        self.dirty = False
        self._set_status(f"[green]Saved[/green] {self.target}")

    def action_save_as(self) -> None:
        if self.doc is None or self.yaml is None:
            return

        def _apply(path_str: str | None) -> None:
            if not path_str:
                self._set_status("Save As cancelled.")
                return
            p = Path(path_str).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            buf = io.StringIO()
            self.yaml.dump(self.doc, buf)
            try:
                p.write_text(buf.getvalue(), encoding="utf-8")
            except OSError as exc:
                self._set_status(f"[red]Save failed:[/red] {exc}")
                return
            self.target = p
            self.dirty = False
            self._set_status(f"[green]Saved as[/green] {p}")

        self.push_screen(
            TextPromptModal("Save as — path:", default=str(self.target)),
            _apply,
        )

    def action_validate(self) -> None:
        """Round-trip + run the cost-stack loader against the on-disk copy.

        If there are unsaved changes, validate the in-memory doc by dumping
        to a temp file so the user can see issues without persisting first.
        """
        if self.yaml is None:
            return
        try:
            if self.dirty:
                import tempfile
                buf = io.StringIO()
                self.yaml.dump(self.doc, buf)
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".yaml", delete=False, encoding="utf-8",
                ) as fh:
                    fh.write(buf.getvalue())
                    tmp_path = fh.name
                load_cost_stack(tmp_path)
                msg = (
                    "[green]In-memory copy validates OK.[/green]\n"
                    "Schema version + all rate series resolvable.\n"
                    f"(validated against {tmp_path})"
                )
            else:
                load_cost_stack(self.target)
                msg = (
                    f"[green]Validates OK[/green] — {self.target}\n"
                    "Schema version + all rate series resolvable."
                )
            self.push_screen(ValidationModal(msg))
        except Exception as exc:
            self.push_screen(ValidationModal(f"[red]Validation error[/red]\n{exc}"))


def main() -> int:
    target: Path | None = None
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
    YamlEditorApp(target=target).run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
