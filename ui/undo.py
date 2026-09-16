"""One undo stack per WINDOW, and the per-document dirty state that hangs off it.

Phase 5 of docs/tabs-plan.md, and the part of it the plan called genuinely
uncertain. Read this before touching anything that pushes a command.

WHY THE STACK MOVED OFF THE CANVAS. Dragging a page from one tab into another
is ONE user action with TWO document-level effects: the page leaves A and
arrives in B. Split across two stacks there is no ordering that survives an
undo. Undo on B's stack re-inserts the page into A while A's stack still thinks
nothing happened, and the user is looking at a duplicate. Undo on A's first has
the mirror problem. QUndoGroup does not help: it only decides which of several
stacks is active, and the two halves still live in different histories.

One stack per window makes the move an ordinary single command with nothing to
pair up. The cost is that undo can now change a tab you are not looking at, and
the mitigation is that a command SWITCHES TO the document it is about to touch
before touching it (see `_PageCommand._focus`), so the user watches the thing
being undone rather than finding out later.

WHY DIRTY CANNOT COME OFF QUndoStack.isClean() ANY MORE. `setClean` marks one
index on one stack, and one stack now carries three documents' worth of
commands. Saving B would clear the modified marker on A. So each document keeps
a REVISION COUNTER instead: every command that touches it bumps the counter on
redo and drops it on undo, a save records the counter it was saved at, and the
document is dirty whenever the two differ. That is exactly QUndoStack's own
clean-index rule, scoped to one document rather than one stack.

The one case that rule gets wrong on its own is the branch: save at revision 3,
undo to 2, then make a new edit and the counter is 3 again while the content is
different. QUndoStack solves it by invalidating its clean index when the redo
branch is dropped; `push` below does the same thing, by telling every document
the stack has touched to give up a save marker that lived in the branch about
to disappear.
"""

import traceback
import weakref

from PySide6.QtGui import QUndoStack


