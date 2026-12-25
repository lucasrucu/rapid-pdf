"""One open PDF, and every piece of UI and state that belongs to just that PDF.

Split out of MainWindow, phase 1 of docs/tabs-plan.md. Nothing in here is new.
The document, the canvas, the page panel, the Organizer, the toolbar, the search
bar and the Editor/Organizer switcher all used to hang off the window, which is
exactly why the window could only ever hold one PDF. They hang off this widget
now, so a shell can hold more than one of them later.

The Editor/Organizer QTabWidget below is NOT document tabs. It is a view
switcher for one document and it belongs in here, one per open PDF. Document
tabs are phase 2 and they go around this widget, not inside it.

WHAT STAYED ON THE WINDOW, AND WHY. Three controls act on a document but read
as part of the frame: the status bar's page box, the status bar's fit-mode
group, and the single-key tool shortcuts (v/h/r/l/t). They stay up there and
call down here, for three reasons. They are chrome, drawn in the status bar and
the menus rather than in the document area. They have to keep working when the
front document changes, which is a rebind, not a second copy. And two live
DocumentViews would each own a window-context QShortcut for "v", which Qt
reports as ambiguous and refuses to route. The search bar went the other way:
it is per document (its hits are page numbers in THIS document), so it lives in
here.

THREE THINGS IN HERE ARE LOAD-BEARING, AND THE WORST ONE FAILS SILENTLY.

1. The flush / save / strip / reload sequence. `_flush_annotations`,
   `_after_successful_save`, `_strip_baked_annotations` and
   `_load_saved_annotations` are what make annotations reopen editable instead
   of as flat pixels. The order is fixed, and they moved as one block. Break it
   and the file still saves; it just stops round-tripping, with nothing raised.

2. The markup-baked clone discipline. `_make_markup_baked_render` hands out a
   throwaway PDFDocument, and every one of them has a paired closer sitting
   next to the thing that makes it:

       _org_render    made by _refresh_organizer         closed by _close_org_render
       _panel_render  made by _refresh_panel_thumbnails  closed by _close_panel_render

   Every clone is closed exactly once, and `teardown()` closes both. That
   pairing is the whole defence: `_refresh_organizer` runs on every switch into
   the Organizer tab, so a missing close leaks a full fitz document per switch.

   THE ORDER WITHIN A REBUILD IS ALSO LOAD-BEARING, and that was known bug 6.
   Build the new clone, hand it over, THEN close the old one; never close first
   and build after, because both widgets rasterise from a queued zero timer and
   anything pumped in between is a render against a closed document. When a
   clone is being released rather than replaced, the widget's pointer at it is
   dropped first (`release_render_source`).

3. Undo stack ownership. `PDFCanvas.set_document` clears the undo stack, so one
   canvas can only ever serve one document. This widget owns its canvas
   outright and never shares it.

PHASE 3 ADDED BACKGROUNDING, and it is where the memory goes. `set_active` is
called by the tab bar on every switch, and a view that is no longer in front
drops its render cache and both markup clones. Phase 2's numbers say which half
matters: one document's six-entry pixmap cache is 207 MB, and ten live
documents plus twenty markup clones came to 2 MB between them. So
`invalidate_render_cache` is the saving and the clones are tidiness. The live
fitz document and the canvas scene stay, because those are what make a switch
back instant and what phase 1's finding 2 proved survive a move between
windows.

Releasing a clone on every tab switch is also what made known bug 6 fire
reliably rather than intermittently, which is why it was fixed in the same
phase. See `_refresh_organizer`.

PHASE 6 ADDED THE PENDING TAB, which is a view that stands for a file it has
not read yet. `stage_path` claims one, `ensure_loaded` opens it, and
`set_active` is what calls that: a restored tab is opened the first time it
comes to the front and never before. Everything that used to ask
`has_document()` to mean "is this tab free" asks `is_empty()` instead, because
a pending tab is spoken for with nothing loaded in it. See ui/session.py.

ONE PAGE EDIT, TWO PANELS. Delete and reorder are asked for by the left strip
and by the Organizer, and both asks land on `_delete_pages` / `_reorder_pages`,
which push a command. Neither panel edits the document itself. It used to: the
Organizer applied its own delete and this view mirrored it afterwards, which
left nothing to undo and cleared the window's whole history, so the one Delete
key meant two different things depending on which panel had focus. If a third
way to remove a page ever turns up, it goes through those two methods too.
"""

import os
import uuid

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QHBoxLayout, QMessageBox, QTabWidget, QVBoxLayout,
    QWidget,
)

from core.ocr_worker import OcrResult, ocr_file_stamp, run_ocr_enhance
from core.page_ops import is_permutation
from core.pdf_document import PDFDocument
from core.settings import dialog_start_dir, remember_dialog_dir
from ui.canvas import PDFCanvas
from ui.combine_dialog import CombineDialog
from ui.navigation import BookmarkOutline, NavigationHistory
from ui.ocr_dialog import OcrOptionsDialog
from ui.organizer import PageOrganizer
from ui.page_commands import (
    DeletePagesCommand, InsertPagesCommand, ReorderPagesCommand,
    TransferPagesCommand,
)
from ui.page_drag import find_source_view
from ui.password_prompt import ask_for_password
from ui.page_panel import PagePanel
from ui.search_bar import SearchBar
from ui.theme import ThemeManager
from ui.toolbar import ToolBar
from ui.worker import (
    SHUTDOWN_WAIT_MS, DocumentSearcher, report_task_error,
    run_blocking_with_progress, shutdown_tasks,
)

# Debounce for search-as-you-type: long enough that fast typing doesn't
# re-scan the document per keystroke, short enough to feel live.
SEARCH_DEBOUNCE_MS = 220

#: Files at or above this go through the threaded open; anything smaller is
#: read inline, exactly as it always was.
#:
#: A THRESHOLD RATHER THAN ALWAYS, and it is not timidity. Starting a thread,
#: raising a window-modal dialog and spinning a local event loop costs more
#: than parsing a 200 KB certificate, so below the line the threaded path would
#: make opening SLOWER while adding a flash of dialog to every double click.
#: The freeze this is here to remove belongs to the A1 drawings and the
#: 500-page packs, and to a file MuPDF decides to repair, which is where the
#: size is. Tests that want the threaded path lower this.
OPEN_ASYNC_MIN_BYTES = 4 * 1024 * 1024


def _transfer_note(warnings: dict) -> str:
    """The one line that says what a page move quietly lost or renamed.

    PyMuPDF reports none of it: an internal link whose target did not come
    along is dropped, layers are flattened, and a colliding form-field name is
    rewritten to `name [27]`. All three are silent, and none of them has a
    generic repair, so the honest thing is to say it once where the user is
    already looking. Empty when nothing was lost, which is the normal case.
    """
    parts = []
    links = warnings.get("links", 0)
    if links:
        parts.append(f"{links} internal link{'s' if links > 1 else ''} dropped")
    if warnings.get("layers"):
        parts.append("layers flattened")
    widgets = warnings.get("widgets", 0)
    if widgets:
        parts.append(f"{widgets} form field{'s' if widgets > 1 else ''} may be renamed")
    return f"  ({', '.join(parts)})" if parts else ""


def _read_pdf(path: str):
    """Build the callable the open worker runs. Module level, and it closes
    over nothing but the path, so there is no object in it the GUI thread also
    holds. See ui/worker.py for why that is the whole rule.

    Returns the fitz handle, or None for every case the core should answer:
    a locked file (which needs the prompt and the retry counters
    `PDFDocument.open` owns), a damaged one, a missing one. Only a clean open
    comes back from here, because only a clean open is worth having done twice.
    """
    def _open(ctx):
        import fitz

        ctx.raise_if_cancelled()
        try:
            handle = fitz.open(path)
        except Exception:
            return None
        if getattr(handle, "needs_pass", False):
            _close_pdf_handle(handle)
            return None
        return handle
    return _open


def _close_pdf_handle(handle):
    """Let go of a fitz document nobody wants, without caring why."""
    try:
        handle.close()
    except Exception:
        pass


