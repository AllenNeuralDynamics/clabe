import asyncio
import contextlib
import dataclasses
import datetime
import logging
import os
import platform as _platform
import queue
import re
import threading
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from typing import Any, ClassVar

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Footer, Header, Input, Label, OptionList, RichLog, Static

from .. import __version__
from ._messages import MessageLevel
from ._requests import (
    AcknowledgeRequest,
    Action,
    AutoCompleteRequest,
    ConfirmRequest,
    FormRequest,
    GroupRequest,
    MarkdownRequest,
    MediaRequest,
    NumberRequest,
    PathRequest,
    PickRequest,
    ReadOnlyTable,
    Request,
    TextRequest,
)
from ._session import NavigationRequested, PromptCancelledError
from ._textual_form import _AcknowledgeScreen, _FormScreen, _ReadOnlyTableScreen, _ReportScreen, push_path_picker

logger = logging.getLogger(__name__)

#: Sentinel pushed back to the caller when a prompt is cancelled (e.g. Ctrl+C).
_CANCELLED = object()
#: Sentinel pushed back to the caller when a prompt is aborted via ``cancel_prompt``.
_PROMPT_CANCELLED = object()
#: Sentinel representing the "none" option in a pick list.
_NONE = object()
#: Sentinels pushed back to the caller when the user asks to go back (Alt+Left) or forward (Alt+Right).
_BACK = object()
_FORWARD = object()
#: What `_LauncherApp._choice_for_key` returns for a key that picks nothing.
_NO_CHOICE = object()
#: Seconds the TUI waits after a key press before asking an options function again.
_OPTIONS_DEBOUNCE = 0.2

_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_RICH_STYLES = {
    MessageLevel.INFO: "",
    MessageLevel.SUCCESS: "green",
    MessageLevel.WARNING: "yellow",
    MessageLevel.ERROR: "bold red",
}

_LOG_STYLES = (
    (logging.CRITICAL, "bold white on red"),
    (logging.ERROR, "bold red"),
    (logging.WARNING, "yellow"),
    (logging.INFO, "cyan"),
    (logging.DEBUG, "grey50"),
)


def _log_style(levelno: int) -> str:
    """Return the Logs-pane color style for a logging level."""
    for threshold, style in _LOG_STYLES:
        if levelno >= threshold:
            return style
    return "grey50"


def _local_time() -> str:
    """Return the current local time formatted as HH:MM:SS."""
    return datetime.datetime.now(datetime.UTC).astimezone().strftime("%H:%M:%S")


#: Matches drive-rooted, absolute, or multi-segment relative paths.
#: Only tokens that resolve to an existing path are linked — filters out incidental "a/b" text.
_PATH_RE = re.compile(
    r"(?<![:\w/\\])"
    r"(?:[A-Za-z]:[\\/][\w.\-]+(?:[\\/][\w.\-]+)*"
    r"|[\\/][\w.\-]+(?:[\\/][\w.\-]+)*"
    r"|[\w.\-]+(?:[\\/][\w.\-]+)+)"
)


def _linkify(message: str, style: str) -> Text:
    """Render paths in ``message`` as OSC 8 ``file://`` hyperlinks where they exist on disk."""
    text = Text(style=style)
    cursor = 0
    for match in _PATH_RE.finditer(message):
        token = match.group(0).rstrip(".,;:!?)]}'\"")
        absolute = os.path.abspath(token)
        if not os.path.exists(absolute):
            continue
        text.append(message[cursor : match.start()])
        text.append(token, style=f"underline link {Path(absolute).as_uri()}")
        cursor = match.start() + len(token)
    text.append(message[cursor:])
    return text


_APP_CSS = """
Screen { layout: vertical; }
#clabe-context { height: auto; padding: 0 1; background: $primary-darken-2; color: $text; display: none; }
#clabe-user { height: 2fr; border: round $accent; padding: 0 1; }
#clabe-logo { height: auto; color: $accent; }
#clabe-user-log { height: 1fr; display: none; }
#clabe-processes { height: auto; min-height: 3; max-height: 8; border: round $warning; padding: 0 1; display: none; }
#clabe-prompt { height: auto; padding: 0 1; border: round $success; }
#clabe-prompt Label { margin: 0; height: 1; }
#clabe-prompt .clabe-note { width: 100%; height: auto; }
#clabe-prompt Input { border: none; height: 1; padding: 0; }
#clabe-prompt OptionList { max-height: 10; border: none; padding: 0; }
#clabe-logs { height: 1fr; border: round $primary; padding: 0 1; }
"""