class WindowUndoStack(QUndoStack):
    """The window's single history, plus a note of which documents are in it.

    The note is what lets a view leaving the window (a tear-off, or a document
    being closed and the view reused) take its commands out of reach.

    THIS USED TO CLEAR THE WHOLE STACK, on the reasoning that QUndoStack has no
    API to remove one command from the middle of its list. That reasoning was
    right about the API and wrong about the conclusion: `clear()` was verified
    (see the commit that changed this) to actually DELETE the underlying
    QUndoCommand objects, not just forget them, so "clear what is left, then
    push the survivors back" is not a workaround either, since the survivors
    are deleted C++ objects by the time there is anything to re-push. Closing
    one tab of several was wiping the whole window's undo history, unrelated
    edits in every other open tab included, which for a daily editing tool is
    a real cost, not a cosmetic one.

    So `drop_history_for` now leaves every command in place and NEUTERS only
    the ones that name the departing view: their `redo`/`undo` are overwritten
    with no-ops, in the instance dict, which is what PySide's C++ -> Python
    virtual dispatch reads from, so `QUndoStack.undo()`/`redo()` landing on one
    of these slots does nothing rather than replaying an edit against a
    document that may not even be open any more. `count()` no longer drops to
    zero the way it used to (a command sits inert rather than being removed),
    and undoing past a neutered command costs an extra keystroke with no
    visible effect, but every OTHER tab's history survives intact, which is
    the whole point.

    A command that names the departing view ALONGSIDE a view that is NOT
    leaving (a page dragged from this tab into another one, the one command
    the module docstring above is about) has no way to keep half of itself:
    neutering it loses the ability to undo that particular transfer, from
    either tab, from here on. The transfer already happened for real when it
    was done; only undoing it is off the table, and only once one side of it
    is gone.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        # Weak, because the stack outlives individual views and must never be
        # the reason one stays alive.
        self._touched: list = []

    # -- who is in here -----------------------------------------------------

    def note_touched(self, view):
        if view is None:
            return
        if not any(ref() is view for ref in self._touched):
            self._touched.append(weakref.ref(view))

    def tracked_views(self) -> list:
        """Live views this stack holds commands for, dead references dropped."""
        alive = []
        kept = []
        for ref in self._touched:
            view = ref()
            if view is not None:
                alive.append(view)
                kept.append(ref)
        self._touched = kept
        return alive

    def touches(self, view) -> bool:
        return any(v is view for v in self.tracked_views())

    def drop_history_for(self, view) -> bool:
        """Neuter this view's own commands, in place. True if any were found.

        Called when a view leaves this window alive, and when a canvas is
        handed a different document. Either way the commands that name it
        would replay against something that is no longer in this window, or no
        longer exists at all. So each is left where it sits, with `_tombstone`
        making sure landing on it during an undo or a redo does nothing.

        Every OTHER command, including one that shares a slot with this view's
        commands only by being ahead of or behind them in the same list, is
        untouched: this is the fix for the bug where closing one tab wiped a
        window's entire shared undo stack.
        """
        hit = False
        for index in range(self.count()):
            command = self.command(index)
            if command.redo is _NOOP:
                continue                      # already tombstoned, not a new hit
            if view in _affected(command):
                _tombstone(command)
                hit = True
        if hit:
            self._touched = [ref for ref in self._touched if ref() is not view]
        return hit

    # -- QUndoStack ---------------------------------------------------------

    def push(self, command):
        """Push, invalidating any save marker that lived in a dropped branch.

        `index() < count()` means the user has undone something and is now
        making a new edit, so QUndoStack is about to throw the redo branch
        away. Any document whose last save happened inside that branch can
        never get back to it, so its marker is retired here rather than
        silently reporting a document clean that is not.
        """
        if self.index() < self.count():
            for view in self.tracked_views():
                marker = getattr(view, "note_branch_dropped", None)
                if marker is not None:
                    marker()
        for view in _affected(command):
            self.note_touched(view)
        super().push(command)

    def clear(self):
        self._touched = []
        super().clear()


def _NOOP() -> None:
    """The one object every tombstoned command's redo/undo is set to.

    A single shared function, not a fresh `lambda: None` per call, so
    `command.redo is _NOOP` is a real identity check: it is how
    `drop_history_for` tells an already-neutered command from a live one,
    which is what keeps a second call against the same view answering False
    the way it always has.
    """
    return None


def _tombstone(command) -> None:
    """Make one command's redo/undo permanent no-ops, without deleting it.

    Setting `redo`/`undo` on the INSTANCE shadows the class body for a plain
    Python call, and it also shadows it for PySide's C++ -> Python virtual
    dispatch, which is what `QUndoStack.undo()`/`redo()` actually goes through
    to reach a command living inside it. So this is enough to make the
    command permanently inert from here on, wherever it happens to sit in the
    stack. Verified against `QUndoStack.clear()` actually deleting the
    underlying command objects, which is why this does not go anywhere near
    `clear()`.
    """
    command.redo = _NOOP
    command.undo = _NOOP


def _affected(command) -> tuple:
    """The DocumentViews a command says it touches, or none.

    Commands opt in by defining `affected_views()`. Anything that does not is
    still perfectly pushable; it just contributes nothing to the bookkeeping,
    which is what a command with no document behind it (a test double) wants.

    A command whose getter RAISES is a different thing entirely: it is a bug in
    that command, and the cost of it is a document that never goes dirty or a
    save marker that is never retired. The push still goes ahead (refusing the
    user's edit over a bookkeeping fault would be worse), but the traceback goes
    to stderr rather than being swallowed whole, which is how this went
    unnoticed long enough to be written up as "no output at all".
    """
    getter = getattr(command, "affected_views", None)
    if getter is None:
        return ()
    try:
        return tuple(v for v in getter() if v is not None)
    except Exception:
        traceback.print_exc()
        return ()
