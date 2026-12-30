"""Small accessible building blocks the dashboard pages share."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Protocol

from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement
from nicegui.events import GenericEventArguments

from sta_fw.dashboard.display import datetime_value, format_local_time


class ShellRenderer(Protocol):
    def __call__(self, *, active: str) -> ui.label: ...


class TextTag(TextElement):
    """Any HTML element whose content is plain text, escaped like every NiceGUI label."""

    def __init__(self, tag: str, text: str = "") -> None:
        super().__init__(tag=tag, text=text)


def set_time(tag: TextTag, moment: datetime) -> None:
    """Shows `moment` in the machine's time zone, with its UTC instant as the machine value."""
    tag.set_text(format_local_time(moment))
    tag.props["datetime"] = datetime_value(moment)


def time_tag(moment: datetime) -> TextTag:
    tag = TextTag("time")
    set_time(tag, moment)
    return tag


def page_link(text: str, target: str) -> ui.link:
    """A link inside a page, in a colour that keeps 4.5:1 contrast on white."""
    return ui.link(text, target).classes("font-medium underline sta-link")


def heading(text: str, level: int) -> ui.label:
    return ui.label(text).props(f'role="heading" aria-level="{level}"')


def page_heading(text: str, description: str) -> ui.label:
    with ui.column().classes("sta-page-heading"):
        title = heading(text, 2)
        TextTag("p", description)
    return title


def set_project_title(heading_label: ui.label, project: str, page: str) -> None:
    heading_label.set_text(project)
    ui.page_title(f"{page} - {project}")


def status_line(text: str) -> ui.label:
    return ui.label(text).props('role="status" aria-live="polite"')


def focus(element: ui.element) -> None:
    if not element.is_deleted:
        element.client.run_javascript(
            f"requestAnimationFrame(() => document.getElementById('{element.html_id}')?.focus())"
        )


def _emit_value(
    element: ui.element, on_change: Callable[[str], None], *, event: str = "change"
) -> None:
    def handle(event: GenericEventArguments) -> None:
        on_change(str(event.args) if event.args is not None else "")

    element.on(event, handle, js_handler="(event) => emit(event.target.value)")


def labelled_select(
    label: str,
    options: Sequence[tuple[str, str]],
    *,
    value: str,
    on_change: Callable[[str], None],
) -> ui.element:
    """A native `<select>` with a `<label>`: keyboard and screen readers work without ARIA."""
    with ui.element("div").classes("sta-field"):
        label_element = TextTag("label", label)
        select = ui.element("select").classes("sta-control")
        label_element.props["for"] = select.html_id
        set_select_options(select, options, value)
    _emit_value(select, on_change)
    return select


def set_select_options(select: ui.element, options: Sequence[tuple[str, str]], value: str) -> None:
    select.clear()
    with select:
        for option_value, option_text in options:
            option = TextTag("option", option_text)
            option.props["value"] = option_value
            if option_value == value:
                option.props["selected"] = True


def labelled_number(
    label: str,
    *,
    value: int,
    low: int,
    high: int,
    on_change: Callable[[str], None],
    update_on_input: bool = False,
) -> ui.element:
    with ui.element("div").classes("sta-field"):
        label_element = TextTag("label", label)
        number = ui.element("input").classes("sta-control")
        label_element.props["for"] = number.html_id
        number.props.update(
            {
                "type": "number",
                "min": str(low),
                "max": str(high),
                "step": "1",
                "inputmode": "numeric",
                "value": str(value),
            }
        )
    _emit_value(number, on_change, event="input" if update_on_input else "change")
    return number


def labelled_text(
    label: str, *, value: str, on_change: Callable[[str], None], secret: bool = False
) -> ui.element:
    """A labelled text input; `secret` hides what is typed and keeps browsers from saving it."""
    with ui.element("div").classes("sta-field"):
        label_element = TextTag("label", label)
        text_input = ui.element("input").classes(
            "sta-control" if secret else "sta-control sta-mono"
        )
        label_element.props["for"] = text_input.html_id
        text_input.props.update(
            {
                "type": "password" if secret else "text",
                "spellcheck": "false",
                "autocomplete": "new-password" if secret else "off",
            }
        )
        # A secret box holds no value on the server: any later update of the page would put that
        # value back into the box and wipe what the person has typed since.
        if not secret:
            text_input.props["value"] = value
    _emit_value(text_input, on_change, event="input")
    return text_input


def set_input_value(element: ui.element, value: str) -> None:
    """Sets a native input's value, also when a person typed text the server never saw."""
    element.props["value"] = value
    if not element.is_deleted:
        element.client.run_javascript(
            f"const input = document.getElementById({json.dumps(element.html_id)});"
            f" if (input) input.value = {json.dumps(value)};"
        )


def labelled_date(label: str, *, value: str, on_change: Callable[[str], None]) -> ui.element:
    with ui.element("div").classes("sta-field"):
        label_element = TextTag("label", label)
        date_input = ui.element("input").classes("sta-control")
        label_element.props["for"] = date_input.html_id
        date_input.props.update({"type": "date", "value": value})
    _emit_value(date_input, on_change, event="input")
    return date_input


def text_list(items: Sequence[str], *, label: str | None = None) -> ui.element:
    container = ui.element("ul").classes("sta-list")
    if label is not None:
        container.props["aria-label"] = label
    with container:
        for item in items:
            TextTag("li", item)
    return container