class _PickList(OptionList):
    """A pick's options; the keys of its actions are in the footer while it has the focus."""

    def __init__(self, *labels: str, actions: Sequence[Action], id: str) -> None:
        super().__init__(*labels, id=id, markup=False)
        self._actions = {action.key: action for action in actions}
        for action in actions:
            self._bindings.bind(action.key, f"answer({action.key!r})", action.label)

    async def action_answer(self, key: str) -> None:
        """Answers the pick with an action."""
        await self.app.answer_action(self._actions[key])


class _ActivityRow(Static):
    """Animated spinner row shown while an activity is in progress."""

    def __init__(self, description: str) -> None:
        """Initialize with the activity description."""
        super().__init__()
        self._description = description
        self._frame = 0

    def on_mount(self) -> None:
        """Start the spinner animation on a 100 ms interval."""
        self._tick()
        self.set_interval(0.1, self._tick)

    def _tick(self) -> None:
        """Advance the spinner frame and redraw the row."""
        self._frame = (self._frame + 1) % len(_SPINNER_FRAMES)
        self.update(f"{_SPINNER_FRAMES[self._frame]} {self._description}")


if _platform.system() == "Windows":
    from textual.drivers.windows_driver import WindowsDriver as _WindowsDriver

    class _WindowsDriverNoAnyEvent(_WindowsDriver):
        """Windows driver that skips ?1003h (any-event motion tracking).

        The default driver sends \\x1b[?1003h which causes Windows terminals that
        only partially support VT mouse modes to echo raw escape sequences as text
        when the mouse moves or scrolls. Dropping it keeps clicks and scroll events
        (\\x1b[?1000h + \\x1b[?1006h) without the noise.
        """

        def _enable_mouse_support(self) -> None:
            """Enable button and scroll tracking without any-event motion."""
            if not self._mouse:
                return
            write = self.write
            write("\x1b[?1000h")  # button + scroll events
            write("\x1b[?1006h")  # SGR extended coordinates
            self.flush()

        def _disable_mouse_support(self) -> None:
            """Disable button and scroll tracking."""
            if not self._mouse:
                return
            write = self.write
            write("\x1b[?1000l")
            write("\x1b[?1006l")
            self.flush()

    _DRIVER_CLASS = _WindowsDriverNoAnyEvent
else:
    _DRIVER_CLASS = None  # type: ignore[assignment]