class DocumentView(QWidget):
    """Everything that belongs to ONE open document."""

    #: The title line needs re-reading (name and/or modified state moved).
    #: The window title is window chrome, so the shell sets it; this only says
    #: when. Emitted from exactly the places that used to call _update_title().
    title_changed = Signal()

    #: Unsaved-changes state crossed a boundary. True means dirty.
    dirty_changed = Signal(bool)

    #: The viewed page moved, or the document under it changed size. The shell
    #: drives the status bar's page box off this.
    page_changed = Signal(int)

    #: A line for the status bar.
    status_message = Signal(str)

    #: This view has been asked to go away (File > Close PDF). The document is
    #: already closed by the time it goes out; what is left is the tab, and
    #: whether the window goes with it. See MainWindow._on_view_close_requested.
    close_requested = Signal()

    #: Files were chosen and want opening. The view does not open them itself
    #: because where they land is a decision about TABS, which is the window's:
    #: a file already open activates its tab, and anything else gets a new one.
    paths_requested = Signal(list)

    #: Files were chosen for a staged combine. Same reason: the merge lands in
    #: a tab, and picking that tab is the window's job.
    combine_requested = Signal(list)

    #: Republished from the canvas: the user zoomed manually, so no fit mode is
    #: active any more. The fit control is window chrome (see the module
    #: docstring), so the event has to cross the seam to reach it.
    fit_mode_broken = Signal()
    zoom_changed = Signal()
    navigation_changed = Signal()
    highlight_availability_changed = Signal()

    #: A freshly opened document should start in the remembered view mode.
    #: Applying it means checking a status-bar button, which is the window's,
    #: so the view asks rather than does.
    default_fit_requested = Signal()

    #: This document is about to be changed by something the user did while
    #: looking at ANOTHER tab, so bring it to the front first. Phase 5: one undo
    #: stack per window means Ctrl+Z can reach across tabs, and an edit you
    #: cannot see being undone is worse than no undo at all. DocumentArea
    #: switches to it; see _view_wiring.
    activation_requested = Signal()

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        # The theme is the window's, borrowed: this widget re-tints its own
        # code-drawn surfaces and hands the palette to the Combine dialog.
        self._theme = theme
        self._doc = PDFDocument()
        # A file this tab STANDS FOR but has not opened yet. Session restore is
        # the only thing that sets it (see ui/session.py): eight A1 drawings
        # opened at once before the window is usable would make startup feel
        # broken, and opening big drawings fast is the whole pitch. The tab
        # exists, is named after the path, and calls PDFDocument.open() the
        # first time it is brought to the front. `_pending_view` is the page,
        # zoom and fit to land on when that happens.
        self._pending_path = None
        self._pending_view: dict = {}
        self._current_page = 0
        self._navigation = NavigationHistory()
        self._has_page_labels = None
        self._last_page_label = None
        self._outline = None
        self._outline_stale = True
        self._bookmarks_visible = False
        self._page_panel_visible = True
        self._org_render = None  # throwaway clone backing the Organizer's markup thumbnails
        self._panel_render = None  # throwaway clone backing the left page panel's thumbnails
        self._dirty = False      # unsaved changes exist (annotations, page edits, merges)
        self._dirty_announced = False  # last value dirty_changed went out with
        # A stable name for THIS document, carried in a page drag's payload so
        # the drop can find its source in the live registry without holding a
        # reference to a widget that may be gone by the time the drop lands.
        self._doc_id = uuid.uuid4().hex
        # DIRTY IS A REVISION COUNTER NOW, not QUndoStack.isClean(). One stack
        # serves the whole window (see ui/undo.py), so its clean index cannot
        # answer the question for three documents at once. Every command that
        # touches this document bumps _rev on redo and drops it on undo; a save
        # records the value it was saved at; dirty is "they differ". A
        # _saved_rev of None means the saved state sat in a redo branch that has
        # since been thrown away and can never be returned to.
        self._rev = 0
        self._saved_rev = 0
        # Dirt that no command produced and no undo can take back: an Organizer
        # merge, an OCR pass. OR'd into dirty and cleared by a save. Page
        # deletes are NOT in that list any more; they are ordinary commands on
        # the stack, from either panel.
        self._forced_dirty = False
        # Front tab or background tab. True to start: a view is built to be
        # shown, and the only thing this flag gates is the RELEASE, so nothing
        # is gained by making a brand new view rebuild what it has not built.
        self._active = True
        self._ocr_thread = None  # active OCR QThread, or None when idle
        self._ocr_worker = None  # keep a ref alive alongside the thread
        self._ocr_job = None
        self._ocr_file_stamp = None
        # Rows the page panel should end up with highlighted after the next
        # structural edit (the pages that were just moved). Consumed once.
        self._pending_page_selection = None
        # Text-search state (driven by the Ctrl+F bar)
        self._search_hits: list = []   # [(page_num, fitz.Rect), ...]
        self._search_index = -1
        self._search_term = None       # term the hits were computed for
        self._search_start_page = 0
        self._search_timer = QTimer(self)   # search-as-you-type debounce
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._run_live_search)
        # The search thread and its private copy of the document. Built the
        # first time the find bar is opened, never before: a window of eight
        # restored tabs would otherwise start eight threads for a search
        # nobody has asked for. See ui/worker.py.
        self._searcher = None
        # Bumped whenever the live document changes, so the search thread knows
        # the copy it is holding is stale. Any value that changes will do.
        self._search_source_token = 0
        self._search_source_sent = None   # the token the searcher was last told
        # A Next/Previous that arrived while the search was still running, to
        # be applied to the hits when they land.
        self._search_pending_step = None
        # True while a threaded open is inside its local event loop, which is
        # the one window in which this view can be asked to open a second file.
        self._opening = False
        # The last open ended at the Cancel button rather than at an error.
        self._open_cancelled = False
        # The last open already put its own message in front of the user, so
        # `open_path` must not say it again.
        self._open_error_reported = False
        self._setup_ui()

    # ------------------------------------------------------------------
    # UI setup
    # ------------------------------------------------------------------

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._tabs = QTabWidget()
        self._tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self._tabs)

        # ---- Tab 0: Editor ----
        editor_widget = QWidget()
        self._editor_layout = editor_layout = QHBoxLayout(editor_widget)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(0)

        self._page_panel = PagePanel()
        self._page_panel.set_document(self._doc)
        self._page_panel.set_view(self)
        self._page_panel.page_selected.connect(self._on_page_selected)
        self._page_panel.pages_delete_requested.connect(self._delete_pages)
        self._page_panel.pages_reorder_requested.connect(self._reorder_pages)
        self._page_panel.pages_transfer_requested.connect(self._on_pages_dropped)
        editor_layout.addWidget(self._page_panel)

        self._canvas = PDFCanvas()
        self._canvas.annotation_changed.connect(self._on_annotation_changed)
        self._canvas.page_changed.connect(self._on_canvas_page_changed)
        self._canvas.link_activated.connect(self.goto_destination)
        # The canvas's edits move THIS document's revision counter, which is
        # what the modified marker is read off now. No cleanChanged connection:
        # the stack is about to become the whole window's (see set_undo_stack),
        # and one stack's clean index cannot speak for three documents.
        self._canvas.set_revision_owner(self)

        # Search bar sits above the canvas, hidden until Ctrl+F.
        self._search_bar = SearchBar()
        self._search_bar.search_changed.connect(self._on_search_term_changed)
        self._search_bar.next_requested.connect(lambda: self._search_step(1))
        self._search_bar.prev_requested.connect(lambda: self._search_step(-1))
        self._search_bar.closed.connect(self._on_search_closed)
        self._search_bar.ocr_requested.connect(self.choose_ocr_scope)
        # Re-apply highlights once a (debounced) page render lands, since
        # _load_page clears any overlays that belonged to the previous page.
        self._canvas.page_loaded.connect(self._on_canvas_page_loaded)

        canvas_col = QVBoxLayout()
        canvas_col.setContentsMargins(0, 0, 0, 0)
        canvas_col.setSpacing(0)
        canvas_col.addWidget(self._search_bar)
        canvas_col.addWidget(self._canvas, stretch=1)
        editor_layout.addLayout(canvas_col, stretch=1)

        self._toolbar = ToolBar()
        self._toolbar.tool_changed.connect(self._canvas.choose_markup_tool)
        self._toolbar.line_color_changed.connect(self._canvas.set_stroke_color)
        self._toolbar.fill_color_changed.connect(self._canvas.set_fill_color)
        self._toolbar.fill_cleared.connect(lambda: self._canvas.set_fill_enabled(False))
        self._toolbar.border_cleared.connect(self._canvas.clear_border)
        self._toolbar.opacity_previewed.connect(self._canvas.preview_opacity)
        self._toolbar.line_width_changed.connect(self._canvas.set_line_width)
        self._toolbar.opacity_changed.connect(self._canvas.set_opacity)
        self._toolbar.font_size_changed.connect(self._canvas.set_font_size)
        self._toolbar.font_color_changed.connect(self._canvas.set_font_color)
        self._toolbar.label_requested.connect(self._canvas.edit_selected_label)
        self._toolbar.preset_requested.connect(self._canvas.apply_style_preset)
        self._canvas.selection_changed.connect(self._toolbar.show_selection)
        self._canvas.text_selection_changed.connect(lambda _count: self.highlight_availability_changed.emit())
        editor_layout.addWidget(self._toolbar)

        self._tabs.addTab(editor_widget, "Editor")

        # ---- Tab 1: Organizer ----
        self._organizer = PageOrganizer()
        self._organizer.set_view(self)
        self._organizer.pages_transfer_requested.connect(self._on_pages_dropped)
        self._organizer.page_activated.connect(self._on_organizer_page_activated)
        # The SAME two slots the left thumbnail strip is wired to, on purpose:
        # one undoable code path for "delete these pages", one for "reorder
        # them", whichever panel asked.
        self._organizer.pages_reorder_requested.connect(self._reorder_pages)
        self._organizer.pages_delete_requested.connect(self._delete_pages)
        self._organizer.pages_insert_requested.connect(self._insert_pages)
        self._organizer.needs_rebuild.connect(self._refresh_organizer)
        self._tabs.addTab(self._organizer, "Organizer")

        # The status bar's fit group listens for this; republish it so the
        # window never has to hold a reference to the canvas.
        self._canvas.fit_mode_broken.connect(self.fit_mode_broken)
        self._canvas.zoom_changed.connect(self.zoom_changed)

    # ------------------------------------------------------------------
    # What the shell asks this view about itself
    # ------------------------------------------------------------------

    def has_document(self) -> bool:
        return self._doc.doc is not None

    def document(self):
        """The PDFDocument this view holds, for a dialog that needs to read it."""
        return self._doc

    def selected_page_rows(self) -> list:
        """Whichever panel is in front, the pages the user has picked.

        Split and Extract offers this as its starting selection, because
        picking the pages and then asking for them is the order the work
        happens in.
        """
        if self._tabs.currentIndex() == 1:      # Organizer tab
            # rotate_rows() is the grid's own answer to "what is lit up", and
            # it is the only public one. selected_rows() is the strip's name
            # for the same thing; the two panels have never shared it.
            return list(self._organizer.rotate_rows())
        return list(self._page_panel.selected_rows())

    def show_status(self, message: str):
        """Put one line in the status bar, next to the usual page position."""
        self._update_status(message)

    def is_pending(self) -> bool:
        """A restored tab that has not been opened yet. See `_pending_path`."""
        return self._pending_path is not None and self._doc.doc is None

    def is_empty(self) -> bool:
        """Nothing open and nothing on the way: the blank tab a window starts with.

        `not has_document()` used to be the whole question, and a lazy tab is
        the case that made it two. Everywhere that means "is this tab free to
        open something into" asks this instead, because a pending tab is spoken
        for even though nothing is loaded in it yet.
        """
        return self._doc.doc is None and self._pending_path is None

    def page_count(self) -> int:
        return self._doc.page_count()

    def current_page(self) -> int:
        return self._current_page

    def document_path(self):
        """The file this document came from, or None for an untitled merge.

        A pending tab answers with the file it is going to open, which is what
        makes the tab label, the tooltip, the duplicate-tab check and
        `WindowRegistry.find_by_path` all work on a tab nobody has opened yet.
        """
        return self._doc.path if self._doc.doc else self._pending_path

    def document_name(self):
        """The basename a title should show, or None with nothing open."""
        if not self._doc.doc:
            return os.path.basename(self._pending_path) if self._pending_path else None
        return os.path.basename(self._doc.path) if self._doc.path else "Untitled"

    def is_dirty(self) -> bool:
        return self._dirty

    def fit_mode(self):
        """The page-fit mode THIS canvas is actually in, or None.

        Not the same thing as the remembered setting: a manual zoom breaks the
        fit on one canvas and leaves the app-wide default alone. The window
        reads this when a tab comes to the front, so the status bar shows the
        mode the document on screen is in rather than the one that was chosen
        for some other tab.
        """
        return self._canvas.fit_mode()

    def view_scale(self) -> float:
        """How far this canvas is zoomed. Saved with the session; see fit_mode.

        Only worth restoring when no fit mode is active, because a fit
        recomputes the scale from the window size the moment it is applied.
        """
        return self._canvas.view_scale()

    def raster_scale(self) -> float:
        """The scale this document's pages are rasterised at.

        Saved with the session for one reason: `view_scale` is measured against
        it, so a zoom restored into a document rendered at a different raster
        scale is the wrong zoom. See PDFCanvas.view_scale.
        """
        return self._canvas.raster_scale()

    def refresh_chrome(self):
        """Re-announce everything the window's chrome reads off this view.

        Called when this view comes to the front, where the status line, the
        page box and the title are all still showing the tab that just left.
        One call because they already share one publisher.
        """
        self._update_status()

    def undo_stack(self):
        """The stack this view's edits go on: the WINDOW's, once it is in one.

        Phase 5 moved it. A cross-document page move is one action with two
        document-level effects, and there is no ordering of two stacks that
        undoes it without leaving a duplicate, so the window owns one stack and
        every tab in it shares it. `MainWindow` hands it over in `_new_view`
        and `adopt`; until then this is the canvas's own, which is what lets a
        DocumentView still be built with no window at all. See ui/undo.py.
        """
        return self._canvas.undo_stack

    def set_undo_stack(self, stack):
        """Join a window's shared history (or leave one, by passing None)."""
        self._canvas.set_undo_stack(stack)

    def doc_id(self) -> str:
        """A stable name for this document, for a page drag's payload."""
        return self._doc_id

    def transfer_label(self) -> str:
        """What to call this document in the other one's close prompt."""
        return self.document_name() or "an untitled document"

    def request_activation(self):
        """Ask to be brought to the front, before something changes under me."""
        self.activation_requested.emit()

    # -- dirty, as a revision counter -----------------------------------

    def note_revision(self, delta: int):
        """One command touching this document was applied (+1) or undone (-1)."""
        self._rev += int(delta)
        self._sync_dirty()

    def note_branch_dropped(self):
        """A redo branch is about to be thrown away by a new edit.

        If this document's last save lives in that branch, the counter can
        never come back to it, so the marker is retired and the document stays
        dirty until it is saved again. Same rule QUndoStack applies to its own
        clean index, scoped to one document.
        """
        if self._saved_rev is not None and self._saved_rev > self._rev:
            self._saved_rev = None

    def _sync_dirty(self):
        """Recompute the modified state and announce it if it moved."""
        self._dirty = bool(
            self._forced_dirty
            or self._saved_rev is None
            or self._rev != self._saved_rev
        )
        self._update_title()

    def _reset_revisions(self):
        """Back to "in sync with disk", for a fresh open or a close."""
        self._rev = 0
        self._saved_rev = 0
        self._forced_dirty = False
        self._dirty = False

    # ------------------------------------------------------------------
    # What the shell does to this view
    # ------------------------------------------------------------------

    def apply_palette(self, palette):
        """Re-tint the code-drawn surfaces inside this view."""
        self._canvas.apply_palette(palette)
        self._page_panel.apply_palette(palette)
        self._organizer.apply_palette(palette)
        self._toolbar.apply_palette(palette)

    def set_page_panel_visible(self, visible: bool):
        """Driven by the View menu's Show Page Panel action, which owns the
        setting. The panel itself is per document, so it lives here."""
        self._page_panel_visible = visible
        self._page_panel.setVisible(visible and not self._bookmarks_visible)

    def set_fit_mode(self, mode: str):
        """Apply a page-fit mode to this view's canvas.

        The choosing, the remembering and the button that shows it are the
        window's (see MainWindow.choose_fit_mode); this is just the applying.
        """
        self._canvas.set_fit_mode(mode)

    def trigger_tool(self, tool: str):
        """Apply a tool shortcut owned by the window."""
        self._toolbar.trigger_tool(tool)

    def can_highlight_text(self) -> bool:
        return self._tabs.currentIndex() == 0 and self._canvas.has_text_selection()

    def highlight_selected_text(self) -> bool:
        return self.can_highlight_text() and self._canvas.highlight_text_selection()

    def bring_to_front(self):
        self._canvas.bring_to_front()

    def send_to_back(self):
        self._canvas.send_to_back()

    def lookup_page_label(self, label):
        if self.has_document():
            try:
                pages = self._doc.doc.get_page_numbers(label, only_one=True)
                return pages[0] if pages else None
            except (IndexError, RuntimeError, ValueError):
                pass
        return None

    def current_page_label(self):
        if not self.has_document():
            return None
        page = self._current_page
        if self._last_page_label is not None and self._last_page_label[0] == page:
            return self._last_page_label[1]
        document = self._doc.doc
        try:
            if self._has_page_labels is None:
                self._has_page_labels = bool(document.get_page_labels())
            label = document[page].get_label() if self._has_page_labels else ""
        except (IndexError, RuntimeError, ValueError):
            label = ""
        if label == str(page + 1):
            label = ""
        self._last_page_label = (page, label)
        return label

    def bookmarks_visible(self):
        return self._bookmarks_visible

    def set_bookmarks_visible(self, visible):
        visible = visible and self.has_document()
        if visible == self._bookmarks_visible:
            return
        self._bookmarks_visible = visible
        if visible:
            if self._outline is None:
                self._outline = BookmarkOutline()
                self._outline.activated.connect(self.goto_destination)
                self._editor_layout.insertWidget(0, self._outline)
            self._tabs.setCurrentIndex(0)
            self._reload_bookmarks()
        self._outline.setVisible(visible)
        self._page_panel.setVisible(self._page_panel_visible and not visible)
        self.navigation_changed.emit()

    def _reload_bookmarks(self):
        if self._bookmarks_visible and self._outline_stale and self.has_document():
            self._outline.load(self._doc.doc)
            self._outline_stale = False

    def _reset_navigation(self):
        self._navigation.clear()
        self._has_page_labels = None
        self._last_page_label = None
        self._outline_stale = True
        self._reload_bookmarks()
        self.navigation_changed.emit()

    def navigation_position(self):
        return self._canvas.navigation_position()

    def _record_navigation(self, previous):
        if self._navigation.record(previous, self.navigation_position()):
            self.navigation_changed.emit()

    def can_navigate_back(self):
        return bool(self._navigation.back)

    def can_navigate_forward(self):
        return bool(self._navigation.forward)

    def navigate_back(self):
        return self._travel_history(backward=True)

    def navigate_forward(self):
        return self._travel_history(backward=False)

    def _travel_history(self, *, backward):
        if not self.has_document():
            return False
        position = self._navigation.travel(self.navigation_position(), backward=backward)
        if position is None:
            return False
        self._on_page_selected(position.page, immediate=True)
        self._canvas.restore_navigation_position(position)
        self._organizer.reveal_page(position.page)
        self.navigation_changed.emit()
        return True

    def jump_to_page(self, page_num: int):
        self.goto_destination(page_num)

    def goto_destination(self, page_num, point=None, zoom=0):
        """Navigate to a zero-based page and optional displayed PDF point."""
        if not self.has_document() or not 0 <= page_num < self.page_count():
            return False
        previous = self.navigation_position()
        self._on_page_selected(page_num, immediate=True)
        if zoom > 0:
            self._canvas.set_fit_mode(None)
            self._canvas.set_view_scale(zoom / self._canvas.raster_scale())
        if point is not None:
            self._canvas.center_pdf_destination(point)
        self._organizer.reveal_page(page_num)
        self._record_navigation(previous)
        return True

    def mark_clean(self):
        """Stop the close path asking about unsaved changes again.

        For the one caller that has already put the question itself (the update
        strip). Deliberately does not touch the title: neither did the line it
        replaces.
        """
        self._forced_dirty = False
        self._saved_rev = self._rev
        self._dirty = False

    def is_active(self) -> bool:
        """Whether this is the front tab of its window."""
        return self._active

    def set_active(self, active: bool):
        """Front tab, or backgrounded. Driven by DocumentArea on every switch.

        This is the memory rule from phase 3 of docs/tabs-plan.md, and phase 2's
        measurements decided its order of importance. Backgrounding drops:

          - THE PIXMAP CACHE, which is where the cost is. One document's six
            entries at A1 and zoom 1.5 measured 207 MB, and ten open documents
            measured 2.02 GB of caches against 2 MB of everything else. It is
            one call and it cannot fail. Measured saving, six A1 tabs with
            every cache full: 1249 MB down to 387 MB, about 173 MB a tab. It is
            173 and not 207 because the canvas scene holds the page currently
            on screen as its background item and QPixmap is implicitly shared,
            so that one entry is not freed by dropping the cache. The corollary
            is that a tab where only one page was ever rendered saves nothing.
          - THE TWO MARKUP CLONES, worth about a megabyte, released because
            leaving them is a slow leak rather than because it is a saving.

        What deliberately stays: the live fitz document and the canvas scene.
        Those are what make a tab switch instant, and what finding 2 in the
        plan proved survive a move between windows.

        AND IT IS WHERE A RESTORED TAB IS OPENED, above the early return rather
        than below it. A view is built with `_active` already True (nothing is
        gained by making a brand new view rebuild what it has not built), so
        the first tab of a restored window is made current without `_active`
        ever changing, and a load hung off the flag would never run for it.
        """
        if active:
            self.ensure_loaded()
        if active == self._active:
            return
        self._active = active
        if active:
            self._on_activated()
        else:
            self._on_backgrounded()

    def _on_backgrounded(self):
        """Give back what a document nobody is looking at does not need."""
        if not self._doc.doc:
            return
        self._doc.invalidate_render_cache()
        self._close_org_render()
        self._close_panel_render()

    def _on_activated(self):
        """Rebuild what backgrounding released. Idempotent, and cheap.

        Only the panel is rebuilt unconditionally: it is on screen the moment
        the tab is. The Organizer is rebuilt only when it is the tab being
        shown, because `_on_tab_changed` already rebuilds it on the way in and
        doing it here as well would clone the document twice for one switch.
        """
        if not self._doc.doc:
            return
        self._refresh_panel_thumbnails(current_page=self._current_page)
        if self._tabs.currentIndex() == 1:
            self._refresh_organizer()

    def rerender_for_screen_change(self):
        """Redraw after the window landed on a monitor at a different scale.

        Cached page pixmaps are DEVICE-dependent. Rendered for a 1.0 screen and
        shown on a 1.5 one they are soft, and the panel thumbnails go with
        them. Nothing about the document changed, so this is a cache drop and a
        redraw, the same three calls the OCR path makes for the same reason.

        Phase 4 needs it because the tear-off can put a document on another
        monitor in one gesture. `MainWindow._on_screen_changed` covers every
        later move of the window; the gesture checks the ratio itself on the
        drop, which is the one move that happens before there is a window to
        have listened to.
        """
        if not self._doc.doc:
            return
        self._doc.invalidate_render_cache()
        self._canvas.reload_current_page()
        self._refresh_panel_thumbnails(current_page=self._current_page)

    def teardown(self):
        """Release everything this view owns, on the way out for good.

        THE THREADS GO FIRST, and the order is the point. `self._doc.close()`
        frees a fitz document; a search thread part way through a page of the
        copy it made would not care, but a threaded open still holding a handle
        would, and neither may be left running into a widget that is going
        away. Both are stopped and JOINED here, so nothing this view started
        outlives it. See ui/worker.py.

        OCR has a detached thread and can only apply its result while this
        view owns the current job. Revoke that ownership before releasing the
        live PDF.
        """
        self._canvas.release_page_detail()
        self._shutdown_ocr()
        if self._searcher is not None:
            self._searcher.shutdown()
            self._searcher = None
        shutdown_tasks(self)
        self._pending_path = None
        self._pending_view = {}
        self._close_org_render()
        self._close_panel_render()
        self._doc.close()

    def _shutdown_ocr(self):
        """Discard any result for this view and let native OCR finish safely."""
        if self._ocr_worker is None:
            return
        self._ocr_job = None
        self._ocr_worker.cancel()
        thread = self._ocr_thread
        if thread is not None:
            # The detached thread also survives a slow, uncancellable native
            # call. Its callback cannot touch a closed or newly opened PDF.
            thread.wait(SHUTDOWN_WAIT_MS)
        self._ocr_thread = None
        self._ocr_worker = None
        QApplication.processEvents()

    # ------------------------------------------------------------------
    # File operations
    # ------------------------------------------------------------------

    def open_pdf(self):
        """File > Open. Picks the files; the window decides where they land."""
        paths, _ = QFileDialog.getOpenFileNames(
            self.window(), "Open PDFs", dialog_start_dir(self._doc.path),
            "PDF Files (*.pdf)"
        )
        if not paths:
            return
        remember_dialog_dir(paths[0])
        self.paths_requested.emit(sorted(paths))

    def open_path(self, path: str) -> bool:
        """Open ONE file into this view, which must be empty.

        THIS IS WHERE THE APPEND USED TO BE. `open_paths` took a list, and with
        a document already open it merged every one of them onto the end of it.
        Opening a second PDF silently changed the one you were reading, and the
        next Save wrote that merge over the file. A second file is a second tab
        now, so this takes one path and never touches an open document.

        Appending still exists where somebody asked for it: the Organizer's
        Add Pages, and the Combine dialog.
        """
        if self._doc.doc:
            return False
        ocr_stamp = ocr_file_stamp(path)
        if not self._load_document(path):
            if self._open_cancelled or self._open_error_reported:
                # Either the user cancelled the read, in which case there is
                # nothing to say and nothing to clean up, or the worker's own
                # failure has already been reported WITH its traceback. The tab
                # is empty either way, which is where it started.
                return False
            if self._doc.needs_password():
                # The prompt owns every word the user sees for a locked file:
                # a cancel is silent, and an exhausted retry has already
                # warned. A box from here would be the same news twice.
                if not ask_for_password(self._doc, parent=self.window()):
                    return False
            else:
                # The document knows WHY. Falls back to the old line otherwise.
                QMessageBox.critical(
                    self.window(), "Error",
                    self._doc.last_open_error or f"Could not open:\n{path}")
                return False
        self._ocr_file_stamp = ocr_stamp
        self._doc.detail_file_stamp = (os.path.abspath(ocr_stamp[0]), *ocr_stamp[1:]) if ocr_stamp else None
        self._reset_revisions()       # freshly opened, in sync with disk
        self._canvas.set_document(self._doc)
        self._current_page = 0
        self._reset_navigation()
        # Stale search hits reference the previous document's pages.
        self._search_hits = []
        self._search_index = -1
        self._search_term = None
        self._invalidate_search_source()
        # A freshly opened file may carry an editable model to restore.
        self._load_saved_annotations()
        # Populate the panel after loading markup so visible thumbnails only
        # render once, from the source that will actually be displayed.
        self._refresh_panel_thumbnails()
        self._apply_default_fit()
        self._update_status()
        return True

    # ------------------------------------------------------------------
    # Reading the file, off the GUI thread when it is worth it
    # ------------------------------------------------------------------

    def _load_document(self, path: str) -> bool:
        """Get `path` into `self._doc`. Same answer as `PDFDocument.open`.

        WHAT MAKES THIS SAFE TO THREAD, when saving is not. The view is empty
        when this runs (`open_path` refuses otherwise), so the handle the
        worker builds is not reachable from the GUI thread until the worker has
        finished with it and the queued result lands. That is the module rule
        in ui/worker.py: a worker may only touch a document no other thread can
        reach. Handing the finished handle over afterwards is fine; two threads
        in it at once would not be.

        EVERY PATH THAT IS NOT A CLEAN OPEN FALLS BACK TO THE CORE. A locked
        file, a broken file, an unreadable one: `PDFDocument.open` owns the
        error text, the locked-handle bookkeeping and the retry counters, and
        none of that is worth a second copy out here. By the time the fallback
        runs, MuPDF has already parsed the file once on the worker and the OS
        cache is warm, so the second read costs almost nothing.

        `adopt` plus the path is exactly a successful `open`: it closes what was
        there, discards any locked handle, drops the render cache and the scale
        decision, clears `_structure_changed` and resets the authentication, and
        the two lines after it put back the only two things `adopt` means to
        leave off, since this document does have a file behind it.
        """
        self._open_cancelled = False
        self._open_error_reported = False
        if self._opening or not self._should_thread_open(path):
            return self._doc.open(path)

        self._opening = True
        try:
            status, handle, message, details = run_blocking_with_progress(
                self.window(), _read_pdf(path), "Opening",
                f"Opening {os.path.basename(path)}…",
                name="open-pdf", dispose=_close_pdf_handle)
        finally:
            self._opening = False

        if status == "ok" and handle is not None:
            self._doc.adopt(handle)
            self._doc.path = path
            self._doc.last_open_error = None
            return True
        if status == "failed":
            # The worker blew up somewhere the core would have reported
            # cleanly. Say so, with the traceback, rather than letting it
            # vanish into a build that has no console.
            report_task_error(self.window(), "Open Error",
                              f"Could not open:\n{path}\n\n{message}", details)
            self._doc.last_open_error = f"Could not open the PDF:\n{message}"
            # Said once, with the traceback. `open_path`'s own box would be the
            # same news a second time, and without the useful half.
            self._open_error_reported = True
            return False
        if status == "cancelled":
            # The user said no. `open_path` reads this and stays quiet, because
            # a box saying "you cancelled" is the same news twice. The handle,
            # if the worker got one anyway, is closed by `dispose` when the
            # thread lands.
            self._open_cancelled = True
            self._doc.last_open_error = None
            return False
        # A clean run that came back with nothing: locked, damaged or gone.
        # The core decides which, and says it in its own words. It re-reads a
        # file MuPDF has just been through, so this costs next to nothing.
        return self._doc.open(path)

    def _should_thread_open(self, path: str) -> bool:
        """Whether this file is big enough that a thread pays for itself."""
        try:
            return os.path.getsize(path) >= OPEN_ASYNC_MIN_BYTES
        except OSError:
            # It is not there, or not readable. Let the core say so.
            return False

    def stage_path(self, path: str, page: int = 0, zoom: float = 0.0,
                   fit_mode: str | None = None,
                   raster_scale: float = 0.0) -> bool:
        """Claim this empty view for a file WITHOUT opening it. Restore only.

        The tab that results is named after `path` and behaves like an open tab
        everywhere the name is what matters (the label, the tooltip, the
        already-open check, the close prompt). What it does not do is read the
        file, which is the point: a window of eight A1 drawings comes up as
        fast as an empty one and each document is read when it is first looked
        at. `ensure_loaded` is where that happens.
        """
        if self._doc.doc or not path:
            return False
        self._pending_path = path
        self._pending_view = {"page": page, "zoom": zoom, "fit_mode": fit_mode,
                              "raster_scale": raster_scale}
        self.title_changed.emit()
        return True

    def ensure_loaded(self) -> bool:
        """Open a pending tab's file, now. True if there was one to open.

        Driven by `set_active`, so the first time a restored tab comes to the
        front it becomes an ordinary open document and every later question
        about it is answered the ordinary way. A file that has gone since the
        session was saved reports itself through `open_path`'s message box,
        which is the right amount of noise for one tab the user just clicked;
        the whole-session case is filtered before any of these are made (see
        ui/session.py).
        """
        path = self._pending_path
        if path is None or self._doc.doc:
            return False
        # Cleared FIRST. open_path refuses to run against a view it thinks is
        # already spoken for, and a failed open must leave an ordinary empty
        # tab rather than one that tries again on every switch.
        self._pending_path = None
        wanted = self._pending_view
        self._pending_view = {}
        if not self.open_path(path):
            self.title_changed.emit()
            return True
        page = wanted.get("page") or 0
        if 0 < page < self._doc.page_count():
            self.jump_to_page(page)
        fit = wanted.get("fit_mode")
        if fit:
            self.set_fit_mode(fit)
        else:
            zoom = wanted.get("zoom") or 0.0
            if zoom > 0:
                # No fit mode was active when this was saved, so the canvas was
                # at a hand-set zoom. `_apply_default_fit` has already put a fit
                # on it by now; taking that off is what restores what was there.
                #
                # THE SAVED ZOOM IS IN THE OLD RASTER SCALE'S UNITS. A view
                # scale is scene pixels to screen pixels and the scene is the
                # page rendered at the raster scale, so the same picture is a
                # different number at a different scale. A document sharpened
                # since the session was written (the setting changed, or the
                # build gained adaptive scaling) would otherwise come back at
                # twice the size. Convert through the ratio; a session with no
                # recorded scale was written by a build that used 1.5 for
                # everything, which is what the settings reader defaults it to.
                was = wanted.get("raster_scale") or 0.0
                now = self._canvas.raster_scale()
                if was > 0 and now > 0:
                    zoom = zoom * was / now
                self._canvas.set_fit_mode(None)
                self._canvas.set_view_scale(zoom)
        return True

    def combine_pdfs(self):
        """File > Combine PDFs: pick files, stage them as movable cards, merge
        only when Combine is clicked.

        The open document is no longer closed to make room. The merge is a new
        document, so it gets a tab of its own and whatever was being read stays
        where it was.
        """
        paths, _ = QFileDialog.getOpenFileNames(
            self.window(), "Combine PDFs", dialog_start_dir(self._doc.path),
            "PDF Files (*.pdf)"
        )
        if not paths:
            return
        remember_dialog_dir(paths[0])
        self.combine_requested.emit(sorted(paths))

    def combine_paths(self, paths: list):
        """Run the staged combine into this view, which must be empty."""
        if self._doc.doc or not paths:
            return
        self._combine_with_dialog(list(paths))

    def _combine_with_dialog(self, paths: list):
        """Run the staged-combine dialog and adopt its merged output.

        The dialog holds everything in memory: cancelling (or closing it)
        leaves the app and every input file exactly as they were."""
        dlg = CombineDialog(paths, palette=self._theme.palette, parent=self.window())
        if dlg.exec() != CombineDialog.DialogCode.Accepted:
            return
        merged = dlg.merged_document()
        if merged is None or len(merged) == 0:
            if merged is not None:
                merged.close()
            return
        self._doc.adopt(merged)       # untitled: first save goes to Save As
        self._canvas.set_document(self._doc)
        self._current_page = 0
        self._reset_navigation()
        self._search_hits = []
        self._search_index = -1
        self._search_term = None
        self._invalidate_search_source()
        self._mark_dirty()
        self._refresh_panel_thumbnails()
        self._apply_default_fit()
        self._update_status(f"Combined {len(paths)} files (not saved yet)")

    def copy_selection(self):
        """Copy the selected annotations into the in-app clipboard."""
        if not self._doc.doc:
            return
        n = self._canvas.copy_selected()
        if n:
            self._update_status(f"Copied {n} object(s), Ctrl+V to paste")
        elif self._canvas.has_text_selection():
            # copy_selected returns 0 for a text copy: the text went to the
            # system clipboard, not the in-app one Ctrl+V reads.
            self._update_status("Copied text")

    def paste(self):
        """Paste in-app copied annotations if any, else fall back to a clipboard image."""
        if not self._doc.doc:
            QMessageBox.warning(self.window(), "No PDF", "Open a PDF first.")
            return
        if self._canvas.has_clipboard_items():
            self._canvas.paste_clipboard_items()
            self._update_status("Pasted, drag to move, drag handles to resize")
        else:
            self.paste_image()

    def paste_image(self):
        """Paste a clipboard image (from Word, a screenshot, etc.) as a movable object."""
        if not self._doc.doc:
            QMessageBox.warning(self.window(), "No PDF", "Open a PDF first.")
            return
        if QApplication.clipboard().image().isNull():
            self._update_status("Clipboard has no image to paste")
            return
        self._canvas._paste_from_clipboard()
        self._update_status("Pasted image, drag to move, drag handles to resize")

    def request_close(self) -> bool:
        """File > Close PDF (Ctrl+W): close the document and tell the shell
        this view was asked to go.

        The document half and the announcement are separate because the
        internal callers (a combine, a CLI launch) want the document closed
        without saying the view is finished.
        """
        if not self.close_document():
            return False
        self.close_requested.emit()
        return True

    def close_document(self) -> bool:
        """Close the current document so the next Open starts fresh instead of
        appending. False when there was nothing open, or the user cancelled."""
        if not self._doc.doc:
            if self._pending_path is None:
                return False
            # A restored tab nobody ever opened. There is no document to save
            # and nothing to release, so closing it is forgetting the file it
            # stood for. Answering False here would make Ctrl+W a dead key on
            # every tab of a freshly restored window.
            self._pending_path = None
            self._pending_view = {}
            self._update_status()
            return True
        if not self.maybe_save_before_close():
            return False
        self.clear_document()
        return True

    def clear_document(self):
        """Drop the open document and return the view to its empty state.

        The prompt is the caller's job: this runs after the decision to close
        has been made, which is why both `close_document` and the
        X-closes-document path in MainWindow.closeEvent can share it.

        `_shutdown_ocr` goes first, same as in `teardown`: an "Enhance for
        Search" pass still running when `self._doc.close()` below runs is
        what lets its result land on a document that is no longer open. See
        `_shutdown_ocr` for the whole story.
        """
        self._shutdown_ocr()
        self._close_org_render()
        self._close_panel_render()
        self._search_bar.hide()
        self._on_search_closed()
        self.set_bookmarks_visible(False)
        self._doc.close()
        self._reset_navigation()
        self._ocr_file_stamp = None
        self._reset_revisions()
        self._canvas.set_document(self._doc)
        self._page_panel.set_document(self._doc)
        # Closing the doc must also clear the Organizer (it holds its own page
        # grid and isn't refreshed by the canvas/panel updates above). With no
        # doc open this empties the grid and disables its buttons.
        self._organizer.set_document(self._doc, None)
        self._current_page = 0
        self._invalidate_search_source()
        self._update_status()

    def _after_successful_save(self, status: str):
        """Shared post-save bookkeeping for both Save and Save As.

        Both paths do the identical work once the write succeeds: clear the
        dirty/clean state, strip the baked markup back out of the live doc,
        drop baked image overlays, and re-sync the panel to the saved page.
        """
        # Ctrl+Z back to here won't prompt to save. Not setClean(): the stack
        # is the whole window's, so its clean index cannot mean "B is saved"
        # without also claiming it for A and C. This document remembers the
        # revision it was written at instead, and the ledger of pages it swapped
        # with another tab is settled by the same write.
        self._forced_dirty = False
        self._saved_rev = self._rev
        self._dirty = False
        self._ocr_file_stamp = ocr_file_stamp(self._doc.path)
        # The file on disk is the document again, so the search thread can go
        # back to reading it rather than a serialised copy.
        self._invalidate_search_source()
        self._doc.clear_transfer_ledger()
        self._strip_baked_annotations()
        self._canvas.drop_baked_image_items()  # avoid re-baking images on the next save
        self._refresh_panel_thumbnails()  # keep panel in sync with the saved page state
        # Rebuilding the panel resets its selection to row 0; restore the row to the
        # page actually being viewed so the thumbnail highlight stays put after save.
        self._page_panel.set_current_page(self._current_page)
        self._update_status(status)

    # SAVE IS THE ONE THAT STAYED ON THE GUI THREAD, AND IT IS NOT AN OVERSIGHT.
    #
    # The rule in ui/worker.py is that a worker may only touch a document no
    # other thread can reach, and a save cannot be made to satisfy it:
    #
    #   - A SIGNED OR ENCRYPTED IN-PLACE SAVE writes INCREMENTALLY THROUGH THE
    #     LIVE HANDLE (see PDFDocument.save_plan). That handle is the one the
    #     canvas and the thumbnail panel render from, continuously. Writing
    #     through it from a worker while the GUI thread reads it is exactly the
    #     two-threads-one-document case that produces an access violation
    #     rather than an exception. There is no version of this that is safe
    #     off-thread, and there is no copy to make instead: an incremental
    #     write is defined against the file it was opened from.
    #   - A PLAIN REWRITE reads the live document too. It could be done on a
    #     private copy, but the copy costs a `tobytes` of the whole document on
    #     THIS thread, which is most of what a save spends. That would move the
    #     disk write off the GUI thread and leave the serialisation on it: a
    #     lot of new machinery, a fork in the one code path that must never
    #     write the wrong bytes, and almost none of the freeze removed.
    #
    # So it stays here, with a wait cursor, and the honest answer is in the
    # report: making this genuinely asynchronous needs a split inside
    # core/pdf_document.py between "serialise this document" and "write these
    # bytes there", which is not this change's to make.

    def _begin_saving(self):
        """Wait cursor and a status line for the length of the write.

        AND NOTHING PUMPS THE EVENT LOOP HERE, which is the interesting part.
        The obvious way to make a busy cursor visible during synchronous work
        is a `processEvents` to force the repaint. Measured, that crashes: the
        Organizer and the page panel rasterise from a queued zero timer against
        a markup-baked clone, and pumping the loop mid-save runs those against a
        document the save is part way through replacing. It is known bug 6 in
        this file's docstring, from the other end. `setOverrideCursor` reaches
        the platform cursor on its own, so the cursor changes without any of
        that, and the status line catches up when the save returns.
        """
        self.status_message.emit("Saving…")
        QApplication.setOverrideCursor(QCursor(Qt.CursorShape.WaitCursor))

    def _end_saving(self):
        QApplication.restoreOverrideCursor()

    def save_pdf(self) -> bool:
        if not self._doc.doc:
            return False
        # A merged/untitled doc has no source file → force a destination via Save As.
        if self._doc.path is None:
            return self.save_pdf_as()
        self._begin_saving()
        try:
            self._flush_annotations()
            written = self._doc.save()
        finally:
            self._end_saving()
        if written:
            self._after_successful_save("Saved")
            return True
        self._report_failed_save()
        return False

    def save_pdf_as(self) -> bool:
        if not self._doc.doc:
            return False
        path, _ = QFileDialog.getSaveFileName(
            self.window(), "Save PDF As", dialog_start_dir(self._doc.path),
            "PDF Files (*.pdf)")
        if not path:
            return False
        remember_dialog_dir(path)
        self._begin_saving()
        try:
            self._flush_annotations()
            # save() adopts `path` as the new canonical path
            written = self._doc.save(path)
        finally:
            self._end_saving()
        if written:
            self._after_successful_save(f"Saved to {path}")
            return True
        self._report_failed_save()
        return False

    def _report_failed_save(self):
        """Say what went wrong, in the words PDFDocument put together.

        It used to say "Could not save the PDF" whatever had happened, which
        was actively misleading for the one failure that does not lose the
        work: an in-place save whose swap over the original fails writes the
        new content to a `.bak` beside it and adopts that file. The user has to
        be told, because the document in front of them is now a different file
        from the one they opened. The title and the tab label both follow the
        path, so both are re-read here.
        """
        if self._doc.last_save_recovered and self._doc.is_open():
            self._after_successful_save(f"Saved recovery copy to {self._doc.path}")
        QMessageBox.critical(
            self.window(), "Save Error",
            self._doc.last_save_error or "Could not save the PDF.")
        self.title_changed.emit()
        self._update_status()

    def choose_ocr_scope(self):
        """Choose pages and language from the File menu or Find."""
        if not self._doc.is_open():
            QMessageBox.warning(self.window(), "No PDF", "Open a PDF first.")
            return
        if self._ocr_thread is not None:
            self._update_status("OCR is already running for this PDF.")
            return
        selection = sorted(set(self.selected_page_rows()))
        dialog = OcrOptionsDialog(self._current_page, selection, self.window())
        if dialog.exec() == dialog.DialogCode.Accepted:
            self.enhance_for_search(dialog.pages.currentData(),
                                    language=dialog.languages.currentData())

    def enhance_for_search(self, page_nums=None, *, language="eng"):
        if not self._doc.is_open():
            QMessageBox.warning(self.window(), "No PDF", "Open a PDF first.")
            return
        if self._ocr_thread is not None:
            self._update_status("OCR is already running for this PDF.")
            return
        if page_nums is not None:
            page_nums = tuple(sorted({page for page in page_nums if 0 <= page < self.page_count()}))
            if not page_nums:
                return

        # A clean document can be opened directly in the worker. Unsaved edits
        # and authorized encrypted documents need a private in-memory snapshot.
        source_path = None
        if (self._ocr_file_stamp and not self.is_dirty() and not self._doc.is_encrypted()
                and ocr_file_stamp(self._doc.path) == self._ocr_file_stamp):
            source_path = self._doc.path

        job = self._ocr_job = object()
        revision = self._rev
        token = self._search_source_token
        stamp = self._ocr_file_stamp

        def can_apply():
            if self._ocr_job is not job or token != self._search_source_token or revision != self._rev:
                return False
            return not source_path or ocr_file_stamp(source_path) == stamp

        def on_done(result):
            if self._ocr_job is job:
                self._on_ocr_finished(result, language)

        self._update_status("Enhancing for search…")
        try:
            self._ocr_thread, self._ocr_worker = run_ocr_enhance(
                self, self._doc, on_done, page_nums=page_nums, language=language,
                source_path=source_path, can_apply=can_apply,
            )
        except Exception as exc:
            total = self.page_count() if page_nums is None else len(page_nums)
            self._on_ocr_finished(OcrResult(total, errors=((-1, str(exc)),)), language)

    def _on_ocr_finished(self, result: OcrResult, language: str):
        self._ocr_thread = None
        self._ocr_worker = None
        self._ocr_job = None
        if result.stale:
            message = "The PDF changed during OCR. Run OCR again on the current version."
            self._update_status(message)
            if not result.cancelled:
                QMessageBox.warning(self.window(), "OCR Result Discarded", message)
            return
        if result.enhanced:
            self._canvas.clear_text_selection()
            self._canvas._forget_page_words()
            self._mark_dirty()

        status = (f"OCR · {result.enhanced} enhanced · {result.skipped} skipped · "
                  f"{len(result.failed_pages)} failed")
        if result.unchecked:
            status += f" · {result.unchecked} unchecked"
        if result.cancelled:
            status += " (stopped)"
        if result.enhanced:
            status += " · Save to keep the text"
        self._update_status(status)

        if result.errors and not result.cancelled:
            self._show_ocr_failures(result, language, status)

    def _show_ocr_failures(self, result: OcrResult, language: str, status: str):
        # Capture the revision after applying any successful pages. A retry may
        # only target the failed page numbers while they still mean the same thing.
        doc = self._doc.doc
        token, revision = self._search_source_token, self._rev
        dialog = QMessageBox(self.window())
        dialog.setWindowTitle("OCR Results")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(status)
        dialog.setIcon(QMessageBox.Icon.Warning)
        report = [f"Page {page + 1} — {error}" if page >= 0 else error
                  for page, error in result.errors]
        dialog.setInformativeText(report[0])
        if len(report) > 1:
            dialog.setDetailedText("\n".join(report))

        retry = None
        if result.failed_pages:
            retry = dialog.addButton("Retry failed pages", QMessageBox.ButtonRole.ActionRole)
        close = dialog.addButton(QMessageBox.StandardButton.Close)
        dialog.setDefaultButton(close)
        dialog.exec()
        if (retry is not None and dialog.clickedButton() == retry and self._doc.doc is doc
                and token == self._search_source_token and revision == self._rev):
            self.enhance_for_search(result.failed_pages, language=language)

    # ------------------------------------------------------------------
    # Text search (Ctrl+F)
    # ------------------------------------------------------------------

    def open_search(self):
        if not self._doc.doc:
            QMessageBox.warning(self.window(), "No PDF", "Open a PDF first.")
            return
        self._tabs.setCurrentIndex(0)   # search lives in the Editor view
        self._search_bar.open_and_focus()

    # THE SEARCH RUNS ON ITS OWN THREAD, OVER ITS OWN COPY OF THE DOCUMENT.
    #
    # It used to run `PDFDocument.search_text` on the GUI thread, across the
    # whole document, on a 220 ms debounce, with no way to stop it. On a
    # 500-page pack every keystroke froze the window for the length of a full
    # scan, and the scan could not be abandoned when the next character
    # arrived, so a fast typist queued up one full scan per letter.
    #
    # `DocumentSearcher` (ui/worker.py) fixes both halves. The scan is off the
    # GUI thread, so the window keeps drawing and the caret keeps up. And a
    # newer query SUPERSEDES an older one rather than queueing behind it: the
    # worker checks the generation counter between pages and drops out, and a
    # result that was already in flight when the newer query arrived is thrown
    # away when it lands instead of being painted over the newer one.
    #
    # THE COPY IS THE PART THAT HAS TO BE RIGHT. PyMuPDF documents are not
    # thread safe, and the GUI thread renders this one continuously, so the
    # search thread is given its own: the file itself when the document on disk
    # is what is being searched, and bytes serialised here when it is not.
    # `_search_source_token` is what tells the worker its copy has gone stale.

    def _ensure_searcher(self):
        """The search thread for this view, built the first time it is wanted."""
        if self._searcher is None:
            self._searcher = DocumentSearcher(owner=self)
            self._searcher.progressed.connect(self._on_search_progress)
            self._searcher.first_matches.connect(self._on_first_search_matches)
            self._searcher.results_ready.connect(self._on_search_results)
            self._searcher.failed.connect(self._on_search_failed)
            self._search_source_sent = None
        self._refresh_search_source()
        return self._searcher

    def _refresh_search_source(self):
        """Point the search thread at a private copy of the current document.

        The file itself whenever it can be: a document that is clean, has a
        path, is not encrypted and is still on disk reads identically from
        disk, and describing it costs nothing at all. Otherwise the bytes,
        serialised here on the GUI thread, which is the same trade
        core/ocr_worker.py makes and for the same reason.

        Done once per source token rather than once per query, because a
        `tobytes` of a 500-page pack is exactly the freeze this is removing.
        """
        searcher = self._searcher
        if searcher is None:
            return
        token = self._search_source_token
        if token == self._search_source_sent:
            return
        if not self._doc.doc:
            searcher.clear_source()
            self._search_source_sent = token
            return
        path = self._doc.path
        if (path and not self.is_dirty() and os.path.isfile(path)
                and not self._doc.is_encrypted()):
            searcher.set_source("path", path, token)
        else:
            searcher.set_source("bytes", self._doc.worker_snapshot_bytes(), token)
        self._search_source_sent = token

    def _invalidate_search_source(self):
        """The document changed, so the search thread's copy is stale.

        Invalidate the installed hits as well as any work still in flight.
        Rebuilding the copy waits until the next search.
        """
        self._search_source_token += 1
        self._search_timer.stop()
        self._cancel_search()
        self._clear_search_results()
        if self._search_bar.isVisible() and self._search_bar.term().strip():
            self._search_bar.set_count_text("Press Enter to refresh")

    def _clear_search_results(self):
        self._search_term = None
        self._search_hits = []
        self._search_index = -1
        self._canvas.clear_search_hits()

    def _cancel_search(self):
        """Stop whatever is in flight. Nothing more is delivered for it."""
        self._search_pending_step = None
        if self._searcher is not None:
            self._searcher.cancel()

    def _start_search(self, term: str, step=None):
        """Ask for `term`, superseding anything already running.

        `step` is a Next or Previous that arrived before there were any hits to
        step through; it is applied when the results land.
        """
        searcher = self._ensure_searcher()
        self._search_pending_step = step
        self._search_start_page = self._current_page
        self._clear_search_results()
        self._search_bar.set_count_text("Searching…")
        searcher.search(term, start_page=self._search_start_page)

    def _on_search_term_changed(self, term: str):
        # Invalidate cached hits on every edit. Search-as-you-type kicks in
        # from the SECOND character (debounced); a single character would
        # light up half the document, so it only searches on Enter.
        self._cancel_search()
        self._clear_search_results()
        self._search_bar.set_count_text("")
        term = term.strip()
        if len(term) >= 2:
            self._search_timer.start()   # restart: debounce while typing
            return
        self._search_timer.stop()

    def _run_live_search(self):
        """Debounce landing: search the typed term and jump to the first hit
        at or after the current page (same landing rule as Enter)."""
        if not self._doc.doc or not self._search_bar.isVisible():
            return
        term = self._search_bar.term().strip()
        if len(term) < 2 or term == self._search_term:
            return
        self._start_search(term)

    def _on_search_progress(self, done: int, total: int):
        """The busy state, and it is a real one: the window is still live.

        Only shown for a document big enough that the scan is visible at all.
        """
        if not self._search_bar.isVisible() or total <= 1:
            return
        prefix = "Match found. " if self._search_hits else ""
        self._search_bar.set_count_text(f"{prefix}Searching {done + 1} of {total} pages…")

    def _on_first_search_matches(self, term: str, hits: list):
        if (not self._search_bar.isVisible() or term != self._search_bar.term().strip()
                or self._search_pending_step == -1):
            return
        self._search_hits = hits
        self._search_index = 0
        self._goto_current_hit(count_complete=False)

    def _on_search_results(self, term: str, hits: list):
        """Hits from the search thread, already checked as not stale."""
        self._search_hits = hits
        self._search_term = term
        self._search_index = -1
        step = self._search_pending_step
        self._search_pending_step = None
        if not self._search_bar.isVisible():
            return
        if not hits:
            self._search_bar.set_count_text("No matches")
            self._canvas.clear_search_hits()
            return
        n = len(hits)
        # Land on the first hit at or after the current page, which is the rule
        # a live search and an Enter have always shared.
        start = next((i for i, (pn, _) in enumerate(hits)
                      if pn >= self._search_start_page), 0)
        self._search_index = start if (step is None or step >= 0) \
            else (start - 1) % n
        self._goto_current_hit()

    def _on_search_failed(self, message: str, details: str):
        """A search that blew up says so. It used to `print` into a windowed
        build with no console, which is the same as saying nothing."""
        self._search_pending_step = None
        self._clear_search_results()
        self._search_bar.set_count_text("Search failed")
        report_task_error(self.window(), "Search Error",
                          f"The search could not be finished.\n\n{message}",
                          details)

    def _search_step(self, delta: int):
        if not self._doc.doc:
            return
        term = self._search_bar.term().strip()
        if not term:
            return
        self._search_timer.stop()   # Enter beats a pending live search
        if term != self._search_term:
            # No hits for this term yet. Ask for them, and remember which way
            # the user wanted to go when they arrive.
            if self._searcher is not None and self._searcher.pending_term() == term:
                self._search_pending_step = delta
            else:
                self._start_search(term, step=delta)
            return
        if not self._search_hits:
            return
        n = len(self._search_hits)
        if self._search_index < 0:
            # First jump: land on the first hit at or after the current page.
            start = next((i for i, (pn, _) in enumerate(self._search_hits)
                          if pn >= self._current_page), 0)
            self._search_index = start if delta >= 0 else (start - 1) % n
        else:
            self._search_index = (self._search_index + delta) % n
        self._goto_current_hit()

    def _goto_current_hit(self, count_complete: bool = True):
        """Update the counter and bring the active hit into view."""
        previous = self.navigation_position()
        n = len(self._search_hits)
        self._search_bar.set_count_text(f"{self._search_index + 1} of {n} matches"
                                        if count_complete else "Match found. Searching…")
        page, _ = self._search_hits[self._search_index]
        if page != self._current_page:
            self._on_page_selected(page, immediate=True)
        else:
            self._apply_search_highlights()
        self._record_navigation(previous)

    def _apply_search_highlights(self):
        """Paint every hit on the current page; emphasise the active one."""
        if not self._search_bar.isVisible() or not self._search_hits:
            return
        page_rects = [(i, r) for i, (pn, r) in enumerate(self._search_hits)
                      if pn == self._current_page]
        rects = [r for _, r in page_rects]
        current = next((k for k, (i, _) in enumerate(page_rects)
                        if i == self._search_index), -1)
        self._canvas.set_search_hits(rects, current)

    def _on_canvas_page_loaded(self, page_num: int):
        # _load_page just cleared any overlays; put back the ones that belong
        # to this page (no-op when the search bar is closed).
        self._apply_search_highlights()

    def _on_search_closed(self):
        self._search_timer.stop()
        self._cancel_search()
        self._clear_search_results()
        self._canvas.setFocus()

    def delete_key(self):
        """Delete routes by what is in front and what has the keyboard: pages in
        the Organizer, pages in the Editor's thumbnail strip when the strip has
        focus, else the selected canvas objects.

        The menu action owns the Delete shortcut at window level, so it fires
        even while the strip has focus. That is why the routing lives here
        rather than only in the strip's own key handler (which still covers
        Backspace, which the menu doesn't claim).
        """
        if self._tabs.currentIndex() == 1:   # Organizer tab
            self._organizer.delete_selected()
        elif self._page_panel.isVisible() and self._page_panel.has_focus():
            self._delete_pages(self._page_panel.selected_rows())
        else:
            self._canvas.delete_selected()

    # ------------------------------------------------------------------
    # Page structure edits from the left panel (undoable)
    # ------------------------------------------------------------------

    def _delete_pages(self, rows: list):
        """Delete the selected pages as one undoable step.

        Both panels arrive here. The Organizer used to delete the pages itself
        and leave this view to clear the whole window's undo history after the
        fact, so the same Delete key was reversible in the strip and took every
        annotation edit with it in the grid.
        """
        if not self._doc.doc or not rows:
            return
        if self._doc.page_count() - len(rows) < 1:
            QMessageBox.warning(self.window(), "Cannot Delete",
                                "A document has to keep at least one page.")
            return
        self._pending_page_selection = None
        self._canvas.undo_stack.push(DeletePagesCommand(self, rows))
        count = len(rows)
        self._update_status(
            f"Deleted {count} page{'s' if count > 1 else ''}  (Ctrl+Z to undo)")

    def _insert_pages(self, paths: list, at: int):
        """Merge other PDFs in at `at`, as one undoable step.

        The Organizer's "+ Add Pages". It used to do this itself and only ask
        for the GRID to be rebuilt, so the Editor's thumbnail strip went on
        showing the page count from before the merge while the status bar under
        it counted the new pages. Every page edit lands on a command now, and a
        command re-syncs both panels; see ui/page_commands.py.
        """
        if not self._doc.doc or not paths:
            return
        command = InsertPagesCommand(self, paths, at)
        count = command.page_count()
        errors = command.errors()
        if count:
            self._pending_page_selection = None   # the command names the rows
            self.undo_stack().push(command)
            self._update_status(
                f"Inserted {count} page{'s' if count > 1 else ''}"
                "  (Ctrl+Z to undo)")
        if errors:
            QMessageBox.critical(self.window(), "Insert Error", "\n".join(errors))

    def _reorder_pages(self, order: list, moved_rows: list):
        """Apply a drag from either panel as one undoable step.

        A drop that doesn't describe a clean permutation is dropped on the floor
        and both panels are rebuilt from the document, so a confused drag can
        never leave them disagreeing with it. The Organizer needs that rebuild
        more than the strip does: its cells have already moved themselves by the
        time this runs.
        """
        if not self._doc.doc:
            return
        if not is_permutation(order, self._doc.page_count()):
            self._refresh_panel_thumbnails(current_page=self._current_page)
            self._resync_organizer()
            return
        # Where the moved pages end up, so they stay selected after the rebuild.
        self._pending_page_selection = sorted(order.index(r) for r in moved_rows
                                              if r in order)
        self._canvas.undo_stack.push(
            ReorderPagesCommand(self, order, len(moved_rows)))
        count = len(moved_rows)
        self._update_status(
            f"Moved {count} page{'s' if count > 1 else ''}  (Ctrl+Z to undo)")

    def _on_pages_dropped(self, payload: dict, at: int, copy: bool):
        """Pages from another document landed in this one's strip or grid.

        The widget has already checked the mime format and that the payload
        names a different document; this resolves the payload to a live view
        and hands it to the undoable edit. Resolving here rather than in the
        widget keeps the widget ignorant of documents, which is the same rule
        that stops it applying a reorder itself.
        """
        source = find_source_view(payload.get("doc_id", ""))
        if source is None:
            self._update_status("That document is no longer open")
            return
        self.transfer_pages_from(source, payload.get("rows", []), at, copy=copy)

    def transfer_pages_from(self, src_view, rows: list, at: int,
                            copy: bool = False) -> bool:
        """Take pages out of another open document into this one, undoably.

        The document half of dragging a page from one tab into another. The
        drop handler has already decided this is a genuine cross-document move
        (a drop back into the source is routed to the plain reorder instead),
        and the window has already refused a cross-WINDOW one; what is left is
        the edit.

        ONE COMMAND, on the WINDOW's stack, because it changes two documents
        and has to come back as one. See ui/undo.py and TransferPagesCommand.
        """
        if src_view is None or src_view is self or not self._doc.doc:
            return False
        if not src_view.has_document():
            return False
        rows = sorted({int(r) for r in rows if 0 <= int(r) < src_view.page_count()})
        if not rows:
            return False
        if not copy and src_view.page_count() - len(rows) < 1:
            # Matches the delete guard: a document has to keep a page. Refused
            # at dragMoveEvent time as well, so the user is not left holding a
            # drag that can never land.
            self._update_status("A document has to keep at least one page")
            return False
        command = TransferPagesCommand(self, src_view, rows, at, copy=copy)
        self.undo_stack().push(command)
        count = len(rows)
        pages = f"{count} page{'s' if count > 1 else ''}"
        verb = "Copied" if copy else "Moved"
        note = _transfer_note(command.warnings())
        self._update_status(
            f"{verb} {pages} from {src_view.transfer_label()}{note}"
            "  (Ctrl+Z to undo)")
        return True

    def transfer_warning(self) -> str:
        """What an unsaved cross-document move means for THIS document's close.

        Save is per document and is never atomic across two, deliberately: this
        is a field tool and the user has to know exactly what got written. So
        the close prompt says what is actually at stake rather than offering a
        "save both" button that would hide it.
        """
        lines = []
        for count, name in self._doc.transfers_sent:
            pages = f"{count} page{'s' if count > 1 else ''}"
            lines.append(
                f"{pages} moved out of here into {name}. Discarding leaves "
                f"{'them' if count > 1 else 'it'} in this file AND in {name}.")
        for count, name in self._doc.transfers_taken:
            pages = f"{count} page{'s' if count > 1 else ''}"
            lines.append(
                f"{pages} moved here from {name}. Discarding loses "
                f"{'them' if count > 1 else 'it'}.")
        return "\n\n".join(lines)

    def after_page_structure_change(self):
        """Re-sync the view around a page delete or reorder, in either direction.

        The command has already changed the document and re-based the canvas's
        markup; this is everything that hangs off that. Called by both redo() and
        undo(), so an undo lands the app in exactly the state a fresh edit would.
        """
        # Not _mark_dirty(): a page command moves the revision counter on both
        # its redo and its undo, so undoing back to the saved state has to be
        # able to land clean again.
        self._sync_dirty()
        self._invalidate_search_source()
        self._current_page = self._canvas.current_page()
        # Rotation, undo and redo can all change what a saved page/scroll refers to.
        self._reset_navigation()
        select = self._pending_page_selection
        self._pending_page_selection = None
        self._refresh_panel_thumbnails(current_page=self._current_page, select=select)
        self._refresh_current_thumb()
        self._resync_organizer(select)
        self._update_status()

    def _resync_organizer(self, select: list | None = None):
        """Rebuild the Organizer grid from the document, when it is the tab in front.

        A page command changes the document under both panels. The strip is
        rebuilt by the caller above; the grid needs the same treatment, and it
        needs a fresh markup-baked clone with it, or its thumbnails would go on
        showing pages that have moved or gone.

        Only when the Organizer is actually the visible tab. A background grid
        is rebuilt by _on_tab_changed the moment it is brought forward, so doing
        it here as well would clone the whole document for nobody to look at.
        """
        if self._tabs.currentIndex() != 1 or not self._doc.doc:
            return
        # pump=False: this runs inside a QUndoCommand's redo/undo, and
        # processEvents() in there would let a queued keystroke push or undo a
        # second command in the middle of the first one.
        self._refresh_organizer(pump=False)
        # The rows a drag just moved, still highlighted, the same way the strip
        # keeps them. The rebuild above dropped the grid's own selection.
        self._organizer.select_rows(select)

    def delete_current_page(self):
        """The menu's "Delete Current Page", through the same undoable command.

        The confirmation stays: this one acts on whatever page happens to be on
        screen, with no selection to look at first. What it no longer does is
        delete the page outside the undo stack.
        """
        if not self._doc.doc or self._doc.page_count() <= 1:
            QMessageBox.warning(self.window(), "Cannot Delete",
                                "Cannot delete the only page.")
            return
        reply = QMessageBox.question(
            self.window(), "Delete Page",
            f"Delete page {self._current_page + 1}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._delete_pages([self._current_page])

    # ------------------------------------------------------------------
    # Editor / Organizer switching, and the markup-baked render clones
    # ------------------------------------------------------------------

    def _on_tab_changed(self, index: int):
        self.highlight_availability_changed.emit()
        if index == 1:  # Organizer tab: (re)load a fresh, current snapshot of the pages
            self._refresh_organizer()

    def _make_markup_baked_render(self) -> PDFDocument:
        """A throwaway PDFDocument whose pages carry the current unsaved overlays
        baked in, for rendering thumbnails without mutating the live document.

        Shared by the Organizer and the left page panel. Both need a clone with
        the same per-page markup baked in; only what they do with it differs.
        Caller owns the returned render and must close it (see _close_* helpers).
        """
        dicts_by_page = {
            pn: self._canvas.get_all_annotation_dicts(pn)
            for pn in range(self._doc.page_count())
        }
        render = PDFDocument()
        render.doc = self._doc.clone_with_annotations(dicts_by_page)
        return render

    def _refresh_organizer(self, pump: bool = True):
        """Load the Organizer with current pages, baking unsaved markup into the
        thumbnails via a throwaway clone (so the live document isn't mutated).

        `pump=False` skips the "Loading organizer" message and the processEvents
        that shows it, for callers that cannot safely run other people's events
        (a page command mid-undo). Skipping it is never less safe: the pump is
        the one moment anything else gets to run in here.

        KNOWN BUG 6 IS FIXED HERE, and the fix is the ORDER. This method used
        to close the previous clone as its first statement and only build the
        replacement several lines later, with a `processEvents()` in between.
        `PageOrganizer.refresh` queues `_render_visible` on a zero timer, so
        that pump ran a render against a fitz document that had just been
        closed and PyMuPDF raised "document closed" from inside a queued Qt
        callback, where PySide prints it to stderr and carries on. The first
        switch into the Organizer was clean because there was no previous clone
        to close, which is why nothing noticed for so long; the second broke
        every time there was still a render queued.

        Build, hand over, THEN close. The Organizer is pointing at a live
        document at every instant, so it no longer matters what runs during the
        pump.
        """
        if not self._doc.doc:
            self._organizer.set_document(self._doc, None)
            self._close_org_render()
            return
        if pump:
            self.status_message.emit("Loading organizer…")
            # Safe here: the Organizer is still rendering from the PREVIOUS
            # clone, which is still open, and stays open until the swap below
            # is done.
            QApplication.processEvents()
        previous, self._org_render = self._org_render, None
        try:
            self._org_render = self._make_markup_baked_render()
        except Exception:
            # Nothing was handed over, so put the grid's source back rather
            # than leaving it pointing at a clone about to be closed.
            self._org_render = previous
            raise
        self._organizer.set_document(self._doc, self._org_render)
        self._close_render(previous)
        self._update_status()

    @staticmethod
    def _close_render(render):
        """Close one throwaway clone. The caller has already made sure nothing
        is still rendering from it."""
        if render is not None and render.doc is not None:
            try:
                render.doc.close()
            except Exception:
                pass

    def _close_org_render(self):
        # The pointer goes before the document does. The Organizer renders on a
        # queued zero timer, so closing the clone while the grid still names it
        # is exactly known bug 6; releasing (rather than replacing) the source
        # leaves the grid on the live document, which is still open.
        self._organizer.release_render_source(self._org_render)
        self._close_render(self._org_render)
        self._org_render = None

    def _refresh_panel_thumbnails(self, current_page: int | None = None,
                                  select: list | None = None):
        """Rebuild the left page panel's thumbnails from a markup-baked clone so
        they match the page + live overlays exactly.

        The live document on its own can't be the panel's render source: drawn
        markup lives as Qt overlay items (not in the doc until save), and on open
        the doc still carries the previous save's BAKED markup right up until the
        strip step, so a panel rendered straight from _doc shows squares the page
        no longer has (and misses squares the page now shows). Baking the current
        overlays into a throwaway clone keeps every thumbnail in sync."""
        self._close_panel_render()
        if not self._doc.doc:
            self._page_panel.set_render_source(None)
            return
        self._panel_render = self._make_markup_baked_render()
        self._page_panel.set_render_source(self._panel_render,
                                           current_page=current_page,
                                           select=select)

    def _close_panel_render(self):
        # Same ordering as _close_org_render, and for the same reason: the
        # panel renders its thumbnails on a queued zero timer too, so it has to
        # stop naming the clone before the clone is closed. It never bit here
        # because the only caller was the rebuild directly above, which closes
        # and re-hands-over with nothing pumped in between. Backgrounding calls
        # it on its own, which is where it would have.
        self._page_panel.release_render_source(self._panel_render)
        self._close_render(self._panel_render)
        self._panel_render = None

    def _on_organizer_page_activated(self, page_num: int):
        self._tabs.setCurrentIndex(0)
        self._on_page_selected(page_num)

    # There is no _on_pages_deleted / _on_pages_reordered_perm here any more.
    # Both were the Organizer's own edits being mirrored after the fact, and
    # both ended in clear_own_history(). The Organizer asks now, and the ask
    # lands on _delete_pages / _reorder_pages, the strip's own path.

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _flush_annotations(self):
        if not self._doc.doc:
            return
        for page_num in range(self._doc.page_count()):
            dicts = self._canvas.get_all_annotation_dicts(page_num)
            self._doc.write_annotations(page_num, dicts)
        # Embed the editable model so the document reopens with its objects editable.
        self._doc.write_annotation_model(self._canvas.export_annotation_model())

    def _strip_baked_annotations(self):
        """After saving, remove baked markup from the live fitz document.

        _flush_annotations() writes canvas items as PDF annotation objects so they
        survive a save. The canvas also renders them as Qt items; if the baked
        objects remain in the live doc, the next _load_page() produces a background
        pixmap that already includes them, and every annotation then appears twice, the
        second copy as an unselectable ghost at a rotated position for rotated pages.
        """
        if not self._doc.doc:
            return
        for pn in range(self._doc.page_count()):
            self._doc.delete_tagged_annotations(pn)

    def _load_saved_annotations(self):
        """Restore editable markup before removing its native appearances."""
        model = self._doc.read_annotation_model()
        if model is None:
            return
        if not self._canvas.load_annotation_model(model):
            self._doc.retain_native_annotations()
            return
        for pn in range(self._doc.page_count()):
            self._doc.delete_tagged_annotations(pn)
        self._canvas.reload_current_page()
        # (The caller, open_path, rebuilds the left-panel thumbnails from a clone
        # with these restored overlays baked in, so pages that aren't the current
        # one don't keep showing now-stripped squares, or miss restored ones.)

    def _on_page_selected(self, page_num: int, *, immediate=False):
        if page_num == self._current_page and self._doc.doc:
            return
        self._current_page = page_num
        self._canvas.set_page(page_num, immediate=immediate)
        self._page_panel.set_current_page(page_num)
        self._update_status()

    def _on_canvas_page_changed(self, page_num: int):
        """The canvas turned the page itself (continuous scroll past an edge)."""
        if not self._doc.doc:
            return
        self._current_page = page_num
        self._canvas.set_page(page_num)
        self._page_panel.set_current_page(page_num)
        self._update_status()

    def _on_annotation_changed(self):
        # Keep the left page panel's thumbnail of the current page in sync with edits.
        # Derive dirty from the undo stack so that undoing back to the saved state clears
        # the modified flag automatically (via the cleanChanged signal connection).
        self._sync_dirty()
        self._refresh_current_thumb()

    def _refresh_current_thumb(self):
        if not self._doc.doc:
            return
        thumb = self._canvas.grab_current_thumbnail(self._page_panel.thumb_width())
        self._page_panel.update_page_thumbnail(self._current_page, thumb)
        # Patch the Organizer's thumbnail too, the same cheap way, so it doesn't
        # lag behind the Editor tab until the next full tab-change rebuild (which
        # re-clones the whole document via _refresh_organizer, much heavier).
        # Grabbed at the organizer's own (larger) thumb width rather than reusing
        # the panel's pixmap, so it isn't an upscaled/blurry copy.
        org_thumb = self._canvas.grab_current_thumbnail(self._organizer.thumb_width())
        self._organizer.update_page_thumbnail(self._current_page, org_thumb)

    def _update_status(self, extra: str = ""):
        self._update_title()
        if self._doc.doc:
            page = f"page {self._current_page + 1} of {self._doc.page_count()}"
            message = extra or self.document_name() or "Untitled"
            self.status_message.emit(f"{message}  ·  {page}")
        else:
            self.status_message.emit(extra or "Open a PDF to start  (Ctrl+O)")
        # The page box is in the status bar, so the window drives it; it reads
        # page_count()/has_document() off this view when this lands.
        self.page_changed.emit(self._current_page)

    def _apply_default_fit(self):
        """A freshly opened document starts in the remembered view mode.

        The mode is applied to this canvas, but choosing it also checks a
        status-bar button, so the window is the one that can do it.
        """
        self.default_fit_requested.emit()

    # ------------------------------------------------------------------
    # Unsaved-changes (dirty) + untitled (merged) state
    # ------------------------------------------------------------------

    def _update_title(self):
        """The title line moved: say so, and let the shell paint it.

        This kept its name and every one of its call sites; all that changed is
        that the two lines which set the window's title and modified flag are
        now the window's, because that is window chrome (see MainWindow).
        """
        self.title_changed.emit()
        if self._dirty != self._dirty_announced:
            self._dirty_announced = self._dirty
            self.dirty_changed.emit(self._dirty)

    def _mark_dirty(self):
        """Dirt no command produced and no undo can take back.

        An Organizer merge, an OCR pass: both change the document outside the
        undo stack, so they set a flag that only a save clears. Everything that
        IS undoable goes through the revision counter instead (see
        note_revision), and page deletes moved into that group when the
        Organizer stopped doing its own edits.
        """
        self._forced_dirty = True
        self._sync_dirty()
        # Content changed outside the undo stack, so the search thread's copy
        # is stale. Cheap: this bumps a counter, and the copy is only rebuilt
        # when somebody actually searches again.
        self._invalidate_search_source()

    def _mark_untitled(self):
        """A merge produced a derived document with no source file → force Save As.

        Called by InsertPagesCommand on the way in; the same command puts the
        path back if the merge is undone, because a document that no longer
        holds the merged pages does match its file again.
        """
        self._doc.path = None

    def maybe_save_before_close(self) -> bool:
        """Prompt to save unsaved changes. Returns True if it's safe to proceed."""
        if not self._doc.doc or not self._dirty:
            return True
        warning = self.transfer_warning()
        reply = QMessageBox.question(
            self.window(), "Unsaved Changes",
            "This document has unsaved changes. Save before closing?"
            + (f"\n\n{warning}" if warning else ""),
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if reply == QMessageBox.StandardButton.Save:
            return self.save_pdf()      # may open Save As; a cancelled save aborts the close
        if reply == QMessageBox.StandardButton.Discard:
            return True
        return False                     # Cancel (or dialog dismissed)