class _LauncherApp(App):
    """
    A single, long-lived Textual app that hosts the whole launcher session.

    The screen is split into four areas: Session (user-facing messages and
    answered prompts), Processes (animated activity rows), Input (current
    prompt widgets), and Logs (diagnostic log stream).

    Prompts are driven from the launcher thread via ``call_from_thread``; each
    ``ask_*`` method mounts widgets and blocks on a queue until the user answers.
    """

    CSS = _APP_CSS
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("ctrl+c", "cancel", "Exit", priority=True),
        Binding("f2", "toggle_logs", "Toggle Logs"),
        Binding("f3", "report", "Report issue"),
        Binding("alt+left", "back", "Back", priority=True),
        Binding("alt+right", "forward", "Forward", priority=True),
    ]

    def __init__(self, show_logs: bool = True) -> None:
        """Initialize the app with the platform-appropriate mouse driver."""
        import os

        driver = None if os.environ.get("TEXTUAL_DRIVER") else _DRIVER_CLASS
        super().__init__(driver_class=driver)
        self._show_logs = show_logs
        self.ready = threading.Event()
        self._pending: queue.Queue | None = None
        self._kind: str | None = None
        self._pick_values: list[object] = []
        self._pick_retry = False  # the pick is a failed step's Retry / Go back / Abort question
        self._auto_all: list[str] = []
        self._auto_request: AutoCompleteRequest | None = None  # set when its options come from a function
        self._auto_query = ""
        self._auto_timer: Any = None
        self._activity_count: int = 0
        #: Files an issue report with a comment and returns its id (set by whoever drives a run, see `set_reporter`).
        self.reporter: Callable[[str], str] | None = None

    def compose(self) -> ComposeResult:
        """Build the four-pane layout."""
        yield Header()
        yield Static("", id="clabe-context")
        with Vertical(id="clabe-user"):
            yield Static("", id="clabe-logo")
            yield RichLog(id="clabe-user-log", highlight=False, wrap=True, auto_scroll=True)
        yield Vertical(id="clabe-processes")
        yield Vertical(id="clabe-prompt")
        yield RichLog(id="clabe-logs", highlight=False, wrap=True, auto_scroll=True)
        yield Footer()

    def on_mount(self) -> None:
        """Set pane titles and signal that the app is ready for input."""
        self.title = "clabe"
        self.sub_title = f"v{__version__}"
        self.query_one("#clabe-user", Vertical).border_title = "Session"
        self.query_one("#clabe-processes", Vertical).border_title = "Processes"
        self.query_one("#clabe-prompt", Vertical).border_title = "Input"
        logs = self.query_one("#clabe-logs", RichLog)
        logs.border_title = "Logs"
        if not self._show_logs:
            logs.display = False
        self.ready.set()

    def set_logo(self, text: str) -> None:
        """Set the placeholder logo shown in an empty Session pane."""
        logos = self.query("#clabe-logo")
        if len(logos):
            logos.first(Static).update(text)

    def set_experiment(self, name: str) -> None:
        """Show the experiment name in the header subtitle."""
        self.sub_title = f"v{__version__} · {name}"

    def set_context(self, context: Any) -> None:
        """Shows what the run is about (a `RunContext`) in the bar under the header; ``—`` for what is not known yet."""
        bar = self.query_one("#clabe-context", Static)
        bar.update(_context_line(context))
        bar.display = True

    def write_user(self, renderable: object) -> None:
        """Append a renderable to the Session pane, retiring the logo on first use."""
        logos = self.query("#clabe-logo")
        if len(logos):
            logos.first(Static).remove()
            self.query_one("#clabe-user-log", RichLog).styles.display = "block"
        pane = self.query_one("#clabe-user-log", RichLog)
        pane.write(renderable)
        pane.scroll_end(animate=False)

    def write_log(self, renderable: object) -> None:
        """Append a renderable to the Logs pane."""
        pane = self.query_one("#clabe-logs", RichLog)
        pane.write(renderable)
        pane.scroll_end(animate=False)

    def add_activity(self, description: str) -> _ActivityRow:
        """Mount an activity row and reveal the Processes pane."""
        row = _ActivityRow(description)
        pane = self.query_one("#clabe-processes", Vertical)
        pane.styles.display = "block"
        pane.mount(row)
        self._activity_count += 1
        return row

    def remove_activity(self, row: _ActivityRow) -> None:
        """Remove an activity row; hide the Processes pane when none remain."""
        row.remove()
        self._activity_count -= 1
        if self._activity_count == 0:
            self.query_one("#clabe-processes", Vertical).styles.display = "none"

    async def ask_text(self, request: TextRequest, reply: "queue.Queue") -> None:
        """Mount a text input; deliver the answer via reply."""
        self._pending, self._kind = reply, "text"
        await self._mount(Label(request.label), Input(value=request.default or "", id="clabe-input"))
        self.query_one("#clabe-input", Input).focus()

    async def ask_autocomplete(self, request: AutoCompleteRequest, reply: "queue.Queue") -> None:
        """Mount a filtering input and suggestion list; deliver the answer via reply."""
        self._pending, self._kind = reply, "auto"
        self._auto_request = request if request.dynamic else None
        # An options function may be slow (e.g. a database search): called off the app's thread.
        self._auto_all = (
            await asyncio.to_thread(_options_for, request, "") if request.dynamic else request.suggestions()
        )
        if self._pending is not reply:
            return  # cancelled while the options were listed
        await self._mount(
            Label(request.label),
            Input(value=request.default or "", id="clabe-input"),
            OptionList(*self._auto_all, id="clabe-options"),
        )
        self.query_one("#clabe-input", Input).focus()

    async def ask_pick(self, request: PickRequest, reply: "queue.Queue") -> None:
        """Mount a pick list; deliver the answer via reply."""
        self._pending, self._kind = reply, "pick"
        self._pick_values = []
        labels: list[str] = []
        if request.allow_none:
            labels.append(request.none_label)
            self._pick_values.append(_NONE)
        for choice in request.choices():
            labels.append(choice.display)
            self._pick_values.append(choice.value)
        self._pick_retry = bool(request.field and request.field.endswith(".failed")) and "retry" in self._pick_values
        # Options 1-9 are picked with their number key.
        labels = [f"{index}. {label}" if index <= 9 else label for index, label in enumerate(labels, start=1)]
        note = (
            [Label(Text(request.note[0], style=_RICH_STYLES[request.note[1]]), classes="clabe-note")]
            if request.note
            else []
        )
        await self._mount(
            *note,
            Label(request.label, markup=False),
            _PickList(*labels, actions=request.actions, id="clabe-options"),
        )
        option_list = self.query_one("#clabe-options", OptionList)
        if request.default is not None and request.default in self._pick_values:
            option_list.highlighted = self._pick_values.index(request.default)
        option_list.focus()

    async def answer_action(self, action: Action) -> None:
        """Answers the open pick with ``action`` and the option it has highlighted."""
        if self._kind != "pick":
            return
        index = self.query_one("#clabe-options", OptionList).highlighted
        value = self._pick_values[index] if index is not None else None
        await self._finish(dataclasses.replace(action, option=value if isinstance(value, str) else None))

    async def ask_path(self, request: PathRequest, reply: "queue.Queue") -> None:
        """Push the file-browser modal(s); deliver the chosen Path (or None) via reply.

        ``kind="any"`` takes an extra screen (a File/Folder disambiguation) since
        no single ``textual-fspicker`` dialog can return either — see
        `push_path_picker`.
        """
        self._pending = reply
        self._kind = "path"

        def _on_result(result: Path | None) -> None:
            """Put the final result onto the reply queue."""
            if self._pending is reply:
                self._pending = None
                self._kind = None
                reply.put(result)

        start = request.start if request.start else request.default
        await push_path_picker(
            self,
            label=request.label,
            start=start,
            kind=request.kind,
            extensions=request.extensions,
            must_exist=request.must_exist,
            on_result=_on_result,
        )

    async def ask_confirm(self, request: ConfirmRequest, reply: "queue.Queue") -> None:
        """Mount a Yes/No list; deliver the answer via reply."""
        self._pending, self._kind = reply, "confirm"
        await self._mount(Label(request.label), OptionList("Yes (y)", "No (n)", id="clabe-options"))
        option_list = self.query_one("#clabe-options", OptionList)
        option_list.highlighted = 0 if request.default else 1
        option_list.focus()

    async def ask_form(self, request: FormRequest, reply: "queue.Queue") -> None:
        """Push a form modal; deliver the result via reply."""
        self._pending = reply
        self._kind = "form"

        async def _on_dismiss(result: object) -> None:
            """Put the form result onto the reply queue."""
            if self._pending is reply:
                self._pending = None
                self._kind = None
                reply.put(result)

        await self.push_screen(_FormScreen(request), _on_dismiss)

    async def ask_acknowledge(
        self,
        request: AcknowledgeRequest | MarkdownRequest | MediaRequest,
        reply: "queue.Queue",
        opened: str | None = None,
    ) -> None:
        """Push an acknowledge modal (``opened``: what a media prompt opened in the browser); deliver True via reply
        once dismissed."""
        self._pending, self._kind = reply, "acknowledge"

        async def _on_dismiss(_: None) -> None:
            """Helper to put True onto the reply queue when the user dismisses the modal."""
            if self._pending is reply:
                self._pending, self._kind = None, None
                reply.put(True)

        await self.push_screen(_AcknowledgeScreen(request, opened), _on_dismiss)

    async def ask_read_only_table(self, request: ReadOnlyTable, reply: "queue.Queue") -> None:
        """Push a read-only table modal; deliver the bool answer via reply."""
        self._pending, self._kind = reply, "table"

        async def _on_dismiss(result: object) -> None:
            """Put the table answer (True/False) onto the reply queue."""
            if self._pending is reply:
                self._pending, self._kind = None, None
                reply.put(result)

        await self.push_screen(_ReadOnlyTableScreen(request), _on_dismiss)

    async def _mount(self, *widgets) -> None:
        """Replace the Input pane contents with the given widgets."""
        box = self.query_one("#clabe-prompt", Vertical)
        await box.remove_children()
        await box.mount(*widgets)

    async def _finish(self, value: object) -> None:
        """Clear the prompt area then hand the answer back to the caller.

        Clearing happens before the queue is released so the caller cannot
        mount its next prompt into a region that is about to be wiped.
        """
        reply, self._pending, self._kind = self._pending, None, None
        await self.query_one("#clabe-prompt", Vertical).remove_children()
        if reply is not None:
            reply.put(value)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        """Resolve text and autocomplete prompts on Enter."""
        if self._kind in ("text", "auto"):
            await self._finish(event.value)

    def on_input_changed(self, event: Input.Changed) -> None:
        """Filter the autocomplete suggestion list as the user types (asking an options function, debounced)."""
        if self._kind != "auto":
            return
        if self._auto_request is not None:
            self._auto_query = event.value
            if self._auto_timer is not None:
                self._auto_timer.stop()
            self._auto_timer = self.set_timer(_OPTIONS_DEBOUNCE, self._refresh_options)
            return
        text = event.value.lower()
        self._show_options([opt for opt in self._auto_all if text in opt.lower()] if text else self._auto_all)

    async def _refresh_options(self) -> None:
        """Asks the options function for the typed text (off the app's thread) and shows its options."""
        request, reply, query = self._auto_request, self._pending, self._auto_query
        if request is None or self._kind != "auto":
            return
        options = await asyncio.to_thread(_options_for, request, query)
        if self._pending is reply and self._kind == "auto" and self._auto_query == query:
            self._show_options(options)

    def _show_options(self, options: list[str]) -> None:
        """Replaces the autocomplete suggestion list."""
        option_list = self.query_one("#clabe-options", OptionList)
        option_list.clear_options()
        option_list.add_options(options)

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Resolve pick, confirm, and autocomplete prompts on selection."""
        if self._kind == "pick":
            value = self._pick_values[event.option_index]
            await self._finish(None if value is _NONE else value)
        elif self._kind == "confirm":
            await self._finish(event.option_index == 0)
        elif self._kind == "auto":
            await self._finish(str(event.option.prompt))

    async def on_key(self, event) -> None:
        """Choice keys outside text inputs (1-9 pick an option, y/n confirm, r retries a failed step); arrow keys
        shuttle focus between the autocomplete input and its suggestion list."""
        if isinstance(self.screen, _ReportScreen):
            return  # keys typed in the report dialog never answer the prompt underneath
        if self._kind in ("pick", "confirm") and not isinstance(self.focused, Input):
            value = self._choice_for_key(event.key)
            if value is not _NO_CHOICE:
                event.stop()
                await self._finish(value)
            return
        if self._kind != "auto":
            return
        if event.key == "down" and isinstance(self.focused, Input):
            option_list = self.query_one("#clabe-options", OptionList)
            if option_list.option_count:
                option_list.focus()
                option_list.highlighted = 0
                event.stop()
        elif event.key == "up" and isinstance(self.focused, OptionList):
            option_list = self.query_one("#clabe-options", OptionList)
            if option_list.highlighted == 0:
                self.query_one("#clabe-input", Input).focus()
                event.stop()

    def _choice_for_key(self, key: str) -> object:
        """The answer ``key`` gives the open pick/confirm prompt, or ``_NO_CHOICE`` when it gives none."""
        if self._kind == "confirm" and key in ("y", "n", "1", "2"):
            return key in ("y", "1")
        if self._kind == "pick":
            if key == "r" and self._pick_retry:
                return "retry"
            if len(key) == 1 and key.isdigit() and 1 <= int(key) <= min(9, len(self._pick_values)):
                value = self._pick_values[int(key) - 1]
                return None if value is _NONE else value
        return _NO_CHOICE

    async def _release_pending(self, value: object) -> None:
        """Tear down the waiting prompt (inline or modal) and hand ``value`` to its caller."""
        reply, self._pending, self._kind = self._pending, None, None
        while len(self.screen_stack) > 1:
            await self.pop_screen()
        await self.query_one("#clabe-prompt", Vertical).remove_children()
        if reply is not None:
            reply.put(value)

    async def cancel_pending(self) -> None:
        """Abort the waiting prompt, if any; its caller raises PromptCancelledError."""
        if self._pending is not None:
            await self._release_pending(_PROMPT_CANCELLED)

    async def action_cancel(self) -> None:
        """Abort on Ctrl+C.

        Textual consumes Ctrl+C as a key event, not a signal, so we propagate
        the interrupt ourselves. If a prompt is waiting we release it with the
        cancel sentinel (which raises KeyboardInterrupt at the call site);
        otherwise we interrupt the main thread directly.
        """
        if self._pending is not None:
            await self._release_pending(_CANCELLED)
        else:
            import _thread

            _thread.interrupt_main()

    async def action_back(self) -> None:
        """Go back to the previous step (Alt+Left): releases the waiting prompt; the run decides."""
        if self._pending is not None:
            await self._release_pending(_BACK)

    async def action_forward(self) -> None:
        """Go forward (Alt+Right): answers the waiting prompt with its earlier answer; the run decides."""
        if self._pending is not None:
            await self._release_pending(_FORWARD)

    async def action_report(self) -> None:
        """Report an issue (F3): asks for a comment, then files the report (the run's records and the comment)."""
        if isinstance(self.screen, _ReportScreen):
            return
        reporter = self.reporter
        if reporter is None:
            self.write_user(
                Text("Nothing to report on yet: an issue can be reported once a run starts.", style="yellow")
            )
            return

        async def _on_dismiss(comment: str | None) -> None:
            """Files the report off the app's thread and says where it went."""
            if comment is None:
                return
            try:
                report_id = await asyncio.to_thread(reporter, comment)
            except Exception as exc:
                logger.exception("Could not save the issue report")
                self.write_user(Text(f"[{_local_time()}] Could not save the issue report: {exc}", style="bold red"))
                return
            self.write_user(
                Text(
                    f"[{_local_time()}] Issue reported ({report_id}); the hub collects it from this PC.", style="green"
                )
            )

        await self.push_screen(_ReportScreen(), _on_dismiss)

    def action_toggle_logs(self) -> None:
        """Show or hide the Logs pane to reclaim vertical space."""
        logs = self.query_one("#clabe-logs", RichLog)
        logs.display = not logs.display
        if logs.display:
            logs.scroll_end(animate=False)
        self.query_one("#clabe-user-log", RichLog).scroll_end(animate=False)


class _TuiActivitySink:
    """Renders activities as animated spinner rows inside the running TUI."""

    def __init__(self, app: _LauncherApp) -> None:
        """Initialize with the running launcher app."""
        self._app = app

    @contextlib.contextmanager
    def activity(self, description: str) -> Generator[None, None, None]:
        """Show an activity row in the Processes pane for the duration of the block."""
        row = self._app.call_from_thread(self._app.add_activity, description)
        try:
            yield
        finally:
            self._app.call_from_thread(self._app.remove_activity, row)


class _TuiLogHandler(logging.Handler):
    """Routes log records (info and above) into the TUI Logs pane."""

    def __init__(self, client: "TextualClient") -> None:
        """Initialize with the owning client."""
        super().__init__(logging.INFO)
        self._client = client

    def emit(self, record: logging.LogRecord) -> None:
        """Format and write a color-coded log record to the Logs pane."""
        try:
            message = self.format(record)
        except Exception:  # noqa: BLE001 -- formatting an arbitrary log record must never crash the log pane
            return
        self._client._write_log(_linkify(message, _log_style(record.levelno)))


def _context_line(context: Any) -> Text:
    """The context bar: workflow, subject, experimenters, rig and host, each labelled; ``—`` when not known yet."""
    experimenters = ", ".join(getattr(context, "experimenter", None) or [])
    fields = (
        ("Subject", getattr(context, "subject", None)),
        ("Experimenters", experimenters or None),
        ("Rig", getattr(context, "rig", None)),
        ("Host", getattr(context, "hostname", None)),
    )
    line = Text(str(getattr(context, "workflow", "")), style="bold")
    for label, value in fields:
        line.append("  │  ", style="dim")
        line.append(f"{label} ", style="dim")
        line.append(value or "—", style="bold" if value else "dim")
    return line


def _options_for(request: AutoCompleteRequest, typed: str) -> list[str]:
    """The options a function returns for ``typed``; none (logged) when it fails."""
    try:
        return request.suggestions(typed)
    except Exception as exc:  # noqa: BLE001 -- a failing search leaves the user typing freely
        logger.warning("The options of %r could not be listed: %s", request.label, exc)
        return []


def _unwrap(value: object) -> object:
    """Translate the cancellation and navigation sentinels into their exceptions."""
    if value is _CANCELLED:
        raise KeyboardInterrupt("Cancelled by user.")
    if value is _PROMPT_CANCELLED:
        raise PromptCancelledError("Prompt cancelled.")
    if value is _BACK:
        raise NavigationRequested("back")
    if value is _FORWARD:
        raise NavigationRequested("forward")
    return value


class TextualClient:
    """
    A [`Client`][clabe.ui.Client] backed by a single persistent Textual app.

    The app is started lazily on first use and runs on a background thread for the remainder of the session.
    Messages, answered prompts, and live activity all render inside the one app; console logging is muted for the
    app's lifetime so nothing corrupts the display.

    Like every client it never validates: `ask` returns the raw answer and whoever drives the client (a run,
    or a [`ClientSession`][clabe.ui.ClientSession]) validates it and asks again if needed.
    """

    #: The method that asks each primitive prompt kind.
    _HANDLERS: ClassVar[dict[str, str]] = {
        "text": "_ask_text",
        "number": "_ask_number",
        "confirm": "_ask_confirm",
        "pick": "_ask_pick",
        "autocomplete": "_ask_autocomplete",
        "path": "_ask_path",
        "form": "_ask_form",
        "group": "_ask_group",
        "table": "_ask_read_only_table",
        "acknowledge": "_ask_acknowledge",
        "markdown": "_ask_acknowledge",
        "media": "_ask_media",
    }

    def __init__(self) -> None:
        self._app: _LauncherApp | None = None
        self._thread: threading.Thread | None = None
        self._log_handler: _TuiLogHandler | None = None
        self._prev_console_level: int | None = None
        self._reporter: Callable[[str], str] | None = None

    def set_context(self, context: Any) -> None:
        """Shows what the run is about (a [`RunContext`][clabe.workflow.RunContext]) in the bar under the header."""
        app = self._ensure()
        app.call_from_thread(app.set_context, context)

    def set_reporter(self, reporter: Callable[[str], str] | None) -> None:
        """Lets the user report an issue (F3): ``reporter`` files a report with the user's comment and returns its
        id. ``None`` turns reporting off."""
        self._reporter = reporter
        if self._app is not None:
            self._app.reporter = reporter

    def _ensure(self) -> _LauncherApp:
        """Start the TUI app on a background thread (once) and return it."""
        if self._app is not None:
            return self._app
        from ..logging import rich_handler

        app = _LauncherApp(show_logs=rich_handler.level <= logging.DEBUG)
        app.reporter = self._reporter
        self._app = app
        self._thread = threading.Thread(target=app.run, name="clabe-tui", daemon=True)
        self._thread.start()
        if not app.ready.wait(timeout=15):
            raise RuntimeError("Timed out starting the TUI.")
        from ..runnable import get_activity_indicator

        get_activity_indicator().set_sink(_TuiActivitySink(app))
        self._capture_logging()
        return app

    def _capture_logging(self) -> None:
        """Mute the console handler and mirror log records into the Logs pane."""
        from ..logging import rich_handler, set_console_level

        self._prev_console_level = rich_handler.level
        set_console_level(logging.CRITICAL + 1)
        handler = _TuiLogHandler(self)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(handler)
        self._log_handler = handler

    def close(self) -> None:
        """Tear down the TUI and restore console logging."""
        if self._app is None:
            return
        from ..logging import set_console_level
        from ..runnable import get_activity_indicator

        get_activity_indicator().set_sink(None)
        if self._log_handler is not None:
            logging.getLogger().removeHandler(self._log_handler)
            self._log_handler = None
        if self._prev_console_level is not None:
            set_console_level(self._prev_console_level)
            self._prev_console_level = None
        try:
            self._app.call_from_thread(self._app.exit)
        except Exception as exc:  # noqa: BLE001 -- best-effort teardown; the thread join below still runs either way
            logger.debug("Ignoring error while exiting the TUI app during close(): %s", exc)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._app = None
        self._thread = None

    # --- Client -------------------------------------------------------------
    def ask(self, request: Request) -> Any:
        """Shows ``request`` in the TUI and returns the raw answer, echoing it in the Session pane.

        Raises:
            PromptCancelledError: `cancel` was called while the prompt was shown.
            ValueError: ``request`` is not a primitive prompt (e.g. an unresolved field request).
        """
        handler = self._HANDLERS.get(request.prompt_kind)
        if handler is None:
            raise ValueError(f"Clients cannot ask {request.prompt_kind!r} prompts; resolve the request first.")
        answer = getattr(self, handler)(request)
        self._echo_answer(request, answer)
        return answer

    def notify(self, message: str, level: MessageLevel = MessageLevel.INFO) -> None:
        """Writes a timestamped, level-styled message to the Session pane."""
        self._ensure()
        line = Text(f"[{_local_time()}] ", style="dim")
        line.append_text(_linkify(message, _RICH_STYLES[level]))
        self._write_user(line)

    def header(self, text: str) -> None:
        """Shows the banner as the empty-state logo in the Session pane."""
        app = self._ensure()
        app.call_from_thread(app.set_logo, text)

    def cancel(self) -> None:
        """Abort the waiting prompt from any thread; it raises `PromptCancelledError`."""
        app = self._app
        if app is None:
            return
        try:
            app.call_from_thread(app.cancel_pending)
        except RuntimeError as exc:  # the app is shutting down or this is the app's own thread
            logger.debug("Could not cancel the TUI prompt: %s", exc)

    def _write_user(self, renderable: object) -> None:
        """Forward a renderable to the Session pane on the app thread."""
        if self._app is not None:
            self._app.call_from_thread(self._app.write_user, renderable)

    def _write_log(self, renderable: object) -> None:
        """Forward a renderable to the Logs pane on the app thread."""
        if self._app is not None:
            self._app.call_from_thread(self._app.write_log, renderable)

    def set_experiment(self, name: str) -> None:
        """Show the running experiment name in the TUI header."""
        app = self._ensure()
        app.call_from_thread(app.set_experiment, name)

    def _echo_answer(self, request: Request, value: object) -> None:
        """Append an answered prompt as a timestamped line in the Session pane."""
        if (
            value is None
            or value == ""
            or isinstance(value, Action)
            or request.prompt_kind in ("acknowledge", "markdown", "media")
        ):
            return
        key = getattr(request, "field", None) or getattr(request, "label", None) or request.prompt_kind
        if isinstance(request, PickRequest):
            shown = {choice.value: choice.display for choice in request.choices()}
            value = " ".join(shown.get(str(value), str(value)).split())
        self._ensure()
        line = Text(f"[{_local_time()}] ", style="dim")
        line.append("› ", style="dim")
        line.append(f"{key}: ")
        line.append(str(value), style="bold")
        self._write_user(line)

    def _ask_text(self, request: TextRequest) -> str:
        """Request a text prompt from the app and block until answered."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_text, request, reply)
        return _unwrap(reply.get()) or ""

    def _ask_number(self, request: NumberRequest) -> str:
        """Request a number as typed text (validation coerces it)."""
        default = f"{request.default:g}" if request.default is not None else None
        return self._ask_text(TextRequest(label=request.label, default=default, field=request.field))

    def _ask_autocomplete(self, request: AutoCompleteRequest) -> str:
        """Request an autocomplete prompt and block until answered."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_autocomplete, request, reply)
        return _unwrap(reply.get()) or ""

    def _ask_pick(self, request: PickRequest) -> str | Action | None:
        """Request a pick prompt and block until answered."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_pick, request, reply)
        return _unwrap(reply.get())

    def _ask_confirm(self, request: ConfirmRequest) -> bool:
        """Request a confirm prompt and block until answered."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_confirm, request, reply)
        return bool(_unwrap(reply.get()))

    def _ask_path(self, request: PathRequest) -> Path | None:
        """Request the file-browser modal and block until the user picks or cancels."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_path, request, reply)
        return _unwrap(reply.get())

    def _ask_form(self, request: FormRequest) -> object | None:
        """Push the form modal and block until the user submits or cancels."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_form, request, reply)
        return _unwrap(reply.get())

    def _ask_group(self, request: GroupRequest) -> object | None:
        """Asks a group as a form of its compiled model."""
        return self._ask_form(FormRequest(model=request.model(), title=request.title or "Group"))

    def _ask_read_only_table(self, request: ReadOnlyTable) -> bool:
        """Push the read-only table modal and block until the user answers."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_read_only_table, request, reply)
        return bool(_unwrap(reply.get()))

    def _ask_media(self, request: MediaRequest) -> None:
        """Opens an HTML or web page in the browser (an image: warns), names it, and waits like an acknowledgement."""
        from ._browser import open_page

        opened = open_page(request)
        if opened is None:
            logger.warning("The TUI cannot show the %s; open it yourself: %s", request.media, request.describe())
        self._ask_acknowledge(request, opened)

    def _ask_acknowledge(
        self, request: AcknowledgeRequest | MarkdownRequest | MediaRequest, opened: str | None = None
    ) -> None:
        """Push the acknowledge modal and block until the user dismisses it."""
        app = self._ensure()
        reply: queue.Queue = queue.Queue()
        app.call_from_thread(app.ask_acknowledge, request, reply, opened)
        _unwrap(reply.get())
